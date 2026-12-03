import { cpSync, existsSync, mkdtempSync, mkdirSync, readFileSync, readdirSync, renameSync, rmSync, writeFileSync } from "node:fs";
import os from "node:os";
import path from "node:path";
import { createHash } from "node:crypto";

import { parseArgs } from "node:util";

export function developerToolsRuntimeFiles(packageRoot) {
  const walk = directory => readdirSync(path.join(packageRoot, directory), { withFileTypes: true })
    .flatMap(entry => {
      const relative = `${directory}/${entry.name}`;
      if (entry.isDirectory()) return walk(relative);
      if (entry.name === "AGENTS.md") return [];
      if (!entry.isFile()) throw new Error(`不支持的开发工具包源码类型: ${relative}`);
      return [relative];
    });
  return ["LICENSE", ...["src", "skills"].flatMap(walk)].sort();
}

function validateDependencies(root) {
  const manifest = JSON.parse(readFileSync(path.join(root, "package.json"), "utf8"));
  const lock = Bun.JSONC.parse(readFileSync(path.join(root, "bun.lock"), "utf8"));
  if (lock.lockfileVersion !== 1 || JSON.stringify(manifest.dependencies) !== JSON.stringify(lock.workspaces?.[""]?.dependencies)) {
    throw new Error("developer-tools package.json 与 Bun 文本锁文件 根依赖不一致");
  }
}


function run(executable, args, cwd, env) {
  const result = Bun.spawnSync([executable, ...args], { cwd, env, stdout: "pipe", stderr: "pipe" });
  if (result.exitCode !== 0) {
    throw new Error(`插件构建阶段失败: ${path.basename(executable)} ${args[0]} exit=${result.exitCode}:\n${result.stdout.toString("utf8")}\n${result.stderr.toString("utf8")}`);
  }
  return result.stdout.toString("utf8");
}


function prepareDependencies({ sourceRoot, stage, target, bunExecutable, nodeExecutable, nodeGypEntrypoint, pythonExecutable, sdk }) {
  if (!target || target.os !== ({ linux: "linux", win32: "windows", darwin: "macos" }[process.platform]) ||
      target.architecture !== ({ x64: "x64", arm64: "arm64" }[process.arch])) {
    throw new Error("developer-tools 含 node-pty，当前构建主机没有匹配的原生目标制品；拒绝跨 OS/架构构建");
  }
  if (!bunExecutable || !nodeExecutable || !nodeGypEntrypoint) throw new Error("插件发布构建缺少 Bun、目标 Node 或 node-gyp");
  const probe = Bun.spawnSync([nodeExecutable, "-p", "JSON.stringify({version:process.versions.node,abi:process.versions.modules})"], { stdout: "pipe", stderr: "pipe" });
  if (probe.exitCode !== 0) throw new Error("目标 Node 不能在当前构建主机执行，缺少可验证的 node-pty 目标制品");
  const runtime = JSON.parse(probe.stdout.toString("utf8"));
  if (runtime.version !== target.node.version || runtime.abi !== target.node.abi) {
    throw new Error(`目标 Node 与插件 manifest 不匹配: ${runtime.version}/${runtime.abi}`);
  }
  const packageRoot = path.join(stage, "source");
  mkdirSync(packageRoot, { recursive: true });
  cpSync(path.join(sourceRoot, "package.json"), path.join(packageRoot, "package.json"));
  cpSync(path.join(sourceRoot, "bun.lock"), path.join(packageRoot, "bun.lock"));
  const sdkPath = `vendor/sdk/${sdk.digest}/${path.basename(sdk.archive)}`;
  mkdirSync(path.dirname(path.join(packageRoot, sdkPath)), { recursive: true });
  cpSync(sdk.archive, path.join(packageRoot, sdkPath));
  const manifestPath = path.join(packageRoot, "package.json");
  const manifest = JSON.parse(readFileSync(manifestPath, "utf8"));
  manifest.dependencies["@boxteam/plugin-sdk"] = `file:${sdkPath}`;
  writeFileSync(manifestPath, JSON.stringify(manifest, null, 2) + "\n");
  const credentialHome = path.join(stage, "home");
  mkdirSync(credentialHome);
  const environment = Object.fromEntries(Object.entries(process.env).filter(([key]) =>
    !/^(NPM_|UV_|PIP_|PYTHON|BUN_)/i.test(key)));
  environment.HOME = credentialHome;
  environment.USERPROFILE = credentialHome;
  environment.BUN_INSTALL_CACHE_DIR = process.env.BUN_INSTALL_CACHE_DIR ?? path.join(os.homedir(), ".bun/install/cache");
  run(bunExecutable, ["--no-env-file", "install", "--lockfile-only", "--ignore-scripts"], packageRoot, environment);
  run(bunExecutable, ["--no-env-file", "install", "--production", "--frozen-lockfile", "--ignore-scripts"], packageRoot, environment);
  rmSync(path.join(packageRoot, "node_modules/.bin"), { recursive: true, force: true });
  const nativePackage = path.join(packageRoot, "node_modules/node-pty");
  const nativeCache = process.platform === "win32"
    ? path.join(process.env.LOCALAPPDATA ?? path.join(os.homedir(), "AppData/Local"), "node-gyp/Cache")
    : path.join(process.env.XDG_CACHE_HOME ?? path.join(os.homedir(), ".cache"), "node-gyp");
  run(nodeExecutable, [nodeGypEntrypoint, "rebuild", `--target=${runtime.version}`, `--devdir=${nativeCache}`,
    ...(pythonExecutable ? [`--python=${pythonExecutable}`] : [])], nativePackage, environment);
  return packageRoot;
}

