import { describe, expect, test } from "bun:test";
import { spawnSync } from "node:child_process";
import { randomUUID } from "node:crypto";
import {
  mkdirSync,
  readFileSync,
  writeFileSync,
} from "node:fs";
import path from "node:path";

import { BACKYARD_VERSION, NODE_RUNTIME_DEPENDENCIES } from "./versions.mjs";
import { stampReleasePackageManifest } from "./runtime-release-assets.mjs";

const projectRoot = process.cwd();
const fixtureRunId = randomUUID();
const outputRoot = path.join(projectRoot, "out/tests/packaging/runtime/runtime-release-assets");
const moduleUrl = new URL("./runtime-release-assets.mjs", import.meta.url).href;

function createScenarioDirectories(scenario) {
  return Object.fromEntries(["workspace", "artifacts"].map((kind) => {
    const directory = path.join(outputRoot, kind, fixtureRunId, scenario);
    mkdirSync(path.dirname(directory), { recursive: true });
    mkdirSync(directory);
    return [kind, directory];
  }));
}

function createManifestPackage(scenario, packageJson) {
  const root = path.join(createScenarioDirectories(scenario).workspace, "待发布 package");
  mkdirSync(root);
  writeFileSync(
    path.join(root, "package.json"),
    `${JSON.stringify(packageJson)}\n`,
    "utf8",
  );
  return root;
}

describe("发布包版本注入", () => {
  test("runtime 包使用根 package.json 版本", () => {
    const rootPackage = JSON.parse(
      readFileSync(path.join(process.cwd(), "package.json"), "utf8"),
    );
    expect(BACKYARD_VERSION).toBe(rootPackage.version);
    const runtimeDependencies = JSON.parse(readFileSync(path.join(projectRoot, "packaging/runtime/node-package.json"), "utf8")).dependencies;
    expect(runtimeDependencies).toEqual(NODE_RUNTIME_DEPENDENCIES);
    expect(runtimeDependencies).not.toHaveProperty("node-pty");
    const root = createManifestPackage("runtime-manifest-version", {
      name: "@backyard/runtime-linux-x64",
      description: "runtime",
    });

    stampReleasePackageManifest(root);

    const packageJson = JSON.parse(
      readFileSync(path.join(root, "package.json"), "utf8"),
    );
    expect(packageJson.version).toBe(BACKYARD_VERSION);
  });

  test("launcher 包使用根版本并绑定同版本平台 runtime", () => {
    const root = createManifestPackage("launcher-platform-dependencies", {
      name: "backyard-ai",
      description: "launcher",
      scripts: { test: "bun test src", doctor: "node bin/bkyd.mjs doctor" },
    });

    stampReleasePackageManifest(root, { launcher: true });

    const packageJson = JSON.parse(
      readFileSync(path.join(root, "package.json"), "utf8"),
    );
    expect(packageJson.version).toBe(BACKYARD_VERSION);
    expect(packageJson.scripts).toEqual({ doctor: "node bin/bkyd.mjs doctor" });
    expect(packageJson.optionalDependencies).toEqual({
      "@backyard/runtime-linux-x64": BACKYARD_VERSION,
      "@backyard/runtime-windows-x64": BACKYARD_VERSION,
    });
  });
});

