import { parseArgs } from "node:util";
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
import { spawnSync } from "node:child_process";
import { extract as extractTar } from "tar";

import {
  BACKYARD_VERSION,
  NODE_RUNTIME_DEPENDENCIES,
  POSIX_RUNTIMES,
} from "./versions.mjs";
import {
  sha256File,
  stageLauncherPackage,
  writeRuntimeSizeReport,
} from "./runtime-release-assets.mjs";
import { downloadPinnedPosixPython, downloadPinnedPosixNode } from "./pinned-archive-download.mjs";
import { copyApplicationSources, writeApplicationNodeManifest } from "./application-sources.mjs";
import { buildProcessRuntime } from "../../scripts/build-process-runtime.mjs";
import { stageBundledPlugins } from "./bundled-plugins.mjs";
import { packLocalRuntimeNpmPackages, readPreviousNpmComponents } from "./component-npm.mjs";
import { buildComponentRelease, componentInputMatch, materializeBuildComponent, readComponentReuse } from "./component-release.mjs";
import { sha256 } from "../../packages/launcher/src/configuration/component-manifest.mjs";
import { productEdition } from "../../packages/launcher/src/configuration/product-edition.mjs";
import { finalizePythonStaging, pythonDependencyInput } from "./python-staging.mjs";
import { workbenchSourceDigest } from "../../src/clients/workbench/scripts/build-receipt.mjs";
import {
  beginRuntimeBuild,
  publishRuntimeBuildResult,
} from "./runtime-build-result.mjs";

const projectRoot = path.resolve(
  process.env.BACKYARD_PROJECT_ROOT ?? process.cwd(),
);
const edition = productEdition(process.env.BACKYARD_PACKAGE_EDITION);
const { values } = parseArgs({ args: process.argv.slice(2), options: {
  "output-root": { type: "string" }, "desktop-renderer": { type: "string" },
  "reuse-components-from": { type: "string" },
} });
const isMac = process.platform === "darwin";
const targetPlatform = `${isMac ? "macos" : process.platform}-${process.arch}`;
const pinned = POSIX_RUNTIMES[targetPlatform];
const outputRoot = path.resolve(values["output-root"] ?? path.join(projectRoot, "out", "packaging", targetPlatform));
const downloadRoot = path.join(outputRoot, "downloads");
const stageRoot = path.join(outputRoot, "stage");
const runtimePackageRoot = path.join(stageRoot, `runtime-${targetPlatform}`, "package");
const launcherPackageRoot = path.join(stageRoot, "launcher", "package");
const tarballRoot = path.join(outputRoot, "tarballs");
const releaseAssetRoot = path.join(outputRoot, "component-release");

