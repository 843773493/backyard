import {
  cpSync,
  existsSync,
  mkdirSync,
  readFileSync,
  renameSync,
  rmSync,
  writeFileSync,
} from "node:fs";
import path from "node:path";
import { performance } from "node:perf_hooks";
import { parseArgs } from "node:util";
import crossSpawn from "cross-spawn";
import { extract as extractTar } from "tar";
import { extractZipArchive } from "../archives/zip.mjs";
import { buildWindowsDistribution } from "./windows/distribution.mjs";

import {
  BACKYARD_VERSION,
  NODE_RUNTIME_WINDOWS_X64,
  NODE_RUNTIME_DEPENDENCIES,
  PYTHON_RUNTIME_WINDOWS_X64,
} from "./versions.mjs";
import {
  sha256File,
  stageLauncherPackage,
  writeRuntimeSizeReport,
} from "./runtime-release-assets.mjs";
import { buildComponentRelease, componentInputMatch, materializeBuildComponent, readComponentReuse } from "./component-release.mjs";
import { sha256 } from "../../packages/launcher/src/configuration/component-manifest.mjs";
import { productEdition } from "../../packages/launcher/src/configuration/product-edition.mjs";
import { packLocalRuntimeNpmPackages, readPreviousNpmComponents } from "./component-npm.mjs";
import { installWindowsPythonDependencies } from "./windows-python-dependencies.mjs";
import { finalizePythonStaging, pythonDependencyInput } from "./python-staging.mjs";
import {
  downloadPinnedWindowsPython,
  downloadPinnedWindowsNode,
} from "./pinned-archive-download.mjs";
import { copyApplicationSources, writeApplicationNodeManifest } from "./application-sources.mjs";
import { buildProcessRuntime } from "../../scripts/build-process-runtime.mjs";
import { stageBundledPlugins } from "./bundled-plugins.mjs";
import { workbenchAssetsDigest, workbenchSourceDigest } from "../../src/clients/workbench/scripts/build-receipt.mjs";
import {
  beginRuntimeBuild,
  publishRuntimeBuildResult,
} from "./runtime-build-result.mjs";

const projectRoot = path.resolve(
  process.env.BACKYARD_PROJECT_ROOT ?? process.cwd(),
);
const edition = productEdition(process.env.BACKYARD_PACKAGE_EDITION);
const { values } = parseArgs({ args: process.argv.slice(2), options: {
  "output-root": { type: "string" }, "install-staging-dir": { type: "string" },
  "desktop-renderer": { type: "string" }, "reuse-components-from": { type: "string" },
  "desktop-component-cache": { type: "string" }, "prepare-install-payload": { type: "boolean" },
  "skip-runtime-installer": { type: "boolean" },
  cross: { type: "boolean" },
} });
const outputRoot = path.resolve(values["output-root"] ?? path.join(projectRoot, "out", "packaging", "windows-x64"));
const downloadRoot = path.join(outputRoot, "downloads");
const pythonDownloadRoot = path.resolve(
  process.env.BACKYARD_PYTHON_DOWNLOAD_ROOT ?? downloadRoot,
);
const nodeDownloadRoot = path.resolve(
  process.env.BACKYARD_NODE_DOWNLOAD_ROOT ?? downloadRoot,
);
const stageRoot = path.join(outputRoot, "stage");
const runtimePackageRoot = values["install-staging-dir"]
  ? path.join(values["install-staging-dir"], `${edition.artifactName}-runtime-windows-x64-${BACKYARD_VERSION}`, "runtime")
  : path.join(stageRoot, "runtime-windows-x64", "package");
const launcherPackageRoot = path.join(stageRoot, "launcher", "package");
const tarballRoot = path.join(outputRoot, "tarballs");
const releaseAssetRoot = path.join(outputRoot, "component-release");
const standaloneRoot = path.join(outputRoot, "standalone");
const installerRoot = path.join(outputRoot, "installer");
const crossBuild = process.argv.includes("--cross");
function run(command, args, options = {}) {
  const result = crossSpawn.sync(command, args, {
    cwd: options.cwd ?? projectRoot,
    env: options.env ?? process.env,
    encoding: "utf8",
    stdio: options.capture ? "pipe" : "inherit",
  });
  if (result.error) throw result.error;
  if (result.status !== 0) {
    throw new Error(
      `命令失败 (${String(result.status)}): ${command} ${args.join(" ")}\n` +
        `${result.stderr ?? ""}`,
    );
  }
  return result.stdout?.trim() ?? "";
}

