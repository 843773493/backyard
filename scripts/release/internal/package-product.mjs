import path from "node:path";
import { parseArgs } from "node:util";
import { spawnSync } from "node:child_process";
import { readFileSync, rmSync } from "node:fs";
import { createPublicKey } from "node:crypto";
import { assertReleaseSource } from "../source-policy.mjs";
import { COMPONENT_PROTOCOL, componentOrigin } from "../../../packages/launcher/src/configuration/component-manifest.mjs";

export function packageProduct(product, args = process.argv.slice(2)) {
  const { values } = parseArgs({ args, options: {
    help: { type: "boolean", short: "h" },
    platform: { type: "string" },
    "project-root": { type: "string" },
    "output-root": { type: "string" },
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
  --windows-channel-url <目录 URL>   Windows 桌面更新渠道来源（需要同时提供以下两项）
  --windows-channel-name <名称>      Windows 桌面更新渠道名称
  --windows-channel-public-key <文件> Windows 桌面更新渠道 Ed25519 公钥
  -h, --help           只显示帮助，不检查 Git 或创建产物

正式构建须在干净且选定提交的 out/worktrees/release 中执行；此命令不发布到 npm。`);
    return;
  }
  const host = `${({ win32: "windows", darwin: "macos" })[process.platform] ?? process.platform}-${process.arch}`;
  const target = values.platform ?? host;
  if (!supported.includes(target)) throw new Error(`不支持的 ${product} 打包目标：${target}；支持 ${supported.join(" / ")}`);
  if (target !== host) throw new Error(`仅支持本机构建：目标=${target} 本机=${host}；不支持交叉构建`);
  const projectRoot = path.resolve(values["project-root"] ?? process.env.BOXTEAM_PROJECT_ROOT ?? process.cwd());
  const outputRoot = path.resolve(values["output-root"] ?? path.join(projectRoot, "out/packaging", product === "runtime" ? target : "electron"));
  const source = assertReleaseSource(projectRoot, { development: values.development === true });
  let windowsTrust = "";
  const origin = values["windows-channel-url"];
  const channel = values["windows-channel-name"];
  const keyFile = values["windows-channel-public-key"];
  if (origin || channel || keyFile) {
    if (product !== "desktop" || target !== "windows-x64" || !origin || !keyFile ||
        !/^[a-z][a-z0-9-]*$/.test(channel ?? "")) {
      throw new Error("Windows 桌面更新渠道必须同时指定 URL、名称及 Ed25519 公钥");
    }
    const publicKey = createPublicKey(readFileSync(path.resolve(keyFile)));
    if (publicKey.asymmetricKeyType !== "ed25519") throw new Error("Windows 更新渠道公钥必须为 Ed25519");
    windowsTrust = JSON.stringify({ protocol: COMPONENT_PROTOCOL, channel, base_url: componentOrigin(origin).href,
      public_key: publicKey.export({ type: "spki", format: "pem" }) });
  }
  console.log(`[release-source] ${JSON.stringify(source)}`);
  console.log(`[package:${product}] platform=${target} output=${outputRoot}`);

  function run(script, output) {
    const result = spawnSync(process.execPath, [path.join(projectRoot, script), "--output-root", output], {
      cwd: projectRoot,
      env: { ...process.env, BOXTEAM_PROJECT_ROOT: projectRoot, BOXTEAM_RELEASE_COMMIT: source.commit,
        BOXTEAM_RELEASE_DATE: source.date,
        BOXTEAM_WINDOWS_UPDATE_TRUST: windowsTrust },
      stdio: "inherit",
    });
    if (result.error) throw result.error;
    if (result.status !== 0 || result.signal) throw new Error(`${script} 失败: exit=${String(result.status)} signal=${String(result.signal)}`);
  }
  if (product === "desktop") rmSync(path.join(outputRoot, "release.json"), { force: true });
  if (product === "runtime" || target === "windows-x64") {
    const runtimeOutput = product === "runtime" ? outputRoot : path.join(outputRoot, "runtime");
    const builder = target === "windows-x64" ? target : "posix";
    run(`packaging/runtime/build-${builder}.mjs`, runtimeOutput);
    // 后续阶段只消费最终归档，及时回收 Windows 打包中间目录。
    if (target === "windows-x64") rmSync(path.join(runtimeOutput, "stage"), { recursive: true, force: true });
    if (product === "runtime") run(`packaging/runtime/verification/verify-${builder}.mjs`, runtimeOutput);
  }
  if (product === "desktop") {
    run("packaging/electron/build.mjs", outputRoot);
    run("packaging/electron/package.mjs", outputRoot);
  }
}