function run(command, args, options = {}) {
  const result = spawnSync(command, args, {
    cwd: options.cwd ?? projectRoot,
    env: { ...process.env, PYTHONDONTWRITEBYTECODE: "1", ...options.env },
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

async function installPythonDependencies(pythonExecutable, previous, buildInputs, systemBaseline, unstagedBytes) {
  run("bun", ["scripts/plugins/prepare-product-sdk.mjs", "--check", "python"]);
  const requirementsPath = path.join(outputRoot, "requirements.locked.txt");
  const sdkRequirements = path.join(outputRoot, "sdk-requirements.locked.txt");
  const dependenciesPath = "python/lib/python3.12/site-packages";
  run("bun", ["scripts/plugins/export-python-requirements.mjs", requirementsPath, sdkRequirements]);
  const input = pythonDependencyInput([targetPlatform, systemBaseline], pinned.python,
    requirementsPath, run("uv", ["--version"], { capture: true }));
  buildInputs["python-dependencies"] = input;
  const component = componentInputMatch(previous, "python-dependencies", input, dependenciesPath);
  const sitePackages = path.join(runtimePackageRoot, dependenciesPath);
  if (component) {
    rmSync(sitePackages, { recursive: true, force: true });
    const size = previous.manifest.build_sizes?.["python-dependencies"];
    if (Number.isSafeInteger(size) && size >= 0) unstagedBytes.python = size;
    else await materializeBuildComponent(previous, component, runtimePackageRoot);
  } else {
    run("uv", ["pip", "install", "--python", pythonExecutable,
      "--target", sitePackages, "--require-hashes", "--requirements", requirementsPath]);
  }
  run("uv", [
    "pip", "install", "--python", pythonExecutable, "--target", path.join(runtimePackageRoot, "application"),
    "--no-deps", "--requirements", sdkRequirements,
  ]);
  return !!component;
}

function installNodeDependencies(applicationRoot, nodeExecutable) {
  writeApplicationNodeManifest(projectRoot, applicationRoot, { nodeExecutable });
  run("bun", ["install", "--production", "--exact", "--ignore-scripts"], {
    cwd: applicationRoot,
    env: { ...process.env, PLAYWRIGHT_SKIP_BROWSER_DOWNLOAD: "1" },
  });
  run(nodeExecutable, ["--input-type=module", "--eval", "await import('@backyard/plugin-sdk/runtime');"], {
    cwd: applicationRoot,
  });
}

async function installChromium(applicationRoot, chromiumRoot, nodeExecutable, previous, buildInputs, unstagedBytes) {
  const chromiumCacheRoot = path.join(downloadRoot, "playwright-browsers");
  mkdirSync(chromiumCacheRoot, { recursive: true });
  const environment = {
    ...process.env,
    PLAYWRIGHT_BROWSERS_PATH: chromiumCacheRoot,
  };
  const executable = run(
    nodeExecutable,
    [
      "--input-type=module",
      "--eval",
      "import { chromium } from 'playwright'; process.stdout.write(chromium.executablePath());",
    ],
    { cwd: applicationRoot, env: environment, capture: true },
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
  const input = sha256(JSON.stringify([1, targetPlatform, executableRelativePath,
    readFileSync(path.join(applicationRoot, "node_modules/playwright/package.json"), "utf8")]));
  buildInputs.chromium = input;
  const component = componentInputMatch(previous, "chromium", input, "chromium");
  if (component) {
    const size = previous.manifest.build_sizes?.chromium;
    if (!isMac && Number.isSafeInteger(size) && size >= 0) unstagedBytes.chromium = size;
    else await materializeBuildComponent(previous, component, runtimePackageRoot);
    return { executable: packagedExecutable, reused: true };
  }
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
  if (!existsSync(executable)) {
    throw new Error(`Playwright 声明的 Chromium 不存在: ${executable}`);
  }
  cpSync(
    path.join(chromiumCacheRoot, browserDirectory),
    path.join(chromiumRoot, browserDirectory),
    { recursive: true, verbatimSymlinks: true },
  );
  if (!existsSync(packagedExecutable)) {
    throw new Error(`复制后缺少 Chromium: ${packagedExecutable}`);
  }
  return { executable: packagedExecutable, reused: false };
}

function writeRuntimeMetadata({ chromiumExecutable, bundledPlugins }) {
  const manifest = {
    schema_version: 1,
    distribution: "npm",
    ...(edition.id === "insiders" && { edition: edition.id }),
    version: BACKYARD_VERSION,
    python_executable: "python/bin/python3.12",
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
    chromium_executable: path.relative(runtimePackageRoot, chromiumExecutable),
    node: {
      source: "bundled",
      executable: "node/bin/node",
    },
  };
  writeFileSync(
    path.join(runtimePackageRoot, "runtime-manifest.json"),
    `${JSON.stringify(manifest, null, 2)}\n`,
  );
  writeFileSync(
    path.join(runtimePackageRoot, "THIRD_PARTY_LICENSES.json"),
    `${JSON.stringify(
      {
        python: pinned.python,
        node_runtime: pinned.node,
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
  if (!pinned) {
    throw new Error(
      `POSIX 运行时构建不支持当前平台: ${process.platform}-${process.arch}`,
    );
  }
  const buildResultPath = path.join(outputRoot, "build-result.json");
  const previousNpm = await readPreviousNpmComponents(buildResultPath, values["reuse-components-from"]);
  const startingSourceFingerprint = beginRuntimeBuild({
    projectRoot,
    targetPlatform,
    buildResultPath,
  });
  rmSync(stageRoot, { recursive: true, force: true });
  mkdirSync(runtimePackageRoot, { recursive: true });
  mkdirSync(tarballRoot, { recursive: true });
  mkdirSync(releaseAssetRoot, { recursive: true });

  const pythonArchive = await downloadPinnedPosixPython(downloadRoot, pinned.python);
  await extractTar({ file: pythonArchive, cwd: runtimePackageRoot, strict: true });
  const pythonExecutable = path.join(
    runtimePackageRoot,
    "python",
    "bin",
    "python3",
  );
  if (!existsSync(pythonExecutable)) {
    throw new Error(`解压后缺少 Python: ${pythonExecutable}`);
  }

  const nodeArchive = await downloadPinnedPosixNode(downloadRoot, pinned.node);
  const bundledNodeRoot = path.join(runtimePackageRoot, "node");
  mkdirSync(bundledNodeRoot, { recursive: true });
  await extractTar({ file: nodeArchive, cwd: bundledNodeRoot, strip: 1, strict: true }, [
    `node-v${pinned.node.version}-${pinned.nodePlatform}/bin/node`,
    `node-v${pinned.node.version}-${pinned.nodePlatform}/LICENSE`,
    ...(targetPlatform === "linux-x64" ? [`node-v${pinned.node.version}-${pinned.nodePlatform}/lib/node_modules/npm`] : []),
  ]);
  const nodeExecutable = path.join(bundledNodeRoot, "bin", "node");
  if (!existsSync(nodeExecutable)) throw new Error(`Node 压缩包缺少 bin/node: ${nodeArchive}`);

  const applicationRoot = path.join(runtimePackageRoot, "application");
  mkdirSync(applicationRoot, { recursive: true });
  copyApplicationSources(projectRoot, applicationRoot, { nativeBrowserWindow: !isMac, edition });
  buildProcessRuntime({ projectRoot, outputRoot: applicationRoot });
  // 内建 SQLite 不导出 C 符号；探针只使用连接注入的 SQLite extension API。
  run("cc", [
    isMac ? "-dynamiclib" : "-shared", "-fPIC", "-O2", "-Wall", "-Wextra", "-Werror",
    "-o", path.join(applicationRoot, "app/core/sqlite_vfs_probe.so"),
    path.join(applicationRoot, "app/core/sqlite_vfs_probe.c"),
  ]);
  const nodeRuntime = JSON.parse(run(nodeExecutable, ["--print",
    "JSON.stringify({version:process.versions.node,abi:process.versions.modules,glibc:process.report.getReport().header.glibcVersionRuntime})",
  ], { capture: true }));
  if (!isMac && !nodeRuntime.glibc) throw new Error("linux-x64 发布构建需要 GNU libc 目标");
  const systemBaseline = isMac ? `macos-${run("sw_vers", ["-productVersion"], { capture: true })}` : `glibc-${nodeRuntime.glibc}`;
  const previous = await readComponentReuse(releaseAssetRoot, targetPlatform, values["reuse-components-from"]);
  const buildInputs = {
    python: sha256(JSON.stringify([1, targetPlatform, pinned.python.sha256])),
    node: sha256(JSON.stringify([1, targetPlatform, pinned.node.sha256])),
  };
  const unstagedBytes = {};
  const reusedDependencies = await installPythonDependencies(pythonExecutable, previous, buildInputs, systemBaseline, unstagedBytes);
  const bunExecutable = Bun.which("bun");
  const uvExecutable = Bun.which("uv");
  if (!bunExecutable || !uvExecutable) {
    throw new Error("发布构建需要明确的 Bun 和 uv 构建工具");
  }
  installNodeDependencies(applicationRoot, nodeExecutable);
  const pluginBuild = {
    projectRoot, nodeExecutable, bunExecutable, uvExecutable, pythonExecutable,
    pythonArchiveSha256: pinned.python.sha256,
    target: {
      os: isMac ? "macos" : "linux", architecture: process.arch,
      system_baseline: systemBaseline,
      node: { version: nodeRuntime.version, abi: nodeRuntime.abi },
      python: { version: pinned.python.version, abi: "cp312" },
    },
  };
  const bundledPlugins = await stageBundledPlugins(applicationRoot, pluginBuild);

  const workbenchRoot = path.join(projectRoot, "src", "clients", "workbench");
  const desktopRenderer = values["desktop-renderer"];
  const { BACKYARD_RELEASE_COMMIT: commit, BACKYARD_RELEASE_DATE: date } = process.env;
  if (!desktopRenderer && commit && date) {
    const upstreamOptions = { cwd: path.join(workbenchRoot, "upstream"), capture: true };
    // 子模块只按固定提交复用，开发中的上游改动仍由真实构建读取。
    if (!run("git", ["status", "--porcelain", "--untracked-files=normal"], upstreamOptions)) {
      const upstream = run("git", ["rev-parse", "HEAD"], upstreamOptions);
      buildInputs.workbench = sha256(JSON.stringify([
        2, workbenchSourceDigest(projectRoot), targetPlatform, edition.id, commit, date, upstream, process.versions.bun,
      ]));
    }
  }
  const archivedWorkbench = componentInputMatch(previous, "workbench", buildInputs.workbench, "web");
  const webBytes = previous?.manifest.build_sizes?.workbench;
  if (archivedWorkbench && Number.isSafeInteger(webBytes) && webBytes >= 0) {
    unstagedBytes.web = webBytes;
  } else {
    const workbenchDist = path.join(stageRoot, "dist");
    run("bun", ["run", "build", "--outdir", workbenchDist,
      ...(desktopRenderer ? ["--desktop-renderer", desktopRenderer] : [])], { cwd: workbenchRoot });
    renameSync(workbenchDist, path.join(runtimePackageRoot, "web"));
  }
  const { executable: chromiumExecutable, reused: reusedChromium } = await installChromium(
    applicationRoot, path.join(runtimePackageRoot, "chromium"), nodeExecutable, previous, buildInputs, unstagedBytes,
  );
  writeRuntimeMetadata({ chromiumExecutable, bundledPlugins });
  if (isMac) {
    for (const binary of [path.join(runtimePackageRoot, "python/bin/python3.12"), nodeExecutable]) {
      run("codesign", ["--verify", "--strict", binary]);
    }
    // Chrome for Testing 的链接器签名没有封装应用资源；签名对象是完整应用包。
    const chromiumBundle = path.resolve(chromiumExecutable, "../../..");
    if (!reusedChromium) run("codesign", ["--force", "--deep", "--sign", "-", chromiumBundle]);
    run("codesign", ["--verify", "--deep", "--strict", chromiumBundle]);
  }
  stageLauncherPackage(projectRoot, launcherPackageRoot, edition);
  const installedLauncher = path.join(runtimePackageRoot, "launcher");
  cpSync(launcherPackageRoot, installedLauncher, { recursive: true });
  const installedPackage = path.join(installedLauncher, "package.json");
  const packageJson = JSON.parse(readFileSync(installedPackage, "utf8"));
  delete packageJson.optionalDependencies;
  writeFileSync(installedPackage, JSON.stringify(packageJson, null, 2) + "\n");
  run("bun", ["install", "--production", "--ignore-scripts"], { cwd: installedLauncher });
  const launcherTarball = npmPack(launcherPackageRoot, tarballRoot);
  finalizePythonStaging(path.join(runtimePackageRoot, "python"), targetPlatform, { reusedDependencies });
  const release = await buildComponentRelease({
    root: runtimePackageRoot, output: releaseAssetRoot, target: targetPlatform,
    version: BACKYARD_VERSION, commit: process.env.BACKYARD_RELEASE_COMMIT,
    reuseFrom: values["reuse-components-from"], buildInputs,
  });
  const { platformTarball, npmComponents, npmTarballs } = await packLocalRuntimeNpmPackages({
    projectRoot, source: releaseAssetRoot, stage: path.join(stageRoot, "npm"), destination: tarballRoot,
    launcherTarball, previous: previousNpm,
  });
  const releaseAssets = release.components.map((entry) => ({
    filename: path.basename(entry.archive), path: path.join(releaseAssetRoot, entry.archive), sha256: entry.archive_sha256,
  }));
  writeRuntimeSizeReport({
    runtimePackageRoot, outputRoot, npmTarballs, unstagedBytes,
    assetGroups: { components_archives: releaseAssets },
  });
  publishRuntimeBuildResult({
    projectRoot,
    targetPlatform,
    buildResultPath,
    startingSourceFingerprint,
    metadata: {
      ...(edition.id === "insiders" && { edition: edition.id }),
      platform: targetPlatform,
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
    },
  });
  process.stdout.write(`构建完成: ${outputRoot}\n`);
}

await main();
