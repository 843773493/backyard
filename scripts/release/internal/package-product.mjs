import path from "node:path";
import { parseArgs } from "node:util";
import { spawnSync } from "node:child_process";
import { accessSync, mkdtempSync, readFileSync, realpathSync, rmSync } from "node:fs";
import { createPublicKey } from "node:crypto";
import { assertReleaseSource } from "../source-policy.mjs";
import { COMPONENT_PROTOCOL, componentOrigin, DEFAULT_COMPONENT_ORIGIN } from "../../../packages/launcher/src/configuration/component-manifest.mjs";

export function packageProduct(product, args = process.argv.slice(2)) {
  const { values } = parseArgs({ args, options: {
    help: { type: "boolean", short: "h" },
    platform: { type: "string" },
    "project-root": { type: "string" },
    "output-root": { type: "string" },
    "reuse-components-from": { type: "string" },
    development: { type: "boolean" },
    "windows-channel-url": { type: "string" },
    "windows-channel-name": { type: "string" },
    "windows-channel-public-key": { type: "string" },
  } });
  const supported = product === "runtime"
    ? ["linux-x64", "windows-x64", "macos-arm64", "macos-x64"]
    : ["linux-x64", "linux-arm64", "windows-x64", "macos-x64", "macos-arm64"];
  if (values.help) {
    const description = product === "runtime"
      ? "后台运行时：npm tarball；Windows 还包含便携 ZIP 与后台安装器。构建后执行安装、迁移目录及产品验收。"
      : "桌面客户端：Electron 便携归档；Windows 还包含 Gateway、后端与桌面的完整安装器。Linux/macOS 桌面包连接已有 Gateway。\nWindows 后台产物可另用 bun run verify:runtime:windows --output-root <桌面产物目录>/runtime 验收。";
    console.log(`用法：bun run package:${product} [选项]
${description}

  --platform <目标>     默认本机；支持 ${supported.join(" / ")}
                       仅支持本机构建，不支持交叉构建
  --project-root <目录> 源码 checkout 根目录，默认 BOXTEAM_PROJECT_ROOT 或当前目录
  --output-root <目录>  全部构建与验收产物根；默认 out/packaging/${product === "runtime" ? "<目标>" : "electron"}
  --development        根/实验 checkout 定向验证；产物不能作为正式发布物
${product === "desktop" ? "  --reuse-components-from <目录>    Windows 桌面：复用可信的上次构建 component-release 目录\n" : ""}  --windows-channel-url <目录 URL>   Windows 桌面更新默认使用 GitHub，可显式指定隔离源
  --windows-channel-name <名称>      Windows 桌面更新渠道名称，默认 stable
  --windows-channel-public-key <文件> Windows 桌面更新渠道 Ed25519 公钥
  -h, --help           只显示帮助，不检查 Git 或创建产物

正式构建须在干净且选定提交的 out/worktrees/release 中执行；此命令不发布到 npm。`);
    return;
  }
  const host = `${({ win32: "windows", darwin: "macos" })[process.platform] ?? process.platform}-${process.arch}`;
  const target = values.platform ?? host;
  if (!supported.includes(target)) throw new Error(`不支持的 ${product} 打包目标：${target}；支持 ${supported.join(" / ")}`);
  if (target !== host) throw new Error(`仅支持本机构建：目标=${target} 本机=${host}；不支持交叉构建`);
  const reuse = values["reuse-components-from"];
  if (reuse !== undefined && (!reuse || product !== "desktop" || target !== "windows-x64")) {
    throw new Error("--reuse-components-from 仅用于 Windows 桌面打包，必须指定以前构建的组件目录");
  }
  const projectRoot = path.resolve(values["project-root"] ?? process.env.BOXTEAM_PROJECT_ROOT ?? process.cwd());
  const outputRoot = path.resolve(values["output-root"] ?? path.join(projectRoot, "out/packaging", product === "runtime" ? target : "electron"));
  const source = assertReleaseSource(projectRoot, { development: values.development === true });
  const reuseFrom = reuse ? path.resolve(reuse) : null;
  if (reuseFrom) accessSync(path.join(reuseFrom, "manifest.unsigned.json"));
  let windowsTrust = "";
  const origin = values["windows-channel-url"];
  const channel = values["windows-channel-name"] ?? "stable";
  const keyFile = values["windows-channel-public-key"];
  if (origin !== undefined || values["windows-channel-name"] !== undefined || keyFile !== undefined) {
    if (product !== "desktop" || target !== "windows-x64" || !keyFile || !/^[a-z][a-z0-9-]*$/.test(channel) ||
        (channel !== "stable" && !origin)) {
      throw new Error("Windows 桌面更新需要 Ed25519 公钥，隔离渠道还需要显式 URL");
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
    windowsTrust = JSON.stringify({ protocol: COMPONENT_PROTOCOL, channel, base_url: componentOrigin(origin ?? DEFAULT_COMPONENT_ORIGIN).href,
      public_key: publicKey.export({ type: "spki", format: "pem" }) });
  }
  console.log(`[release-source] ${JSON.stringify(source)}`);
  console.log(`[package:${product}] platform=${target} output=${outputRoot}`);

  function run(script, output, stageArgs = []) {
    const result = spawnSync(process.execPath, [path.join(projectRoot, script), "--output-root", output, ...stageArgs], {
      cwd: projectRoot,
      env: { ...process.env, BOXTEAM_PROJECT_ROOT: projectRoot, BOXTEAM_RELEASE_COMMIT: source.commit,
        BOXTEAM_RELEASE_DATE: source.date,
        BOXTEAM_WINDOWS_UPDATE_TRUST: windowsTrust },
      stdio: "inherit",
    });
    if (result.error) throw result.error;
    if (result.status !== 0 || result.signal) throw new Error(`${script} 失败: exit=${String(result.status)} signal=${String(result.signal)}`);
  }
  if (product === "runtime") {
    const builder = target === "windows-x64" ? target : "posix";
    run(`packaging/runtime/build-${builder}.mjs`, outputRoot);
    if (target === "windows-x64") rmSync(path.join(outputRoot, "stage"), { recursive: true, force: true });
    run(`packaging/runtime/verification/verify-${builder}.mjs`, outputRoot);
    return;
  }
  rmSync(path.join(outputRoot, "release.json"), { force: true });
  // 后台与桌面安装器共用一个短物理路径，避免 NSIS 递归读取超过 MAX_PATH。
  const stage = target === "windows-x64"
    ? mkdtempSync(path.join(path.parse(realpathSync.native(projectRoot)).root, "bt-"))
    : null;
  const stageArgs = stage ? ["--standalone-stage", stage] : [];
  try {
    if (stage) {
      const runtimeOutput = path.join(outputRoot, "runtime");
      run("packaging/runtime/build-windows-x64.mjs", runtimeOutput, stageArgs);
      rmSync(path.join(runtimeOutput, "stage"), { recursive: true, force: true });
    }
    run("packaging/electron/build.mjs", outputRoot);
    run("packaging/electron/package.mjs", outputRoot, [
      ...stageArgs, ...(reuseFrom ? ["--reuse-components-from", reuseFrom] : []),
    ]);
  } finally {
    if (stage) rmSync(stage, { recursive: true, force: true });
  }
}
