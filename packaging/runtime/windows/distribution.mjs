import { cpSync, existsSync, mkdirSync, mkdtempSync, readFileSync, realpathSync, rmSync, writeFileSync } from "node:fs";
import path from "node:path";
import { BACKYARD_VERSION } from "../versions.mjs";
import { createZipArchive } from "../../archives/zip.mjs";
import { compileWindowsInstaller } from "../../installers/windows-package.mjs";
import { productEdition } from "../../../packages/launcher/src/configuration/product-edition.mjs";

export async function buildWindowsDistribution(options) {
  const { standaloneRoot, installStagingDir, prepareInstallPayload, skipRuntimeInstaller,
    projectRoot, edition = productEdition() } = options;
  // NSIS 无法读取超过 Windows MAX_PATH 的递归输入。
  const stage = installStagingDir ?? mkdtempSync(path.join(path.parse(realpathSync.native(projectRoot)).root, "bkyd-"));
  const directory = `${edition.artifactName}-runtime-windows-x64-${BACKYARD_VERSION}`;
  const packageRoot = path.join(stage, directory);
  try {
    stageStandalonePackage({ ...options, packageRoot, edition });
    if (prepareInstallPayload) return;
    const standaloneArchive = path.join(standaloneRoot, directory + ".zip");
    mkdirSync(standaloneRoot, { recursive: true });
    const zipStarted = performance.now();
    await createZipArchive(packageRoot, standaloneArchive);
    console.error(`[package:runtime-zip] ms=${Math.round(performance.now() - zipStarted)}`);
    if (skipRuntimeInstaller) return { standaloneArchive };
    const installerArchive = await buildWindowsInstaller({ ...options, packageRoot, edition, directory });
    return { standaloneArchive, installerArchive };
  } finally {
    if (!installStagingDir) rmSync(stage, { recursive: true, force: true });
  }
}

function writeStandaloneLauncherScripts(packageRoot, edition) {
  writeFileSync(
    path.join(packageRoot, "bkyd.cmd"),
    [
      "@echo off",
      "setlocal",
      'set "BACKYARD_RUNTIME_MANIFEST=%~dp0runtime\\runtime-manifest.json"',
      '"%~dp0runtime\\node\\node.exe" "%~dp0launcher\\bin\\bkyd.mjs" %*',
      "exit /b %ERRORLEVEL%",
      "",
    ].join("\r\n"),
  );
  writeFileSync(
    path.join(packageRoot, "backyard-doctor.cmd"),
    [
      "@echo off",
      "setlocal",
      'set "BACKYARD_RUNTIME_MANIFEST=%~dp0runtime\\runtime-manifest.json"',
      '"%~dp0runtime\\node\\node.exe" "%~dp0launcher\\bin\\bkyd.mjs" doctor %*',
      "exit /b %ERRORLEVEL%",
      "",
    ].join("\r\n"),
  );
  writeFileSync(
    path.join(packageRoot, "README.txt"),
    [
      `${edition.name} Windows x64 便携版`,
      "",
      "运行：双击 Backyard.exe；也可以在 PowerShell 中执行 .\\bkyd.cmd。",
      "诊断：双击 BackyardDoctor.exe，或执行 .\\backyard-doctor.cmd --json。",
      "",
      "本目录已经包含 Node、Python、Web UI 和 Chromium，无需安装 npm、Node、Python 或 Bun。",
      `安装版默认安装到 %LOCALAPPDATA%\\Programs\\${edition.name}，可在安装器中选择其他目录。`,
      `请保持目录结构完整；配置和运行日志默认写入当前用户的 ${edition.homeDirectory} 目录。`,
      "",
    ].join("\r\n"),
  );
}

