import { createHash } from "node:crypto";
import { existsSync, mkdirSync, readFileSync, renameSync, rmSync, writeFileSync } from "node:fs";
import path from "node:path";
import { parse } from "jsonc-parser";
import { buildPluginSdk } from "../../plugins/build-sdk.mjs";
import { pluginDirectoryDigest } from "../../plugins/artifact-directory.mjs";
import { buildDeveloperToolsDirectory, developerToolsSourceDigest } from "../../plugins/pack-developer-tools.mjs";
import { buildCuaDriverDirectory } from "../../plugins/pack-cua-driver.mjs";
import { buildGatewayChannelsDirectory } from "../../plugins/pack-gateway-channels.mjs";
import { CUA_FILES } from "../../../plugins/cua-driver/assemble.mjs";
import { GATEWAY_CHANNEL_FILES } from "../../../plugins/gateway-channels/assemble.mjs";
import { ALPINE_LAKE_FILES, buildAlpineLakeDirectory } from "../../../plugins/alpine-lake/assemble.mjs";
import { TEAM_FILES, buildTeamDirectory } from "../../../plugins/team/assemble.mjs";

async function prepareDirectory(directory, build) {
  if (!existsSync(directory)) {
    const temporary = `${directory}-${process.pid}`;
    try {
      await build(temporary);
      const manifestPath = path.join(temporary, "plugin.jsonc");
      const manifest = parse(readFileSync(manifestPath, "utf8"));
      manifest.version = `${manifest.version}-dev.${pluginDirectoryDigest(temporary)}`;
      writeFileSync(manifestPath, JSON.stringify(manifest, null, 2) + "\n");
      renameSync(temporary, directory);
    } finally { rmSync(temporary, { recursive: true, force: true }); }
  }
  const manifest = parse(readFileSync(path.join(directory, "plugin.jsonc"), "utf8"));
  return { package_id: manifest.package_id, package_version: manifest.version, directory };
}

