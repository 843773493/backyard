import assert from "node:assert/strict";
import { execFile } from "node:child_process";
import { writeFile } from "node:fs/promises";
import { promisify } from "node:util";
import { chromium } from "playwright";
import { expect } from "playwright/test";
import { TestRunContext } from "../../../harness/js/run-context.mjs";
import { Perf } from "../../../harness/js/performance.mjs";
import { observeRealtime } from "../../../support/workbench/realtime.mjs";
import { testControl } from "../../../support/e2e_control/browser_client.mjs";

const input = JSON.parse(process.env.BACKYARD_REALTIME_RECOVERY_INPUT ?? "null");
if (!input?.baseUrl || !input?.resultPath || !input?.chromium) {
  throw new Error("实时订阅恢复验收缺少 baseUrl、resultPath 或 Chromium");
}

const MANAGEMENT_PATH = "/api/gateway/management/gateways/events";
const WORKSPACES_PATH = "/api/gateway/workspaces/events";
const ACTIVITY_PATH = "/api/v1/session-catalog/events/stream";
const CATALOG_PATH = "/api/v1/session-catalog/snapshot/events";
const PERMANENT_MARKER = "受控永久拒绝 realtime-recovery-permanent";
const PERMANENT_REQUEST_ID = "req_realtime_recovery_permanent";
const run = await TestRunContext.fromTestFile(
  "tests/integration/clients/web/test_realtime_subscription_recovery.py",
).prepare();
const perf = new Perf(run, { mode: "core" });
const result = {
  status: "running",
  phase: "launch",
  boundary: "真实 Workbench、真实 Gateway 与 Gateway 托管 Workspace Backend；只在浏览器和 Gateway 的 WS 控制帧边界注入故障，不替换业务成功响应",
  pageErrors: [],
};

const sleep = milliseconds => new Promise(resolve => setTimeout(resolve, milliseconds));

async function waitFor(predicate, label, timeout = 15_000, interval = 20) {
  const deadline = performance.now() + timeout;
  let lastError;
  while (performance.now() < deadline) {
    try {
      const value = await predicate();
      if (value) return value;
    } catch (error) {
      lastError = error;
    }
    await sleep(interval);
  }
  throw new Error(`等待${label}超时${lastError ? `: ${lastError}` : ""}`);
}

function requestMonitor(page, label) {
  let phase = "initialization";
  const requests = [];
  const pending = new Map();
  page.on("request", request => {
    const url = new URL(request.url());
    if (!url.pathname.startsWith("/api/") || url.pathname === "/api/gateway/realtime") return;
    const record = {
      label,
      phase,
      method: request.method(),
      path: url.pathname + url.search,
      startedAt: Date.now(),
      status: null,
      failure: null,
    };
    requests.push(record);
    pending.set(request, record);
  });
  page.on("requestfinished", request => {
    const record = pending.get(request);
    if (!record) return;
    pending.delete(request);
    void request.response().then(response => { record.status = response?.status() ?? null; });
  });
  page.on("requestfailed", request => {
    const record = pending.get(request);
    if (!record) return;
    pending.delete(request);
    record.failure = request.failure()?.errorText ?? "unknown request failure";
  });
  return {
    get phase() { return phase; },
    requests,
    pending,
    setPhase(next) { phase = next; },
    inPhase(target) { return requests.filter(request => request.phase === target); },
  };
}

function frameFrom(message) {
  if (typeof message !== "string") return null;
  try {
    const value = JSON.parse(message);
    return value && typeof value === "object" ? value : null;
  } catch {
    return null;
  }
}

