// Integration：生产 hook/IndexedDB/HTTP 文件路由；Gateway 认证与身份入口为受控替身。
import { createServer, request as proxyRequest } from "node:http";
import { createServer as createTcpServer } from "node:net";
import { spawn } from "node:child_process";
import { createWriteStream } from "node:fs";
import { mkdir, readFile, rm, writeFile } from "node:fs/promises";
import { createHash } from "node:crypto";
import path from "node:path";
import { chromium } from "playwright";

import { configureChromiumTemporaryDirectory } from "./chromium-temporary-directory.mjs";
import { TestRunContext } from "../../../../harness/js/run-context.mjs";
import { countFileIntentReads, observeRealtime } from "../../../../support/workbench/realtime.mjs";

const root = process.cwd();
const mode = process.argv[2] ?? "full";
if (!["backend", "proxy", "smoke", "cleanup", "full"].includes(mode)) throw new Error(`未知测试阶段: ${mode}`);
const scope = await TestRunContext.fromTestFile("tests/integration/clients/web/workspace_files/workspace_file_operations.mjs").prepare();
const output = scope.outputRoot;
const artifacts = scope.artifactsDir;
const bundle = path.join(artifacts, "bundle");
const runtime = scope.runtimeDir;
const browserTemporary = path.join(runtime, "browser-temporary");
const downloads = path.join(artifacts, "downloads");
await mkdir(bundle, { recursive: true });
const reserve = createTcpServer();
await new Promise((resolve, reject) => { reserve.once("error", reject); reserve.listen(0, "127.0.0.1", resolve); });
const backendPort = reserve.address().port;
await new Promise((resolve) => reserve.close(resolve));
const backendUrl = `http://127.0.0.1:${backendPort}`;
const modulePath = (relative) => JSON.stringify(path.join(root, "src/clients/web/src", relative));
const entry = path.join(bundle, "harness.tsx");
if (!["backend", "proxy"].includes(mode)) {
await writeFile(entry, `
import React, { useEffect, useRef } from "react";
import { createRoot } from "react-dom/client";
import { useWorkspaceFileOperations } from ${modulePath("components/workspace/fileTree/useWorkspaceFileOperations.ts")};
import { useWorkspaceFileTreeDirectories } from ${modulePath("components/workspace/fileTree/useWorkspaceFileTreeDirectories.ts")};
import * as storage from ${modulePath("state/workspaceFiles/intentStore.ts")};
import * as api from ${modulePath("api.ts")};
import { sendWorkspaceUpload } from ${modulePath("api/workspaceFileTransfers.ts")};
import { gatewayWorkspaceKey } from ${modulePath("api/workspaceIdentity.ts")};
import { useWorkspaceFileWatch } from ${modulePath("hooks/workspace/useWorkspaceFileWatch.ts")};
import { WORKSPACE_FILE_CHANGES_EVENT } from ${modulePath("state/workspaceFileTreeEvents.ts")};
import { setLocaleResources } from ${JSON.stringify(path.join(root, "src/clients/shared/core/i18n/index.ts"))};
import chinese from ${JSON.stringify(path.join(root, "src/clients/shared/core/i18n/messages/zh-cn.json"))};
setLocaleResources("zh-cn", chinese);
const fixtures = await (await fetch("/control/info")).json();
window.owners = Object.fromEntries(Object.entries(fixtures).map(([label, fixture]) =>
  [label, { gatewayId: fixture.gateway_id, workspaceId: fixture.workspace_id }]));
window.workspaceSelection = (label) => gatewayWorkspaceKey(window.owners[label]);
window.storage = storage;
window.api = api;
window.resumeUpload = sendWorkspaceUpload;
window.statuses = [];
window.errors = [];
window.committed = [];
const watchPaths = [];
const ignoreOverflow = () => {};
const reportStatus = (message) => window.statuses.push(message);
function Harness({ label }) {
  const route = window.workspaceSelection(label);
  const expanded = useRef(new Set());
  const shortcuts = useRef(new Set());
  const active = useRef(null);
  const directories = useWorkspaceFileTreeDirectories({ port: Number(location.port), workspaceId: route,
    expandedPathsRef: expanded, shortcutTreePathsRef: shortcuts, activeFilePathRef: active,
    onStatusChange: (message) => window.statuses.push(message) });
  const operations = useWorkspaceFileOperations({ port: Number(location.port), workspaceId: route,
    reconcileDirectories: directories.reconcileDirectories, acceptSnapshots: directories.acceptSnapshots,
    directoryVersion: directories.directoryVersion, onStatusChange: (message) => window.statuses.push(message),
    onError: (message) => window.errors.push(message),
    onCommitted: (parent) => { expanded.current.add(parent); window.committed.push({ route: label, parent }); } });
  useWorkspaceFileWatch({ active: true, port: Number(location.port), workspaceId: route,
    paths: watchPaths, onOverflow: ignoreOverflow, onStatusChange: reportStatus });
  useEffect(() => {
    const onFilesChanged = ({ detail }) => {
      if (detail.workspaceId !== route) return;
      directories.acceptSnapshots(detail.snapshots);
      void directories.reconcileDirectories(detail.directories);
    };
    window.addEventListener(WORKSPACE_FILE_CHANGES_EVENT, onFilesChanged);
    return () => window.removeEventListener(WORKSPACE_FILE_CHANGES_EVENT, onFilesChanged);
  }, [route, directories.acceptSnapshots, directories.reconcileDirectories]);
  useEffect(() => {
    let cancelled = false;
    void api.getWorkspaceFiles(Number(location.port), "", route).then((result) => {
      if (cancelled) return;
      window.fileRoot = result.directory_key.root;
      window.filePath = (relative) => window.fileRoot + (relative ? "/" + relative : "");
      expanded.current = new Set([window.filePath("target"), window.filePath("other")]);
      void directories.loadDirectory(window.filePath("target"));
      void directories.loadDirectory(window.filePath("other"));
    }).catch((error) => window.errors.push(String(error)));
    return () => { cancelled = true; };
  }, [route]);
  window.driver = { ...operations, ...directories, route: label };
  return <pre>{JSON.stringify({ route, directories: directories.directories, pending: operations.pendingCreations })}</pre>;
}
const renderer = createRoot(document.getElementById("root"));
window.mount = (label) => renderer.render(<Harness key={label} label={label}/>);
window.mount(new URL(location.href).searchParams.get("route") || "gw-files-a");
`, "utf8");
const built = await Bun.build({ entrypoints: [entry], target: "browser", outdir: bundle, naming: "harness.js",
  plugins: [{ name: "client-react", setup(build) {
    build.onResolve({ filter: /^react(?:-dom)?(?:\/.*)?$/ }, (args) => ({
      path: Bun.resolveSync(args.path, path.join(root, "src/clients/web")),
    }));
  } }],
});
if (!built.success) throw new AggregateError(built.logs, "文件操作生产模块 harness 打包失败");
}
const backendLogPath = path.join(artifacts, `backend-${mode}.log`);
const backendLog = createWriteStream(backendLogPath);
const backendStarted = performance.now();
// 与正式 process helper 一致：复用现有项目 .venv，生命周期 owner 直接持有 Python。
const python = path.join(root, ".venv", process.platform === "win32" ? "Scripts/python.exe" : "bin/python");
const backend = spawn(python, ["-u",
  "-m", "tests.integration.clients.web.workspace_files.workspace_file_operations_backend",
  "--port", String(backendPort), "--output-root", output, "--runtime-root", runtime], {
    cwd: root, env: {
      ...process.env,
      BACKYARD_HOME: path.join(runtime, "backyard-home"),
      PYTHONPATH: [root, process.env.PYTHONPATH].filter(Boolean).join(path.delimiter),
    }, stdio: ["ignore", "pipe", "pipe"],
  });