function stageStandalonePackage({ projectRoot, runtimePackageRoot, launcherPackageRoot, packageRoot, stageRoot, run, edition }) {
  const runtimeRoot = path.join(packageRoot, "runtime");
  const launcherRoot = path.join(packageRoot, "launcher");
  if (runtimePackageRoot !== runtimeRoot) cpSync(runtimePackageRoot, runtimeRoot, { recursive: true });

  const npmManifest = JSON.parse(
    readFileSync(path.join(runtimePackageRoot, "runtime-manifest.json"), "utf8"),
  );
  writeFileSync(path.join(runtimeRoot, "runtime-manifest.json"),
    `${JSON.stringify({ ...npmManifest, distribution: "standalone" }, null, 2)}\n`);
  cpSync(launcherPackageRoot, launcherRoot, { recursive: true });
  // 便携版已有内置 runtime，仅安装 Launcher 依赖及其 Windows 原生预构建。
  const launcherManifestPath = path.join(launcherRoot, "package.json");
  const launcherManifest = JSON.parse(readFileSync(launcherManifestPath, "utf8"));
  delete launcherManifest.optionalDependencies;
  writeFileSync(launcherManifestPath, `${JSON.stringify(launcherManifest, null, 2)}\n`);
  run("bun", ["install", "--production", "--ignore-scripts", "--os", "win32", "--cpu", "x64"], { cwd: launcherRoot });
  // Windows 从原生扩展所在目录查找其 MSVC 依赖，沿用固定 Python 发行包内的 x64 DLL。
  cpSync(path.join(runtimeRoot, "python", "vcruntime140.dll"),
    path.join(launcherRoot, "node_modules/@lickle/lock-win32-x64-msvc/vcruntime140.dll"));
  const brandingRoot = path.join(runtimeRoot, "application", "resources", "branding");
  const windowsLauncher = buildWindowsLauncher({ projectRoot, stageRoot, run, edition, brandingRoot });
  cpSync(windowsLauncher, path.join(packageRoot, "Backyard.exe"));
  cpSync(windowsLauncher, path.join(packageRoot, "BackyardDoctor.exe"));
  writeStandaloneLauncherScripts(packageRoot, edition);
}

function buildWindowsLauncher({ projectRoot, stageRoot, run, edition, brandingRoot }) {
  const compiler =
    process.env.BACKYARD_WINDOWS_CC ??
    "gcc";
  const launcherOutputRoot = path.join(stageRoot, "windows-launcher");
  const launcherOutput = path.join(launcherOutputRoot, "Backyard.exe");
  const iconResource = path.join(launcherOutputRoot, "branding.o");
  mkdirSync(launcherOutputRoot, { recursive: true });
  const compilerPath = path.dirname(compiler);
  const compilerEnvironment = { ...process.env };
  if (path.isAbsolute(compiler)) {
    // Windows 环境通常使用 Path；不能再加 PATH，让子进程收到两份不同值。
    const pathKey = Object.keys(compilerEnvironment).find(key => key.toLowerCase() === "path") ?? "PATH";
    compilerEnvironment[pathKey] = `${compilerPath}${path.delimiter}${compilerEnvironment[pathKey] ?? ""}`;
  }
  // 与 GCC 使用同一工具链环境，将多尺寸树叶图标嵌入 EXE 的资源表。
  run("windres", [
    "--include-dir", brandingRoot,
    "--input", path.join(projectRoot, "packaging/runtime/windows/launcher.rc"),
    "--output-format", "coff", "--output", iconResource,
  ], { env: compilerEnvironment });
  run(compiler, [
    "-municode",
    "-mconsole",
    "-O2",
    "-s",
    "-Wl,--no-insert-timestamp",
    `-DBACKYARD_PRODUCT_NAME=L${JSON.stringify(edition.name)}`,
    path.join(projectRoot, "packaging", "runtime", "windows", "launcher.c"),
    iconResource,
    "-o",
    launcherOutput,
    "-lole32", "-loleaut32", "-luuid", "-lshell32", "-ladvapi32",
  ], { env: compilerEnvironment });
  if (!existsSync(launcherOutput)) {
    throw new Error(`Windows 原生启动器未生成: ${launcherOutput}`);
  }
  return launcherOutput;
}

async function buildWindowsInstaller({ projectRoot, installerRoot, packageRoot, edition, directory }) {
  const installerArchive = path.join(
    installerRoot,
    `${directory}-setup.exe`,
  );
  mkdirSync(installerRoot, { recursive: true });
  await compileWindowsInstaller({ projectRoot, packageRoot, version: BACKYARD_VERSION, output: installerArchive, edition });
  return installerArchive;
}