async function realtimeProxy(page, label, monitor) {
  const physicalConnections = [];
  const subscriptions = [];
  const proxyErrors = [];
  const observed = { subscriptions: [], headers: [], events: [], ends: [] };
  let managementMode = "pass";

  const injectManagementFault = (subscription, mode) => {
    const frame = mode === "permanent" ? {
      type: "error",
      subscription_id: subscription.subscriptionId,
      status: 403,
      request_id: PERMANENT_REQUEST_ID,
      message: PERMANENT_MARKER,
      detail: { code: "realtime_recovery_permanent", message: PERMANENT_MARKER },
    } : { type: "end", subscription_id: subscription.subscriptionId };
    subscription.scenario = mode;
    subscription.injected = frame;
    subscription.endedAt = performance.now();
    subscription.suppressed = true;
    subscription.route.send(JSON.stringify(frame));
    subscription.upstream.send(JSON.stringify({
      type: "unsubscribe",
      subscription_id: subscription.subscriptionId,
      headers: {},
    }));
    return subscription;
  };

  const relevant = path => [MANAGEMENT_PATH, WORKSPACES_PATH, CATALOG_PATH].includes(path) || path.startsWith(ACTIVITY_PATH);
  const observation = observeRealtime(page, {
    subscribe(request) {
      if (relevant(request.path)) observed.subscriptions.push({
        path: request.path,
        subscriptionId: request.subscription_id,
        transport: request.transport,
      });
    },
    headers(request, frame) {
      if (relevant(request.path)) observed.headers.push({
        path: request.path,
        subscriptionId: request.subscription_id,
        status: frame.status,
        requestId: frame.headers?.["x-request-id"] ?? frame.headers?.["X-Request-ID"] ?? null,
      });
    },
    data(request, frame) {
      if (relevant(request.path) && frame.type === "event") observed.events.push({
        path: request.path,
        subscriptionId: request.subscription_id,
        event: frame.event,
        id: frame.id ?? null,
        ...(frame.event === "ready" && request.path.startsWith(ACTIVITY_PATH) ? { cursor: frame.data.cursor } : {}),
        ...(request.path === WORKSPACES_PATH && frame.event === "snapshot" ? {
          directoryCursor: frame.data.directory_cursor, workspaceNames: frame.data.items.map(item => item.name),
        } : {}),
      });
    },
    end(request, frame) {
      if (relevant(request.path)) observed.ends.push({
        path: request.path,
        subscriptionId: request.subscription_id,
        type: frame?.type ?? "unsubscribe",
        status: frame?.status ?? null,
        requestId: frame?.request_id ?? null,
      });
    },
  });

  await page.routeWebSocket("**/api/gateway/realtime", route => {
    const socketIndex = physicalConnections.length;
    const upstream = route.connectToServer();
    const socket = { index: socketIndex, openedAt: performance.now() };
    physicalConnections.push(socket);
    const byId = new Map();

    route.onMessage(message => {
      const frame = frameFrom(message);
      if (frame?.type === "subscribe") {
        const path = String(frame.path ?? "");
        const subscription = {
          socketIndex,
          subscriptionId: frame.subscription_id,
          path,
          phase: monitor.phase,
          scenario: path === MANAGEMENT_PATH ? managementMode : null,
          subscribedAt: performance.now(),
          headersAt: null,
          snapshotAt: null,
          endedAt: null,
          injected: null,
          suppressed: false,
          route,
          upstream,
        };
        subscriptions.push(subscription);
        byId.set(frame.subscription_id, subscription);
      } else if (frame?.type === "unsubscribe") {
        const subscription = byId.get(frame.subscription_id);
        if (subscription && subscription.endedAt === null) subscription.endedAt = performance.now();
      }
      upstream.send(message);
    });

    upstream.onMessage(message => {
      const frame = frameFrom(message);
      if (!frame || frame.subscription_id === undefined) {
        route.send(message);
        return;
      }
      const subscription = byId.get(frame.subscription_id);
      if (!subscription) {
        route.send(message);
        return;
      }
      if (subscription.suppressed) return;

      if (frame.type === "headers") {
        subscription.headersAt = performance.now();
        route.send(message);
        return;
      }

      route.send(message);
      if (frame.type === "event" && frame.event === "snapshot") {
        subscription.snapshotAt = performance.now();
        if (subscription.path === MANAGEMENT_PATH && subscription.scenario === "exhaust")
          injectManagementFault(subscription, "exhaust");
      } else if (frame.type === "end" || frame.type === "error") {
        subscription.endedAt = performance.now();
      }
    });
  });

  const records = scenario => subscriptions.filter(subscription =>
    subscription.path === MANAGEMENT_PATH && subscription.scenario === scenario);
  const activeManagement = () => subscriptions.findLast(subscription =>
    subscription.path === MANAGEMENT_PATH && subscription.snapshotAt !== null && subscription.endedAt === null);
  return {
    label,
    physicalConnections,
    subscriptions,
    proxyErrors,
    observed,
    activeObserved: observation.active,
    dispose: observation.dispose,
    setManagementMode(mode) { managementMode = mode; },
    managementRecords: records,
    activeManagement,
    breakManagement(mode) {
      const subscription = activeManagement();
      if (!subscription) throw new Error(`${label} 没有已建立的共享连接目录订阅`);
      return injectManagementFault(subscription, mode);
    },
    activityRecords() {
      return subscriptions.filter(subscription => subscription.path.startsWith(ACTIVITY_PATH));
    },
    injectActivityCursorGone() {
      const subscription = subscriptions.findLast(candidate =>
        candidate.path.startsWith(ACTIVITY_PATH)
        && candidate.headersAt !== null
        && candidate.endedAt === null
        && !candidate.suppressed);
      if (!subscription) throw new Error(`${label} 没有已建立的活动订阅可注入 cursor_gone`);
      const frame = {
        type: "event",
        subscription_id: subscription.subscriptionId,
        event: "cursor_gone",
        id: null,
        data: { message: "受控旧游标：要求原 owner 权威补读" },
      };
      subscription.injected = frame;
      subscription.endedAt = performance.now();
      subscription.suppressed = true;
      subscription.route.send(JSON.stringify(frame));
      subscription.upstream.send(JSON.stringify({
        type: "unsubscribe",
        subscription_id: subscription.subscriptionId,
        headers: {},
      }));
      return subscription;
    },
    hasActiveObserved(pathPrefix) {
      return [...observation.active.keys()].some(request => request.path.startsWith(pathPrefix));
    },
  };
}

async function command(page, id, ...args) {
  await page.evaluate(({ id, args }) => globalThis.workbench.commands.executeCommand(id, ...args), { id, args });
}