function precompilePythonBytecode(pythonExecutable, applicationRoot, reusedDependencies) {
  // 编译第三方依赖（site-packages）与应用源码的字节码缓存，随安装包分发，
  // 避免用户首次运行时现场编译导致冷启动超时（Windows 上可能超过 120 秒）。
  // 串行编译固定模块处理顺序，避免 marshal 的引用编码随 worker 调度变化。
  const compileArguments = [
    "-B",
    "-m",
    "compileall",
    "-q",
    "-f",
    // 发行的源码与字节码成对替换，去掉构建路径和时间戳，使跨版本的同一依赖可复用。
    "--invalidation-mode",
    "unchecked-hash",
    "-s",
    runtimePackageRoot,
  ];
  const sourceRoots = [
    ...(!reusedDependencies ? [path.join(runtimePackageRoot, "python", "Lib", "site-packages")] : []),
    path.join(applicationRoot, "app"),
    path.join(applicationRoot, "backyard_plugin_sdk"),
  ];
  if (crossBuild) {
    // 目标 Python 无法在 Linux 上执行；主次版本相同时，主机 compileall 生成的字节码可由 Windows 运行时使用。
    run("uv", ["run", "python", ...compileArguments, ...sourceRoots]);
    return;
  }
  run(pythonExecutable, [...compileArguments, ...sourceRoots], { env: { ...process.env, PYTHONHASHSEED: "0" } });
}

function installNodeDependencies(applicationRoot, nodeExecutable) {
  writeApplicationNodeManifest(projectRoot, applicationRoot, { nodeExecutable });
  const installArguments = ["install", "--production", "--exact", "--ignore-scripts"];
  if (crossBuild) {
    // 这里只准备目标依赖；完整插件原生制品仍由 packer 校验，不能用 Linux 构建代替。
    installArguments.push("--os", "win32", "--cpu", "x64");
  }
  run("bun", installArguments, {
    cwd: applicationRoot,
    env: {
      ...process.env,
      PLAYWRIGHT_SKIP_BROWSER_DOWNLOAD: "1",
    },
  });
  if (!crossBuild) {
    run(nodeExecutable, ["--input-type=module", "--eval", "await import('@backyard/plugin-sdk/runtime');"], {
      cwd: applicationRoot,
    });
  }
}

