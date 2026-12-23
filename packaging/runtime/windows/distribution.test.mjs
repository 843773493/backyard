import { expect, test } from "bun:test";
import { randomUUID } from "node:crypto";
import { existsSync, mkdirSync, readFileSync, writeFileSync } from "node:fs";
import * as fs from "node:fs";
import path from "node:path";
import vm from "node:vm";
import ts from "typescript";
import { createZipArchive, extractZipArchive } from "../../archives/zip.mjs";
import * as versions from "../versions.mjs";
import { productEdition } from "../../../packages/launcher/src/configuration/product-edition.mjs";

const outputRoot = path.resolve("out/tests/packaging/runtime/windows/distribution");

test("便携版 staging 复制完整 runtime 并等待最终 ZIP 写完", async () => {
  const workspace = path.join(outputRoot, "workspace", randomUUID());
  mkdirSync(workspace, { recursive: true });
  const runtimePackageRoot = path.join(workspace, "runtime-package");
  const launcherPackageRoot = path.join(workspace, "launcher-package");
  const nodeDirectory = path.join(runtimePackageRoot, "node");
  mkdirSync(nodeDirectory, { recursive: true });
  mkdirSync(path.join(runtimePackageRoot, "python"));
  mkdirSync(launcherPackageRoot);
  writeFileSync(path.join(nodeDirectory, "node.exe"), "fixture-node-bytes");
  writeFileSync(path.join(nodeDirectory, "LICENSE"), "fixture-node-license");
  writeFileSync(path.join(runtimePackageRoot, "python/vcruntime140.dll"), "fixture-vcruntime");
  const originalManifest = { schema_version: 1, distribution: "npm", version: versions.BACKYARD_VERSION,
    chromium_executable: "chromium/chrome.exe", node: { source: "bundled", executable: "node/node.exe" },
    bundled_plugins: [{ package_id: "backyard.tools", archive: "application/resources/plugins/tools.zip" }] };
  writeFileSync(path.join(runtimePackageRoot, "runtime-manifest.json"), JSON.stringify(originalManifest));
  writeFileSync(path.join(runtimePackageRoot, "THIRD_PARTY_LICENSES.json"), '{"fixture":"license bytes"}\n');
  writeFileSync(path.join(launcherPackageRoot, "package.json"), JSON.stringify({
    name: "backyard-ai", dependencies: { open: "11.0.4" }, optionalDependencies: { "@backyard/runtime-windows-x64": "fixture" },
  }));
  const executable = path.join(workspace, "Backyard.exe");
  writeFileSync(executable, "fixture-native-launcher");
  const parsed = ts.createSourceFile("distribution.mjs",
    readFileSync(new URL("./distribution.mjs", import.meta.url), "utf8"),
    ts.ScriptTarget.Latest, true, ts.ScriptKind.JS);
  const names = ["buildWindowsDistribution", "stageStandalonePackage", "writeStandaloneLauncherScripts"];
  const declarations = parsed.statements.filter(node => ts.isFunctionDeclaration(node) && names.includes(node.name?.text));
  expect(declarations).toHaveLength(names.length);
  const commands = [];
  const packageStageRoot = path.join(workspace, "short-stage");
  mkdirSync(packageStageRoot);
  let installerBuilds = 0;
  const context = vm.createContext({
    ...fs, ...versions, path, createZipArchive, extractZipArchive, productEdition,
    console, performance,
    projectRoot: workspace,
    runtimePackageRoot, launcherPackageRoot,
    buildWindowsLauncher: () => executable,
    buildWindowsInstaller: () => { installerBuilds += 1; return "fixture-installer"; },
    run(command, args, { cwd }) {
      commands.push([command, Array.from(args)]);
      mkdirSync(path.join(cwd, "node_modules/@lickle/lock-win32-x64-msvc"), { recursive: true });
    },
  });
  vm.runInContext(declarations.map(node => node.getText(parsed).replace(/^export /, "")).join("\n"), context);
  const options = { projectRoot: workspace, runtimePackageRoot, launcherPackageRoot,
    standaloneRoot: path.join(workspace, "releases"), stageRoot: path.join(workspace, "stage"),
    installStagingDir: packageStageRoot, run: context.run };
  const desktopStage = path.join(workspace, "desktop-short-stage");
  await context.buildWindowsDistribution({ ...options, installStagingDir: desktopStage, prepareInstallPayload: true });
  expect(installerBuilds).toBe(0);
  expect(existsSync(options.standaloneRoot)).toBe(false);
  const directory = `backyard-runtime-windows-x64-${versions.BACKYARD_VERSION}`;
  expect(readFileSync(path.join(desktopStage, directory, "Backyard.exe"), "utf8")).toBe("fixture-native-launcher");
  expect(readFileSync(path.join(desktopStage, directory, "runtime/node/node.exe"), "utf8")).toBe("fixture-node-bytes");
  expect(commands).toHaveLength(1);
  commands.length = 0;
  const staged = await context.buildWindowsDistribution(options);
  expect(installerBuilds).toBe(1);
  const archive = staged.standaloneArchive;
  expect(archive).toBe(path.join(workspace, `releases/backyard-runtime-windows-x64-${versions.BACKYARD_VERSION}.zip`));
  expect(commands).toEqual([["bun", ["install", "--production", "--ignore-scripts", "--os", "win32", "--cpu", "x64"]]]);
  const extracted = path.join(workspace, "extracted");
  await extractZipArchive(archive, { dir: extracted });
  const root = path.join(extracted, `backyard-runtime-windows-x64-${versions.BACKYARD_VERSION}`);
  expect(readFileSync(path.join(packageStageRoot, path.basename(root), "runtime/node/node.exe"), "utf8"))
    .toBe(readFileSync(path.join(root, "runtime/node/node.exe"), "utf8"));
  expect(readFileSync(path.join(root, "runtime/node/node.exe"), "utf8")).toBe("fixture-node-bytes");
  expect(readFileSync(path.join(root, "runtime/node/LICENSE"), "utf8")).toBe("fixture-node-license");
  expect(readFileSync(path.join(root, "launcher/node_modules/@lickle/lock-win32-x64-msvc/vcruntime140.dll"), "utf8")).toBe("fixture-vcruntime");
  expect(readFileSync(path.join(root, "Backyard.exe"), "utf8")).toBe("fixture-native-launcher");
  expect(readFileSync(path.join(root, "BackyardDoctor.exe"), "utf8")).toBe("fixture-native-launcher");
  expect(readFileSync(path.join(root, "bkyd.cmd"), "utf8")).toContain('"%~dp0Backyard.exe" %*');
  expect(readFileSync(path.join(root, "backyard-doctor.cmd"), "utf8")).toContain('"%~dp0BackyardDoctor.exe" %*');
  const manifest = JSON.parse(readFileSync(path.join(root, "runtime/runtime-manifest.json"), "utf8"));
  expect(manifest).toEqual({ ...originalManifest, distribution: "standalone" });
  expect(readFileSync(path.join(root, "runtime/THIRD_PARTY_LICENSES.json"), "utf8")).toBe('{"fixture":"license bytes"}\n');
  expect(manifest.node).toEqual({ source: "bundled", executable: "node/node.exe" });
  const launcher = JSON.parse(readFileSync(path.join(root, "launcher/package.json"), "utf8"));
  expect(launcher.dependencies).toEqual({ open: "11.0.4" });
  expect(launcher.optionalDependencies).toBeUndefined();

  const zipOnly = await context.buildWindowsDistribution({
    ...options, installStagingDir: path.join(workspace, "ci-short-stage"),
    standaloneRoot: path.join(workspace, "ci-releases"), skipRuntimeInstaller: true,
  });
  expect(zipOnly.installerArchive).toBeUndefined();
  expect(installerBuilds).toBe(1);
  expect(existsSync(zipOnly.standaloneArchive)).toBe(true);
  const ciExtracted = path.join(workspace, "ci-extracted");
  await extractZipArchive(zipOnly.standaloneArchive, { dir: ciExtracted });
  expect(readFileSync(path.join(ciExtracted, directory, "runtime/node/node.exe"), "utf8")).toBe("fixture-node-bytes");
});