function observeSizeReport(scenario) {
  const directories = createScenarioDirectories(scenario);
  const script = `
    import fs from "node:fs";
    import path from "node:path";
    import { syncBuiltinESMExports } from "node:module";
    const [moduleUrl, workspace, scenario] = JSON.parse(process.argv[1]);
    const runtimePackageRoot = path.join(workspace, "runtime package");
    const outputRoot = path.join(workspace, "归档 输出");
    for (const [relative, content] of [
      ["python/core.bin", Buffer.from([0, 1, 254, 255])], ["node/bin/node", "fixed-node"],
      ["application/层 目录/main.py", "汉字\\n"], ["application/empty.txt", ""],
      ["web/index.html", "web bytes"], ["chromium/browser.exe", Buffer.alloc(17, 2)],
    ]) {
      const file = path.join(runtimePackageRoot, relative);
      fs.mkdirSync(path.dirname(file), { recursive: true });
      fs.writeFileSync(file, content);
    }
    fs.mkdirSync(path.join(runtimePackageRoot, "python/empty"));
    fs.mkdirSync(outputRoot);
    const archives = {};
    for (const [filename, length] of [["npm下载器.tgz", 5], ["launcher.tgz", 7], ["runtime.tgz", 29], ["standalone.zip", 31], ["installer.exe", 37]]) {
      const file = path.join(outputRoot, filename);
      fs.writeFileSync(file, Buffer.alloc(length));
      archives[filename] = { filename, path: file };
    }
    const assetGroups = { release_assets: [archives["runtime.tgz"]] };
    if (scenario === "size-windows") {
      assetGroups.standalone_assets = [archives["standalone.zip"]];
      assetGroups.installer_assets = [archives["installer.exe"]];
    }
    // 体积报告只需元数据，不允许为统计而读取组件正文。
    for (const method of ["readFileSync", "createReadStream"]) {
      const original = fs[method];
      fs[method] = (file, ...args) => {
        if (typeof file === "string" && file.startsWith(runtimePackageRoot + path.sep)) {
          throw new Error("体积统计不得读取组件正文: " + file);
        }
        return original(file, ...args);
      };
    }
    syncBuiltinESMExports();
    const { writeRuntimeSizeReport } = await import(moduleUrl);
    writeRuntimeSizeReport({ runtimePackageRoot, outputRoot,
      npmTarballs: [archives["npm下载器.tgz"].path, archives["launcher.tgz"].path], assetGroups });
  `;
  const args = ["--input-type=module", "--eval", script, JSON.stringify([moduleUrl, directories.workspace, scenario])];
  const result = spawnSync("node", args, { cwd: projectRoot, timeout: 5_000 });
  const stdout = result.stdout ?? Buffer.alloc(0);
  const stderr = result.stderr ?? Buffer.alloc(0);
  writeFileSync(path.join(directories.artifacts, "stdout.raw"), stdout, { flag: "wx" });
  writeFileSync(path.join(directories.artifacts, "stderr.raw"), stderr, { flag: "wx" });
  writeFileSync(path.join(directories.artifacts, "result.json"), `${JSON.stringify({
    command: ["node", ...args], cwd: projectRoot, status: result.status, signal: result.signal,
    error: result.error ? { name: result.error.name, message: result.error.message, code: result.error.code ?? null } : null,
  }, null, 2)}\n`, { flag: "wx" });
  if (result.error || result.status !== 0) {
    throw new Error(`发布体积报告 ${scenario} 失败: exit=${result.status} signal=${result.signal}；artifacts=${directories.artifacts}\n${stderr.toString("utf8")}`, { cause: result.error });
  }
  return { report: JSON.parse(stdout), stdout: stdout.toString("utf8"), workspace: directories.workspace };
}

describe("两平台共用发布体积报告", () => {
  for (const scenario of ["size-linux", "size-windows"]) {
    test(`${scenario}保留组件和平台产物字节，文件与stdout完全一致`, () => {
      const result = observeSizeReport(scenario);
      expect(result.report).toEqual({
        components: { python: 4, node: 10, application: 7, web: 9, chromium: 17 },
        npm_tarballs: { "npm下载器.tgz": 5, "launcher.tgz": 7 },
        release_assets: { "runtime.tgz": 29 },
        ...(scenario === "size-windows" ? {
          standalone_assets: { "standalone.zip": 31 }, installer_assets: { "installer.exe": 37 },
        } : {}),
      });
      expect(readFileSync(path.join(result.workspace, "归档 输出/size-report.json"), "utf8")).toBe(result.stdout);
    });
  }
});


