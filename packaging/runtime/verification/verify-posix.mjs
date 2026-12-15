import { parseArgs } from "node:util";
import {
  createReadStream,
  existsSync,
  mkdirSync,
  readFileSync,
  readdirSync,
  renameSync,
  mkdtempSync,
  statSync,
  writeFileSync,
} from "node:fs";
import { generateKeyPairSync } from "node:crypto";
import { createServer } from "node:http";
import { createServer as createPortProbe } from "node:net";
import path from "node:path";
import { spawn, spawnSync } from "node:child_process";
import { once } from "node:events";

import { BOXTEAM_VERSION } from "../versions.mjs";
import { publishComponentRelease } from "../component-release.mjs";
import { packComponentNpmPackage, stageComponentNpmPackage } from "../component-npm.mjs";
import { generationLocation } from "../../../packages/launcher/src/configuration/component-installation.mjs";
import { waitForInstalledGateway } from "./verification-readiness.mjs";
import { verifyBrowserResource } from "./browser-product.mjs";
import { verifyFileTransferProduct } from "./file-transfer-product.mjs";
import { verifyInstalledProcessRuntime } from "./process-runtime.mjs";

const projectRoot = path.resolve(
  process.env.BOXTEAM_PROJECT_ROOT ?? process.cwd(),
);
const { values } = parseArgs({ args: process.argv.slice(2), options: { "output-root": { type: "string" } } });
const target = `${process.platform === "darwin" ? "macos" : process.platform}-${process.arch}`;
const outputRoot = path.resolve(values["output-root"] ?? path.join(projectRoot, "out", "packaging", target));
const tarballRoot = path.join(outputRoot, "tarballs");
mkdirSync(path.join(outputRoot, "verification"), { recursive: true });
const verificationRoot = mkdtempSync(path.join(outputRoot, "verification", "runtime-"));
const installRoot = path.join(verificationRoot, "installed");
const relocatedRoot = path.join(verificationRoot, "relocated");
const boxteamHome = path.join(verificationRoot, "home");
const emptyPath = path.join(verificationRoot, "empty-path");
const gatewayPort = 8014;
const gatewayUrl = `http://127.0.0.1:${gatewayPort}`;
const headers = {};

