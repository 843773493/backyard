import { spawnSync as nodeSpawnSync } from "node:child_process";
import { existsSync, readFileSync, statSync } from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";
import crossSpawn from "cross-spawn";
import { installedNpmComponent, npmSignedManifest } from "../../packages/launcher/src/configuration/npm-component-packages.mjs";
import { readComponentManifest, readSignedObject } from "../../packages/launcher/src/configuration/component-manifest.mjs";
import { assertReleaseSource } from "../release/source-policy.mjs";

import { computeBuildInputFingerprint } from "../../packaging/runtime/build-input-fingerprint.mjs";
import { sha256File } from "../../packaging/runtime/runtime-release-assets.mjs";
import { BACKYARD_VERSION } from "../../packaging/runtime/versions.mjs";

import { productEdition } from "../../packages/launcher/src/configuration/product-edition.mjs";

const LAUNCHER_PACKAGE_NAME = productEdition().npmPackage;

function requiredValue(value, optionName) {
  const normalized = value?.trim() ?? "";
  if (normalized === "" || normalized.startsWith("-")) {
    throw new Error(`${optionName} 必须提供非空值`);
  }
  return normalized;
}

function resolveTargetPlatform(platform, architecture) {
  if (platform === "linux" && architecture === "x64") return "linux-x64";
  if (platform === "win32" && architecture === "x64") return "windows-x64";
  throw new Error(
    `本地发布安装仅支持 Linux x64 和 Windows x64，实际为 ${platform}-${architecture}`,
  );
}

function resolveLocalPackagePaths({ projectRoot, targetPlatform, version }) {
  const outputRoot = path.join(projectRoot, "out", "packaging", targetPlatform);
  return Object.freeze({
    buildResult: path.join(outputRoot, "build-result.json"),
    buildScript: path.join(
      projectRoot,
      "scripts",
      "release",
      "package-runtime.mjs",
    ),
    launcherTarball: path.join(
      outputRoot,
      "tarballs",
      `${LAUNCHER_PACKAGE_NAME}-${version}.tgz`,
    ),
    runtimeTarball: path.join(
      outputRoot,
      "tarballs",
      `backyard-runtime-${targetPlatform}-${version}.tgz`,
    ),
  });
}

async function buildResultMatches({
  paths,
  targetPlatform,
  version,
  sourceFingerprint,
}) {
  if (
    !existsSync(paths.buildResult) ||
    !existsSync(paths.launcherTarball) ||
    !existsSync(paths.runtimeTarball)
  ) {
    return false;
  }

  const launcherStats = statSync(paths.launcherTarball);
  const runtimeStats = statSync(paths.runtimeTarball);
  if (
    !launcherStats.isFile() ||
    !runtimeStats.isFile() ||
    launcherStats.size === 0 ||
    runtimeStats.size === 0
  ) {
    return false;
  }

  let result;
  try {
    result = JSON.parse(readFileSync(paths.buildResult, "utf8"));
  } catch (error) {
    if (error instanceof SyntaxError) return false;
    throw error;
  }

  if (result === null || typeof result !== "object" || Array.isArray(result)) {
    return false;
  }
  const installTarballs = result.install_tarballs;
  if (
    result.platform !== targetPlatform ||
    result.version !== version ||
    result.source_fingerprint !== sourceFingerprint ||
    !installTarballs ||
    typeof installTarballs !== "object" ||
    installTarballs.launcher?.filename !== path.basename(paths.launcherTarball) ||
    installTarballs.runtime?.filename !== path.basename(paths.runtimeTarball)
  ) {
    return false;
  }

  const components = result.npm_components;
  if (!Array.isArray(components) || !components.length ||
      components.some(item => typeof item?.filename !== "string" ||
        !new RegExp(`^backyard-runtime-${targetPlatform}-[a-z0-9-]+-0\\.0\\.0-sha256\\.h[a-f0-9]{64}\\.tgz$`).test(item.filename) ||
        !/^[a-f0-9]{64}$/.test(item.sha256)) ||
      new Set(components.map(item => item.filename)).size !== components.length) {
    return false;
  }
  const componentFiles = components.map(item => path.join(path.dirname(paths.runtimeTarball), item.filename));
  if (componentFiles.some(file => !existsSync(file) || !statSync(file).isFile())) return false;
  const expected = [installTarballs.launcher, installTarballs.runtime, ...components];
  const actual = await Promise.all([paths.launcherTarball, paths.runtimeTarball, ...componentFiles].map(sha256File));
  return actual.every((digest, index) => digest === expected[index].sha256) && componentFiles;
}