/** 开发与发行共用完整目录构建；Gateway 安装不补装依赖。 */
export async function prepareDevelopmentPlugins({ projectRoot, pythonExecutable, nodeExecutable, bunExecutable }) {
  if (!nodeExecutable) throw new Error("构建内置插件需要可用的 Node 可执行文件");
  const probe = Bun.spawnSync([nodeExecutable, "-p", "JSON.stringify({version:process.versions.node,abi:process.versions.modules,glibc:process.report.getReport().header.glibcVersionRuntime})"], { stdout: "pipe", stderr: "pipe" });
  if (probe.exitCode !== 0) throw new Error(`内置插件 Node 探测失败: ${probe.stderr.toString()}`);
  const runtime = JSON.parse(probe.stdout.toString());
  const baseline = Bun.spawnSync([pythonExecutable, "-c", `import json,platform,sys
baseline = 'glibc-'+platform.libc_ver()[1] if sys.platform=='linux' else 'windows-'+platform.version() if sys.platform=='win32' else 'macos-'+platform.mac_ver()[0]
print(json.dumps({'system_baseline': baseline, 'python': {'version': platform.python_version(), 'abi': f'cp{sys.version_info.major}{sys.version_info.minor}'}}))`], { stdout: "pipe", stderr: "pipe" });
  if (baseline.exitCode !== 0) throw new Error(`内置插件系统基线探测失败: ${baseline.stderr.toString()}`);
  const { system_baseline, python } = JSON.parse(baseline.stdout.toString());
  const platform = { os: { linux: "linux", darwin: "macos", win32: "windows" }[process.platform],
    architecture: process.arch, system_baseline };
  const target = { ...platform,
    node: { version: runtime.version, abi: runtime.abi } };
  const sdk = buildPluginSdk({ projectRoot, language: "node", bunExecutable, nodeExecutable, development: true });
  const hash = createHash("sha256").update(JSON.stringify({ target, sdk: sdk.digest }));
  const bunVersion = Bun.spawnSync([bunExecutable, "--version"], { stdout: "pipe", stderr: "pipe" });
  if (bunVersion.exitCode !== 0) throw new Error(`内置插件 Bun 探测失败: ${bunVersion.stderr.toString()}`);
  hash.update(bunVersion.stdout);
  const channelHash = hash.copy();
  hash.update(developerToolsSourceDigest(projectRoot));
  for (const file of ["scripts/plugins/pack-developer-tools.mjs", "scripts/plugins/build-sdk.mjs", "scripts/plugins/artifact-directory.mjs", "scripts/launch/development/bundled-plugins.mjs"]) {
    hash.update(file).update(readFileSync(path.join(projectRoot, file)));
  }
  const directory = path.join(projectRoot, "out/development-runtime/bundled-plugins", hash.digest("hex"));
  const packageDirectory = path.join(directory, "developer-tools");
  const developerTools = await prepareDirectory(packageDirectory, output => {
    mkdirSync(directory, { recursive: true });
    console.log("[dev] 构建内置开发工具完整目录（未变依赖复用）");
    return buildDeveloperToolsDirectory({ projectRoot, output, target, sdk, bunExecutable, nodeExecutable });
  });
  for (const file of [
    ...[...GATEWAY_CHANNEL_FILES, "assemble.mjs"].map(file => `plugins/gateway-channels/${file}`),
    "scripts/plugins/pack-gateway-channels.mjs", "scripts/plugins/prepare-bun-dependencies.mjs",
    "scripts/plugins/artifact-directory.mjs", "scripts/launch/development/bundled-plugins.mjs",
  ]) channelHash.update(file).update(readFileSync(path.join(projectRoot, file)));
  const channelDirectory = path.join(projectRoot, "out/development-runtime/bundled-plugins", "gateway-channels", channelHash.digest("hex"));
  const channels = await prepareDirectory(channelDirectory, output =>
    buildGatewayChannelsDirectory({ projectRoot, output, target, sdk, bunExecutable, nodeExecutable }));
  // 主题独立按内容复用，修改图片不重建开发工具或安装依赖。
  const themeHash = createHash("sha256");
  for (const file of [...ALPINE_LAKE_FILES.map(file => `plugins/alpine-lake/${file}`), "plugins/alpine-lake/assemble.mjs", "scripts/plugins/artifact-directory.mjs", "scripts/launch/development/bundled-plugins.mjs"]) {
    themeHash.update(file).update(readFileSync(path.join(projectRoot, file)));
  }
  const themeDirectory = path.join(projectRoot, "out/development-runtime/bundled-plugins", "alpine-lake", themeHash.digest("hex"));
  const theme = await prepareDirectory(themeDirectory, output =>
    buildAlpineLakeDirectory({ packageRoot: path.join(projectRoot, "plugins/alpine-lake"), output }));
  const teamHash = createHash("sha256");
  for (const file of [...TEAM_FILES.map(file => `plugins/team/${file}`), "plugins/team/assemble.mjs"]) {
    teamHash.update(file).update(readFileSync(path.join(projectRoot, file)));
  }
  const teamDirectory = path.join(projectRoot, "out/development-runtime/bundled-plugins", "team", teamHash.digest("hex"));
  const team = await prepareDirectory(teamDirectory, buildTeamDirectory);
  const uvExecutable = Bun.which("uv");
  if (!uvExecutable) throw new Error("构建内置 Cua Driver 插件需要 uv");
  const pythonSdk = buildPluginSdk({ projectRoot, language: "python", uvExecutable });
  const pythonTarget = { ...platform, python };
  const uvVersion = Bun.spawnSync([uvExecutable, "--version"], { stdout: "pipe", stderr: "pipe" });
  if (uvVersion.exitCode !== 0) throw new Error(`内置插件 uv 探测失败: ${uvVersion.stderr}`);
  const cuaHash = createHash("sha256").update(JSON.stringify({ pythonTarget, sdk: pythonSdk.digest })).update(uvVersion.stdout);
  for (const file of [
    ...[...CUA_FILES, "assemble.mjs", "plugin.jsonc", "pyproject.toml", "uv.lock"].map(file => `plugins/cua-driver/${file}`),
    "scripts/plugins/pack-cua-driver.mjs", "scripts/plugins/prepare-python-dependencies.mjs",
    "packages/process-runtime/bindings/python/backyard_process_runtime.py", "scripts/plugins/artifact-directory.mjs",
    "scripts/launch/development/bundled-plugins.mjs",
  ]) cuaHash.update(file).update(readFileSync(path.join(projectRoot, file)));
  const cuaDirectory = path.join(projectRoot, "out/development-runtime/bundled-plugins", "cua-driver", cuaHash.digest("hex"));
  const cua = await prepareDirectory(cuaDirectory, output =>
    buildCuaDriverDirectory({ projectRoot, output, target: pythonTarget, sdk: pythonSdk, pythonExecutable, uvExecutable }));
  return [developerTools, cua, theme, team, channels];
}