async function api(page, path, { method = "GET", body, owner, expectedStatus = 200 } = {}) {
  const response = await page.evaluate(async ({ path, method, body, owner }) => {
    globalThis.__backyardRealtimeRecoveryToken ??= await (async () => {
      const credential = await fetch("/api/gateway/auth/local-credential");
      if (!credential.ok) throw new Error(`本机凭据读取失败: ${credential.status}`);
      return (await credential.json()).data.token;
    })();
    const headers = {
      "X-Local-Token": globalThis.__backyardRealtimeRecoveryToken,
      ...(body === undefined ? {} : { "Content-Type": "application/json" }),
      ...(owner ? {
        "X-Backyard-Target-Gateway-Id": owner.gatewayId,
        "X-Backyard-Workspace-Id": owner.workspaceId,
      } : {}),
    };
    const started = performance.now();
    const actual = await fetch(path, {
      method,
      headers,
      body: body === undefined ? undefined : JSON.stringify(body),
    });
    const text = await actual.text();
    return {
      status: actual.status,
      requestId: actual.headers.get("X-Request-ID"),
      body: text ? JSON.parse(text) : null,
      bytes: new TextEncoder().encode(text).length,
      milliseconds: performance.now() - started,
    };
  }, { path, method, body, owner });
  assert.equal(response.status, expectedStatus, `${method} ${path}: ${JSON.stringify(response.body)}`);
  assert(response.requestId, `${method} ${path} 缺少 X-Request-ID`);
  if (response.body?.request_id) assert.equal(response.body.request_id, response.requestId);
  return response;
}

async function initializationSample(response, phase) {
  await response.finished();
  const text = await response.text();
  const body = text ? JSON.parse(text) : null;
  const sample = {
    phase,
    method: response.request().method(),
    path: new URL(response.url()).pathname + new URL(response.url()).search,
    status: response.status(),
    requestId: response.headers()["x-request-id"] ?? null,
    body,
    bytes: new TextEncoder().encode(text).length,
    milliseconds: response.request().timing().responseEnd,
  };
  assert.equal(sample.status, 200, `${sample.method} ${sample.path}: ${text}`);
  assert(sample.requestId, `${sample.method} ${sample.path} 缺少 X-Request-ID`);
  if (sample.body?.request_id) assert.equal(sample.body.request_id, sample.requestId);
  return sample;
}

async function readWindowLogs(page) {
  return await page.evaluate(async () => {
    const database = await new Promise((resolve, reject) => {
      const request = indexedDB.open("vscode-web-db");
      request.onsuccess = () => resolve(request.result);
      request.onerror = () => reject(request.error);
      request.onupgradeneeded = () => request.transaction.abort();
    });
    try {
      return await new Promise((resolve, reject) => {
        const entries = [];
        const transaction = database.transaction("vscode-logs-store", "readonly");
        const cursor = transaction.objectStore("vscode-logs-store").openCursor();
        cursor.onsuccess = () => {
          if (!cursor.result) return;
          if (String(cursor.result.key).endsWith("/window.log")) entries.push({
            key: String(cursor.result.key),
            text: new TextDecoder().decode(cursor.result.value),
          });
          cursor.result.continue();
        };
        transaction.oncomplete = () => resolve(entries);
        transaction.onerror = () => reject(transaction.error);
        transaction.onabort = () => reject(transaction.error);
      });
    } finally {
      database.close();
    }
  });
}

async function initialize(client) {
  const { page, monitor, proxy, label } = client;
  monitor.setPhase("initialization");
  const healthPending = page.waitForResponse(response => {
    const url = new URL(response.url());
    return response.request().method() === "GET" && url.pathname === "/api/gateway/health";
  }, { timeout: 30_000 });
  const workspacesPending = page.waitForResponse(response => {
    const url = new URL(response.url());
    return response.request().method() === "GET" && url.pathname === "/api/gateway/workspaces"
      && url.searchParams.get("check_health") === "false";
  }, { timeout: 30_000 });
  const started = performance.now();
  await page.goto(input.baseUrl, { waitUntil: "domcontentloaded" });
  await expect(page.locator("#workbench .monaco-workbench")).toBeVisible({ timeout: 30_000 });
  await page.waitForFunction(() => typeof globalThis.workbench?.commands?.executeCommand === "function", null, { timeout: 30_000 });
  const [healthResponse, workspacesResponse] = await Promise.all([
    healthPending,
    workspacesPending,
  ]);
  const [health, workspaces] = await Promise.all([
    initializationSample(healthResponse, "gateway-ready"),
    initializationSample(workspacesResponse, "managed-backend-cold-recovery"),
  ]);
  const active = workspaces.body.data.active_workspace;
  assert(active?.gateway_id && active?.workspace_id, `${label} 没有活动工作区`);
  assert.equal(active.gateway_id, health.body.data.gateway_id);
  const owner = { gatewayId: active.gateway_id, workspaceId: active.workspace_id };
  // Workbench 启动只需要 Gateway 登记，不保证读取本端 Workspace metadata；
  // 冷恢复响应取得 owner 后从同一真实页面补一条明确的 Backend 暖读。
  await expect(page.getByRole('button', { name: /工作区：.*，ready/ })).toBeVisible({ timeout: 15_000 });
  const workspaceResponse = await api(page, "/api/v1/workspace", { owner });
  const workspace = {
    phase: "workspace-ready",
    method: "GET",
    path: "/api/v1/workspace",
    ...workspaceResponse,
  };
  assert.equal(workspace.body.data.workspace_id, owner.workspaceId);
  const value = {
    owner,
    elapsedMs: performance.now() - started,
    reads: [health, workspaces, workspace].map(({ body, ...sample }) => sample),
    coldManagedRecoveryMs: workspaces.milliseconds,
    requestIds: [health.requestId, workspaces.requestId, workspace.requestId],
  };
  result.initializationReads ??= {};
  result.initializationReads[label] = value;
  for (const sample of [health, workspace]) assert(sample.milliseconds <= 3_000,
    `${label} ${sample.phase} 暖读取 ${sample.path} 超过 3000ms: ${sample.milliseconds}`);
  const workspaceRow = page.getByTestId(`workspace-node-${JSON.stringify([owner.gatewayId, owner.workspaceId])}`);
  await expect(workspaceRow).toBeVisible({ timeout: 30_000 });
  const toggle = workspaceRow.locator(".session-resource-expand-toggle");
  if (await toggle.getAttribute("aria-expanded") === "false") await toggle.click();
  await waitFor(() => proxy.activityRecords().some(record => record.headersAt !== null && record.endedAt === null), `${label} 活动订阅响应头`, 15_000);
  await waitFor(() => proxy.subscriptions.some(record => record.path === CATALOG_PATH && record.headersAt !== null && record.endedAt === null), `${label} 目录订阅响应头`, 15_000);
  await waitFor(() => proxy.activeManagement(), `${label} 窗口共享连接目录首帧`, 15_000);
  await waitFor(() => monitor.pending.size === 0, `${label} 初始化请求结清`, 10_000);
  return value;
}