function runPackageBuild({
  paths,
  projectRoot,
  environment,
  spawnSyncImpl = nodeSpawnSync,
}) {
  const result = spawnSyncImpl(process.execPath, [paths.buildScript], {
    cwd: projectRoot,
    env: { ...environment, BACKYARD_PROJECT_ROOT: projectRoot },
    stdio: "inherit",
  });
  if (result.error) {
    throw new Error(`本地发行包构建失败: ${result.error.message}`, {
      cause: result.error,
    });
  }
  if (result.status !== 0) {
    throw new Error(
      `本地发行包构建失败: ${paths.buildScript} exit=${String(result.status)}`,
    );
  }
}

export function buildReleaseInstallCommand({
  prefix = null,
  platform = process.platform,
  architecture = process.arch,
  projectRoot = process.cwd(),
  version = BACKYARD_VERSION,
} = {}) {
  const targetPlatform = resolveTargetPlatform(platform, architecture);
  const paths = resolveLocalPackagePaths({
    projectRoot: path.resolve(projectRoot),
    targetPlatform,
    version: requiredValue(version, "version"),
  });
  const args = [
    "install",
    "--global",
    "--no-audit",
    "--no-fund",
    "--offline",
  ];
  if (prefix !== null) {
    args.push("--prefix", path.resolve(requiredValue(prefix, "--prefix")));
  }
  args.push(paths.launcherTarball, paths.runtimeTarball);

  return Object.freeze({
    command: "npm",
    args: Object.freeze(args),
    targetPlatform,
    version: requiredValue(version, "version"),
    prefix: prefix === null ? null : path.resolve(prefix),
    packageTarballs: Object.freeze([
      paths.launcherTarball,
      paths.runtimeTarball,
    ]),
    buildScript: paths.buildScript,
    buildResult: paths.buildResult,
  });
}

export function parseInstallArguments(args) {
  let prefix = null;
  for (let index = 0; index < args.length; index += 1) {
    const argument = args[index];
    if (argument === "--prefix") {
      prefix = requiredValue(args[++index], "--prefix");
    } else if (argument === "--help" || argument === "-h") {
      if (args.length !== 1) {
        throw new Error("--help 不能与其他参数同时使用");
      }
      return Object.freeze({ help: true });
    } else {
      throw new Error(`未知发布安装参数: ${argument}`);
    }
  }
  return Object.freeze({ help: false, prefix });
}

export function runReleaseInstall({
  command,
  args,
  cwd = process.cwd(),
  environment = process.env,
  spawnSyncImpl = crossSpawn.sync,
} = {}) {
  const result = spawnSyncImpl(command, args, {
    cwd,
    env: environment,
    stdio: "inherit",
  });
  if (result.error) {
    throw new Error(`执行本地发行包安装失败: ${command}: ${result.error.message}`, {
      cause: result.error,
    });
  }
  if (result.status !== 0) {
    throw new Error(
      `本地发行包安装失败: ${command} ${args.join(" ")} exit=${String(result.status)}`,
    );
  }
}

