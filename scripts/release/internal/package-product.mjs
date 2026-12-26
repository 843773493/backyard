import path from "node:path";
import { parseArgs } from "node:util";
import { spawnSync } from "node:child_process";
import { accessSync, existsSync, mkdtempSync, readFileSync, realpathSync, rmSync } from "node:fs";
import { createPublicKey } from "node:crypto";
import { assertReleaseSource } from "../source-policy.mjs";
import { requireAgentCapabilities } from "../agent-capabilities.mjs";
import { openPackageCache, rememberPackageComponents } from "./package-cache.mjs";
import { COMPONENT_PROTOCOL } from "../../../packages/launcher/src/configuration/component-manifest.mjs";
import { productEdition } from "../../../packages/launcher/src/configuration/product-edition.mjs";

export async function packageProduct(product, args = process.argv.slice(2)) {
  const started = performance.now();
  const { values } = parseArgs({ args, options: {
    help: { type: "boolean", short: "h" },
    platform: { type: "string" },
    "project-root": { type: "string" },
    "output-root": { type: "string" },
    "agent-capability-evidence": { type: "string" },
    "reuse-components-from": { type: "string" },
    "windows-artifacts": { type: "string" },
    "with-standalone-runtime-packages": { type: "boolean" },
    "skip-runtime-installer": { type: "boolean" },
    development: { type: "boolean" },
    insiders: { type: "boolean" },
    "windows-channel-name": { type: "string" },
    "windows-channel-public-key": { type: "string" },
  } });
  const supported = product === "runtime"
    ? ["linux-x64", "windows-x64", "macos-arm64", "macos-x64"]
    : ["linux-x64", "linux-arm64", "windows-x64", "macos-x64", "macos-arm64"];
  if (values.help) {
    const description = product === "runtime"
      ? "后台运行时：npm 包；Windows 还生成后台便携 ZIP 和独立安装器。正式构建随后验收安装与迁移。"
      : "桌面客户端：Windows 正式构建生成含后台的完整 EXE 和在线更新组件。Linux/macOS 生成连接已有 Gateway 的桌面归档。";
    const desktopOptions = product === "desktop" ? `  --windows-artifacts <模式>  Windows 桌面产物
    release     完整离线 EXE 和在线更新组件（正式构建默认）
    installer   仅完整离线 EXE（--development 默认）
    components  仅在线更新组件和待签名清单
    portable    连接已有 Gateway 的 Electron .tar.gz
  --with-standalone-runtime-packages  Windows / Linux x64 额外交付独立后台产物
  --windows-channel-name <名称>       Windows 桌面更新渠道，默认与发行类别一致
  --windows-channel-public-key <文件> Windows 桌面更新渠道 Ed25519 公钥
` : "";
    const installerHelp = product === "desktop" ? "（同时指定 --with-standalone-runtime-packages）" : "";
    console.log(`用法：bun run package:${product} [选项]
${description}

  --platform <目标>     默认本机；支持 ${supported.join(" / ")}
                       仅支持本机构建，不支持交叉构建
  --project-root <目录> 源码 checkout 根目录，默认 BACKYARD_PROJECT_ROOT 或当前目录
  --output-root <目录>  全部构建与验收产物根；默认 out/packaging/${product === "runtime" ? "<目标>" : "electron"}
  --agent-capability-evidence <文件>  正式发行的 Agent 能力审核证据
  --development        根/实验 checkout 试装；制品及摘要就绪后返回
  --insiders           构建 Backyard Insiders；使用独立安装身份与 npm 包
${desktopOptions}  --skip-runtime-installer  Windows 跳过独立后台 EXE，保留 npm 包与后台 ZIP${installerHelp}
  --reuse-components-from <目录>    手动选择同目标的可信 component-release
                       正式构建默认复用当前输出或上次成功的组件，跨输出目录生效
  -h, --help           只显示帮助，不检查 Git 或创建产物

正式构建须在干净且选定提交的 out/worktrees/release 中执行；此命令不发布到 npm。`);
    return;
  }
  const host = `${({ win32: "windows", darwin: "macos" })[process.platform] ?? process.platform}-${process.arch}`;
  const target = values.platform ?? host;
  if (!supported.includes(target)) throw new Error(`不支持的 ${product} 打包目标：${target}；支持 ${supported.join(" / ")}`);
  if (target !== host) throw new Error(`仅支持本机构建：目标=${target} 本机=${host}；不支持交叉构建`);
  const windowsDesktop = product === "desktop" && target === "windows-x64";
  const development = values.development === true;
  const windowsArtifacts = values["windows-artifacts"] ?? (development && windowsDesktop ? "installer" : undefined);
  if (windowsArtifacts !== undefined && (!windowsDesktop || !["release", "installer", "components", "portable"].includes(windowsArtifacts))) {
    throw new Error("--windows-artifacts 仅用于 Windows 桌面打包，支持 release、installer、components、portable");
  }
  const withStandaloneRuntimePackages = values["with-standalone-runtime-packages"] === true;
  if (withStandaloneRuntimePackages && (product !== "desktop" || !["windows-x64", "linux-x64"].includes(target) ||
      windowsArtifacts === "portable")) {
    throw new Error("--with-standalone-runtime-packages 仅用于 Windows x64 一体桌面打包与 Linux x64 桌面打包");
  }
  if (values["skip-runtime-installer"] && (target !== "windows-x64" || !(product === "runtime" || withStandaloneRuntimePackages))) {
    throw new Error("--skip-runtime-installer 需要构建 Windows x64 独立后台产物");
  }
  const reuse = values["reuse-components-from"];
  if (reuse !== undefined && (!reuse || (product !== "runtime" && !windowsDesktop && !withStandaloneRuntimePackages) ||
      windowsArtifacts === "portable")) {
    throw new Error("--reuse-components-from 必须指定以前构建的同一目标组件目录");
  }
  const projectRoot = path.resolve(values["project-root"] ?? process.env.BACKYARD_PROJECT_ROOT ?? process.cwd());
  const edition = productEdition(values.insiders ? "insiders" : "stable");
  const defaultOutput = product === "runtime" ? target : "electron";
  const outputRoot = path.resolve(values["output-root"] ?? path.join(projectRoot, "out/packaging",
    edition.id === "insiders" ? `${defaultOutput}-insiders` : defaultOutput));
  const source = assertReleaseSource(projectRoot, { development });
  const reuseFrom = reuse ? path.resolve(reuse) : null;
  if (reuseFrom) accessSync(path.join(reuseFrom, "manifest.unsigned.json"));
  let windowsTrust = "";
  const channel = values["windows-channel-name"] ?? edition.id;
  const keyFile = values["windows-channel-public-key"];
  const insidersWindows = edition.id === "insiders" && product === "desktop" && target === "windows-x64";
  if (insidersWindows && (channel !== "insiders" || !keyFile)) {
    throw new Error("Windows Insiders 桌面需要 insiders 渠道和公钥");
  }
  if (edition.id === "stable" && channel === "insiders") throw new Error("insiders 渠道只能用于 --insiders 构建");
  if (values["windows-channel-name"] !== undefined || keyFile !== undefined) {
    if (product !== "desktop" || target !== "windows-x64" || !keyFile || !/^[a-z][a-z0-9-]*$/.test(channel)) {
      throw new Error("Windows 桌面更新需要有效的渠道名称及 Ed25519 公钥");
    }
    const keyBytes = readFileSync(path.resolve(keyFile));
    const pem = /^-----BEGIN PUBLIC KEY-----\r?\n([A-Za-z0-9+/=\r\n]+)\r?\n-----END PUBLIC KEY-----$/.exec(keyBytes.toString("ascii").trim());
    // createPublicKey 的默认 PEM 解析也接受私钥并导出公钥；此入口只接受 SPKI。
    let publicKey;
    try {
      publicKey = createPublicKey({
        key: pem ? Buffer.from(pem[1], "base64") : keyBytes, format: "der", type: "spki",
      });
    } catch (error) {
      throw new Error("Windows 更新渠道需要 Ed25519 SPKI 公钥", { cause: error });
    }
    if (publicKey.asymmetricKeyType !== "ed25519") throw new Error("Windows 更新渠道需要 Ed25519 SPKI 公钥");
    windowsTrust = JSON.stringify({ protocol: COMPONENT_PROTOCOL, channel,
      ...(insidersWindows && { edition: edition.id }),
      public_key: publicKey.export({ type: "spki", format: "pem" }) });
  }
  console.log(`[release-source] ${JSON.stringify(source)}`);
  console.log(`[package:${product}] platform=${target} output=${outputRoot}`);

  function run(script, output, stageArgs = []) {
    const started = performance.now();
    const result = spawnSync(process.execPath, [path.join(projectRoot, script), "--output-root", output, ...stageArgs], {
      cwd: projectRoot,
      env: { ...process.env, BACKYARD_PROJECT_ROOT: projectRoot, BACKYARD_RELEASE_COMMIT: source.commit,
        BACKYARD_RELEASE_DATE: source.date,
        BACKYARD_WINDOWS_UPDATE_TRUST: windowsTrust, BACKYARD_PACKAGE_EDITION: edition.id },
      stdio: "inherit",
    });
    console.log(`[package:stage] ${script} ms=${Math.round(performance.now() - started)} exit=${result.status}`);
    if (result.error) throw result.error;
    if (result.status !== 0 || result.signal) throw new Error(`${script} 失败: exit=${String(result.status)} signal=${String(result.signal)}`);
  }
  function reportReady(result) {
    console.log(`[package:ready] ${JSON.stringify({ ms: Math.round(performance.now() - started), result, development })}`);
  }
  const buildsRuntime = product === "runtime" || withStandaloneRuntimePackages;
  const buildsWindowsDesktop = windowsDesktop && windowsArtifacts !== "portable";
  const runtimeTarget = target === "windows-x64" ? "windows-npm-x64" : target;
  const evidence = values["agent-capability-evidence"];
  if (!development) {
    if (buildsWindowsDesktop) requireAgentCapabilities(projectRoot, source.commit, target, evidence);
    if (buildsRuntime) requireAgentCapabilities(projectRoot, source.commit, runtimeTarget, evidence);
  }
  const cache = !development && (buildsRuntime || buildsWindowsDesktop)
    ? await openPackageCache(projectRoot, edition.id, target) : null;
  let installStagingDir = null;
  const runtimeInstallerArgs = values["skip-runtime-installer"] ? ["--skip-runtime-installer"] : [];
  try {
    // Windows 从短暂存路径直接构建，供 NSIS 与桌面组装消费，避免再复制展开后的运行时。
    if (target === "windows-x64" && windowsArtifacts !== "portable") {
      installStagingDir = mkdtempSync(path.join(path.parse(realpathSync.native(projectRoot)).root, "bkyd-"));
    }
    const installStagingArgs = installStagingDir ? ["--install-staging-dir", installStagingDir] : [];
    const runtimeOutput = product === "runtime" ? outputRoot : path.join(outputRoot, "runtime");
    const runtimeComponents = path.join(runtimeOutput, "component-release");
    const runtimeReceipt = path.join(runtimeOutput, "build-result.json");
    const siblingRuntime = windowsDesktop && reuseFrom
      ? path.join(path.dirname(reuseFrom), "runtime", "component-release") : null;
    const previousSibling = siblingRuntime && existsSync(path.join(siblingRuntime, "manifest.unsigned.json"))
      ? siblingRuntime : null;
    const localRuntime = existsSync(path.join(runtimeComponents, "manifest.unsigned.json"));
    const runtimeReuse = (windowsDesktop ? previousSibling : reuseFrom) ?? (localRuntime ? null : cache?.runtime.components);
    const runtimeReuseArgs = runtimeReuse ? ["--reuse-components-from", runtimeReuse] : [];
    if (product === "runtime") {
      const builder = target === "windows-x64" ? target : "posix";
      run(`packaging/runtime/build-${builder}.mjs`, outputRoot, [...installStagingArgs, ...runtimeReuseArgs, ...runtimeInstallerArgs]);
      if (!development) requireAgentCapabilities(projectRoot, source.commit, runtimeTarget, evidence, runtimeComponents);
      rmSync(path.join(outputRoot, "stage"), { recursive: true, force: true });
      if (installStagingDir) rmSync(installStagingDir, { recursive: true, force: true });
      reportReady(path.join(outputRoot, "build-result.json"));
      if (!development) run(`packaging/runtime/verification/verify-${builder}.mjs`, outputRoot);
      if (cache) await rememberPackageComponents(cache.runtime, runtimeComponents, runtimeTarget, runtimeReceipt);
      return;
    }
    rmSync(path.join(outputRoot, "release.json"), { force: true });
    const renderers = ["--desktop-renderer", path.join(outputRoot, "app", "renderer")];
    let desktopReuseArgs = [];
    let desktopComponents;
    if (installStagingDir) {
      const componentStore = path.join(outputRoot, "component-release");
      const offlineCache = path.join(outputRoot, "component-cache");
      const offlineHasInputs = existsSync(path.join(offlineCache, "manifest.unsigned.json"));
      const onlineHasInputs = existsSync(path.join(componentStore, "manifest.unsigned.json"));
      const desktopCache = offlineHasInputs && (windowsArtifacts === "installer" || !onlineHasInputs)
        ? offlineCache : componentStore;
      desktopComponents = windowsArtifacts === "installer" ? offlineCache : componentStore;
      const desktopReuse = reuseFrom ?? (!offlineHasInputs && !onlineHasInputs ? cache?.desktop.components : null);
      if (desktopReuse) desktopReuseArgs = ["--reuse-components-from", desktopReuse];
      run("packaging/runtime/build-windows-x64.mjs", runtimeOutput,
        [...installStagingArgs, ...renderers, ...(withStandaloneRuntimePackages ? [...runtimeInstallerArgs, ...runtimeReuseArgs] :
          ["--prepare-install-payload", "--desktop-component-cache", desktopCache, ...desktopReuseArgs])]);
      rmSync(path.join(runtimeOutput, "stage"), { recursive: true, force: true });
    } else if (withStandaloneRuntimePackages) {
      run("packaging/runtime/build-posix.mjs", runtimeOutput,
        [...renderers, ...runtimeReuseArgs]);
      rmSync(path.join(runtimeOutput, "stage"), { recursive: true, force: true });
    }
    run("packaging/electron/build-app.mjs", outputRoot,
      installStagingDir || withStandaloneRuntimePackages ? ["--prepared-renderer"] : []);
    run("packaging/electron/assemble-distribution.mjs", outputRoot, [
      ...installStagingArgs, ...(development ? ["--development"] : []), ...(windowsArtifacts ? ["--windows-artifacts", windowsArtifacts] : []),
      ...desktopReuseArgs,
    ]);
    if (!development) {
      if (desktopComponents) requireAgentCapabilities(projectRoot, source.commit, target, evidence, desktopComponents);
      if (buildsRuntime) requireAgentCapabilities(projectRoot, source.commit, runtimeTarget, evidence, runtimeComponents);
    }
    reportReady(path.join(outputRoot, "release.json"));
    if (!development && !installStagingDir && withStandaloneRuntimePackages) {
      run("packaging/runtime/verification/verify-posix.mjs", runtimeOutput);
    }
    if (cache && desktopComponents) await rememberPackageComponents(cache.desktop, desktopComponents, target);
    if (cache && buildsRuntime) await rememberPackageComponents(cache.runtime, runtimeComponents, runtimeTarget, runtimeReceipt);
  } finally {
    try {
      if (installStagingDir) rmSync(installStagingDir, { recursive: true, force: true });
    } finally {
      await cache?.close();
    }
  }
}
