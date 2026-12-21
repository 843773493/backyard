import { cpSync, existsSync, mkdtempSync, mkdirSync, readFileSync, renameSync, rmSync } from "node:fs";
import os from "node:os";
import path from "node:path";
import { createHash } from "node:crypto";

import { parseArgs } from "node:util";

function run(executable, args, cwd, env) {
  const result = Bun.spawnSync([executable, ...args], { cwd, env, stdout: "pipe", stderr: "pipe" });
  if (result.exitCode !== 0) {
    throw new Error(`MCP 插件构建阶段失败: ${path.basename(executable)} ${args[0]} exit=${result.exitCode}: ${result.stderr.toString("utf8")}`);
  }
  return result.stdout.toString("utf8");
}

function validateTarget(target, pythonExecutable) {
  const hostOs = { linux: "linux", win32: "windows", darwin: "macos" }[process.platform];
  const hostArchitecture = { x64: "x64", arm64: "arm64" }[process.arch];
  if (target?.os !== hostOs || target?.architecture !== hostArchitecture) {
    throw new Error("MCP 插件含 Python 目标依赖，当前构建主机没有匹配的原生制品；拒绝跨 OS/架构构建");
  }
  if (!target.python) throw new Error("MCP stdio 插件 target 必须声明 Python runtime");
  const actual = JSON.parse(Bun.spawnSync([pythonExecutable, "-c",
    "import json,sys; print(json.dumps({'version':sys.version.split()[0], 'abi':f'cp{sys.version_info.major}{sys.version_info.minor}'}))"],
    { stdout: "pipe", stderr: "pipe" }).stdout.toString("utf8"));
  if (actual.version !== target.python.version || actual.abi !== target.python.abi) {
    throw new Error(`MCP 插件 Python 目标与构建解释器不匹配: target=${target.python.version}/${target.python.abi}, actual=${actual.version}/${actual.abi}`);
  }
  const manifestTarget = { os: target.os, architecture: target.architecture,
    system_baseline: target.system_baseline, python: target.python };
  return manifestTarget;
}

export async function buildMcpStdioDirectory(options) {
  const { packageRoot = import.meta.dirname, cacheRoot, output, target, uvExecutable, pythonExecutable,
    pythonArchiveSha256, sdk, processBinding } = options;
  if (!path.isAbsolute(output) || existsSync(output)) throw new Error(`MCP 插件目录必须是未使用的绝对路径: ${output}`);
  const manifest = Bun.JSONC.parse(readFileSync(path.join(packageRoot, "plugin.jsonc"), "utf8"));
  manifest.version = options.packageVersion ?? manifest.version;
  const targetManifest = validateTarget(target, pythonExecutable);
  // 产品传入已校验的解释器归档身份，换候选的暂存目录仍能命中同一份准备结果。
  const python = pythonArchiveSha256 ? { archive: pythonArchiveSha256 } : { executable: pythonExecutable };
  const hash = createHash("sha256").update(JSON.stringify({ target: targetManifest, sdk: sdk.digest, uvExecutable, python }));
  hash.update(run(uvExecutable, ["--version"], packageRoot, process.env));
  for (const file of ["pyproject.toml", "uv.lock"]) {
    hash.update(readFileSync(path.join(packageRoot, file)));
  }
  hash.update(readFileSync(import.meta.path));
  const cache = path.join(cacheRoot, hash.digest("hex"));
  mkdirSync(path.dirname(cache), { recursive: true });
  const reused = existsSync(cache);
  if (!reused) {
    const stage = mkdtempSync(path.join(path.dirname(cache), ".prepare-"));
    try {
      const source = path.join(stage, "package");
      mkdirSync(source);
      const sdkPath = `vendor/sdk/${sdk.digest}/${path.basename(sdk.archive)}`;
      mkdirSync(path.dirname(path.join(source, sdkPath)), { recursive: true });
      cpSync(sdk.archive, path.join(source, sdkPath));
      const project = readFileSync(path.join(packageRoot, "pyproject.toml"), "utf8")
        .replace("dependencies = [", `dependencies = [\n    "backyard-plugin-sdk==${sdk.version}",`)
        + `\n[tool.uv.sources]\nbackyard-plugin-sdk = { path = "${sdkPath}" }\n`;
      await Bun.write(path.join(source, "pyproject.toml"), project);
      cpSync(path.join(packageRoot, "uv.lock"), path.join(source, "uv.lock"));
      const home = path.join(stage, "home");
      mkdirSync(home);
      const environment = Object.fromEntries(Object.entries(process.env).filter(([key]) => !/^(UV_|PIP_|PYTHON)/i.test(key)));
      environment.HOME = home;
      environment.USERPROFILE = home;
      environment.UV_CACHE_DIR = process.env.UV_CACHE_DIR ?? (process.platform === "win32"
        ? path.join(process.env.LOCALAPPDATA ?? os.homedir(), "uv/cache") : path.join(os.homedir(), ".cache/uv"));
      const requirements = path.join(stage, "requirements.txt");
      run(uvExecutable, ["--no-config", "lock", "--project", source, "--python", pythonExecutable], source, environment);
      run(uvExecutable, ["--no-config", "export", "--locked", "--no-dev", "--no-emit-project", "--format", "requirements-txt",
        "--project", source, "--output-file", requirements], source, environment);
      run(uvExecutable, ["--no-config", "pip", "install", "--python", pythonExecutable, "--target", path.join(source, "python/site-packages"),
        "--require-hashes", "--no-deps", "--no-build", "--requirements", requirements], source, environment);
      renameSync(source, cache);
    } finally { rmSync(stage, { recursive: true, force: true }); }
  }
  console.log(`[package:plugin] mcp-stdio dependencies=${reused ? "reuse" : "prepare"}`);
  mkdirSync(path.dirname(output), { recursive: true });
  const stage = mkdtempSync(path.join(path.dirname(output), ".mcp-stdio-"));
  try {
    const directory = path.join(stage, "package");
    cpSync(cache, directory, { recursive: true });
    for (const file of ["LICENSE", "bridge.py"]) cpSync(path.join(packageRoot, file), path.join(directory, file));
    cpSync(processBinding, path.join(directory, "backyard_process_runtime.py"));
    await Bun.write(path.join(directory, "plugin.jsonc"), JSON.stringify({ ...manifest, target: targetManifest }, null, 2) + "\n");
    renameSync(directory, output);
    return output;
  } finally { rmSync(stage, { recursive: true, force: true }); }
}

if (import.meta.main) {
  const { values } = parseArgs({ options: Object.fromEntries(
    ["out", "target-json", "sdk", "cache", "python", "uv", "sdk-version", "process-binding"].map(name => [name, { type: "string" }]),
  ) });
  const archive = path.resolve(values.sdk);
  await buildMcpStdioDirectory({
    output: path.resolve(values.out),
    cacheRoot: path.resolve(values.cache),
    target: JSON.parse(values["target-json"]),
    pythonExecutable: path.resolve(values.python),
    uvExecutable: path.resolve(values.uv),
    processBinding: path.resolve(values["process-binding"]),
    sdk: {
      archive,
      digest: createHash("sha256").update(readFileSync(archive)).digest("hex"),
      version: values["sdk-version"],
    },
  });
}
