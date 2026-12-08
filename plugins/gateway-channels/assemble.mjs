import { createHash } from "node:crypto";
import {
  cpSync,
  existsSync,
  mkdirSync,
  mkdtempSync,
  readFileSync,
  renameSync,
  rmSync,
  writeFileSync,
} from "node:fs";
import os from "node:os";
import path from "node:path";
import { parseArgs } from "node:util";

export const GATEWAY_CHANNEL_FILES = Object.freeze([
  "LICENSE",
  "plugin.jsonc",
  "package.json",
  "bun.lock",
  "src/entry.mjs",
  "src/accounts.mjs",
  "src/flows.mjs",
  "src/shared.mjs",
  "src/platforms/qq.mjs",
  "src/platforms/feishu.mjs",
  "skills/channel-communication/SKILL.md",
]);

function validateDependencies(root) {
  const manifest = JSON.parse(readFileSync(path.join(root, "package.json"), "utf8"));
  const lock = Bun.JSONC.parse(readFileSync(path.join(root, "bun.lock"), "utf8"));
  if (lock.lockfileVersion !== 1 || Object.keys(lock.workspaces ?? {}).length !== 1
      || JSON.stringify(manifest.dependencies) !== JSON.stringify(lock.workspaces?.[""]?.dependencies)) {
    throw new Error("Gateway 通道插件 package.json 与 Bun 文本锁根依赖不一致");
  }
}

function run(executable, args, cwd, environment) {
  const result = Bun.spawnSync([executable, ...args], {
    cwd,
    env: environment,
    stdout: "pipe",
    stderr: "pipe",
  });
  if (result.exitCode !== 0) {
    throw new Error(`Gateway 通道插件构建失败: ${path.basename(executable)} ${args[0]} exit=${result.exitCode}:\n`
      + result.stdout.toString("utf8") + result.stderr.toString("utf8"));
  }
  return result.stdout.toString("utf8");
}

function validateTarget(target, nodeExecutable) {
  const hostOs = { linux: "linux", win32: "windows", darwin: "macos" }[process.platform];
  const hostArchitecture = { x64: "x64", arm64: "arm64" }[process.arch];
  if (target?.os !== hostOs || target?.architecture !== hostArchitecture
      || typeof target.system_baseline !== "string" || !target.system_baseline) {
    throw new Error("Gateway 通道插件必须在匹配目标 OS、架构与系统基线的构建主机准备完整依赖");
  }
  const result = Bun.spawnSync([nodeExecutable, "-p",
    "JSON.stringify({version:process.versions.node,abi:process.versions.modules})"], {
    stdout: "pipe", stderr: "pipe",
  });
  if (result.exitCode !== 0) throw new Error("Gateway 通道插件目标 Node 无法执行");
  const runtime = JSON.parse(result.stdout.toString("utf8"));
  if (target.node?.version !== runtime.version || target.node?.abi !== runtime.abi) {
    throw new Error(`Gateway 通道插件 Node 目标不匹配: target=${target.node?.version}/${target.node?.abi}, `
      + `actual=${runtime.version}/${runtime.abi}`);
  }
}

function prepareDependencies({ sourceRoot, stage, bunExecutable, sdk }) {
  const packageRoot = path.join(stage, "package");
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
  environment.BUN_INSTALL_CACHE_DIR = process.env.BUN_INSTALL_CACHE_DIR
    ?? path.join(os.homedir(), ".bun/install/cache");
  run(bunExecutable, ["--no-env-file", "install", "--lockfile-only", "--ignore-scripts"], packageRoot, environment);
  run(bunExecutable, ["--no-env-file", "install", "--production", "--frozen-lockfile", "--ignore-scripts"],
    packageRoot, environment);
  rmSync(path.join(packageRoot, "node_modules/.bin"), { recursive: true, force: true });
  return packageRoot;
}

export async function buildGatewayChannelsDirectory(options) {
  const { packageRoot = import.meta.dirname, cacheRoot, output, target, bunExecutable, nodeExecutable, sdk } = options;
  validateDependencies(packageRoot);
  validateTarget(target, nodeExecutable);
  if (!path.isAbsolute(output) || existsSync(output)) {
    throw new Error(`Gateway 通道插件目录必须是未使用的绝对路径: ${output}`);
  }
  const input = createHash("sha256").update(JSON.stringify({
    target, sdk: sdk.digest, bunExecutable, nodeExecutable,
  }));
  input.update(run(bunExecutable, ["--version"], packageRoot, process.env));
  input.update(run(nodeExecutable, ["--version"], packageRoot, process.env));
  for (const relative of ["package.json", "bun.lock"]) {
    input.update(relative).update(readFileSync(path.join(packageRoot, relative)));
  }
  input.update(readFileSync(import.meta.path));
  const cache = path.join(cacheRoot, input.digest("hex"));
  mkdirSync(path.dirname(cache), { recursive: true });
  if (!existsSync(cache)) {
    const temporary = mkdtempSync(path.join(path.dirname(cache), ".prepare-"));
    try {
      const prepared = prepareDependencies({ sourceRoot: packageRoot, stage: temporary, bunExecutable, sdk });
      renameSync(prepared, cache);
    } finally {
      rmSync(temporary, { recursive: true, force: true });
    }
  }

  mkdirSync(path.dirname(output), { recursive: true });
  const stage = mkdtempSync(path.join(path.dirname(output), ".gateway-channels-"));
  const directory = path.join(stage, "package");
  try {
    cpSync(cache, directory, { recursive: true });
    for (const relative of GATEWAY_CHANNEL_FILES) {
      if (["plugin.jsonc", "package.json", "bun.lock"].includes(relative)) continue;
      mkdirSync(path.dirname(path.join(directory, relative)), { recursive: true });
      cpSync(path.join(packageRoot, relative), path.join(directory, relative));
    }
    const manifest = Bun.JSONC.parse(readFileSync(
      path.join(packageRoot, "plugin.jsonc"), "utf8"));
    manifest.version = options.packageVersion ?? manifest.version;
    manifest.target = target;
    writeFileSync(path.join(directory, "plugin.jsonc"), JSON.stringify(manifest, null, 2) + "\n");
    renameSync(directory, output);
    return output;
  } finally {
    rmSync(stage, { recursive: true, force: true });
  }
}

if (import.meta.main) {
  const { values } = parseArgs({ options: Object.fromEntries(
    ["out", "target-json", "sdk", "cache", "bun", "node"].map(name => [name, { type: "string" }]),
  ) });
  const archive = path.resolve(values.sdk);
  await buildGatewayChannelsDirectory({
    output: path.resolve(values.out),
    cacheRoot: path.resolve(values.cache),
    target: JSON.parse(values["target-json"]),
    bunExecutable: path.resolve(values.bun),
    nodeExecutable: path.resolve(values.node),
    sdk: {
      archive,
      digest: createHash("sha256").update(readFileSync(archive)).digest("hex"),
    },
  });
}
