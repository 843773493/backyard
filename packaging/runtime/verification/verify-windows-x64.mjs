import { parseArgs } from "node:util";
import {
  existsSync,
  mkdirSync,
  readFileSync,
  readdirSync,
  renameSync,
  rmSync,
} from "node:fs";
import path from "node:path";
import { spawn } from "node:child_process";
import { once } from "node:events";
import crossSpawn from "cross-spawn";
import { extractZipArchive } from "../../archives/zip.mjs";

import { generationLocation } from "../../../packages/launcher/src/configuration/component-installation.mjs";
import { BACKYARD_VERSION } from "../versions.mjs";
import { productEdition } from "../../../packages/launcher/src/configuration/product-edition.mjs";
import { npmRuntimePackage } from "../../../packages/launcher/src/configuration/npm-component-packages.mjs";
import { waitForInstalledGateway } from "./verification-readiness.mjs";
import { verifyBrowserResource } from "./browser-product.mjs";
import { verifyDebugProduct } from "./debug-product.mjs";
import { verifyFileTransferProduct } from "./file-transfer-product.mjs";
import { verifyInstalledProcessRuntime } from "./process-runtime.mjs";

const projectRoot = path.resolve(
  process.env.BACKYARD_PROJECT_ROOT ?? process.cwd(),
);
const { values } = parseArgs({ args: process.argv.slice(2), options: { "output-root": { type: "string" } } });
const outputRoot = path.resolve(values["output-root"] ?? path.join(projectRoot, "out", "packaging", "windows-x64"));
const tarballRoot = path.join(outputRoot, "tarballs");
const build = JSON.parse(readFileSync(path.join(outputRoot, "build-result.json"), "utf8"));
const edition = productEdition(build.edition);
const verificationRoot = path.join(outputRoot, "verification");
const installRoot = path.join(verificationRoot, "installed");
const relocatedRoot = path.join(verificationRoot, "relocated");
const standaloneExtractRoot = path.join(verificationRoot, "standalone");
const backyardHome = path.join(verificationRoot, "home");
const standaloneBackyardHome = path.join(verificationRoot, "standalone-home");
const emptyPath = path.join(verificationRoot, "empty-path");
const gatewayUrl = `http://127.0.0.1:${edition.gatewayPort}`;
// TODO: Windows 打包 Python 首次导入依赖较慢，验证等待窗口需覆盖 Launcher 的冷启动上限。
const gatewayReadyTimeoutMs = 180_000;
const headers = {};