async function installChromium(applicationRoot, chromiumRoot, nodeExecutable, previous, buildInputs, prepareInstallPayload) {
  const configuredCacheRoot =
    process.env.BACKYARD_PLAYWRIGHT_BROWSERS_PATH?.trim() || null;
  const ownsChromiumCache = configuredCacheRoot === null;
  const chromiumCacheRoot = ownsChromiumCache
    ? path.join(downloadRoot, "playwright-browsers")
    : path.resolve(configuredCacheRoot);
  mkdirSync(chromiumCacheRoot, { recursive: true });
  const baseEnvironment = {
    ...process.env,
    PLAYWRIGHT_BROWSERS_PATH: chromiumCacheRoot,
    PLAYWRIGHT_DOWNLOAD_CONNECTION_TIMEOUT: "120000",
    ...(crossBuild ? { PLAYWRIGHT_HOST_PLATFORM_OVERRIDE: "win64" } : {}),
  };
  const executable = run(
    nodeExecutable,
    [
      "--input-type=module",
      "--eval",
      "import { chromium } from 'playwright'; process.stdout.write(chromium.executablePath());",
    ],
    { cwd: applicationRoot, env: baseEnvironment, capture: true },
  );
  const executableRelativePath = path.relative(chromiumCacheRoot, executable);
  const [browserDirectory] = executableRelativePath.split(path.sep);
  if (
    !browserDirectory ||
    browserDirectory === "." ||
    browserDirectory === ".." ||
    executableRelativePath.startsWith(`..${path.sep}`)
  ) {
    throw new Error(`Playwright Chromium 不在浏览器缓存目录内: ${executable}`);
  }
  const packagedExecutable = path.join(chromiumRoot, executableRelativePath);
  const input = sha256(JSON.stringify([1, "windows-x64", executableRelativePath,
    readFileSync(path.join(applicationRoot, "node_modules/playwright/package.json"), "utf8")]));
  buildInputs.chromium = input;
  const component = componentInputMatch(previous, "chromium", input, prepareInstallPayload ? "runtime/chromium" : "chromium");
  if (component) {
    if (!prepareInstallPayload) await materializeBuildComponent(previous, component, runtimePackageRoot);
    return packagedExecutable;
  }
  let environment = baseEnvironment;
  let lastError = null;
  for (let attempt = 1; attempt <= 5; attempt += 1) {
    mkdirSync(chromiumCacheRoot, { recursive: true });
    const downloadHost =
      attempt % 2 === 0
        ? "https://playwright.download.prss.microsoft.com"
        : null;
    environment = {
      ...baseEnvironment,
      ...(downloadHost === null
        ? {}
        : { PLAYWRIGHT_DOWNLOAD_HOST: downloadHost }),
    };
    try {
      run(
        nodeExecutable,
        [
          path.join(applicationRoot, "node_modules", "playwright", "cli.js"),
          "install",
          "--no-shell",
          "chromium",
        ],
        { cwd: applicationRoot, env: environment },
      );
      lastError = null;
      break;
    } catch (error) {
      lastError = error;
      if (attempt < 5) {
        await new Promise((resolve) => setTimeout(resolve, 1_000));
      }
    }
  }
  if (lastError !== null) throw lastError;
  if (!existsSync(executable)) {
    throw new Error(`Playwright 声明的 Chromium 不存在: ${executable}`);
  }
  cpSync(
    path.join(chromiumCacheRoot, browserDirectory),
    path.join(chromiumRoot, browserDirectory),
    { recursive: true },
  );
  if (!existsSync(packagedExecutable)) {
    throw new Error(`复制后缺少 Chromium: ${packagedExecutable}`);
  }
  return packagedExecutable;
}

function writeRuntimeMetadata({ chromiumExecutable, bundledPlugins }) {
  const runtimeRoot = runtimePackageRoot;
  const manifest = {
    schema_version: 1,
    distribution: "npm",
    ...(edition.id === "insiders" && { edition: edition.id }),
    version: BACKYARD_VERSION,
    // npm pack 会排除包内符号链接，因此必须指向实际解释器文件。
    python_executable: "python/python.exe",
    application_root: "application",
    config_resources: {
      gateway_inline: "application/configs/gateway_inline.jsonc",
      gateway_schema: "application/configs/gateway_schema.jsonc",
      workspace_inline: "application/configs/workspace_inline.jsonc",
      workspace_schema: "application/configs/workspace_schema.jsonc",
    },
    skill_resources: "application/resources/skills",
    bundled_plugins: bundledPlugins.bundled,
    optional_plugins: bundledPlugins.optional,
    web_assets: "web",
    chromium_executable:
      path.relative(runtimeRoot, chromiumExecutable),
    node: {
      source: "bundled",
      executable: "node/node.exe",
    },
  };
  writeFileSync(
    path.join(runtimeRoot, "runtime-manifest.json"),
    `${JSON.stringify(manifest, null, 2)}\n`,
  );
  writeFileSync(
    path.join(runtimeRoot, "THIRD_PARTY_LICENSES.json"),
    `${JSON.stringify(
      {
        python: PYTHON_RUNTIME_WINDOWS_X64,
        node_runtime: NODE_RUNTIME_WINDOWS_X64,
        node_dependencies: NODE_RUNTIME_DEPENDENCIES,
        copyparty: "MIT（许可证随锁定 Python wheel 分发）",
        playwright: "Apache-2.0",
        chromium: "Chromium 项目随附许可文件，仅打包 manifest 指向的浏览器资源",
      },
      null,
      2,
    )}\n`,
  );
}

function npmPack(packageRoot, destinationRoot) {
  const filename = run(
    "npm",
    ["pack", "--silent", "--pack-destination", destinationRoot],
    { cwd: packageRoot, capture: true },
  );
  const outputLines = filename.split(/\r?\n/).filter(Boolean);
  if (outputLines.length !== 1 || !outputLines[0].endsWith(".tgz")) {
    throw new Error(`npm pack 返回未知结果: ${filename}`);
  }
  return path.join(destinationRoot, outputLines[0]);
}