async function verifyStartupWait(clientA, clientB, owner) {
  const data = (await api(clientB.page, '/api/gateway/workspaces')).body.data;
  const target = data.items.find(item => item.gateway_id === owner.gatewayId && item.workspace_id === owner.workspaceId);
  const roots = (await api(clientB.page, '/api/v1/workspace/files/roots', { owner })).body.data;
  const openFile = (client, name = 'startup-readiness.txt') => client.page.evaluate(({ owner, root, name }) => {
    const { commands, URI } = globalThis.workbench;
    const file = URI.from({ scheme: 'backyard-file', authority: owner.gatewayId,
      path: `/${owner.workspaceId}/${encodeURIComponent(root)}/${name}` });
    void commands.executeCommand('_workbench.open', file, [undefined, { pinned: true }]);
  }, { owner, root: roots.workspace_uri, name });
  const contentPath = '/api/v1/workspace/files/content';
  const written = 'STARTUP_WRITE_ACCEPTED';
  clientB.monitor.setPhase('startup-write');
  await openFile(clientB, 'startup-write.txt');
  await expect(clientB.page.locator('.monaco-editor .view-lines')).toContainText('STARTUP_WRITE_ORIGINAL');
  const editor = clientB.page.locator('.monaco-editor:visible').getByRole('textbox');
  await editor.press('ControlOrMeta+A');
  await clientB.page.keyboard.insertText(written);
  const writeReply = Promise.withResolvers();
  void writeReply.promise.catch(() => {});
  const deliverWriteReply = Promise.withResolvers();
  await clientB.page.route(url => url.pathname === contentPath, async route => {
    const request = route.request();
    if (request.method() !== 'PUT' || request.postDataJSON()?.content !== written) return route.fallback();
    try {
      const response = await route.fetch({ maxRetries: 0 });
      const body = await response.json();
      assert.equal(response.status(), 200, JSON.stringify(body));
      assert.equal(body.data.content, written);
      assert.equal(response.headers()['x-request-id'], body.request_id);
      writeReply.resolve(body.request_id);
      await deliverWriteReply.promise;
      await route.fulfill({ response });
    } catch (error) {
      writeReply.reject(error);
      await route.abort().catch(() => {});
    }
  });
  await editor.press('ControlOrMeta+S');
  const writeRequestId = await writeReply.promise;
  const filePath = url => url.pathname === '/api/v1/workspace/files/raw' && url.search.includes('startup-readiness.txt');
  let forwardFirstRead;
  const firstReadHeld = new Promise(resolve => { forwardFirstRead = resolve; });
  let incoming;
  await clientB.page.route(filePath, async route => {
    incoming = route;
    await firstReadHeld;
    await route.continue();
  }, { times: 1 });
  clientB.monitor.setPhase('startup-wait');
  await openFile(clientB);
  await waitFor(() => incoming, '已就绪读进入真实传输边界');
  const barrier = { phase: 'gateway.workspace.before_startup_proof', operation_id: owner.workspaceId };
  await testControl({ action: 'arm', ...barrier });
  const restart = api(clientB.page, `/api/gateway/workspaces/${owner.workspaceId}/runtime/restart-force`, {
    method: 'POST', owner, body: { expected_backend_generation: target.backend_generation,
      expected_workspace_ids: target.affected_workspace_ids },
  });
  void restart.catch(() => {});
  const fileRequests = client => client.monitor.inPhase('startup-wait').filter(request =>
    request.path.startsWith('/api/v1/workspace/files/raw') && request.path.includes('startup-readiness.txt'));
  const files = clientB.page.locator('.browse-workspace-files');
  const contrast = [];
  let reconnected, releasedAt, rejection;
  try {
    await testControl({ action: 'acknowledged', ...barrier, timeout: 30 });
    deliverWriteReply.resolve();
    await Promise.all([clientA, clientB].map(async client => {
      client.monitor.setPhase('startup-wait');
      await expect(client.page.getByRole('button', { name: /工作区：.*正在启动后端/ })).toBeVisible();
    }));
    const firstResponse = clientB.page.waitForResponse(response => filePath(new URL(response.url())));
    forwardFirstRead();
    const rejected = await firstResponse;
    assert.equal(rejected.status(), 503);
    const body = await rejected.json();
    assert.equal(body.detail.code, 'workspace_starting');
    assert.equal(body.request_id, rejected.headers()['x-request-id']);
    rejection = { requestId: body.request_id, detail: body.detail };
    await openFile(clientA);
    await clientA.context.close();
    const directory = clientB.proxy.subscriptions.findLast(subscription => subscription.path === WORKSPACES_PATH);
    await directory.route.close({ code: 1012, reason: 'test startup reconnect' });
    reconnected = await waitFor(() => clientB.proxy.subscriptions.find(subscription =>
      subscription.path === WORKSPACES_PATH && subscription.socketIndex > directory.socketIndex && subscription.snapshotAt !== null),
    '启动期间的真实目录重连快照');
    await command(clientB.page, 'workbench.view.explorer');
    if (!await files.isVisible()) await clientB.page.getByRole('button', { name: '文件部分', exact: true }).click();
    await expect(files.getByRole('status')).toHaveText('正在启动后端');
    for (const [name, mode] of [['Dark Modern', 'vs-dark'], ['Light Modern', 'vs']]) {
      const choosing = command(clientB.page, 'workbench.action.selectTheme');
      void choosing.catch(() => {});
      await clientB.page.locator('.quick-input-widget input').fill(name);
      await clientB.page.locator('.quick-input-list .monaco-list-row').filter({ hasText: name }).first().click();
      await choosing;
      await expect(clientB.page.locator('.monaco-workbench').first()).toHaveClass(new RegExp(`(?:^|\\s)${mode}(?:\\s|$)`));
      for (const selector of ['[id="backyard.status.workspace"]', '.backyard-react-surface >> .files-workspace-status']) {
        const { stdout, stderr } = await promisify(execFile)('bun', ['run', 'check:theme-contrast', '--', clientB.page.url(),
          '--cdp', `http://127.0.0.1:${input.cdpPort}`, '--selector', selector], { timeout: 25_000 });
        contrast.push({ mode, selector, stdout, stderr });
      }
    }
    assert.deepEqual(fileRequests(clientA), []);
    assert.equal(fileRequests(clientB).length, 1);
  } finally {
    deliverWriteReply.resolve();
    forwardFirstRead();
    releasedAt = performance.now();
    await testControl({ action: 'release', ...barrier });
  }
  const receipt = await restart;
  await expect(clientB.page.locator('.monaco-editor .view-lines')).toContainText('STARTUP_FILE_READY');
  await expect(files.getByText('startup-readiness.txt', { exact: true })).toBeVisible();
  assert.deepEqual(fileRequests(clientA), []);
  assert.equal(fileRequests(clientB).length, 2);
  assert.equal(clientB.monitor.requests.filter(request => request.method === 'PUT' && request.path.startsWith(contentPath)).length, 1);
  const writePath = `${contentPath}?scope=workspace&path=${encodeURIComponent(`${roots.workspace_uri}/startup-write.txt`)}`;
  assert.equal((await api(clientB.page, writePath, { owner })).body.data.content, written);
  return { restartRequestId: receipt.requestId, rejection, writeRequestId, reconnected: compactSubscription(reconnected), contrast,
    fileRequests: fileRequests(clientB), millisecondsToContent: performance.now() - releasedAt };
}