function run(command, args, options = {}) {
  const result = crossSpawn.sync(command, args, {
    cwd: options.cwd ?? projectRoot,
    env: options.env ?? process.env,
    encoding: "utf8",
    stdio: options.capture ? "pipe" : "inherit",
    timeout: options.timeout,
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

function requiredStandaloneArchive() {
  const result = readdirSync(path.join(outputRoot, "standalone"))
    .filter((name) => name.startsWith(`${edition.artifactName}-runtime-windows-x64-`) && name.endsWith(".zip"))
    .map((name) => path.join(outputRoot, "standalone", name));
  if (result.length !== 1) {
    throw new Error(`期望一个 Windows 便携版 ZIP，实际: ${result.join(", ")}`);
  }
  return result[0];
}

async function waitForGatewayStopped({
  url = `${gatewayUrl}/api/gateway/health`,
  headers: requestHeaders = headers,
  timeoutMs = 30_000,
} = {}) {
  const deadline = performance.now() + timeoutMs;
  const retryableCodes = new Set([
    "ECONNRESET",
    "ECONNREFUSED",
    "ETIMEDOUT",
    "UND_ERR_SOCKET",
    "UND_ERR_CONNECT_TIMEOUT",
  ]);
  const hasErrorCode = (error, expectedCode) => {
    for (let current = error; current; current = current.cause) {
      if (current.code === expectedCode) return true;
    }
    return false;
  };
  const hasRetryableError = (error) => {
    for (const code of retryableCodes) {
      if (hasErrorCode(error, code)) return true;
    }
    return false;
  };
  let lastCause;
  while (performance.now() < deadline) {
    const remainingMs = deadline - performance.now();
    if (remainingMs <= 0) break;

    const controller = new AbortController();
    let timer;
    const requestDeadline = new Promise((_, reject) => {
      timer = setTimeout(() => {
        controller.abort(
          new DOMException("Gateway 健康请求超过停止观察期限", "AbortError"),
        );
        reject(controller.signal.reason);
      }, Math.ceil(remainingMs));
    });

    let phase = "fetch";
    try {
      const response = await Promise.race([
        fetch(url, {
          headers: requestHeaders,
          signal: controller.signal,
        }),
        requestDeadline,
      ]);
      phase = "body";
      // 停止观察只读状态码；取消正文会关闭本次健康连接。
      await Promise.race([response.body?.cancel(), requestDeadline]);
      lastCause = new Error(`Gateway 健康接口仍可访问 (HTTP ${response.status})`);
    } catch (error) {
      if (controller.signal.aborted) {
        lastCause = controller.signal.reason;
      } else if (phase === "fetch" &&
        (hasErrorCode(error, "ECONNREFUSED") || hasErrorCode(error, "ConnectionRefused"))) {
        if (performance.now() < deadline) return;
        lastCause = error;
      } else if (hasRetryableError(error)) {
        lastCause = error;
      } else {
        throw error;
      }
    } finally {
      clearTimeout(timer);
      controller.abort();
    }

    const retryDelayMs = Math.min(250, deadline - performance.now());
    if (retryDelayMs > 0) {
      await new Promise((resolve) => setTimeout(resolve, retryDelayMs));
    }
  }

  const cause = lastCause ?? new Error("观察期限结束前未取得 Gateway 健康响应");
  throw new Error(
    `Windows Launcher 结束后 Gateway 停止观察超时: ${cause.message}`,
    { cause },
  );
}

async function requestJson(pathname, options = {}) {
  const response = await fetch(`${gatewayUrl}${pathname}`, {
    ...options,
    headers: {
      ...headers,
      "Content-Type": "application/json",
      ...(options.headers ?? {}),
    },
  });
  const text = await response.text();
  if (!response.ok) {
    throw new Error(
      `${pathname} 返回 ${response.status}: ${text.slice(0, 500)}`,
    );
  }
  return JSON.parse(text);
}

async function stopLauncher(child, { nodeExecutable, launcherEntry, cwd, env }) {
  // 被信号终止时exitCode仍为null，必须同时查看signalCode。
  if (child.exitCode !== null || child.signalCode !== null) return;
  // 由发行 Node 执行原认证停机链，避免验证器重复管理 Windows 进程树。
  run(nodeExecutable, [launcherEntry, "stop"], { cwd, env, timeout: 180_000 });
  if (child.exitCode !== null || child.signalCode !== null) return;
  let timer;
  try {
    await Promise.race([
      once(child, "exit"),
      new Promise((_, reject) => {
        timer = setTimeout(() => reject(new Error("stop 命令完成后原 Launcher 仍未退出")), 5_000);
      }),
    ]);
  } finally {
    clearTimeout(timer);
  }
}

async function verifyRunningProduct({ pluginArchive, nodeExecutable }) {
  const rootResponse = await fetch(`${gatewayUrl}/`);
  if (
    !rootResponse.ok ||
    !(await rootResponse.text()).includes('id="workbench"')
  ) {
    throw new Error("安装版 Gateway 未提供打包 Web UI");
  }
  const credentialResponse = await fetch(
    `${gatewayUrl}/api/gateway/auth/local-credential`,
    { headers: { "Sec-Fetch-Site": "same-origin" } },
  );
  if (!credentialResponse.ok) {
    throw new Error(
      `安装版 Gateway 本地凭据不可用: ${credentialResponse.status}`,
    );
  }
  const credentialPayload = await credentialResponse.json();
  const localToken = credentialPayload.data?.token;
  if (typeof localToken !== "string" || !localToken) {
    throw new Error("安装版 Gateway 本地凭据响应非法");
  }
  headers["X-Local-Token"] = localToken;

  const workspacePayload = await requestJson("/api/gateway/workspaces");
  const workspace = workspacePayload.data?.items?.find((item) => item.managed);
  if (!workspace) {
    throw new Error("安装版 Gateway 未创建默认托管工作区");
  }
  await verifyFileTransferProduct(requestJson, { gatewayId: workspace.gateway_id, workspaceId: workspace.workspace_id });

  const browser = await verifyBrowserResource(requestJson, {
    gatewayId: workspace.gateway_id, workspaceId: workspace.workspace_id,
    packagePath: pluginArchive,
    url: "data:text/html,<title>Backyard packaged browser</title>",
  });

  await verifyDebugProduct(requestJson, {
    gatewayId: workspace.gateway_id,
    workspaceId: workspace.workspace_id,
    packageVersion: browser.packageVersion,
    nodeExecutable,
  });

  const restartPayload = await requestJson(
    `/api/gateway/workspaces/${encodeURIComponent(
      workspace.workspace_id,
    )}/runtime/restart-safe`,
    { method: "POST" },
  );
  if (restartPayload.data?.status !== "restarted") {
    throw new Error(`安全重启后端失败: ${JSON.stringify(restartPayload)}`);
  }
  const restored = await requestJson(`/api/v1/resources/${encodeURIComponent(browser.resource_id)}`, {
    headers: { "X-Backyard-Workspace-Id": workspace.workspace_id },
  });
  if (restored.data?.metadata?.page_id !== browser.page_id) {
    throw new Error(`Backend 重启后 Browser 页面身份改变: ${JSON.stringify(restored.data)}`);
  }
}

async function verifyInstalledProduct(child, readLauncherOutput, options) {
  const failures = [];
  try {
    await waitForInstalledGateway({
      child, url: `${gatewayUrl}/api/gateway/health`, headers, timeoutMs: gatewayReadyTimeoutMs,
    });
    await verifyRunningProduct(options);
  } catch (error) {
    failures.push(error);
  }
  try {
    await stopLauncher(child, options);
    if (child.exitCode !== 0 || child.signalCode !== null) {
      throw new Error(`Launcher 关闭结果异常: exit=${String(child.exitCode)} signal=${String(child.signalCode)}`);
    }
    await waitForGatewayStopped();
    const launcherOutput = readLauncherOutput();
    if (/Traceback|KeyboardInterrupt|CancelledError/.test(launcherOutput)) {
      throw new Error(`Launcher 关闭输出包含异常堆栈:\n${launcherOutput}`);
    }
  } catch (error) {
    failures.push(error);
  }
  if (failures.length === 1) throw failures[0];
  if (failures.length > 1) {
    throw new AggregateError(failures, "Windows 安装验收及 Launcher 清理均失败");
  }
}

async function main() {
  if (process.platform !== "win32" || process.arch !== "x64") {
    throw new Error(
      `windows-x64 验证器不支持当前平台: ${process.platform}-${process.arch}`,
    );
  }
  // 安装验收只连接本机 Gateway，保留系统代理用于安装依赖。
  process.env.NO_PROXY = [process.env.NO_PROXY ?? process.env.no_proxy, "127.0.0.1", "localhost"]
    .filter(Boolean).join(",");
  const mainTarball = path.join(tarballRoot, build.install_tarballs.launcher.filename);
  const runtimeTarball = path.join(tarballRoot, build.install_tarballs.runtime.filename);
  const standaloneArchivePath = requiredStandaloneArchive();

  rmSync(verificationRoot, { recursive: true, force: true });
  mkdirSync(installRoot, { recursive: true });
  mkdirSync(emptyPath, { recursive: true });
  run(
    "npm",
    [
      "install",
      "--no-audit",
      "--no-fund",
      "--prefix",
      installRoot,
      "--ignore-scripts",
      mainTarball,
      runtimeTarball,
      ...build.npm_components.map(component => path.join(tarballRoot, component.filename)),
    ],
  );
  renameSync(installRoot, relocatedRoot);

  const launcherEntry = path.join(
    relocatedRoot,
    "node_modules",
    edition.npmPackage,
    "bin",
    "bkyd.mjs",
  );
  if (!existsSync(launcherEntry)) {
    throw new Error(`relocation 后缺少 Launcher: ${launcherEntry}`);
  }
  const descriptor = JSON.parse(readFileSync(path.join(relocatedRoot, "node_modules",
    npmRuntimePackage("windows-x64", edition.id), "component-release.json"), "utf8"));
  const installedRuntimeRoot = generationLocation(backyardHome, descriptor);
  // npm 入口由执行安装的 Node 运行；服务资源使用目标签名代。
  const nodeExecutable = run("node", ["-p", "process.execPath"], { capture: true });
  const environment = {
    ...process.env,
    BACKYARD_HOME: backyardHome,
    // 清空 PATH，证明启动只依赖发行物内的 Node、Python 和 Chromium。
    PATH: emptyPath,
  };
  const doctor = run(nodeExecutable, [launcherEntry, "doctor", "--json"], {
    cwd: relocatedRoot,
    env: environment,
    capture: true,
  });
  const doctorPayload = JSON.parse(doctor);
  if (doctorPayload.npm?.selected !== BACKYARD_VERSION || doctorPayload.npm.prepared !== null) {
    throw new Error(`doctor 未使用 npm runtime: ${doctor}`);
  }

  const child = spawn(nodeExecutable, [launcherEntry, "--no-open"], {
    cwd: relocatedRoot,
    env: environment,
    stdio: ["ignore", "pipe", "pipe"],
  });
  let launcherOutput = "";
  for (const stream of [child.stdout, child.stderr]) {
    stream?.on("data", (chunk) => {
      const text = String(chunk);
      launcherOutput += text;
      process.stdout.write(text);
    });
  }
  await verifyInstalledProduct(child, () => launcherOutput, {
    pluginArchive: path.join(installedRuntimeRoot, "application/resources/plugins/developer-tools.zip"),
    nodeExecutable,
    launcherEntry,
    cwd: relocatedRoot,
    env: environment,
  });

  for (const name of [
    "gateway.jsonc",
    "gateway_local.jsonc",
    "gateway_schema.jsonc",
    "workspace.jsonc",
    "workspace_local.jsonc",
    "workspace_schema.jsonc",
  ]) {
    const configPath = path.join(backyardHome, "config", name);
    if (!existsSync(configPath)) {
      throw new Error(`首次启动未生成配置资源: ${configPath}`);
    }
  }
  const manifestPath = path.join(installedRuntimeRoot, "runtime-manifest.json");
  const manifest = JSON.parse(readFileSync(manifestPath, "utf8"));
  for (const resource of [
    manifest.python_executable,
    ...Object.values(manifest.config_resources),
    manifest.skill_resources,
  ]) {
    if (path.isAbsolute(resource)) {
      throw new Error(`runtime manifest 不得记录构建机绝对路径: ${resource}`);
    }
  }
  if (!existsSync(path.resolve(installedRuntimeRoot, manifest.skill_resources))) {
    throw new Error(
      `安装包缺少共享 Skill 资源: ${manifest.skill_resources}`,
    );
  }
  verifyInstalledProcessRuntime(manifestPath, environment);
  process.stdout.write(`Windows relocation 验证通过: ${relocatedRoot}\n`);

  mkdirSync(standaloneExtractRoot, { recursive: true });
  await extractZipArchive(standaloneArchivePath, { dir: standaloneExtractRoot });
  const [standaloneDirectory] = readdirSync(standaloneExtractRoot, {
    withFileTypes: true,
  }).filter((entry) => entry.isDirectory());
  if (!standaloneDirectory) {
    throw new Error(`便携版 ZIP 缺少顶层目录: ${standaloneArchivePath}`);
  }
  const standalonePackageRoot = path.join(
    standaloneExtractRoot,
    standaloneDirectory.name,
  );
  const standaloneLauncher = path.join(standalonePackageRoot, "Backyard.exe");
  const standaloneDoctorLauncher = path.join(
    standalonePackageRoot,
    "BackyardDoctor.exe",
  );
  const standaloneNode = path.join(
    standalonePackageRoot,
    "runtime",
    "node",
    "node.exe",
  );
  if (
    !existsSync(standaloneLauncher) ||
    !existsSync(standaloneDoctorLauncher) ||
    !existsSync(standaloneNode)
  ) {
    throw new Error(
      `便携版缺少启动文件: launcher=${standaloneLauncher} doctor=${standaloneDoctorLauncher} node=${standaloneNode}`,
    );
  }
  const standaloneEnvironment = {
    ...process.env,
    BACKYARD_HOME: standaloneBackyardHome,
    // 清空 PATH，证明便携版使用自己携带的 Node、Python 和 Chromium。
    PATH: emptyPath,
  };
  verifyInstalledProcessRuntime(path.join(standalonePackageRoot, "runtime/runtime-manifest.json"), standaloneEnvironment);
  const standaloneDoctor = run(
    standaloneDoctorLauncher,
    ["--json"],
    {
      cwd: standalonePackageRoot,
      env: standaloneEnvironment,
      capture: true,
    },
  );
  const standaloneDoctorPayload = JSON.parse(standaloneDoctor);
  if (standaloneDoctorPayload.distribution !== "standalone") {
    throw new Error(`便携版 doctor 未使用 standalone runtime: ${standaloneDoctor}`);
  }
  if (
    standaloneDoctorPayload.node?.source !== "bundled" ||
    standaloneDoctorPayload.node?.executable !== standaloneNode ||
    standaloneDoctorPayload.node?.exists !== true
  ) {
    throw new Error(`便携版未使用携带的 Node: ${standaloneDoctor}`);
  }

  const standaloneChild = spawn(
    standaloneLauncher,
    ["--no-open"],
    {
      cwd: standalonePackageRoot,
      env: standaloneEnvironment,
      stdio: ["ignore", "pipe", "pipe"],
    },
  );
  let standaloneOutput = "";
  for (const stream of [standaloneChild.stdout, standaloneChild.stderr]) {
    stream?.on("data", (chunk) => {
      const text = String(chunk);
      standaloneOutput += text;
      process.stdout.write(text);
    });
  }
  await verifyInstalledProduct(
    standaloneChild,
    () => standaloneOutput,
    { pluginArchive: path.join(
      standalonePackageRoot, "runtime/application/resources/plugins/developer-tools.zip",
    ), nodeExecutable: standaloneNode,
      launcherEntry: path.join(standalonePackageRoot, "launcher/bin/bkyd.mjs"),
      cwd: standalonePackageRoot,
      env: { ...standaloneEnvironment,
        BACKYARD_RUNTIME_MANIFEST: path.join(standalonePackageRoot, "runtime/runtime-manifest.json") },
    },
  );
  for (const name of [
    "gateway.jsonc",
    "gateway_local.jsonc",
    "gateway_schema.jsonc",
    "workspace.jsonc",
    "workspace_local.jsonc",
    "workspace_schema.jsonc",
  ]) {
    const configPath = path.join(standaloneBackyardHome, "config", name);
    if (!existsSync(configPath)) {
      throw new Error(`便携版首次启动未生成配置资源: ${configPath}`);
    }
  }
  process.stdout.write(`Windows 便携版验证通过: ${standalonePackageRoot}\n`);
  rmSync(verificationRoot, { recursive: true, force: true });
}

await main();