async function main() {
  const nativeWindowsBuild =
    process.platform === "win32" && process.arch === "x64" && !crossBuild;
  if (!nativeWindowsBuild) {
    throw new Error(
      `windows-x64 构建器不支持当前模式: host=${process.platform}-${process.arch} cross=${String(crossBuild)}`,
    );
  }
  const prepareInstallPayload = values["prepare-install-payload"] === true;
  if (prepareInstallPayload && !values["install-staging-dir"]) {
    throw new Error("--prepare-install-payload 需要桌面打包入口提供 --install-staging-dir");
  }
  const buildResultPath = path.join(outputRoot, "build-result.json");
  const previousNpm = prepareInstallPayload ? null : await readPreviousNpmComponents(buildResultPath, values["reuse-components-from"]);
  const startingSourceFingerprint = prepareInstallPayload ? null : beginRuntimeBuild({
    projectRoot,
    targetPlatform: "windows-x64",
    buildResultPath,
  });
  rmSync(stageRoot, { recursive: true, force: true });
  if (!prepareInstallPayload) {
    rmSync(standaloneRoot, { recursive: true, force: true });
    rmSync(installerRoot, { recursive: true, force: true });
  }
  mkdirSync(runtimePackageRoot, { recursive: true });

  const pythonArchive = await downloadPinnedWindowsPython(pythonDownloadRoot);
  const nodeArchive = await downloadPinnedWindowsNode(nodeDownloadRoot);
  const pythonUnpackStarted = performance.now();
  await extractTar({ file: pythonArchive, cwd: runtimePackageRoot, strict: true });
  console.error(`[package:python-unpack] ms=${Math.round(performance.now() - pythonUnpackStarted)}`);
  const pythonExecutable = path.join(
    runtimePackageRoot,
    "python",
    "python.exe",
  );
  if (!existsSync(pythonExecutable)) {
    throw new Error(`解压后缺少 Windows Python: ${pythonExecutable}`);
  }

  const applicationRoot = path.join(runtimePackageRoot, "application");
  mkdirSync(applicationRoot, { recursive: true });
  copyApplicationSources(projectRoot, applicationRoot, { edition });
  buildProcessRuntime({ projectRoot, outputRoot: applicationRoot });
  const target = prepareInstallPayload ? "windows-x64" : "windows-npm-x64";
  const componentRoot = prepareInstallPayload ? values["desktop-component-cache"] : releaseAssetRoot;
  const previous = componentRoot && await readComponentReuse(componentRoot, target, values["reuse-components-from"]);
  const prefix = prepareInstallPayload ? "runtime/" : "";
  const dependenciesPath = "python/Lib/site-packages";
  const buildInputs = {
    python: sha256(JSON.stringify([1, "windows-x64", PYTHON_RUNTIME_WINDOWS_X64.sha256])),
    node: sha256(JSON.stringify([1, "windows-x64", NODE_RUNTIME_WINDOWS_X64.sha256])),
  };
  let reusedDependencies = false;
  await installWindowsPythonDependencies({
    pythonExecutable, outputRoot, runtimePackageRoot, crossBuild, run,
    async reuseSitePackages(requirementsPath) {
      const input = pythonDependencyInput("windows-x64", PYTHON_RUNTIME_WINDOWS_X64,
        requirementsPath, run("uv", ["--version"], { capture: true }));
      buildInputs["python-dependencies"] = input;
      const component = componentInputMatch(previous, "python-dependencies", input, prefix + dependenciesPath);
      if (!component) return false;
      rmSync(path.join(runtimePackageRoot, dependenciesPath), { recursive: true, force: true });
      if (!prepareInstallPayload) await materializeBuildComponent(previous, component, runtimePackageRoot);
      reusedDependencies = true;
      return true;
    },
  });
  // 预编译 Python 字节码缓存（__pycache__/.pyc）：
  // - 打包产物首次运行时，Python 需要现场编译 site-packages 与 app 源码的全部字节码，
  //   在普通 Windows 机器上冷启动可能超过 120 秒，导致 Gateway 等待后端就绪超时退出。
  // - 这里提前用 compileall 生成字节码缓存并打进安装包，显著缩短用户首次启动时间。
  precompilePythonBytecode(pythonExecutable, applicationRoot, reusedDependencies);
  const nodeExtractRoot = path.join(stageRoot, "build-node");
  mkdirSync(nodeExtractRoot, { recursive: true });
  await extractZipArchive(nodeArchive, { dir: nodeExtractRoot });
  const extractedNodeExecutable = path.join(nodeExtractRoot, `node-v${NODE_RUNTIME_WINDOWS_X64.version}-win-x64`, "node.exe");
  if (!existsSync(extractedNodeExecutable)) throw new Error(`Windows Node 压缩包缺少 node.exe: ${nodeArchive}`);
  const bundledNodeRoot = path.join(runtimePackageRoot, "node");
  mkdirSync(bundledNodeRoot, { recursive: true });
  cpSync(extractedNodeExecutable, path.join(bundledNodeRoot, "node.exe"));
  cpSync(path.join(path.dirname(extractedNodeExecutable), "LICENSE"), path.join(bundledNodeRoot, "LICENSE"));
  const nodeExecutable = path.join(bundledNodeRoot, "node.exe");
  const bunExecutable = Bun.which("bun");
  const uvExecutable = Bun.which("uv");
  if (!bunExecutable || !uvExecutable) throw new Error("发布构建需要明确的 Bun 和 uv 构建工具");
  installNodeDependencies(applicationRoot, nodeExecutable);
  const pluginBuild = {
    projectRoot, nodeExecutable, bunExecutable, uvExecutable, pythonExecutable,
    pythonArchiveSha256: PYTHON_RUNTIME_WINDOWS_X64.sha256,
    target: {
      os: "windows", architecture: "x64", system_baseline: "windows-10.0.19041",
      node: { version: NODE_RUNTIME_WINDOWS_X64.version, abi: NODE_RUNTIME_WINDOWS_X64.abi },
      python: { version: PYTHON_RUNTIME_WINDOWS_X64.version, abi: "cp312" },
    },
  };
  const bundledPlugins = await stageBundledPlugins(applicationRoot, pluginBuild);

  const workbenchRoot = path.join(projectRoot, "src", "clients", "workbench");
  const renderer = values["desktop-renderer"];
  const workbenchStarted = performance.now();
  const rendererReceipt = path.join(outputRoot, "workbench-renderer.json");
  const { BACKYARD_RELEASE_COMMIT: commit, BACKYARD_RELEASE_DATE: date } = process.env;
  let workbenchInput;
  if (prepareInstallPayload && renderer && commit && date) {
    const upstreamOptions = { cwd: path.join(workbenchRoot, "upstream"), capture: true };
    if (!run("git", ["status", "--porcelain", "--untracked-files=normal"], upstreamOptions)) {
      const upstream = run("git", ["rev-parse", "HEAD"], upstreamOptions);
      workbenchInput = (source) => sha256(JSON.stringify([
        1, source, target, edition.id, commit, date, upstream, process.versions.bun,
      ]));
      buildInputs.workbench = workbenchInput(workbenchSourceDigest(projectRoot, true));
    }
  }
  const archivedWorkbench = componentInputMatch(previous, "workbench", buildInputs.workbench, "runtime/web");
  let reuseRenderer = false;
  if (archivedWorkbench && existsSync(rendererReceipt) && existsSync(path.join(renderer, "version.json"))) {
    const receipt = JSON.parse(readFileSync(rendererReceipt, "utf8"));
    reuseRenderer = receipt.input === buildInputs.workbench && receipt.assets_sha256 === workbenchAssetsDigest(renderer);
  }
  if (!reuseRenderer) {
    rmSync(rendererReceipt, { force: true });
    const workbenchDist = path.join(path.dirname(runtimePackageRoot), "dist");
    run("bun", ["run", "build", "--outdir", workbenchDist,
      ...(renderer ? ["--desktop-renderer", renderer] : [])], { cwd: workbenchRoot });
    const web = path.join(runtimePackageRoot, "web");
    renameSync(workbenchDist, web);
    if (workbenchInput) {
      const receipt = JSON.parse(readFileSync(path.join(web, "build-receipt.json"), "utf8"));
      buildInputs.workbench = workbenchInput(receipt.source_sha256);
      writeFileSync(rendererReceipt, JSON.stringify({
        input: buildInputs.workbench, assets_sha256: workbenchAssetsDigest(renderer),
      }) + "\n");
    }
  }
  console.log(`[package:workbench] ${reuseRenderer ? "reuse" : "build"} ms=${Math.round(performance.now() - workbenchStarted)}`);
  const chromiumExecutable = await installChromium(
    applicationRoot,
    path.join(runtimePackageRoot, "chromium"),
    nodeExecutable, previous, buildInputs, prepareInstallPayload,
  );
  writeRuntimeMetadata({ chromiumExecutable, bundledPlugins });
  finalizePythonStaging(path.join(runtimePackageRoot, "python"), "windows-x64", { reusedDependencies });
  if (values["install-staging-dir"]) {
    writeFileSync(path.join(values["install-staging-dir"], "component-inputs.json"), JSON.stringify(buildInputs));
  }
  stageLauncherPackage(projectRoot, launcherPackageRoot, edition);
  const distributionOptions = {
    projectRoot, runtimePackageRoot, launcherPackageRoot, stageRoot, standaloneRoot, installerRoot, run, edition,
    installStagingDir: values["install-staging-dir"], prepareInstallPayload,
    skipRuntimeInstaller: values["skip-runtime-installer"],
  };
  if (prepareInstallPayload) {
    await buildWindowsDistribution(distributionOptions);
    process.stdout.write("Windows 桌面运行时已准备完成\n");
    return;
  }
  mkdirSync(tarballRoot, { recursive: true });
  const launcherTarball = npmPack(launcherPackageRoot, tarballRoot);
  const release = await buildComponentRelease({
    root: runtimePackageRoot, output: releaseAssetRoot, target: "windows-npm-x64",
    version: BACKYARD_VERSION, commit: process.env.BACKYARD_RELEASE_COMMIT,
    reuseFrom: values["reuse-components-from"], buildInputs,
  });
  const { platformTarball, npmComponents, npmTarballs } = await packLocalRuntimeNpmPackages({
    projectRoot, source: releaseAssetRoot, stage: path.join(stageRoot, "npm"), destination: tarballRoot,
    launcherTarball, previous: previousNpm,
  });
  const { standaloneArchive, installerArchive } = await buildWindowsDistribution(distributionOptions);
  const [standaloneSha256, installerSha256] = await Promise.all([
    sha256File(standaloneArchive), installerArchive ? sha256File(installerArchive) : undefined,
  ]);
  const releaseAssets = release.components.map(entry => ({
    filename: path.basename(entry.archive), path: path.join(releaseAssetRoot, entry.archive), sha256: entry.archive_sha256,
  }));
  const standaloneAssets = [
    {
      filename: path.basename(standaloneArchive),
      path: standaloneArchive,
      sha256: standaloneSha256,
    },
  ];
  const installerAssets = installerArchive ? [
    {
      filename: path.basename(installerArchive),
      path: installerArchive,
      sha256: installerSha256,
    },
  ] : [];
  writeRuntimeSizeReport({
    runtimePackageRoot, outputRoot, npmTarballs,
    assetGroups: {
      release_assets: releaseAssets,
      standalone_assets: standaloneAssets,
      installer_assets: installerAssets,
    },
  });
  publishRuntimeBuildResult({
    projectRoot,
    targetPlatform: "windows-x64",
    buildResultPath,
    startingSourceFingerprint,
    metadata: {
      ...(edition.id === "insiders" && { edition: edition.id }),
      platform: "windows-x64",
      version: BACKYARD_VERSION,
      install_tarballs: {
        launcher: {
          filename: path.basename(launcherTarball),
          sha256: await sha256File(launcherTarball),
        },
        runtime: {
          filename: path.basename(platformTarball),
          sha256: await sha256File(platformTarball),
        },
      },
      npm_components: npmComponents,
      npm_tarballs: npmTarballs,
      component_manifest: path.join(releaseAssetRoot, "manifest.unsigned.json"),
      release_assets: releaseAssets,
      standalone_assets: standaloneAssets,
      installer_assets: installerAssets,
    },
  });
  process.stdout.write(`Windows x64 构建完成: ${outputRoot}\n`);
}

await main();
