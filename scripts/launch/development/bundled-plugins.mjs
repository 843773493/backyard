import { createHash } from "node:crypto";
import { existsSync, mkdirSync, readFileSync, renameSync, rmSync, writeFileSync } from "node:fs";
import path from "node:path";
import { parse } from "jsonc-parser";
import { buildPluginSdk } from "../../plugins/build-sdk.mjs";
import { pluginDirectoryDigest } from "../../plugins/artifact-directory.mjs";
import { buildDeveloperToolsDirectory, developerToolsSourceDigest } from "../../plugins/pack-developer-tools.mjs";
import { ALPINE_LAKE_FILES, buildAlpineLakeDirectory } from "../../../plugins/alpine-lake/assemble.mjs";
import { TEAM_FILES, buildTeamDirectory } from "../../../plugins/team/assemble.mjs";

function stampDevelopmentVersion(directory) {
  const manifestPath = path.join(directory, "plugin.jsonc");
  const manifest = parse(readFileSync(manifestPath, "utf8"));
  manifest.version = `${manifest.version}-dev.${pluginDirectoryDigest(directory)}`;
  writeFileSync(manifestPath, JSON.stringify(manifest, null, 2) + "\n");
}

/** 开发与发行共用完整目录构建；Gateway 安装不补装依赖。 */
export async function prepareDevelopmentPlugins({ projectRoot, pythonExecutable, nodeExecutable, bunExecutable }) {
  if (!nodeExecutable) throw new Error("构建内置插件需要可用的 Node 可执行文件");
  const probe = Bun.spawnSync([nodeExecutable, "-p", "JSON.stringify({version:process.versions.node,abi:process.versions.modules,glibc:process.report.getReport().header.glibcVersionRuntime})"], { stdout: "pipe", stderr: "pipe" });
  if (probe.exitCode !== 0) throw new Error(`内置插件 Node 探测失败: ${probe.stderr.toString()}`);
  const runtime = JSON.parse(probe.stdout.toString());
  const baseline = Bun.spawnSync([pythonExecutable, "-c", "import json,platform,sys; print(json.dumps('glibc-'+platform.libc_ver()[1] if sys.platform=='linux' else 'windows-'+platform.version() if sys.platform=='win32' else 'macos-'+platform.mac_ver()[0]))"], { stdout: "pipe", stderr: "pipe" });
  if (baseline.exitCode !== 0) throw new Error(`内置插件系统基线探测失败: ${baseline.stderr.toString()}`);
  const target = { os: { linux: "linux", darwin: "macos", win32: "windows" }[process.platform],
    architecture: process.arch, system_baseline: JSON.parse(baseline.stdout.toString()),
    node: { version: runtime.version, abi: runtime.abi } };
  const sdk = buildPluginSdk({ projectRoot, language: "node", bunExecutable, nodeExecutable, development: true });
  const hash = createHash("sha256").update(JSON.stringify({ target, sdk: sdk.digest }));
  const bunVersion = Bun.spawnSync([bunExecutable, "--version"], { stdout: "pipe", stderr: "pipe" });
  if (bunVersion.exitCode !== 0) throw new Error(`内置插件 Bun 探测失败: ${bunVersion.stderr.toString()}`);
  hash.update(bunVersion.stdout);
  hash.update(developerToolsSourceDigest(projectRoot));
  for (const file of ["scripts/plugins/pack-developer-tools.mjs", "scripts/plugins/build-sdk.mjs", "scripts/plugins/artifact-directory.mjs", "scripts/launch/development/bundled-plugins.mjs"]) {
    hash.update(file).update(readFileSync(path.join(projectRoot, file)));
  }
  const directory = path.join(projectRoot, "out/development-runtime/bundled-plugins", hash.digest("hex"));
  const packageDirectory = path.join(directory, "developer-tools");
  if (!existsSync(packageDirectory)) {
    mkdirSync(directory, { recursive: true });
    const temporary = path.join(directory, `developer-tools-${process.pid}`);
    console.log("[dev] 构建内置开发工具完整目录（未变依赖复用）");
    try {
      await buildDeveloperToolsDirectory({ projectRoot, output: temporary, target, sdk, bunExecutable, nodeExecutable });
      stampDevelopmentVersion(temporary);
      renameSync(temporary, packageDirectory);
    } finally { rmSync(temporary, { recursive: true, force: true }); }
  }
  const manifest = parse(readFileSync(path.join(packageDirectory, "plugin.jsonc"), "utf8"));
  // 主题独立按内容复用，修改图片不重建开发工具或安装依赖。
  const themeHash = createHash("sha256");
  for (const file of [...ALPINE_LAKE_FILES.map(file => `plugins/alpine-lake/${file}`), "plugins/alpine-lake/assemble.mjs", "scripts/plugins/artifact-directory.mjs", "scripts/launch/development/bundled-plugins.mjs"]) {
    themeHash.update(file).update(readFileSync(path.join(projectRoot, file)));
  }
  const themeDirectory = path.join(projectRoot, "out/development-runtime/bundled-plugins", "alpine-lake", themeHash.digest("hex"));
  if (!existsSync(themeDirectory)) {
    const temporary = `${themeDirectory}-${process.pid}`;
    try {
      buildAlpineLakeDirectory({ packageRoot: path.join(projectRoot, "plugins/alpine-lake"), output: temporary });
      stampDevelopmentVersion(temporary);
      renameSync(temporary, themeDirectory);
    } finally { rmSync(temporary, { recursive: true, force: true }); }
  }
  const theme = parse(readFileSync(path.join(themeDirectory, "plugin.jsonc"), "utf8"));
  const teamHash = createHash("sha256");
  for (const file of [...TEAM_FILES.map(file => `plugins/team/${file}`), "plugins/team/assemble.mjs"]) {
    teamHash.update(file).update(readFileSync(path.join(projectRoot, file)));
  }
  const teamDirectory = path.join(projectRoot, "out/development-runtime/bundled-plugins", "team", teamHash.digest("hex"));
  if (!existsSync(teamDirectory)) {
    const temporary = `${teamDirectory}-${process.pid}`;
    try {
      buildTeamDirectory(temporary);
      stampDevelopmentVersion(temporary);
      renameSync(temporary, teamDirectory);
    } finally { rmSync(temporary, { recursive: true, force: true }); }
  }
  const team = parse(readFileSync(path.join(teamDirectory, "plugin.jsonc"), "utf8"));
  return [{ package_id: manifest.package_id, package_version: manifest.version, directory: packageDirectory },
    { package_id: theme.package_id, package_version: theme.version, directory: themeDirectory },
    { package_id: team.package_id, package_version: team.version, directory: teamDirectory }];
}