backend.stdout.pipe(backendLog, { end: false });
backend.stderr.pipe(backendLog, { end: false });
const backendExit = new Promise((resolve, reject) => {
  backend.once("error", reject);
  backend.once("exit", (code, signal) => resolve({ code, signal }));
});

const upstreamRequests = new Set();
const proxyResponses = new Set();
const proxyErrors = [];
const sockets = new Set();
const server = createServer(async (request, response) => {
  try {
    const url = new URL(request.url || "/", "http://127.0.0.1");
    if (url.pathname === "/") {
      response.writeHead(200, { "Content-Type": "text/html; charset=utf-8" });
      response.end('<!doctype html><html lang="zh-CN"><title>文件操作 Integration harness</title><div id="root"></div>'
        + (mode === "proxy" ? "" : '<script type="module" src="/harness.js"></script>') + '</html>');
    } else if (url.pathname === "/harness.js") {
      response.writeHead(200, { "Content-Type": "text/javascript" });
      response.end(await readFile(path.join(bundle, "harness.js")));
    } else {
      let incoming;
      let cancelled = false;
      const fail = (error) => {
        if (cancelled) return;
        proxyErrors.push(error);
        if (response.destroyed || response.writableEnded) return;
        if (response.headersSent) response.destroy(error);
        else { response.writeHead(502); response.end(String(error)); }
      };
      const upstream = proxyRequest(new URL(request.url, backendUrl), {
        method: request.method, agent: false,
        headers: { ...request.headers, host: new URL(backendUrl).host,
          "x-backyard-navigation-actor": "local", "x-backyard-gateway-id": "gateway_01900000000070008000000000000001" },
      }, (received) => {
        incoming = received;
        proxyResponses.add(incoming);
        incoming.once("close", () => proxyResponses.delete(incoming));
        incoming.once("error", fail);
        if (cancelled) { incoming.destroy(); return; }
        response.writeHead(incoming.statusCode, incoming.headers);
        incoming.pipe(response);
      });
      upstreamRequests.add(upstream);
      upstream.once("close", () => upstreamRequests.delete(upstream));
      upstream.once("error", fail);
      // 显式持有原 request/IncomingMessage；客户端取消直接销毁二者。
      const disconnect = () => {
        cancelled = true;
        upstream.destroy();
        incoming?.destroy();
      };
      response.once("close", disconnect);
      request.once("aborted", disconnect);
      request.pipe(upstream);
    }
  } catch (error) {
    proxyErrors.push(error);
    if (response.destroyed || response.writableEnded) return;
    if (response.headersSent) response.destroy(error);
    else { response.writeHead(500); response.end(String(error)); }
  }
});
server.on("connection", (socket) => {
  sockets.add(socket);
  socket.once("close", () => sockets.delete(socket));
});
let browser;
let context;
let releaseChromiumTemporaryDirectory;
let failure;
const evidence = {};
function assert(condition, message) { if (!condition) throw new Error(message); }
async function launchBrowser() {
  await mkdir(downloads, { recursive: true });
  releaseChromiumTemporaryDirectory = await configureChromiumTemporaryDirectory(browserTemporary);
  return await chromium.launch({
    executablePath: process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH || undefined,
    headless: true, downloadsPath: downloads, env: { ...process.env },
  });
}
async function openContext() {
  const value = await browser.newContext();
  await value.addInitScript(countFileIntentReads);
  // HTTP 装具使用受控代理。实时订阅直接连接测试后端的生产 WS 路由。
  await value.addInitScript(({ websocketOrigin }) => {
    const NativeWebSocket = window.WebSocket;
    window.WebSocket = class extends NativeWebSocket {
      constructor(url, protocols) {
        const endpoint = new URL(url, location.href);
        if (endpoint.pathname === "/api/gateway/realtime") url = websocketOrigin + endpoint.pathname;
        super(url, protocols);
      }
    };
  }, { websocketOrigin: backendUrl.replace("http:", "ws:") });
  await value.tracing.start({ screenshots: true, snapshots: true, sources: true });
  return value;
}
async function control(url, method = "GET") {
  const response = await fetch(backendUrl + url, { method });
  assert(response.ok, `控制请求失败 ${url}: ${await response.clone().text()}`);
  return await response.json();
}
async function loadPage(page, base) {
  await page.goto(base, { waitUntil: "load" });
  await page.waitForFunction(() => window.filePath && window.driver?.directoryVersion(window.filePath("target")) && window.filePath && window.driver?.directoryVersion(window.filePath("other")));
}
function lists(inspection, route, directory) {
  return inspection.requests.filter((value) => value.route === route && value.path === "/api/v1/workspace/files"
    && (new URLSearchParams(value.query).get("path") || "") === evidence.backend.owners[route].uri + (directory ? "/" + directory : "")).length;
}
async function fileIdle(pages) {
  const observations = pages.map(page => {
    const requests = [], subscriptions = [];
    const record = request => {
      const { pathname } = new URL(request.url());
      if (pathname.startsWith("/api/v1/workspace/files")) requests.push([request.method(), pathname]);
    };
    page.on("request", record);
    const monitor = observeRealtime(page, { subscribe(request) {
      const { pathname } = new URL(request.url);
      if (pathname.startsWith("/api/v1/workspace/files")) subscriptions.push(pathname);
    } });
    return { page, requests, subscriptions, stop: () => { page.off("request", record); monitor.dispose(); } };
  });
  try {
    const counts = () => Promise.all(pages.map(page => page.evaluate(() => window.fileIntentReads)));
    const first = await counts();
    const started = performance.now();
    await new Promise(resolve => setTimeout(resolve, 61_000));
    const last = await counts();
    return { durationMs: performance.now() - started, pages: observations.map(({ requests, subscriptions }, index) => ({
      requests, subscriptions, intentReads: last[index] - first[index],
    })) };
  } finally {
    for (const observation of observations) observation.stop();
  }
}
try {
  let ready = false;
  const deadline = performance.now() + 60_000;
  while (performance.now() < deadline) {
    try { const response = await fetch(backendUrl + "/control/info", { signal: AbortSignal.timeout(2_000) }); if (response.ok) { ready = true; break; } }
    catch (error) {
      if (backend.exitCode !== null) throw new Error(`真实文件 owner 启动退出 ${JSON.stringify(await backendExit)}: ${await readFile(backendLogPath, "utf8")}`, { cause: error });
    }
    await new Promise((resolve) => setTimeout(resolve, 100));
  }
  assert(ready, `真实文件 HTTP owner 未在60秒内就绪: ${await readFile(backendLogPath, "utf8")}`);
  const owners = await control("/control/info");
  evidence.backend = { ready_ms: performance.now() - backendStarted, owners };
  for (const route of Object.keys(owners)) {
    const response = await fetch(backendUrl + "/api/v1/workspace/files?path=target&scope=workspace", {
      headers: { "X-Backyard-Workspace-Id": owners[route].workspace_id,
        "X-Backyard-Target-Gateway-Id": owners[route].gateway_id },
    });
    const body = await response.json();
    assert(response.ok && body.request_id === response.headers.get("X-Request-ID")
      && body.data.directory_key.workspace_id === owners[route].workspace_id
      && body.data.directory_revision > 0, `真实文件列表入口失败: ${route} ${JSON.stringify(body)}`);
  }
  console.log(`真实文件owner就绪 ${Math.round(evidence.backend.ready_ms)}ms，两个固定工作区生产列表入口通过`);
  if (mode === "proxy") {
    await new Promise((resolve, reject) => { server.once("error", reject); server.listen(0, "127.0.0.1", resolve); });
    browser = await launchBrowser();
    context = await openContext();
    const page = await context.newPage();
    await page.goto(`http://127.0.0.1:${server.address().port}/`);
    const status = await page.evaluate(async (owner) => {
      const controller = new AbortController();
      const response = await fetch("/api/v1/workspace/files/events", {
        method: "POST", headers: { "X-Backyard-Workspace-Id": owner.workspace_id,
          "X-Backyard-Target-Gateway-Id": owner.gateway_id, "Content-Type": "application/json" },
        body: JSON.stringify({ paths: [] }), signal: controller.signal,
      });
      // 真正消费首个 keepalive，确保 Chromium 已持有流，再取消同一 response。
      const reader = response.body.getReader();
      const first = await reader.read();
      if (first.done) throw new Error("生产 SSE 未发送首个 keepalive");
      controller.abort();
      reader.releaseLock();
      return response.status;
    }, owners["gw-files-a"]);
    assert(status === 200, "代理SSE必须真实发出200头");
    await page.close();
    const deadline = performance.now() + 5_000;
    while ((upstreamRequests.size || proxyResponses.size) && performance.now() < deadline) await new Promise((resolve) => setTimeout(resolve, 50));
    assert(upstreamRequests.size === 0 && proxyResponses.size === 0, "headers后取消必须回收原upstream");
    assert(proxyErrors.length === 0, "SSE取消不得变成代理异常");
  }
  if (!["backend", "proxy"].includes(mode)) {
  await new Promise((resolve, reject) => { server.once("error", reject); server.listen(0, "127.0.0.1", resolve); });
  const base = `http://127.0.0.1:${server.address().port}/`;
  browser = await launchBrowser();
  context = await openContext();
  const page = await context.newPage();
  const pageErrors = [];
  page.on("pageerror", (error) => pageErrors.push(error.message));
  await loadPage(page, base);
  // 先各做一个真实入口样本；smoke 阶段不注入网络故障或重复完整组合。
  const samples = [
    { name: "smoke-file.txt", command: { kind: "create", name: "smoke-file.txt", entryKind: "file" } },
    { name: "smoke-directory", command: { kind: "create", name: "smoke-directory", entryKind: "directory" } },
    { name: "source-copy.txt", command: { kind: "copy", sourceScope: "workspace", sourcePath: "source-copy.txt" } },
    { name: "source-paste.txt", command: { kind: "paste", sourcePaths: [path.join(owners["gw-files-a"].root_path, "source-paste.txt")] } },
    { name: "smoke-upload.bin", command: { kind: "upload" } },
  ];
  const sampleStart = await control("/control/gw-files-a/inspect");
  let directoryReadsBeforeUpload;
  for (const sample of samples) {
    if (sample.command.kind === "upload") {
      directoryReadsBeforeUpload = lists(await control("/control/gw-files-a/inspect"), "gw-files-a", "target");
    }
    const hasSource = ["copy", "paste"].includes(sample.command.kind);
    if (hasSource) await control("/control/gw-files-a/gate/pause", "POST");
    await page.evaluate(async ({ name, command }) => {
      if (command.kind === "upload") command.entries = [{ file: new Blob(["真实上传样本"]), name, relativePath: name }];
      await window.driver.submit(window.filePath("target"), command);
    }, sample);
    if (hasSource) {
      const stored = await page.evaluate(async () =>
        (await (await window.storage.openWorkspaceFileIntentStore()).loadForWorkspace(window.owners["gw-files-a"]))[0]);
      const sources = stored.command.kind === "copy" ? [stored.command.sourcePath] : stored.command.sourcePaths;
      assert(sources.every((value) => value.startsWith("backyard://")), "复制来源必须在真实IndexedDB中持久化为URI");
      assert(!JSON.stringify(stored).includes(owners["gw-files-a"].root_path), "原生输入不得落入浏览器持久intent");
      await control("/control/gw-files-a/gate/release", "POST");
    }
    await page.waitForFunction((name) => window.driver.directoriesRef.current[window.filePath("target")]?.items.some((item) => item.name === name), sample.name);
  }
  const sampleEnd = await control("/control/gw-files-a/inspect");
  assert(sampleEnd.operations.length === 5 && sampleEnd.operations.every((value) => value.state === "committed"), "五类入口必须真实提交");
  assert(directoryReadsBeforeUpload === lists(sampleStart, "gw-files-a", "target"), "通过原回执取得快照的操作不得重拉父目录");
  assert(lists(sampleEnd, "gw-files-a", "target") <= directoryReadsBeforeUpload + 1,
    "异步发布的上传最多按受影响目录补读一次");
  evidence.samples = sampleEnd;
  console.log("五类生产入口单样本通过：创建、复制和粘贴复用原回执，上传只核对受影响目录");
  if (mode === "full") {
  await control("/control/gw-files-a/gate/pause", "POST");
  let confirmedChunk = false;
  await page.route("**/api/v1/workspace/files/transfers/*/parts/0/chunk", async (route) => {
    const response = await route.fetch();
    assert(response.ok(), "真实分片入口未确认字节");
    confirmedChunk = true;
    await route.abort("failed");
  });
  const originalUploadError = await page.evaluate(async () => {
    const bytes = Uint8Array.from({ length: 65536 }, (_, index) => index % 251);
    try {
      await window.driver.submit(window.filePath("target"), { kind: "upload", entries: [
        { file: new Blob([bytes]), name: "上传.bin", relativePath: "上传.bin" },
      ] });
    } catch (error) {
      return String(error);
    }
    return null;
  });
  assert(confirmedChunk && originalUploadError, "分片确认响应丢失应保留服务端任务并显示发送失败");
  const beforeReload = await control("/control/gw-files-a/inspect");
  const originalUpload = beforeReload.operations.at(-1);
  assert(originalUpload.state === "paused" && originalUpload.effect === "none",
    "目标确认分片后源端断开应暂停原任务，且文件尚未发布");
  await page.unroute("**/api/v1/workspace/files/transfers/*/parts/0/chunk");
  await loadPage(page, base);
  assert(await page.evaluate(async () => !(await (await window.storage.openWorkspaceFileIntentStore())
    .loadForWorkspace(window.owners["gw-files-a"])).length), "刷新后不能由 IndexedDB 中的 Blob 自动续发");
  await page.evaluate(async (operation_id) => {
    const bytes = Uint8Array.from({ length: 65536 }, (_, index) => index % 251);
    await window.resumeUpload(Number(location.port), window.workspaceSelection("gw-files-a"),
      [{ file: new Blob([bytes]), name: "上传.bin", relativePath: "上传.bin" }], { client_operation_id: operation_id });
  }, originalUpload.operation_id);
  const beforeFinish = await control("/control/gw-files-a/inspect");
  await control("/control/gw-files-a/gate/release", "POST");
  await page.waitForFunction(() => window.driver.directoriesRef.current[window.filePath("target")]?.items.some((item) => item.name === "上传.bin"));
  const afterFinish = await control("/control/gw-files-a/inspect");
  assert(afterFinish.operations.length === 6 && afterFinish.operations[5].operation_id === originalUpload.operation_id,
    "重新选择源文件必须使用原受理");
  assert(afterFinish.requests.filter((value) => value.path.includes(originalUpload.operation_id)
    && value.path.endsWith("/chunk")).length === 1, "重新握手后不重发已确认分片");
  assert(lists(afterFinish, "gw-files-a", "target") <= lists(beforeFinish, "gw-files-a", "target") + 1
    && lists(afterFinish, "gw-files-a", "other") === lists(beforeFinish, "gw-files-a", "other"),
    "上传发布最多核对一次受影响目录，兄弟目录不读");
  const bytes = await readFile(path.join(owners["gw-files-a"].root_path, "target/上传.bin"));
  assert(bytes.length === 65536 && [...bytes].every((byte, index) => byte === index % 251), "发布文件必须等于经过核验的原内容");
  evidence.upload = { originalUpload, originalUploadError, sha256: createHash("sha256").update(bytes).digest("hex"),
    before: beforeFinish, after: afterFinish };

  await page.route("**/api/v1/workspace/files/entries?*", (route) => route.abort("failed"));
  const failedAcceptance = page.waitForEvent("requestfailed", request =>
    request.method() === "POST" && new URL(request.url()).pathname === "/api/v1/workspace/files/entries");
  const unknown = await page.evaluate(async () => {
    await window.driver.submit(window.filePath("target"), { kind: "create", name: "未受理.txt", entryKind: "file" });
    return (await (await window.storage.openWorkspaceFileIntentStore()).loadForWorkspace(window.owners["gw-files-a"]))[0].intent;
  });
  await failedAcceptance;
  await page.unroute("**/api/v1/workspace/files/entries?*");
  await loadPage(page, base);
  await page.waitForFunction(() => window.driver.directoriesRef.current[window.filePath("target")]?.items.some((item) => item.name === "未受理.txt"));
  const resent = await control("/control/gw-files-a/inspect");
  assert(resent.operations.length === 7 && resent.operations[6].operation_id === unknown.client_operation_id, "未受理未知结果只能沿原ID重发");
  evidence.unknownBeforeAcceptance = { original: unknown, final: resent.operations[6] };

  await control("/control/gw-files-a/gate/pause", "POST");
  const switched = await page.evaluate(async () => {
    await window.driver.submit(window.filePath("target"), { kind: "create", name: "原目标.txt", entryKind: "file" });
    return (await (await window.storage.openWorkspaceFileIntentStore()).loadForWorkspace(window.owners["gw-files-a"]))[0];
  });
  await page.evaluate(() => window.mount("gw-files-b"));
  await page.waitForFunction(() => window.driver.route === "gw-files-b" && window.driver.directoryVersion(window.filePath("target")));
  await control("/control/gw-files-a/gate/release", "POST");
  await page.waitForTimeout(600);
  const b = await control("/control/gw-files-b/inspect");
  assert(b.operations.length === 0 && !b.requests.some((value) => value.route === "gw-files-b"
    && ["/entries", "/copy", "/paste", "/transfers"].some((suffix) => value.path.endsWith(suffix))), "切换不得把原操作改投B");
  await page.evaluate(() => window.mount("gw-files-a"));
  await page.waitForFunction(() => window.driver.route === "gw-files-a"
    && window.driver.directoriesRef.current[window.filePath("target")]?.items.some((item) => item.name === "原目标.txt"));
  await page.waitForFunction(() => window.committed.some((value) => value.route === "gw-files-a"));
  evidence.switch = { originalId: switched.intent.client_operation_id, originalScope: switched.scope,
    a: await control("/control/gw-files-a/inspect"), b };

  const beforeCold = await control("/control/gw-files-a/inspect");
  await page.evaluate(() => window.driver.submit(window.filePath("cold"), { kind: "create", name: "未展开子树", entryKind: "directory" }));
  await page.waitForFunction(() => window.driver.directoriesRef.current[window.filePath("cold")]?.items.some((item) => item.name === "未展开子树"));
  const afterCold = await control("/control/gw-files-a/inspect");
  assert(lists(afterCold, "gw-files-a", "cold") - lists(beforeCold, "gw-files-a", "cold") === 1, "cold目标只按需读取原基线");
  assert(lists(afterCold, "gw-files-a", "cold/未展开子树") === 0, "成功不能请求cold子树");
  evidence.cold = { before: beforeCold, after: afterCold };

  const readyRoots = await page.evaluate(async () => {
    const controller = new AbortController();
    let roots;
    try {
      await window.api.streamWorkspaceFileEvents(Number(location.port), [], {
        workspaceId: window.workspaceSelection("gw-files-a"), signal: controller.signal,
        onReady: (value) => { roots = value; controller.abort(); },
      });
    } catch (error) { if (error.name !== "AbortError") throw error; }
    return roots;
  });
  assert(readyRoots?.length === 1 && readyRoots[0] === owners["gw-files-a"].uri,
    "重新观察只失效当前授权根");
  evidence.fileWatchReady = readyRoots;

  let second = await context.newPage();
  await loadPage(second, base);
  await control("/control/gw-files-a/gate/pause", "POST");
  await second.route("**/api/v1/workspace/files/entries?*", (route) => route.abort("failed"));
  const handedOff = await second.evaluate(async () => {
    await window.driver.submit(window.filePath("target"), { kind: "create", name: "同源接力.txt", entryKind: "file" });
    const pending = await (await window.storage.openWorkspaceFileIntentStore()).loadForWorkspace(window.owners["gw-files-a"]);
    return pending.find((record) => record.command.name === "同源接力.txt").intent;
  });
  await second.close();
  await control("/control/gw-files-a/gate/release", "POST");
  await page.waitForFunction(() => window.driver.directoriesRef.current[window.filePath("target")]?.items.some((item) => item.name === "同源接力.txt"));
  const handoff = await control("/control/gw-files-a/inspect");
  const matching = handoff.operations.filter((value) => value.operation_id === handedOff.client_operation_id);
  assert(matching.length === 1 && matching[0].state === "committed", "先监听的同源标签必须沿原操作 ID 完成接力");
  evidence.sameOriginHandoff = { intent: handedOff, receipt: matching[0] };

  const connections = [];
  const recoveryReady = Promise.withResolvers();
  const delayedQuery = Promise.withResolvers();
  const releaseQuery = Promise.withResolvers();
  let recoveringId;
  let acceptanceCount = 0;
  let lostFirstQuery = false;
  await page.routeWebSocket("**/api/gateway/realtime", socket => {
    connections.push(socket);
    socket.connectToServer();
  });
  const observation = observeRealtime(page, { data(request, frame) {
    if (connections.length > 1 && recoveringId && frame.event === "ready"
      && JSON.parse(request.body ?? "{}").operation_ids?.includes(recoveringId)) recoveryReady.resolve();
  } });
  await loadPage(page, base);
  const entriesPattern = "**/api/v1/workspace/files/entries?*";
  const receiptPattern = "**/api/v1/workspace/files/operations?*";
  await page.route(entriesPattern, async route => {
    const intent = route.request().postDataJSON().intent;
    recoveringId = intent.client_operation_id;
    acceptanceCount++;
    const accepted = await route.fetch({ maxRetries: 0 });
    assert(accepted.status() === 202, await accepted.text());
    await route.abort("failed");
  });
  await page.route(receiptPattern, async route => {
    const id = new URL(route.request().url()).searchParams.get("operation_id");
    if (!recoveringId || id !== recoveringId || lostFirstQuery) return await route.continue();
    lostFirstQuery = true;
    delayedQuery.resolve();
    await releaseQuery.promise;
    await route.abort("failed");
  });
  await page.evaluate(() => window.driver.submit(window.filePath("target"),
    { kind: "create", name: "旧连接迟到失败.txt", entryKind: "file" }));
  try {
    await delayedQuery.promise;
    await connections.at(-1).close({ code: 1012, reason: "原 ID 核对在途时更换连接" });
    await recoveryReady.promise;
  } finally {
    releaseQuery.resolve();
  }
  await page.waitForFunction(() => window.committed.length === 1);
  assert(acceptanceCount === 1 && (await page.evaluate(() => window.errors)).length === 0,
    "新连接应按原 ID 核对已提交操作，旧连接迟到的异常不得结束新观察");
  await page.unroute(entriesPattern);
  await page.unroute(receiptPattern);
  observation.dispose();
  evidence.receiptDuringReconnect = { originalId: recoveringId, acceptanceCount, connections: connections.length };

  // 来源在真实 202 后消失，目标目录未改动，终态只能由原操作通知唤醒。
  const source = path.join(owners["gw-files-a"].root_path, "other", "lost-copy-source.txt");
  await writeFile(source, "来源字节", { flag: "wx" });
  const targetRevision = await page.evaluate(() => window.driver.directoryVersion(window.filePath("target")).revision);
  await control("/control/gw-files-a/gate/pause", "POST");
  const copied = page.waitForResponse(response => response.request().method() === "POST"
    && new URL(response.url()).pathname === "/api/v1/workspace/files/copy");
  try {
    await page.evaluate(() => window.driver.submit(window.filePath("target"), {
      kind: "copy", sourceScope: "workspace", sourcePath: window.filePath("other/lost-copy-source.txt"),
    }));
    const accepted = await copied;
    assert(accepted.status() === 202, await accepted.text());
    await rm(source);
  } finally {
    await control("/control/gw-files-a/gate/release", "POST");
  }
  await page.waitForFunction(() => window.errors.length === 1);
  const rejectedCopy = (await control("/control/gw-files-a/inspect")).operations.at(-1);
  assert(rejectedCopy.state === "rejected" && rejectedCopy.effect === "none", JSON.stringify(rejectedCopy));
  const finalRevision = await page.evaluate(() => window.driver.directoryVersion(window.filePath("target")).revision);
  assert(finalRevision === targetRevision, "操作失败通知不得依赖目标目录 revision 增长");
  evidence.failedReceipt = { originalId: rejectedCopy.operation_id, targetRevision, finalRevision };

  await page.waitForFunction(async () =>
    (await (await window.storage.openWorkspaceFileIntentStore()).loadForWorkspace(window.owners["gw-files-a"])).length === 0);
  evidence.singleTabIdle = await fileIdle([page]);
  second = await context.newPage();
  await loadPage(second, base);
  evidence.sameOriginIdle = await fileIdle([page, second]);
  for (const idle of [evidence.singleTabIdle, evidence.sameOriginIdle]) {
    assert(idle.durationMs >= 60_000 && idle.pages.every(value =>
      value.requests.length === 0 && value.subscriptions.length === 0 && value.intentReads === 0), JSON.stringify(idle));
  }
  const scope = { gatewayId: "idb-only-gateway", workspaceId: owners["gw-files-a"].workspace_id, workspaceRoot: owners["gw-files-a"].uri, actor: "local" };
  const key = { workspace_id: scope.workspaceId, scope: "workspace", root: scope.workspaceRoot, path: scope.workspaceRoot + "/target" };
  const insert = (targetPage, name) => targetPage.evaluate(async ({ scope, key, name }) =>
    (await window.storage.openWorkspaceFileIntentStore()).insert({ scope, directoryKey: key, directoryPath: key.path,
      directoryRevision: 1, command: { kind: "create", name, entryKind: "file" } }), { scope, key, name });
  const pair = await Promise.all([insert(page, "tab-a"), insert(second, "tab-b")]);
  assert(pair.map((value) => value.intent.client_sequence).sort().join(",") === "1,2", "真实多tab事务必须分配单调唯一序号");
  for (let index = 0; index < 105; index += 1) await insert(page, "frontier-" + index);
  const alias = await page.evaluate(async ({ scope, key, nativeTarget }) => {
    const store = await window.storage.openWorkspaceFileIntentStore();
    const before = await store.load(scope);
    const [targetUri] = await window.api.resolveWorkspaceFileReferences(Number(location.port), [nativeTarget], window.workspaceSelection("gw-files-a"));
    const aliasKey = { ...key, path: targetUri };
    const record = await store.insert({ scope, directoryKey: aliasKey, directoryPath: aliasKey.path,
      directoryRevision: 1, command: { kind: "create", name: "alias", entryKind: "file" } });
    const source = await store.insert({ scope, directoryKey: { ...key, path: scope.workspaceRoot + "/other" }, directoryPath: scope.workspaceRoot + "/other",
      directoryRevision: 1, command: { kind: "copy", sourceScope: "workspace", sourcePath: scope.workspaceRoot + "/target/tab-a" } });
    return { record, source, priorId: before.at(-1).intent.client_operation_id,
      maxDependencies: Math.max(...(await store.load(scope)).map((value) => value.intent.depends_on.length)) };
  }, { scope, key, nativeTarget: path.join(owners["gw-files-a"].root_path, "target") });
  assert(alias.record.intent.directory_revision_from_operation_id === alias.priorId, "原生输入归一同一URI目录后必须依赖原前序版本");
  assert(alias.source.intent.depends_on.includes(alias.record.intent.client_operation_id), "复制来源必须纳入前序依赖");
  assert(alias.maxDependencies <= 2, "连续意图必须只保存依赖前沿，不能突破100上限");
  evidence.multiTab = { pair: pair.map((value) => value.intent), alias };
  }
  assert(pageErrors.length === 0, "生产浏览器模块出现未处理错误: " + pageErrors.join("; "));
  }
  if (mode === "cleanup") {
    const response = await fetch(backendUrl + "/api/v1/workspace/files/events", { method: "POST",
      headers: { "X-Backyard-Workspace-Id": owners["gw-files-a"].workspace_id,
        "X-Backyard-Target-Gateway-Id": owners["gw-files-a"].gateway_id, "Content-Type": "application/json" },
      body: JSON.stringify({ paths: [] }) });
    assert(response.ok, "SSE回收样本必须进入生产文件watch入口");
    await response.body.cancel();
  }
  await writeFile(path.join(artifacts, `result-${mode}.json`), JSON.stringify({ status: "assertions_passed",
    mode, boundary: "真实Chromium/IndexedDB/Workspace文件owner；Gateway身份与认证入口为受控替身", evidence }, null, 2));
  console.log(`业务断言通过: ${mode}`);
} catch (error) {
  failure = error;
  throw error;
} finally {
  const cleanupErrors = [];
  const close = async (name, action) => {
    try { await action(); console.log(`回收完成: ${name}`); } catch (error) { cleanupErrors.push(error); }
  };
  await close("Playwright trace", async () => {
    await context?.tracing.stop({ path: path.join(artifacts, `trace-${mode}.zip`) });
  });
  await close("Chromium context", async () => { await context?.close(); });
  await close("Chromium browser", async () => { await browser?.close(); });
  await close("Chromium temporary path", async () => { await releaseChromiumTemporaryDirectory?.(); });
  await close("Chromium profile", async () => {
    await rm(browserTemporary, { recursive: true, force: true });
  });
  await close("HTTP/SSE proxy", () => new Promise((resolve) => {
    for (const upstream of upstreamRequests) upstream.destroy();
    for (const incoming of proxyResponses) incoming.destroy();
    server.close(resolve); server.closeAllConnections();
    for (const socket of sockets) socket.destroy();
  }));
  await close("Python backend", async () => {
    backend.kill("SIGTERM");
    const outcome = await Promise.race([backendExit, new Promise((resolve) => setTimeout(() => resolve(null), 10_000))]);
    const actual = outcome ?? (backend.kill("SIGKILL"), await backendExit);
    await writeFile(path.join(artifacts, `backend-exit-${mode}.json`), JSON.stringify(actual));
    backend.stdout.unpipe(backendLog);
    backend.stderr.unpipe(backendLog);
    backend.stdout.destroy();
    backend.stderr.destroy();
  });
  await close("backend log", () => new Promise((resolve) => backendLog.end(resolve)));
  cleanupErrors.push(...proxyErrors);
  if (cleanupErrors.length) throw new AggregateError(failure ? [failure, ...cleanupErrors] : cleanupErrors, "文件浏览器集成回收失败");
}
await writeFile(path.join(artifacts, `result-${mode}.json`), JSON.stringify({ status: "passed",
  mode, boundary: "真实Chromium/IndexedDB/Workspace文件owner；Gateway身份与认证入口为受控替身", evidence }, null, 2));
console.log(`PASS: ${mode}`);