async function observeBuilderPackageStaging(builderUrl, mode, launcherSourceRoot, themeSource) {
  const { default: assert } = await import("node:assert/strict");
  const fs = await import("node:fs");
  const { default: path } = await import("node:path");
  const { spawnSync } = await import("node:child_process");
  const { createContext, SourceTextModule, SyntheticModule } = await import("node:vm");
  const fixtureRoot = process.cwd();
  const write = (relative, content) => {
    const file = path.join(fixtureRoot, relative);
    fs.mkdirSync(path.dirname(file), { recursive: true });
    fs.writeFileSync(file, content);
    return file;
  };
  const target = mode === "linux" ? "linux-x64" : "windows-x64";
  const fixtureVersion = "0.0.0-staging-fixture";
  write("LICENSE", "Backyard MIT License\n");
  write("resources/branding/fixture.txt", "Runtime branding fixture\n");
  write("package.json", JSON.stringify({ version: fixtureVersion }));
  const { PYTHON_RUNTIME, PYTHON_RUNTIME_WINDOWS_X64 } = await import(new URL("./versions.mjs", builderUrl));
  write("packaging/runtime/node-package.json", "{}");
  const sourceRoot = path.join(fixtureRoot, "packages/launcher");
  fs.cpSync(launcherSourceRoot, sourceRoot, {
    recursive: true, filter: (source) => !source.split(path.sep).includes("node_modules"),
  });
  // 同名目录中的产品正文仍须复制；只有普通测试、说明文件被排除。
  write("packages/launcher/src/fixture.test.mjs/真实 模块.mjs", "export const value = '目录不是测试文件';\n");
  write("packages/launcher/src/fixture.test.mjs/AGENTS.md", "fixture说明\n");
  write("packages/launcher/src/node_modules/unused/index.mjs", "不得复制的依赖\n");
  write("packages/launcher/node_modules/unused/index.mjs", "不得复制的依赖\n");
  const outputRoot = path.join(fixtureRoot, "out/packaging", target);
  const runtimePackageRoot = path.join(outputRoot, "stage", `runtime-${target}`, "package");
  const launcherPackageRoot = path.join(outputRoot, "stage/launcher/package");
  const pythonExecutable = path.join(runtimePackageRoot, "python", mode === "linux" ? "bin/python3" : "python.exe");
  const toolchainRoot = path.join(fixtureRoot, "toolchain");
  const nodeExecutable = path.join(runtimePackageRoot, "node", mode === "linux" ? "bin/node" : "node.exe");
  const bunExecutable = path.join(toolchainRoot, "bun");
  const uvExecutable = path.join(toolchainRoot, "uv");
  const expectedTarget = {
    os: mode === "linux" ? "linux" : "windows",
    architecture: "x64",
    system_baseline: mode === "linux" ? "glibc-2.35" : "windows-10.0.19041",
    node: { version: "22.17.0", abi: "127" },
    python: { version: "3.12.13", abi: "cp312" },
  };
  const stopBeforePack = new Error("fixture在第一次npm pack前结束");
  const packCalls = [];
  const pluginPackCalls = [];
  const fixturePluginVersion = "0.1.0+bundle.fixture";
  const themePackCalls = [];
  const buildEvents = [];
  function mockPluginPack(name) {
    return async (options) => {
      pluginPackCalls.push([name, JSON.parse(JSON.stringify(options))]);
      buildEvents.push(`${name}.zip`);
      assert.deepEqual(JSON.parse(JSON.stringify(options.target)), expectedTarget);
      write(path.relative(fixtureRoot, options.output), `ZIP fixture\n${JSON.stringify(options.target)}\n`);
      return { package_id: `backyard.${name}`, package_version: fixturePluginVersion };
    };
  }
  const frontendBuilds = [];
  const downloadCalls = [];
  let buildStarts = 0;
  for (const name of ["developer-tools", "mcp-stdio"]) {
    write(`plugins/${name}/plugin.jsonc`, JSON.stringify({ package_id: `backyard.${name}`, version: "0.1.0" }));
  }
  fs.cpSync(themeSource, path.join(fixtureRoot, "plugins/alpine-lake"), { recursive: true });
  // 两份不同的旧产物用于识别构建、复制目录错配，不能由装具替构建入口选中来源。
  for (const client of ["web", "workbench"]) write(`src/clients/${client}/dist/index.html`, `stale-${client}`);
  process.env.BACKYARD_PROJECT_ROOT = fixtureRoot;
  const context = createContext({ console: { ...console, log: console.error }, Buffer, process: {
    env: { BACKYARD_PROJECT_ROOT: fixtureRoot }, cwd: () => fixtureRoot,
    execPath: process.execPath, arch: "x64",
    platform: mode === "windows-native" ? "win32" : "linux",
    argv: ["node", "builder", ...(mode === "windows-cross" ? ["--cross"] : [])],
  }, Bun: { which(name) {
    if (name === "bun") return bunExecutable;
    if (name === "uv") return uvExecutable;
    return null;
  } } });
  // 执行原builder全文；仅替换下载、依赖、应用复制和外部命令边界。
  const module = new SourceTextModule(fs.readFileSync(new URL(builderUrl), "utf8"), { identifier: builderUrl, context });
  async function link(specifier) {
    if (specifier === "./bundled-plugins.mjs") {
      const url = new URL(specifier, builderUrl);
      return new SourceTextModule(fs.readFileSync(url, "utf8"), {
        identifier: url.href, context,
        async importModuleDynamically(name) {
          const plugin = await link(name);
          await plugin.link(link);
          await plugin.evaluate();
          return plugin;
        },
      });
    }
    let exports;
    if (specifier === "./bundled-plugin-builds.json") exports = {
      default: JSON.parse(fs.readFileSync(new URL(specifier, builderUrl), "utf8")),
    };
    else if (specifier === "./pinned-archive-download.mjs") exports = {
      downloadPinnedPosixPython: async () => { downloadCalls.push("linux-python"); return "fixture-python.tgz"; },
      downloadPinnedPosixNode: async () => { downloadCalls.push("linux-node"); return "fixture-node.tgz"; },
      downloadPinnedWindowsPython: async () => { downloadCalls.push("windows-python"); return "fixture-python.tgz"; },
      downloadPinnedWindowsNode: async () => { downloadCalls.push("windows-node"); return "fixture-node.zip"; },
    };
    else if (specifier === "tar") exports = {
      async extract(options, entries) {
        if (options.file === "fixture-python.tgz") {
          write(path.relative(fixtureRoot, pythonExecutable), "fixture-python");
          const library = mode === "linux" ? "lib/python3.12" : "Lib";
          fs.mkdirSync(path.join(runtimePackageRoot, "python", library, "site-packages"), { recursive: true });
        }
        else {
          assert.equal(options.file, "fixture-node.tgz");
          assert.equal(options.cwd, path.join(runtimePackageRoot, "node"));
          assert.equal(options.strip, 1);
          assert.deepEqual(Array.from(entries), ["node-v22.17.0-linux-x64/bin/node", "node-v22.17.0-linux-x64/LICENSE", "node-v22.17.0-linux-x64/lib/node_modules/npm"]);
          write(path.relative(fixtureRoot, nodeExecutable), "fixture-node");
          write(path.relative(fixtureRoot, path.join(options.cwd, "LICENSE")), "fixture-license");
        }
      },
    };
    else if (specifier === "../archives/zip.mjs") exports = {
      async extractZipArchive(archive, { dir }) {
        assert.equal(archive, "fixture-node.zip");
        write(path.relative(fixtureRoot, path.join(dir, "node-v22.17.0-win-x64/node.exe")), "fixture-node");
        write(path.relative(fixtureRoot, path.join(dir, "node-v22.17.0-win-x64/LICENSE")), "fixture-license");
      },
      async createZipArchive() { throw new Error("fixture不得进入便携包归档"); },
    };
    else if (specifier === "./runtime-build-result.mjs") exports = {
      beginRuntimeBuild: () => { buildStarts++; return "fixture-fingerprint"; },
      publishRuntimeBuildResult: () => { throw new Error("fixture不得进入构建发布"); },
    };
    else if (specifier === "../../scripts/plugins/pack-developer-tools.mjs") exports = {
      packDeveloperTools: mockPluginPack("developer-tools"),
    };
    else if (specifier === "../../scripts/plugins/pack-cua-driver.mjs") exports = {
      packCuaDriver: mockPluginPack("cua-driver"),
    };
    else if (specifier === "../../scripts/plugins/pack-gateway-channels.mjs") exports = {
      packGatewayChannels: mockPluginPack("gateway-channels"),
    };
    else if (specifier === "../../scripts/plugins/pack-mcp-stdio.mjs") exports = {
      packMcpStdio: mockPluginPack("mcp-stdio"),
    };
    else if (specifier === "../../plugins/team/assemble.mjs") exports = {
      packTeam: mockPluginPack("team"),
    };
    else if (specifier === "../../scripts/plugins/pack-alpine-lake.mjs") exports = {
      async packAlpineLake(options) {
        themePackCalls.push(JSON.parse(JSON.stringify(options)));
        const { packAlpineLake } = await import(new URL(specifier, builderUrl).href);
        return await packAlpineLake(options);
      },
    };
    else if (specifier === "./application-sources.mjs") exports = {
      copyApplicationSources(_, application) {
        fs.cpSync(path.join(fixtureRoot, "resources"), path.join(application, "resources"), { recursive: true });
        const entries = [
          { package_id: "backyard.developer-tools", package_version: "0.1.0" },
          { package_id: "backyard.team", package_version: "@bundled" },
        ];
        write(path.relative(fixtureRoot, path.join(application, "configs/gateway.jsonc")),
          JSON.stringify({ settings: mode === "linux" ? {} : { gateway: { plugins: { workspace_defaults: { entries: [] } } } } }));
        write(path.relative(fixtureRoot, path.join(application, "configs/gateway_inline.jsonc")),
          JSON.stringify({ settings: { gateway: { plugins: { workspace_defaults: { entries } } } } }));
      },
      writeApplicationNodeManifest() {},
    };
    else if (specifier === "../../scripts/build-process-runtime.mjs") exports = {
      buildProcessRuntime({ projectRoot, outputRoot }) {
        assert.equal(projectRoot, fixtureRoot);
        assert.equal(outputRoot, path.join(runtimePackageRoot, "application"));
        const binary = mode === "linux" ? "supervise" : "supervise.exe";
        write(path.relative(fixtureRoot, path.join(outputRoot, "out/native/process-runtime", binary)), "supervisor fixture");
      },
    };
    else if (specifier === "./versions.mjs") exports = { ...await import(new URL(specifier, builderUrl).href), BACKYARD_VERSION: fixtureVersion };
    else if (specifier === "./windows-python-dependencies.mjs") exports = {
      async installWindowsPythonDependencies() {
        const { createHash } = await import("node:crypto");
        const packages = path.relative(fixtureRoot, path.join(runtimePackageRoot, "python/Lib/site-packages"));
        const hash = createHash("sha256").update("worker").digest("base64url");
        write(path.join(packages, "../../Scripts/monty.exe"), "worker");
        write(path.join(packages, "pydantic_monty_client-1.7.0.dist-info/RECORD"), "");
        write(path.join(packages, "pydantic_monty_runtime-1.7.0.dist-info/RECORD"), `../../Scripts/monty.exe,sha256=${hash},6\n`);
      },
    };
    else {
      exports = { ...await import(specifier.startsWith(".") ? new URL(specifier, builderUrl).href : specifier) };
      if (specifier === "node:child_process" || specifier === "cross-spawn") {
        const spawnSync = (command, args, options) => {
          if (args[0] === "pack") {
            packCalls.push({ command, args: [...args], cwd: options.cwd, shell: options.shell ?? false });
            buildEvents.push("npm pack");
            return { error: stopBeforePack };
          }
          buildEvents.push(`${command} ${args.join(" ")}`);
          if (command === nodeExecutable && args[0] === "--print") {
            assert.match(args[1], /process\.report\.getReport\(\)\.header\.glibcVersionRuntime/);
            return { status: 0, stdout: JSON.stringify({ version: "22.17.0", abi: "127", glibc: "2.35" }) };
          }
          if (command === nodeExecutable && args.includes("await import('@backyard/plugin-sdk/runtime');")) {
            assert.equal(options.cwd, path.join(runtimePackageRoot, "application"));
            return { status: 0, stdout: "" };
          }
          if (command === "bun" && args[0] === "scripts/plugins/export-python-requirements.mjs") {
            fs.writeFileSync(args[1], "example==1.0.0\n");
          }
          if (command === "bun" && args[0] === "install" && options.cwd === path.join(runtimePackageRoot, "application")) {
            write(path.relative(fixtureRoot, path.join(options.cwd, "node_modules/playwright/package.json")), '{"version":"1.2.3"}');
          }
          if (command === "bun" && args[0] === "run" && args[1] === "build") {
            const relativeRoot = path.relative(fixtureRoot, options.cwd);
            const marker = `fixture-frontend:${relativeRoot}`;
            const frontendOutput = args[args.indexOf("--outdir") + 1];
            const files = [
              ["index.html", marker], ["out/worker.js", `${marker}:worker`],
              ["extensions/fixture/package.json", JSON.stringify({ name: marker })],
            ];
            for (const [name, content] of files) write(path.relative(fixtureRoot, path.join(frontendOutput, name)), content);
            frontendBuilds.push({ command, args: [...args], cwd: options.cwd, output: frontendOutput, files });
          }
          if (command === nodeExecutable && args[0] !== "--print" && !args.includes("rebuild")) {
            const browserExecutable = path.join(options.env.PLAYWRIGHT_BROWSERS_PATH, "chromium-fixture", "browser.exe");
            if (args.includes("--eval")) return { status: 0, stdout: `${browserExecutable}\n` };
            write(path.relative(fixtureRoot, browserExecutable), "fixture-chromium");
          }
          return { status: 0, stdout: "" };
        };
        if (specifier === "cross-spawn") exports = { default: { sync: spawnSync } };
        else exports.spawnSync = spawnSync;
      }
    }
    return new SyntheticModule(Object.keys(exports), function () {
      for (const [name, value] of Object.entries(exports)) this.setExport(name, value);
    }, { context });
  }
  await module.link(link);
  if (mode === "windows-cross") {
    await assert.rejects(module.evaluate(), (error) => {
      assert.match(error.message, /windows-x64 构建器不支持当前模式: host=linux-x64 cross=true/);
      return true;
    });
    assert.equal(buildStarts, 0, "Linux --cross 必须在构建快照前拒绝");
    assert.deepEqual(downloadCalls, [], "Linux --cross 不得下载归档");
    assert.deepEqual(buildEvents, [], "Linux --cross 不得调用外部构建命令");
    assert.deepEqual(pluginPackCalls, []);
    assert.deepEqual(packCalls, []);
    assert.deepEqual(frontendBuilds, []);
    assert.equal(fs.existsSync(outputRoot), false, "Linux --cross 不得创建staging或发布输出");
    return { mode, rejectedBeforeWrites: true, downloads: 0, buildStarts };
  }
  await assert.rejects(module.evaluate(), (error) => error === stopBeforePack);
  const snapshot = (root, relative = "") => fs.readdirSync(path.join(root, relative), { withFileTypes: true }).flatMap((entry) => {
    const name = path.posix.join(relative, entry.name);
    return entry.isDirectory() ? snapshot(root, name) : [{ path: name, bytes: fs.statSync(path.join(root, name)).size }];
  }).sort((left, right) => left.path < right.path ? -1 : left.path > right.path ? 1 : 0);
  const sourceFiles = snapshot(sourceRoot);
  const isDevelopmentFile = (name) => name.split("/").includes("node_modules") || name.endsWith(".test.mjs") || path.posix.basename(name) === "AGENTS.md";
  const expectedFiles = sourceFiles.filter(({ path: name }) => !isDevelopmentFile(name));
  const stagedFiles = snapshot(launcherPackageRoot);
  assert.equal(frontendBuilds.length, 1, "平台构建必须只生成一份 Web 产物");
  const { output: frontendSource, files: frontendFiles } = frontendBuilds[0];
  const stagedFrontend = path.join(runtimePackageRoot, "web");
  const builtFrontendFiles = frontendFiles.map(([path, content]) => ({ path, bytes: Buffer.byteLength(content) }))
    .sort((left, right) => left.path.localeCompare(right.path));
  const stagedFrontendFiles = snapshot(stagedFrontend);
  const cliArgs = [path.join(launcherPackageRoot, "bin/bkyd.mjs"), "--version"];
  const cli = spawnSync(process.execPath, cliArgs, { cwd: fixtureRoot, timeout: 5000 });
  const summary = {
    mode, sourceFiles, stagedFiles, packCalls, pluginPackCalls, frontendBuilds, builtFrontendFiles, stagedFrontendFiles,
    cli: { command: [process.execPath, ...cliArgs], status: cli.status, signal: cli.signal,
      error: cli.error ? { name: cli.error.name, message: cli.error.message } : null },
  };
  const artifacts = process.argv[3];
  fs.writeFileSync(path.join(artifacts, "stage-observation.json"), `${JSON.stringify(summary, null, 2)}\n`, { flag: "wx" });
  fs.writeFileSync(path.join(artifacts, "launcher-version.stdout.raw"), cli.stdout ?? "", { flag: "wx" });
  fs.writeFileSync(path.join(artifacts, "launcher-version.stderr.raw"), cli.stderr ?? "", { flag: "wx" });
  assert.equal(frontendBuilds[0].cwd, path.join(fixtureRoot, "src/clients/workbench"), "平台发行必须构建唯一 Workbench 入口");
  assert.deepEqual(stagedFrontendFiles, builtFrontendFiles, "发行资源必须完整来自本次实际构建目录");
  assert.equal(fs.existsSync(frontendSource), false, "发行资源移动到运行时后不保留第二份构建目录");
  for (const [name, content] of frontendFiles) {
    assert.equal(fs.readFileSync(path.join(stagedFrontend, name), "utf8"), content, name);
  }
  assert.equal(cli.status, 0, String(cli.stderr));
  assert.equal(String(cli.stdout), `${fixtureVersion}\n`);
  const supervisor = mode === "linux" ? "supervise" : "supervise.exe";
  assert.equal(fs.readFileSync(path.join(runtimePackageRoot, "application/out/native/process-runtime", supervisor), "utf8"),
    "supervisor fixture");
  assert.deepEqual(stagedFiles.map(({ path }) => path), ["LICENSE", ...expectedFiles.map(({ path }) => path)]);
  const license = fs.readFileSync(path.join(fixtureRoot, "LICENSE"));
  assert.deepEqual(fs.readFileSync(path.join(launcherPackageRoot, "LICENSE")), license);
  for (const { path: name } of expectedFiles) {
    if (name !== "package.json") assert.deepEqual(fs.readFileSync(path.join(launcherPackageRoot, name)), fs.readFileSync(path.join(sourceRoot, name)), name);
  }
  const launcherManifest = JSON.parse(fs.readFileSync(path.join(launcherPackageRoot, "package.json"), "utf8"));
  assert.equal(launcherManifest.version, fixtureVersion);
  assert.deepEqual(launcherManifest.dependencies, JSON.parse(fs.readFileSync(path.join(sourceRoot, "package.json"), "utf8")).dependencies);
  assert.equal(launcherManifest.scripts.test, undefined);
  assert.equal(JSON.parse(fs.readFileSync(path.join(sourceRoot, "package.json"), "utf8")).scripts.test, "bun test src");
  assert.deepEqual(launcherManifest.optionalDependencies, {
    "@backyard/runtime-linux-x64": fixtureVersion,
    "@backyard/runtime-windows-x64": fixtureVersion,
  });
  const runtimePackage = path.join(runtimePackageRoot, "package.json");
  assert.equal(fs.existsSync(runtimePackage), false);
  const runtimeManifest = JSON.parse(fs.readFileSync(path.join(runtimePackageRoot, "runtime-manifest.json"), "utf8"));
  const themeManifest = JSON.parse(fs.readFileSync(path.join(themeSource, "plugin.jsonc"), "utf8"));
  const themeArchive = "application/resources/plugins/alpine-lake.zip";
  const themeVersion = runtimeManifest.bundled_plugins.find(item => item.package_id === themeManifest.package_id).package_version;
  assert.equal(themeVersion.split("+bundle.")[0], themeManifest.version);
  assert.match(themeVersion.split("+bundle.")[1], /^[0-9a-f]{32}$/);
  const repeat = path.join(runtimePackageRoot, "theme-repeat.zip");
  const { packAlpineLake } = await import(new URL("../../scripts/plugins/pack-alpine-lake.mjs", builderUrl).href);
  const sameTheme = await packAlpineLake({ projectRoot: fixtureRoot, output: repeat, bundled: true });
  assert.equal(sameTheme.package_version, themeVersion, "同一组装内容不因不同发行目录而换号");
  assert.deepEqual(fs.readFileSync(repeat), fs.readFileSync(path.join(runtimePackageRoot, themeArchive)));
  assert.deepEqual(runtimeManifest.bundled_plugins, [
    { package_id: "backyard.developer-tools", package_version: fixturePluginVersion, archive: "application/resources/plugins/developer-tools.zip" },
    { package_id: "backyard.cua-driver", package_version: fixturePluginVersion, archive: "application/resources/plugins/cua-driver.zip" },
    { package_id: themeManifest.package_id, package_version: themeVersion, archive: themeArchive },
    { package_id: "backyard.team", package_version: fixturePluginVersion, archive: "application/resources/plugins/team.zip" },
  ]);
  const defaults = JSON.parse(fs.readFileSync(path.join(runtimePackageRoot, "application/configs/gateway.jsonc"), "utf8"));
  assert.deepEqual(defaults.settings.gateway.plugins.workspace_defaults.entries, mode === "linux" ? [
    { package_id: "backyard.developer-tools", package_version: "@bundled" },
    { package_id: "backyard.team", package_version: "@bundled" },
  ] : []);
  const stagedConfig = JSON.parse(fs.readFileSync(path.join(runtimePackageRoot, runtimeManifest.config_resources.gateway_inline), "utf8"));
  assert.deepEqual(stagedConfig.settings.gateway.plugins.workspace_defaults.entries, [
    { package_id: "backyard.developer-tools", package_version: fixturePluginVersion },
    { package_id: "backyard.team", package_version: "@bundled" },
  ]);
  assert.deepEqual(themePackCalls, [{ ...pluginPackCalls[0][1], output: path.join(runtimePackageRoot, themeArchive) }]);
  assert.equal(fs.readFileSync(path.join(runtimePackageRoot, themeArchive)).subarray(0, 4).toString('hex'), '504b0304');
  assert.deepEqual(runtimeManifest.node, { source: "bundled", executable: mode === "linux" ? "node/bin/node" : "node/node.exe" });
  assert.equal(fs.readFileSync(nodeExecutable, "utf8"), "fixture-node");
  assert.equal(fs.readFileSync(path.join(runtimePackageRoot, "node/LICENSE"), "utf8"), "fixture-license");
  assert.deepEqual(downloadCalls, mode === "linux" ? ["linux-python", "linux-node"] : ["windows-python", "windows-node"]);
  assert.equal(runtimeManifest.optional_plugins.length, 1);
  assert.equal(runtimeManifest.optional_plugins[0].archive, "application/resources/plugins/gateway-channels.zip");
  assert.match(runtimeManifest.optional_plugins[0].digest, /^sha256:[a-f0-9]{64}$/);
  const expectedPluginOptions = ["developer-tools", "cua-driver", "mcp-stdio", "team", "gateway-channels"].map(name => [name, {
    projectRoot: fixtureRoot, output: path.join(runtimePackageRoot, "application/resources/plugins", `${name}.zip`),
    target: expectedTarget, bundled: true,
    bunExecutable, nodeExecutable, uvExecutable, pythonExecutable,
    pythonArchiveSha256: (mode === "linux" ? PYTHON_RUNTIME : PYTHON_RUNTIME_WINDOWS_X64).sha256,
  }]);
  assert.deepEqual(pluginPackCalls, expectedPluginOptions, "内置插件必须使用同一目标 runtime 与明确工具路径");
  assert(!buildEvents.some(event => event.includes("node-gyp") || event.includes("subst.exe")),
    "应用不再重复构建插件 ZIP 独占的原生依赖");
  const nodeDependencyInstall = buildEvents.findIndex((event) => event.startsWith("bun install --production"));
  assert(nodeDependencyInstall >= 0, "构建入口必须先准备产品 Node 依赖");
  assert(nodeDependencyInstall < buildEvents.indexOf("developer-tools.zip"));
  const runtimeImport = buildEvents.findIndex((event) => event.includes("await import('@backyard/plugin-sdk/runtime');"));
  assert(runtimeImport > nodeDependencyInstall, "必须用目标 Node 校验发行应用的插件管理依赖");
  assert(runtimeImport < buildEvents.indexOf("developer-tools.zip"));
  assert(buildEvents.indexOf("developer-tools.zip") < buildEvents.indexOf("mcp-stdio.zip"));
  assert(buildEvents.indexOf("team.zip") < buildEvents.indexOf("npm pack"));
  for (const [, options] of pluginPackCalls) {
    assert.equal(path.isAbsolute(options.bunExecutable), true);
    assert.equal(path.isAbsolute(options.nodeExecutable), true);
    assert.equal(path.isAbsolute(options.uvExecutable), true);
    assert.equal(path.isAbsolute(options.pythonExecutable), true);
    assert.equal(fs.readFileSync(options.output, "utf8"), `ZIP fixture\n${JSON.stringify(expectedTarget)}\n`);
  }
  assert.equal(packCalls.length, 1);
  assert.equal(packCalls[0].cwd, launcherPackageRoot);
  return { mode, sourceFiles: sourceFiles.length, stagedFiles: stagedFiles.length,
    sourceBytes: sourceFiles.reduce((total, file) => total + file.bytes, 0),
    stagedBytes: stagedFiles.reduce((total, file) => total + file.bytes, 0), launcherVersion: String(cli.stdout).trim() };
}