function run(command, args, options = {}) {
  const result = spawnSync(command, args, {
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

function requiredTarball(prefix) {
  const result = readdirSync(tarballRoot)
    .filter((name) => name.startsWith(prefix) && name.endsWith(".tgz"))
    .map((name) => path.join(tarballRoot, name));
  if (result.length !== 1) {
    throw new Error(`期望一个 ${prefix} tarball，实际: ${result.join(", ")}`);
  }
  return result[0];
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

async function stopLauncher(child) {
  // 被信号终止时exitCode仍为null，必须同时查看signalCode。
  if (child.exitCode !== null || child.signalCode !== null) return;
  child.kill("SIGTERM");
  let timer;
  let exitedGracefully;
  try {
    exitedGracefully = await Promise.race([
      once(child, "exit").then(() => true),
      new Promise((resolve) => {
        timer = setTimeout(() => resolve(false), 45_000);
      }),
    ]);
  } finally {
    clearTimeout(timer);
  }
  if (exitedGracefully || child.exitCode !== null || child.signalCode !== null) return;
  if (process.platform === "win32") {
    child.kill("SIGKILL");
    return;
  }
  try {
    process.kill(-child.pid, "SIGKILL");
  } catch (error) {
    if (error?.code !== "ESRCH") throw error;
  }
}

async function verifyRunningProduct(child, readLauncherOutput, pluginArchive, expectedToken) {
  const rootResponse = await fetch(`${gatewayUrl}/`);
  if (!rootResponse.ok || !(await rootResponse.text()).includes('id="workbench"')) {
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
  if (localToken !== expectedToken) {
    throw new Error("安装验收访问的 Gateway 不属于本次隔离 Home");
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
    url: "data:text/html,<title>BoxTeam packaged browser</title>",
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
    headers: { "X-BoxTeam-Workspace-Id": workspace.workspace_id },
  });
  if (restored.data?.metadata?.page_id !== browser.page_id) {
    throw new Error(`Backend 重启后 Browser 页面身份改变: ${JSON.stringify(restored.data)}`);
  }

  const shutdownOffset = readLauncherOutput().length;
  child.kill("SIGINT");
  let exitResult;
  let timer;
  try {
    exitResult = await Promise.race([
      once(child, "exit"),
      new Promise((_, reject) => {
        timer = setTimeout(
          () => reject(new Error("Launcher 关闭超时")),
          45_000,
        );
      }),
    ]);
  } finally {
    clearTimeout(timer);
  }
  const [exitCode, signal] = exitResult;
  if (exitCode !== 0 || signal !== null) {
    throw new Error(
      `Launcher 关闭结果异常: exit=${String(exitCode)} signal=${String(signal)}`,
    );
  }
  const launcherOutput = readLauncherOutput().slice(shutdownOffset);
  if (/Traceback|KeyboardInterrupt|CancelledError/.test(launcherOutput)) {
    throw new Error(`Launcher Ctrl+C 输出包含异常堆栈:\n${launcherOutput}`);
  }
}

async function main() {
  const mainTarball = requiredTarball(`boxteam-${BOXTEAM_VERSION}`);
  mkdirSync(installRoot, { recursive: true });
  mkdirSync(emptyPath, { recursive: true });
  const origin = path.join(verificationRoot, "origin");
  const { privateKey } = generateKeyPairSync("ed25519");
  const signed = await publishComponentRelease({ source: path.join(outputRoot, "component-release"),
    destination: origin, privateKey: privateKey.export({ type: "pkcs8", format: "pem" }) });
  const downloads = [];
  const server = createServer((request, response) => {
    const relative = request.url?.slice(1);
    const file = relative && /^[a-z\d][a-z\d/.-]+$/.test(relative) && !relative.split("/").includes("..")
      ? path.join(origin, relative) : null;
    if (request.method !== "GET" || !file || !existsSync(file) || !statSync(file).isFile()) {
      response.writeHead(404).end();
      return;
    }
    const bytes = statSync(file).size;
    response.writeHead(200, { "Content-Length": bytes });
    response.once("finish", () => downloads.push({ object: relative, bytes }));
    const stream = createReadStream(file);
    stream.on("error", (error) => response.destroy(error));
    response.once("close", () => stream.destroy());
    stream.pipe(response);
  });
  server.listen(0, "127.0.0.1");
  await once(server, "listening");
  try {
  const baseUrl = `http://127.0.0.1:${server.address().port}/`;
  const platformPack = await stageComponentNpmPackage({ projectRoot, directory: path.join(verificationRoot, "npm-stage"), signed, baseUrl });
  const runtimeTarball = await packComponentNpmPackage(platformPack, path.join(verificationRoot, "tarballs"));
  run(
    "npm",
    [
      "install",
      "--no-audit",
      "--no-fund",
      "--ignore-scripts",
      "--prefix",
      installRoot,
      mainTarball,
      runtimeTarball,
    ],
  );
  renameSync(installRoot, relocatedRoot);

  const launcherEntry = path.join(
    relocatedRoot,
    "node_modules",
    "boxteam",
    "bin",
    "boxteam.mjs",
  );
  if (!existsSync(launcherEntry)) {
    throw new Error(`relocation 后缺少 Launcher: ${launcherEntry}`);
  }
  const nodeExecutable = Bun.which("node");
  if (!nodeExecutable) throw new Error("原生 npm 验证需要 Node 22.17 或以上");
  // 安装版本固定使用 8014；需要在独立网络中验收，不能连接用户现有实例。
  const portProbe = createPortProbe().listen(gatewayPort, "127.0.0.1");
  try {
    await once(portProbe, "listening");
  } catch (error) {
    throw new Error(`安装验收不能占用 ${gatewayUrl}；请使用独立网络执行`, { cause: error });
  }
  await new Promise((resolve, reject) => portProbe.close((error) => error ? reject(error) : resolve()));
  const environment = {
    ...process.env,
    BOXTEAM_HOME: boxteamHome,
    PATH: emptyPath,
  };
  const doctor = run(nodeExecutable, [launcherEntry, "doctor", "--json"], {
    cwd: relocatedRoot,
    env: environment,
    capture: true,
  });
  const doctorPayload = JSON.parse(doctor);
  if (doctorPayload.npm?.selected !== BOXTEAM_VERSION || doctorPayload.npm.prepared !== null) {
    throw new Error(`doctor 未显示准确的未准备状态: ${doctor}`);
  }
  const installedRuntimeRoot = generationLocation(boxteamHome, {
    target, version: BOXTEAM_VERSION, manifest_sha256: signed.digest,
  });

  const child = spawn(nodeExecutable, [launcherEntry, "--no-open"], {
    cwd: relocatedRoot,
    env: environment,
    stdio: ["ignore", "pipe", "pipe"],
    // 隔离验证进程组，避免测试清理信号被外层命令执行器解释为自身退出。
    detached: process.platform !== "win32",
  });
  let launcherOutput = "";
  for (const stream of [child.stdout, child.stderr]) {
    stream?.on("data", (chunk) => {
      const text = String(chunk);
      launcherOutput += text;
      process.stdout.write(text);
    });
  }
  try {
    await waitForInstalledGateway({
      // --ignore-scripts 将组件准备延后到首次启动，预算包含本地传输、落盘与服务启动。
      child, url: `${gatewayUrl}/api/gateway/health`, headers, timeoutMs: 300_000,
    });
    const expectedToken = readFileSync(path.join(boxteamHome, "state", "gateway", "credentials", "local-token"), "utf8").trim();
    await verifyRunningProduct(child, () => launcherOutput, path.join(
      installedRuntimeRoot, "application/resources/plugins/developer-tools.zip",
    ), expectedToken);
  } finally {
    await stopLauncher(child);
  }

  for (const name of [
    "gateway.jsonc",
    "gateway_local.jsonc",
    "gateway_schema.jsonc",
    "workspace.jsonc",
    "workspace_local.jsonc",
    "workspace_schema.jsonc",
  ]) {
    const configPath = path.join(boxteamHome, "config", name);
    if (!existsSync(configPath)) {
      throw new Error(`首次启动未生成配置资源: ${configPath}`);
    }
  }
  const manifestPath = path.join(installedRuntimeRoot, "runtime-manifest.json");
  const manifest = JSON.parse(
    readFileSync(
      manifestPath,
      "utf8",
    ),
  );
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
  process.stdout.write(`relocation 验证通过: ${relocatedRoot}\n`);
  } finally {
    server.close();
    server.closeAllConnections();
    writeFileSync(path.join(verificationRoot, "downloads.json"), JSON.stringify(downloads, null, 2) + "\n");
  }
}

await main();