async function publishDirectory(source, destination) {
  if (process.platform === "win32") {
    // MSVC 构建后的目录仍可能被扫描进程短暂持有，等文件句柄释放后再原子发布。
    for (const delay of [100, 300, 1000, 3000, 5000]) {
      try {
        return renameSync(source, destination);
      } catch (error) {
        if (error.code !== "EPERM" && error.code !== "EBUSY") throw error;
        await Bun.sleep(delay);
      }
    }
  }
  renameSync(source, destination);
}

export async function buildDeveloperToolsDirectory(options) {
  const { packageRoot = import.meta.dirname, cacheRoot, output, target, bunExecutable, nodeExecutable, nodeGypEntrypoint, pythonExecutable, sdk } = options;
  if (!path.isAbsolute(output) || existsSync(output)) throw new Error(`插件目录必须是未使用的绝对路径: ${output}`);
  validateDependencies(packageRoot);
  // 依赖缓存只由声明、锁、SDK 归档与目标构建工具决定，业务源码变化不重装依赖。
  const hash = createHash("sha256").update(JSON.stringify({ target, sdk: sdk.digest, bunExecutable, nodeExecutable, pythonExecutable }));
  hash.update(run(bunExecutable, ["--version"], packageRoot, process.env));
  hash.update(run(pythonExecutable, ["--version"], packageRoot, process.env));
  hash.update(run(nodeExecutable, [nodeGypEntrypoint, "--version"], packageRoot, process.env));
  for (const relative of ["package.json", "bun.lock"]) {
    hash.update(readFileSync(path.join(packageRoot, relative)));
  }
  hash.update(readFileSync(nodeGypEntrypoint)).update(readFileSync(import.meta.path));
  const cache = path.join(cacheRoot, hash.digest("hex"));
  mkdirSync(path.dirname(cache), { recursive: true });
  if (!existsSync(cache)) {
    // MSVC 仍有 MAX_PATH 限制；短 staging 与缓存同卷，发布继续使用原子 rename。
    const temporary = mkdtempSync(process.platform === "win32"
      ? path.join(path.parse(cache).root, "bt-plugin-") : path.join(path.dirname(cache), ".prepare-"));
    try {
      const prepared = prepareDependencies({ ...options, sourceRoot: packageRoot, stage: temporary, sdk });
      await publishDirectory(prepared, cache);
    } finally { rmSync(temporary, { recursive: true, force: true }); }
  }
  mkdirSync(path.dirname(output), { recursive: true });
  const stage = mkdtempSync(path.join(path.dirname(output), ".developer-tools-"));
  const directory = path.join(stage, "package");
  try {
    cpSync(cache, directory, { recursive: true });
    for (const relative of developerToolsRuntimeFiles(packageRoot)) {
      mkdirSync(path.dirname(path.join(directory, relative)), { recursive: true });
      cpSync(path.join(packageRoot, relative), path.join(directory, relative));
    }
    const manifest = Bun.JSONC.parse(readFileSync(path.join(packageRoot, "plugin.jsonc"), "utf8"));
    manifest.version = options.packageVersion ?? manifest.version;
    manifest.target = { os: target.os, architecture: target.architecture, system_baseline: target.system_baseline, node: target.node };
    writeFileSync(path.join(directory, "plugin.jsonc"), JSON.stringify(manifest, null, 2) + "\n");
    await publishDirectory(directory, output);
    return output;
  } finally { rmSync(stage, { recursive: true, force: true }); }
}

if (import.meta.main) {
  const names = ["out", "cache", "target-json", "sdk", "bun", "node", "node-gyp", "python"];
  const { values } = parseArgs({ options: Object.fromEntries(names.map(name => [name, { type: "string" }])) });
  for (const name of names) if (!values[name]) throw new Error(`developer-tools 装配缺少 --${name}`);
  const archive = path.resolve(values.sdk);
  await buildDeveloperToolsDirectory({
    output: path.resolve(values.out), cacheRoot: path.resolve(values.cache),
    target: JSON.parse(values["target-json"]),
    bunExecutable: path.resolve(values.bun), nodeExecutable: path.resolve(values.node),
    nodeGypEntrypoint: path.resolve(values["node-gyp"]), pythonExecutable: path.resolve(values.python),
    sdk: { archive, digest: createHash("sha256").update(readFileSync(archive)).digest("hex") },
  });
}