export function verifyInstalledRelease({
  command,
  cwd,
  environment,
  spawnSyncImpl = crossSpawn.sync,
}) {
  const rootArguments = ["root", "--global"];
  if (command.prefix !== null) {
    rootArguments.push("--prefix", command.prefix);
  }
  const rootResult = spawnSyncImpl(command.command, rootArguments, {
    cwd,
    env: environment,
    encoding: "utf8",
    stdio: ["ignore", "pipe", "inherit"],
  });
  if (rootResult.error) {
    throw new Error(`读取全局 npm 安装目录失败: ${rootResult.error.message}`, {
      cause: rootResult.error,
    });
  }
  if (rootResult.status !== 0 || !rootResult.stdout?.trim()) {
    throw new Error(
      `读取全局 npm 安装目录失败: exit=${String(rootResult.status)}`,
    );
  }

  const globalRoot = path.resolve(rootResult.stdout.trim());
  const launcherRoot = path.join(globalRoot, LAUNCHER_PACKAGE_NAME);
  const runtimeRoot = path.join(
    globalRoot,
    "@backyard",
    `runtime-${command.targetPlatform}`,
  );
  const launcherPackage = JSON.parse(
    readFileSync(path.join(launcherRoot, "package.json"), "utf8"),
  );
  const runtimePackage = JSON.parse(
    readFileSync(path.join(runtimeRoot, "package.json"), "utf8"),
  );
  if (
    launcherPackage.name !== LAUNCHER_PACKAGE_NAME ||
    launcherPackage.version !== command.version ||
    runtimePackage.name !== `@backyard/runtime-${command.targetPlatform}` ||
    runtimePackage.version !== command.version
  ) {
    throw new Error(
      `全局 npm 安装包版本不匹配: expected=${command.version}, ` +
        `launcher=${String(launcherPackage.version)}, ` +
        `runtime=${String(runtimePackage.version)}`,
    );
  }

  if (!existsSync(path.join(launcherRoot, "bin", "bkyd.mjs"))) {
    throw new Error(`全局 npm 安装缺少启动入口: ${launcherRoot}`);
  }
  const release = JSON.parse(readFileSync(path.join(runtimeRoot, "component-release.json"), "utf8"));
  const target = command.targetPlatform === "windows-x64" ? "windows-npm-x64" : command.targetPlatform;
  const bytes = readFileSync(path.join(runtimeRoot, npmSignedManifest));
  const { document } = readSignedObject(bytes, release.public_key, release.manifest_sha256);
  const manifest = readComponentManifest(document, target, command.version);
  for (const component of manifest.components) installedNpmComponent({ ...release, directory: runtimeRoot }, component);

}

export async function ensureCurrentLocalPackage({
  command,
  projectRoot,
  environment = process.env,
  spawnSyncImpl = nodeSpawnSync,
} = {}) {
  const sourceFingerprint = computeBuildInputFingerprint({
    projectRoot,
    targetPlatform: command.targetPlatform,
  });
  const buildMetadata = {
    paths: {
      buildResult: command.buildResult,
      launcherTarball: command.packageTarballs[0],
      runtimeTarball: command.packageTarballs[1],
    },
    targetPlatform: command.targetPlatform,
    version: command.version,
    sourceFingerprint,
  };
  const cached = await buildResultMatches(buildMetadata);
  if (cached) {
    process.stdout.write(
      `本地发行包与当前源码匹配: ${command.targetPlatform} ${command.version}\n`,
    );
    return cached;
  }

  process.stdout.write(
    `本地发行包缺失或已过期，重新打包: ${command.targetPlatform} ${BACKYARD_VERSION}\n`,
  );
  runPackageBuild({
    paths: {
      buildScript: command.buildScript,
    },
    projectRoot,
    environment,
    spawnSyncImpl,
  });

  const rebuiltFingerprint = computeBuildInputFingerprint({
    projectRoot,
    targetPlatform: command.targetPlatform,
  });
  const rebuilt = rebuiltFingerprint === sourceFingerprint && await buildResultMatches(buildMetadata);
  if (!rebuilt) {
    throw new Error(
      `本地发行包构建结果与当前源码不一致: ${command.targetPlatform}`,
    );
  }
  return rebuilt;
}

export async function main(args = process.argv.slice(2)) {
  const options = parseInstallArguments(args);
  if (options.help) {
    process.stdout.write(
      "用法: bun run scripts/install/install-release.mjs [--prefix <目录>]\n" +
        "安装本地源码打包的 Backyard CLI 和当前平台 runtime；缺失或过期时自动重新打包。\n" +
        "安装完成后使用 bkyd start 启动 packaged Gateway。\n",
    );
    return;
  }

  const projectRoot = path.resolve(
    process.env.BACKYARD_PROJECT_ROOT?.trim() || process.cwd(),
  );
  assertReleaseSource(projectRoot);
  const command = buildReleaseInstallCommand({
    prefix: options.prefix,
    projectRoot,
  });
  const componentFiles = await ensureCurrentLocalPackage({ command, projectRoot });
  runReleaseInstall({
    command: command.command,
    args: [...command.args, ...componentFiles],
    cwd: projectRoot,
  });
  verifyInstalledRelease({
    command,
    cwd: projectRoot,
    environment: process.env,
  });
  process.stdout.write(
    `本地发行包安装完成: ${command.version}\n` +
      "下一步: bkyd start（Gateway 将在 8014 托管打包 Web UI）\n",
  );
}

const currentModulePath = fileURLToPath(import.meta.url);
if (process.argv[1] && path.resolve(process.argv[1]) === currentModulePath) {
  await main();
}