const stagingObserverPath = path.join(outputRoot, "artifacts", fixtureRunId, "staging-observer.mjs");
mkdirSync(path.dirname(stagingObserverPath), { recursive: true });
writeFileSync(stagingObserverPath, `import { readFileSync } from "node:fs";\n${observeBuilderPackageStaging.toString()}\nconsole.log(JSON.stringify(await observeBuilderPackageStaging(...JSON.parse(readFileSync(process.argv[2], "utf8")))));\n`, { flag: "wx" });

describe("两平台构建入口共用Launcher发布内容", () => {
  for (const mode of ["linux", "windows-cross", "windows-native"]) {
    test(mode === "windows-cross"
      ? "Linux --cross 在创建staging前拒绝"
      : `${mode}排除开发文件，保留产品正文与真实Launcher入口`, () => {
      const directories = createScenarioDirectories(`package-staging-${mode}`);
      const builderUrl = new URL(mode === "linux" ? "./build-posix.mjs" : "./build-windows-x64.mjs", import.meta.url).href;
      const inputPath = path.join(directories.artifacts, "input.json");
      writeFileSync(inputPath, `${JSON.stringify([builderUrl, mode, path.join(projectRoot, "packages/launcher"),
        path.join(projectRoot, "plugins/alpine-lake")])}\n`, { flag: "wx" });
      const args = ["--experimental-vm-modules", stagingObserverPath, inputPath, directories.artifacts];
      const result = spawnSync("node", args, { cwd: directories.workspace, timeout: 10000 });
      writeFileSync(path.join(directories.artifacts, "stdout.raw"), result.stdout ?? "", { flag: "wx" });
      writeFileSync(path.join(directories.artifacts, "stderr.raw"), result.stderr ?? "", { flag: "wx" });
      writeFileSync(path.join(directories.artifacts, "result.json"), `${JSON.stringify({
        command: ["node", ...args], cwd: directories.workspace, timeout_ms: 10000,
        status: result.status, signal: result.signal,
        error: result.error ? { name: result.error.name, message: result.error.message, code: result.error.code ?? null } : null,
      }, null, 2)}\n`, { flag: "wx" });
      if (result.error || result.status !== 0) throw new Error(`包staging ${mode}失败；artifacts=${directories.artifacts}\n${result.stderr ?? ""}`, { cause: result.error });
      const observation = JSON.parse(result.stdout);
      expect(observation.mode).toBe(mode);
      if (mode === "windows-cross") {
        expect(observation).toEqual({ mode, rejectedBeforeWrites: true, downloads: 0, buildStarts: 0 });
      }
    });
  }
});