function compactSubscription(record) {
  return {
    socketIndex: record.socketIndex,
    subscriptionId: record.subscriptionId,
    path: record.path,
    phase: record.phase,
    scenario: record.scenario,
    subscribedAt: record.subscribedAt,
    headersAt: record.headersAt,
    snapshotAt: record.snapshotAt,
    endedAt: record.endedAt,
    injectedType: record.injected?.type ?? null,
    injectedStatus: record.injected?.status ?? null,
    injectedRequestId: record.injected?.request_id ?? null,
  };
}

const clients = [];
let browser;
let failure;
try {
  browser = await chromium.launch({
    executablePath: input.chromium,
    headless: true,
    args: ["--no-sandbox", "--disable-dev-shm-usage", `--remote-debugging-port=${input.cdpPort}`],
  });
  run.addCleanup("实时恢复 Chromium", () => browser.close());
  for (const label of ["A", "B"]) {
    const context = await browser.newContext({ viewport: { width: 1600, height: 1000 }, reducedMotion: "reduce" });
    run.addCleanup(`实时恢复 BrowserContext ${label}`, () => context.close());
    const page = await context.newPage();
    page.setDefaultTimeout(15_000);
    page.on("pageerror", error => result.pageErrors.push({ label, message: error.message }));
    const monitor = requestMonitor(page, label);
    const proxy = await realtimeProxy(page, label, monitor);
    run.addCleanup(`实时观察 ${label}`, () => proxy.dispose());
    clients.push({ label, context, page, monitor, proxy });
  }

  result.phase = "initialization";
  const initialization = await Promise.all(clients.map(client =>
    perf.stage("realtime.initialization", { client: client.label }, async fields => {
      const value = await initialize(client);
      fields.business_requests = client.monitor.inPhase("initialization").length;
      return value;
    })));
  assert.deepEqual(initialization[0].owner, initialization[1].owner);
  const owner = initialization[0].owner;
  result.initialization = initialization;
  for (const client of clients) client.monitor.setPhase("steady");
  await sleep(300);

  const [clientA, clientB] = clients;
  const panelB = clientB.page.locator('[data-management-page="connections"]');

  result.phase = "cancel-during-backoff";
  clientB.monitor.setPhase("cancellation");
  const cancellation = await perf.stage("realtime.cancel-during-backoff", { client: "B" }, async fields => {
    const started = performance.now();
    const shared = clientB.proxy.activeManagement();
    await command(clientB.page, "backyard.gateway.connections");
    await expect(panelB).toBeVisible({ timeout: 3_000 });
    const first = clientB.proxy.breakManagement("cancel");
    assert.equal(first, shared, "打开面板应复用窗口已有的连接目录订阅");
    const firstReadMs = first.endedAt - started;
    assert(firstReadMs <= 3_000, `连接管理首次读取超过 3000ms: ${firstReadMs}`);
    await sleep(50);
    await command(clientB.page, "workbench.action.closeActiveEditor");
    await expect(panelB).toHaveCount(0);
    const closeAfterFaultMs = performance.now() - first.endedAt;
    assert(closeAfterFaultMs < 1_000, `连接管理未在首轮 1 秒退避内关闭: ${closeAfterFaultMs}`);
    const resumed = await waitFor(() => clientB.proxy.activeManagement(), "关闭面板后窗口的连接目录观察恢复", 3_000);
    assert.notEqual(resumed.subscriptionId, first.subscriptionId);
    assert.equal(resumed.socketIndex, first.socketIndex);
    assert.equal(clientB.proxy.managementRecords("pass").length, 1, "面板关闭后只恢复窗口共享的订阅");
    fields.logical_attempts = 1;
    fields.first_read_ms = Math.round(firstReadMs);
    fields.close_after_fault_ms = Math.round(closeAfterFaultMs);
    return { firstReadMs, closeAfterFaultMs, subscription: compactSubscription(first), resumed: compactSubscription(resumed) };
  });
  clientB.proxy.setManagementMode("pass");
  result.cancellation = cancellation;

  result.phase = "permanent-error";
  clientB.monitor.setPhase("permanent-error");
  const permanent = await perf.stage("realtime.permanent-error", { client: "B", status: 403 }, async fields => {
    const started = performance.now();
    await command(clientB.page, "backyard.gateway.connections");
    await expect(panelB).toBeVisible({ timeout: 2_000 });
    const record = clientB.proxy.breakManagement("permanent");
    const alert = panelB.getByRole("alert");
    await expect(alert).toContainText(PERMANENT_MARKER, { timeout: 2_000 });
    const visibleMs = performance.now() - started;
    assert(visibleMs <= 2_000, `永久错误可见耗时超过 2000ms: ${visibleMs}`);
    await sleep(1_300);
    assert.equal(clientB.proxy.managementRecords("permanent").length, 1, "403 永久错误不得重试");
    assert(!clientB.proxy.activeManagement(), "403 后窗口共享连接目录也不得重试");
    const diagnostic = await waitFor(async () => {
      const entries = await readWindowLogs(clientB.page);
      const text = entries.map(entry => entry.text).join("\n");
      return text.includes(PERMANENT_REQUEST_ID)
        && text.includes(`subscription_id: ${record.subscriptionId}`)
        && text.includes(`path: ${MANAGEMENT_PATH}`)
        && text.includes(PERMANENT_MARKER)
        ? { entries: entries.map(entry => entry.key), text }
        : null;
    }, "窗口日志保留永久错误身份", 6_000, 100);
    fields.logical_attempts = 1;
    fields.visible_ms = Math.round(visibleMs);
    await command(clientB.page, "workbench.action.closeActiveEditor");
    await expect(panelB).toHaveCount(0);
    return {
      visibleMs,
      requestId: PERMANENT_REQUEST_ID,
      diagnosticKeys: diagnostic.entries,
      subscription: compactSubscription(record),
    };
  });
  clientB.proxy.setManagementMode("pass");
  result.permanent = permanent;

  result.phase = "budget-exhaustion";
  clientA.monitor.setPhase("exhaustion");
  clientA.proxy.setManagementMode("exhaust");
  const panelA = clientA.page.locator('[data-management-page="connections"]');
  const exhaustionPending = perf.stage("realtime.budget-exhaustion", { client: "A", expected_attempts: 7 }, async fields => {
    const started = performance.now();
    await command(clientA.page, "backyard.gateway.connections");
    await expect(panelA).toBeVisible({ timeout: 3_000 });
    const first = clientA.proxy.breakManagement("exhaust");
    await expect(panelA.getByRole("alert")).toContainText("实时订阅连续重连失败，已停止重试", { timeout: 85_000 });
    const attempts = clientA.proxy.managementRecords("exhaust");
    assert.equal(attempts.length, 7, "六次重试必须恰好产生七次逻辑订阅");
    assert(attempts.every(attempt => attempt.headersAt !== null && attempt.snapshotAt !== null && attempt.injected?.type === "end"),
      "每次尝试必须先收到真实响应头和 snapshot，再在控制帧边界结束");
    assert.equal(new Set(attempts.map(attempt => attempt.subscriptionId)).size, 7);
    assert.deepEqual([...new Set(attempts.map(attempt => attempt.socketIndex))], [0]);
    const retryWindowMs = attempts.at(-1).subscribedAt - first.endedAt;
    assert(retryWindowMs >= 59_500, `重试退避未覆盖 1/2/4/8/16/30 秒: ${retryWindowMs}`);
    assert(retryWindowMs <= 90_000, `重试退避异常缓慢: ${retryWindowMs}`);
    fields.logical_attempts = attempts.length;
    fields.retry_window_ms = Math.round(retryWindowMs);
    fields.total_ms = Math.round(performance.now() - started);
    return { retryWindowMs, totalMs: performance.now() - started, attempts: attempts.map(compactSubscription) };
  });
  await waitFor(() => clientA.proxy.managementRecords("exhaust")[0]?.endedAt, "预算耗尽场景首轮断线", 5_000);

  result.phase = "sibling-activity";
  clientB.monitor.setPhase("activity");
  const activity = await perf.stage("realtime.sibling-authoritative-update", { clients: 2 }, async fields => {
    const title = `实时恢复真实 Session ${Date.now()}`;
    const started = performance.now();
    const created = await api(clientB.page, "/api/v1/sessions", { method: "POST", body: { title }, owner });
    const session = created.body.data;
    const nodeId = `catalog-node-${JSON.stringify([owner.gatewayId, owner.workspaceId])}-${session.session_id}`;
    await Promise.all(clients.map(client => expect(client.page.getByTestId(nodeId)).toBeVisible({ timeout: 2_000 })));
    const visibleMs = performance.now() - started;
    assert(visibleMs <= 2_000, `真实 Session 跨两个 BrowserContext 可见超过 2000ms: ${visibleMs}`);
    assert(clientA.proxy.hasActiveObserved(CATALOG_PATH), "预算耗尽时兄弟目录订阅必须继续工作");
    assert(clientB.proxy.hasActiveObserved(ACTIVITY_PATH), "取消连接管理后活动订阅必须继续工作");
    fields.visible_ms = Math.round(visibleMs);
    fields.business_requests = clientB.monitor.inPhase("activity").length;
    return { title, sessionId: session.session_id, nodeId, visibleMs, requestId: created.requestId };
  });
  result.activity = activity;

  const name = "订阅验证工作区名称";
  const requestCounts = clients.map(client => client.monitor.requests.length);
  const renamed = await api(clientB.page, `/api/gateway/workspaces/${owner.workspaceId}`, {
    method: "PATCH", body: { name }, owner,
  });
  await Promise.all(clients.map(client => waitFor(() => client.proxy.observed.events.some(event =>
    event.path === WORKSPACES_PATH && event.directoryCursor === renamed.body.data.directory_cursor
      && event.workspaceNames?.includes(name)), `${client.label} 收到目录提交快照`)));
  await Promise.all(clients.map(client => expect(client.page.getByTestId(
    `workspace-node-${JSON.stringify([owner.gatewayId, owner.workspaceId])}`)).toContainText(name)));
  const directoryReads = clients.flatMap((client, index) => client.monitor.requests.slice(requestCounts[index])
    .filter(request => request.method === "GET" && new URL(request.path, input.baseUrl).pathname === "/api/gateway/workspaces"));
  assert.deepEqual(directoryReads, [], "工作区目录推送后不得回读列表");
  result.workspaceDirectory = { cursor: renamed.body.data.directory_cursor, clients: clients.map(client => client.label), directoryReads };

  result.phase = "cursor-recovery";
  clientB.monitor.setPhase("recovery");
  const recovery = await perf.stage("realtime.cursor-recovery", { client: "B" }, async fields => {
    await waitFor(() => clientB.monitor.pending.size === 0, "活动操作请求结清", 5_000);
    const before = clientB.proxy.activityRecords().length;
    const sessionListResponse = clientB.page.waitForResponse(response => {
      const url = new URL(response.url());
      return response.request().method() === "GET" && url.pathname === "/api/v1/sessions";
    }, { timeout: 5_000 });
    const started = performance.now();
    const old = clientB.proxy.injectActivityCursorGone();
    const sessionsResponse = await sessionListResponse;
    assert.equal(sessionsResponse.status(), 200);
    const sessionsBody = await sessionsResponse.json();
    assert.equal(sessionsBody.request_id, sessionsResponse.headers()["x-request-id"]);
    assert(sessionsBody.data.items.some(session => session.session_id === activity.sessionId),
      "cursor_gone 权威补读必须包含新 Session");
    const next = await waitFor(() => clientB.proxy.activityRecords().length > before
      ? clientB.proxy.activityRecords().at(-1) : null, "活动流以权威 cursor 重订阅", 3_000);
    assert.equal(next.path, ACTIVITY_PATH);
    const ready = await waitFor(() => clientB.proxy.observed.events.find(event =>
      event.subscriptionId === next.subscriptionId && event.event === "ready"), "活动订阅交接当前游标");
    assert(Number.isSafeInteger(ready.cursor) && ready.cursor >= 0);
    await expect(clientB.page.getByTestId(activity.nodeId)).toBeVisible();
    const recoveredMs = performance.now() - started;
    assert(recoveredMs <= 2_000, `旧游标补读并恢复订阅超过 2000ms: ${recoveredMs}`);
    fields.authoritative_reads = 1;
    fields.recovered_ms = Math.round(recoveredMs);
    fields.cursor = ready.cursor;
    return {
      old: compactSubscription(old),
      next: compactSubscription(next),
      cursor: ready.cursor,
      recoveredMs,
      sessionListRequestId: sessionsBody.request_id,
    };
  });
  result.recovery = recovery;
  clientB.monitor.setPhase("steady");

  result.exhaustion = await exhaustionPending;
  clientA.proxy.setManagementMode("pass");
  await command(clientA.page, "workbench.action.closeActiveEditor");
  await expect(panelA).toHaveCount(0);

  result.phase = "idle";
  await waitFor(() => clients.every(client => client.monitor.pending.size === 0), "空闲前业务请求结清", 10_000);
  await sleep(1_000);
  const idleBaselines = clients.map(client => ({
    client,
    requestCount: client.monitor.requests.length,
    subscriptionCount: client.proxy.subscriptions.length,
  }));
  for (const client of clients) client.monitor.setPhase("idle");
  const idleStartedAt = new Date().toISOString();
  await sleep(5_000);
  const idleFinishedAt = new Date().toISOString();
  for (const baseline of idleBaselines) {
    assert.equal(baseline.client.monitor.requests.length, baseline.requestCount,
      `${baseline.client.label} 空闲窗口不得新增业务 HTTP`);
    assert.equal(baseline.client.proxy.subscriptions.length, baseline.subscriptionCount,
      `${baseline.client.label} 空闲窗口不得新增逻辑订阅`);
  }

  assert.deepEqual(result.pageErrors, []);
  for (const client of clients) {
    assert.deepEqual(client.proxy.proxyErrors, []);
    assert.equal(client.proxy.physicalConnections.length, 1,
      `${client.label} 所有逻辑订阅必须共享一个物理 WS`);
    assert(client.proxy.observed.subscriptions.every(subscription => subscription.transport === "websocket"));
    assert(client.proxy.hasActiveObserved(ACTIVITY_PATH));
    assert(client.proxy.hasActiveObserved(CATALOG_PATH));
  }

  const requestAccounting = {};
  for (const phase of ["initialization", "cancellation", "permanent-error", "exhaustion", "activity", "recovery", "idle"]) {
    requestAccounting[phase] = clients.flatMap(client => client.monitor.inPhase(phase));
  }
  assert(requestAccounting.initialization.some(request => request.path === "/api/gateway/health"));
  assert(requestAccounting.initialization.some(request => request.path === "/api/gateway/workspaces?check_health=false"));
  assert(requestAccounting.initialization.some(request => request.path === "/api/v1/workspace"));
  assert.equal(requestAccounting.recovery.filter(request =>
    request.method === "GET" && new URL(request.path, input.baseUrl).pathname === "/api/v1/sessions").length, 1);
  assert(!Object.values(requestAccounting).flat().some(request => request.path.startsWith("/api/v1/session-catalog/events?")));
  assert.deepEqual(requestAccounting.idle, []);
  result.requestAccounting = requestAccounting;
  result.logicalAttemptAccounting = {
    cancellation: clientB.proxy.managementRecords("cancel").length,
    permanentError: clientB.proxy.managementRecords("permanent").length,
    exhaustion: clientA.proxy.managementRecords("exhaust").length,
  };
  result.physicalConnections = Object.fromEntries(clients.map(client => [client.label, client.proxy.physicalConnections.length]));
  result.realtime = Object.fromEntries(clients.map(client => [client.label, {
    subscriptions: client.proxy.subscriptions.map(compactSubscription),
    observed: client.proxy.observed,
  }]));
  result.idle = { startedAt: idleStartedAt, finishedAt: idleFinishedAt, businessHttpRequests: [], logicalSubscriptions: [] };
  result.phase = "workspace-startup";
  result.workspaceStartup = await verifyStartupWait(clientA, clientB, owner);
  result.phase = "complete";
  result.status = "passed";
  await run.writeResult("passed", {
    boundary: result.boundary,
    physicalConnections: result.physicalConnections,
    logicalAttemptAccounting: result.logicalAttemptAccounting,
  });
} catch (error) {
  failure = error;
  result.status = "failed";
  result.error = String(error?.stack ?? error);
  for (const client of clients) {
    try {
      await client.page.screenshot({ path: `${input.artifacts}/${client.label}-failure.png`, fullPage: true });
    } catch (screenshotError) {
      result[`screenshotError${client.label}`] = String(screenshotError);
    }
  }
  try { await run.writeResult("failed", { phase: result.phase, error: result.error }); }
  catch (recordError) { result.resultRecordError = String(recordError); }
} finally {
  const cleanupErrors = [];
  try { await writeFile(input.resultPath, JSON.stringify(result, null, 2) + "\n"); }
  catch (error) { cleanupErrors.push(error); }
  try { await run.close(); }
  catch (error) { cleanupErrors.push(error); }
  if (failure || cleanupErrors.length) {
    throw new AggregateError([...(failure ? [failure] : []), ...cleanupErrors], "实时订阅恢复验收失败");
  }
}
