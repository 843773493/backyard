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
import { pathToFileURL } from "node:url";

import { parse as parseJsonc } from "jsonc-parser";

import { archivePluginDirectory } from "./artifact-directory.mjs";
import { buildPluginSdk } from "./build-sdk.mjs";

export const GATEWAY_CHANNEL_FILES = Object.freeze([
  ["resources/plugins/gateway-channels/plugin.jsonc", "plugin.jsonc"],
  ["resources/plugins/gateway-channels/package.json", "package.json"],
  ["resources/plugins/gateway-channels/bun.lock", "bun.lock"],
  ["resources/plugins/gateway-channels/src/entry.mjs", "src/entry.mjs"],
  ["resources/plugins/gateway-channels/src/accounts.mjs", "src/accounts.mjs"],
  ["resources/plugins/gateway-channels/src/flows.mjs", "src/flows.mjs"],
  ["resources/plugins/gateway-channels/src/shared.mjs", "src/shared.mjs"],
  ["resources/plugins/gateway-channels/src/platforms/qq.mjs", "src/platforms/qq.mjs"],
  ["resources/plugins/gateway-channels/src/platforms/feishu.mjs", "src/platforms/feishu.mjs"],
  ["resources/plugins/gateway-channels/skills/channel-communication/SKILL.md", "skills/channel-communication/SKILL.md"],
]);

function parseArguments(args) {
  const values = new Map();
  for (let index = 0; index < args.length; index += 2) {
    const key = args[index], value = args[index + 1];
    if (!key?.startsWith("--") || !value || values.has(key)) {
      throw new Error("Gateway 通道插件打包参数必须是唯一的 --key value 对");
    }
    values.set(key, value);
  }
  for (const key of ["--out", "--target-json", "--bun", "--node"]) {
    if (!values.has(key)) throw new Error(`Gateway 通道插件打包缺少 ${key}`);
  }
  const output = path.resolve(values.get("--out"));
  if (!output.toLowerCase().endsWith(".zip")) throw new Error("--out 必须指向 ZIP 文件");
  return {
    output,
    target: JSON.parse(values.get("--target-json")),
    bunExecutable: path.resolve(values.get("--bun")),
    nodeExecutable: path.resolve(values.get("--node")),
  };
}

function assertRepositoryRoot(root) {
  for (const required of ["package.json", "sdk/node", ...GATEWAY_CHANNEL_FILES.map(([source]) => source)]) {
    if (!existsSync(path.join(root, required))) {
      throw new Error(`请从仓库根目录运行 Gateway 通道插件打包脚本；缺少 ${required}`);
    }
  }
}

function sourceDependencies(projectRoot) {
  const root = path.join(projectRoot, "resources/plugins/gateway-channels");
  const manifest = JSON.parse(readFileSync(path.join(root, "package.json"), "utf8"));
  const errors = [];
  const lock = parseJsonc(readFileSync(path.join(root, "bun.lock"), "utf8"), errors, { allowTrailingComma: true });
  if (errors.length || lock.lockfileVersion !== 1 || Object.keys(lock.workspaces ?? {}).length !== 1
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

function prepareDependencies({ projectRoot, stage, target, bunExecutable, sdk }) {
  const sourceRoot = path.join(projectRoot, "resources/plugins/gateway-channels");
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
  const { projectRoot, output, target, bunExecutable, nodeExecutable } = options;
  assertRepositoryRoot(projectRoot);
  sourceDependencies(projectRoot);
  validateTarget(target, nodeExecutable);
  if (!path.isAbsolute(output) || existsSync(output)) {
    throw new Error(`Gateway 通道插件目录必须是未使用的绝对路径: ${output}`);
  }
  const sdk = options.sdk ?? buildPluginSdk({
    projectRoot, language: "node", bunExecutable, nodeExecutable,
  });
  const input = createHash("sha256").update(JSON.stringify({
    target, sdk: sdk.digest, bunExecutable, nodeExecutable,
  }));
  input.update(run(bunExecutable, ["--version"], projectRoot, process.env));
  input.update(run(nodeExecutable, ["--version"], projectRoot, process.env));
  for (const relative of [
    "resources/plugins/gateway-channels/package.json",
    "resources/plugins/gateway-channels/bun.lock",
    "scripts/plugins/pack-gateway-channels.mjs",
  ]) input.update(relative).update(readFileSync(path.join(projectRoot, relative)));
  const cache = path.join(projectRoot, "out/plugin-dependencies/gateway-channels", input.digest("hex"));
  mkdirSync(path.dirname(cache), { recursive: true });
  if (!existsSync(cache)) {
    const temporary = mkdtempSync(path.join(path.dirname(cache), ".prepare-"));
    try {
      const prepared = prepareDependencies({ ...options, stage: temporary, sdk });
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
    for (const [source, relative] of GATEWAY_CHANNEL_FILES) {
      if (["plugin.jsonc", "package.json", "bun.lock"].includes(relative)) continue;
      mkdirSync(path.dirname(path.join(directory, relative)), { recursive: true });
      cpSync(path.join(projectRoot, source), path.join(directory, relative));
    }
    const manifest = parseJsonc(readFileSync(
      path.join(projectRoot, "resources/plugins/gateway-channels/plugin.jsonc"), "utf8"));
    manifest.target = target;
    writeFileSync(path.join(directory, "plugin.jsonc"), JSON.stringify(manifest, null, 2) + "\n");
    renameSync(directory, output);
    return output;
  } finally {
    rmSync(stage, { recursive: true, force: true });
  }
}

export async function packGatewayChannels(options) {
  const { output } = options;
  if (!path.isAbsolute(output) || !output.toLowerCase().endsWith(".zip") || existsSync(output)) {
    throw new Error(`Gateway 通道插件包输出必须是未使用的 ZIP 绝对路径: ${output}`);
  }
  mkdirSync(path.dirname(output), { recursive: true });
  const stage = mkdtempSync(path.join(path.dirname(output), ".gateway-channels-zip-"));
  try {
    const directory = await buildGatewayChannelsDirectory({ ...options, output: path.join(stage, "package") });
    await archivePluginDirectory(options.projectRoot, directory, output);
  } finally {
    rmSync(stage, { recursive: true, force: true });
  }
}

if (process.argv[1] && import.meta.url === pathToFileURL(path.resolve(process.argv[1])).href) {
  const options = parseArguments(process.argv.slice(2));
  await packGatewayChannels({ projectRoot: process.cwd(), ...options });
  console.log(`Gateway 通道插件 ZIP 已生成: ${options.output}`);
}
