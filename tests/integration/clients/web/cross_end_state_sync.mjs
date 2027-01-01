import assert from "node:assert/strict";
import { writeFile } from "node:fs/promises";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { chromium } from "playwright";
import { expect } from "playwright/test";
import { applyEdits, modify } from "jsonc-parser";
import { TestRunContext } from "../../../harness/js/run-context.mjs";
import { Perf } from "../../../harness/js/performance.mjs";
import { observePage } from "../../../harness/js/browser-performance.mjs";
import { planChatCalls, testControl } from "../../../support/e2e_control/browser_client.mjs";
import { captureRealtimeSocket, countFileIntentReads, observeRealtime } from "../../../support/workbench/realtime.mjs";
import { observeThreadAvailabilityWire, verifyThreadActionAvailability } from "./thread_action_availability.mjs";
import { workspaceLabels } from "../../../../src/clients/web/src/components/workspace/workspaceOptions.ts";
import { confirmContentCategories } from "./quick_access/default_interactions.mjs";

const required = name => { assert(process.env[name], `缺少 ${name}`); return process.env[name]; };
const base = required("BACKYARD_SYNC_BASE_URL");
const secondary = required("BACKYARD_SYNC_SECONDARY_URL");
const artifacts = required("BACKYARD_SYNC_ARTIFACTS");
const owner = { gatewayId: required("BACKYARD_SYNC_TARGET_GATEWAY"), workspaceId: required("BACKYARD_SYNC_WORKSPACE") };
const headers = { "X-Backyard-Target-Gateway-Id": owner.gatewayId, "X-Backyard-Workspace-Id": owner.workspaceId, "Content-Type": "application/json" };
const context = await TestRunContext.fromTestFile(fileURLToPath(import.meta.url)).prepare();
const perf = new Perf(context, { mode: "core" });
const scope = required("BACKYARD_SYNC_SCOPE");
const contrastPort = process.env.BACKYARD_SYNC_CHROMIUM_CDP_PORT;
const result = { status: "running", phase: "launch", owner, scope,
  fault: scope === "thread_availability" ? "真正停止目标 Backend，并仅延迟精确 Thread 的真实选择帧"
    : scope === "composer_notices" ? "只向 A 现有 Thread 选择订阅注入明确的 403，C 和恢复请求均走真实链路"
    : scope === "messages" ? "真实 POST 已提交后丢弃响应，并暂时阻断原身份 GET；不伪造业务响应" : "第二观察者真实断网后重连；不伪造业务响应" };
const errors = [];
const pages = [];
const closeObservers = [];
const connectionClients = [];
const transcriptFrames = [[], []];
const transcriptSubscriptions = [[], []];
const selectionFrames = [[], []];
const noticeWire = { frames: [[], []], ended: [[], []], active: [] };
const transcriptRequests = { initialize: [], activity: [], recovery: [] };
let transcriptPhase = "initialize";

async function timed(action) {
  const start = performance.now();
  const value = await action();
  return { value, ms: performance.now() - start };
}

async function checkThemes(page, label, selector) {
  await page.waitForFunction(() => performance.getEntriesByName("code/didHandleExtensionPoint/themes", "mark").length > 0);
  for (const [name, scheme] of [["Light Modern", "light"], ["Dark Modern", "dark"]]) {
    const selection = page.evaluate(() => globalThis.workbench.commands.executeCommand("workbench.action.selectTheme"));
    const picker = page.locator(".quick-input-widget");
    await picker.locator("input").fill(name);
    await picker.locator(".quick-input-list .monaco-list-row").filter({ hasText: name }).first().click();
    await selection;
    const contrast = Bun.spawn([
      "timeout", "35", "bash", "-c", 'ulimit -d 4194304; exec "$@"', "bash",
      "bun", "run", "check:theme-contrast", "--", page.url(),
      "--cdp", `http://127.0.0.1:${contrastPort}`, "--selector", selector,
    ], { stdout: "pipe", stderr: "pipe" });
    const [stdout, stderr, exit] = await Promise.all([
      new Response(contrast.stdout).text(), new Response(contrast.stderr).text(), contrast.exited,
    ]);
    await writeFile(path.join(artifacts, `${label}-contrast-${scheme}.log`), stdout + stderr);
    assert.equal(exit, 0, stderr);
    await page.screenshot({ path: path.join(artifacts, `${label}-${scheme}.png`) });
  }
}

async function observeIdle(clients, durationMs = 5000, readCounters) {
  // 等本轮事件的必要补读结清，再按实际请求计数。
  await new Promise(resolve => setTimeout(resolve, 1000));
  const before = await readCounters?.();
  const requests = [];
  const record = request => {
    const { pathname } = new URL(request.url());
    if (!pathname.startsWith("/api/")) return;
    const query = pathname.endsWith("/history") ? request.postDataJSON() : null;
    requests.push({ method: request.method(), path: pathname, client: request.frame().page().url(),
      at: new Date().toISOString(), ...(query ? { direction: query.direction, include: query.include,
        executionId: query.execution_id, turnIds: query.turn_ids } : {}) });
  };
  for (const page of clients) page.on("request", record);
  const startedAt = new Date().toISOString();
  await new Promise(resolve => setTimeout(resolve, durationMs));
  const finishedAt = new Date().toISOString();
  for (const page of clients) page.off("request", record);
  assert.deepEqual(requests, [], "空闲时不得持续产生业务 HTTP 请求，失败与取消也计入");
  return { clients: clients.length, startedAt, finishedAt, businessHttpRequests: requests,
    ...(readCounters ? { before, after: await readCounters() } : {}) };
}

const credentials = new WeakMap();

async function api(page, pathname, init = {}, expectedStatus = 200) {
  let token = credentials.get(page);
  if (!token) {
    token = await page.evaluate(async () => {
      const credential = await fetch("/api/gateway/auth/local-credential");
      if (!credential.ok) throw new Error(`本机认证 ${credential.status}`);
      return (await credential.json()).data.token;
    });
    credentials.set(page, token);
  }
  const value = await page.evaluate(async ({ pathname, init, ownerHeaders, token }) => {
    const start = performance.now();
    const response = await fetch(pathname, { ...init, headers: { ...ownerHeaders, ...init.headers, "X-Local-Token": token } });
    const text = await response.text();
    return { status: response.status, body: JSON.parse(text), requestId: response.headers.get("x-request-id"), bytes: new TextEncoder().encode(text).length, ms: performance.now() - start };
  }, { pathname, init, ownerHeaders: headers, token });
  assert([expectedStatus].flat().includes(value.status), JSON.stringify(value.body));
  assert(value.requestId);
  if (value.body.request_id) assert.equal(value.body.request_id, value.requestId);
  return value;
}

async function open(page, url) {
  await page.goto(url, { waitUntil: "domcontentloaded" });
  await expect(page.locator("#workbench .monaco-workbench")).toBeVisible({ timeout: 30_000 });
  for (const endpoint of ["/api/gateway/health", "/api/gateway/workspaces", "/api/v1/workspace"]) await api(page, endpoint);
}

async function thread(page) {
  await page.waitForFunction(() => typeof globalThis.workbench?.commands?.executeCommand === "function", undefined, { timeout: 30_000 });
  await expect(page.getByTestId(`workspace-node-${JSON.stringify([owner.gatewayId, owner.workspaceId])}`)).toBeVisible({ timeout: 30_000 });
  await page.evaluate(resource => globalThis.workbench.commands.executeCommand("_workbench.open", resource),
    `backyard://${owner.gatewayId}/workspace/${owner.workspaceId}/resources/session/${owner.sessionId}/threads/${owner.threadId}`);
  const pane = page.locator(`section.backyard-thread[data-workspace-id="${owner.workspaceId}"][data-session-id="${owner.sessionId}"][data-thread-id="${owner.threadId}"]`);
  await expect(pane).toBeVisible();
  await expect(pane.getByTestId("composer-input")).toBeEditable();
  return pane;
}

async function slash(pane, command) {
  const input = pane.getByTestId("composer-input");
  await input.fill(command);
  await expect(pane.getByTestId("composer-send")).toBeEnabled();
  await input.press("Enter");
  await expect(input).toHaveValue("");
}

async function showTasks(pane) {
  const trigger = pane.locator('button[data-status-section="tasks"]');
  await expect(trigger).toBeVisible({ timeout: 35_000 });
  if (await trigger.getAttribute("aria-expanded") === "false") await trigger.click();
  return pane.locator('.composer-task-list [role="listitem"]');
}

async function navigation(page, kind, fields, targetThread = owner.threadId) {
  const snapshot = (await api(page, "/api/v1/session-catalog/snapshot")).body.data;
  const intent = { client_operation_id: `op_${crypto.randomUUID().replaceAll("-", "")}`, client_sequence: 1, kind,
    base_catalog_revision: snapshot.catalog_revision, ...fields };
  if (fields.target_node_id) {
    if (kind === "archive_session" || kind === "restore_session") {
      const root = `/api/v1/sessions/${fields.target_node_id}/threads/${targetThread}/selection`;
      intent.expected_revision = (await api(page, root)).body.data.session_node_revision;
    } else {
      const nodes = (await api(page, `/api/v1/session-catalog/export?node_id=${fields.target_node_id}`)).body.data.items;
      intent.expected_revision = nodes.find(node => node.node_id === fields.target_node_id).node_revision;
    }
  }
  await api(page, "/api/v1/session-catalog/operations:enqueue", { method: "POST", body: JSON.stringify({ intents: [intent] }) }, 202);
  let receipt;
  await expect.poll(async () => {
    receipt = (await api(page, `/api/v1/session-catalog/operations?operation_id=${intent.client_operation_id}`)).body.data.items[0];
    return receipt?.state;
  }, { timeout: 30_000, intervals: [30, 60, 120, 250] }).toBe("committed");
  return receipt;
}

let failure;
let availabilityWire;
try {
  const browser = await chromium.launch({
    executablePath: required("PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH"), headless: true,
    args: contrastPort ? [`--remote-debugging-port=${contrastPort}`] : [],
  });
  context.addCleanup("同步验收 Chromium", () => browser.close());
  for (let index = 0; index < 2; index++) {
    const profile = await browser.newContext({ viewport: { width: 1600, height: 1000 } });
    if (scope === "file_route") await profile.addInitScript(countFileIntentReads);
    if (scope === "transcript" && index === 1 || scope === "composer_notices" && index === 0) {
      await profile.addInitScript(captureRealtimeSocket);
    }
    await profile.grantPermissions(["clipboard-read", "clipboard-write"]);
    context.addCleanup(`独立观察者 ${index}`, () => profile.close());
    const page = await profile.newPage();
    pages.push(page);
    if (scope === "connection_recovery") {
      const { trackClient } = await import("./gateway_recovery_check.mjs");
      connectionClients.push(await trackClient(page, result, owner, index));
    }
    if (scope === "thread_availability" && index === 0) availabilityWire = await observeThreadAvailabilityWire(page);
    if (scope === "composer_notices") {
      const isNotice = request => request.path.endsWith("/status-notices/events");
      const monitor = observeRealtime(page, {
        data(request, frame) {
          if (isNotice(request) && frame.event === "notice_state") noticeWire.frames[index].push(frame.data);
        },
        end(request, frame) {
          if (isNotice(request)) noticeWire.ended[index].push({
            request, type: frame?.type ?? "unsubscribe", status: frame?.status,
          });
        },
      });
      noticeWire.active[index] = monitor.active;
      context.addCleanup(`提示观察 ${index}`, monitor.dispose);
    }
    if (scope === "transcript") {
      page.on("request", request => {
        const pathname = new URL(request.url()).pathname;
        assert(!pathname.includes("/message-streams/availability"), pathname);
        if (pathname.endsWith("/history") || pathname.endsWith("/bootstrap")) {
          transcriptRequests[transcriptPhase].push({ index, pathname, body: request.postDataJSON() });
        }
      });
      const isTranscript = request => new URL(request.url).pathname.endsWith("/transcript/events");
      const monitor = observeRealtime(page, {
        subscribe(request) {
          assert(!request.path.includes("/message-stream"), request.path);
          if (isTranscript(request)) transcriptSubscriptions[index].push(request.path);
        },
        data(request, frame) {
          if (isTranscript(request) && frame.type === "event") transcriptFrames[index].push(frame);
          if (frame.event === "thread_selection" && request.headers["x-backyard-workspace-id"] === owner.workspaceId
            && frame.data.session_id === owner.sessionId && frame.data.thread_id === owner.threadId
            && frame.data.session_node_revision != null && frame.data.thread_catalog_revision != null) {
            selectionFrames[index].push(frame);
          }
        },
      });
      context.addCleanup(`正文流观察 ${index}`, monitor.dispose);
    }
    if (scope === "file_route") {
      const report = { ready: [], closed: [], subscriptions: [] };
      const isFileRoot = request => new URL(request.url).pathname === "/api/v1/workspace/files/events"
        && !JSON.parse(request.body ?? "{}").operation_ids?.length
        && request.headers["x-backyard-workspace-id"] === owner.workspaceId;
      const monitor = observeRealtime(page, {
        subscribe(request) { report.subscriptions.push(new URL(request.url).pathname); },
        data(request, frame) {
          if (isFileRoot(request) && frame.event === "ready") report.ready.push(request.subscription_id);
        },
        end(request, frame) {
          if (isFileRoot(request)) report.closed.push({ id: request.subscription_id, status: frame?.status ?? null });
        },
      });
      result.fileSubscriptions ??= [];
      result.fileSubscriptions.push(report);
      context.addCleanup(`目录流观察 ${index}`, monitor.dispose);
    }
    page.on("pageerror", error => errors.push(String(error)));
    const observer = await observePage(page, perf, profile);
    if (observer.close) {
      let observing = true;
      const close = async () => { if (observing) { observing = false; await observer.close(); } };
      closeObservers[index] = close;
      context.addCleanup(`页面观测 ${index}`, close);
    }
  }
  result.phase = "target-initialization";
  result.initialization = (await timed(() => Promise.all([open(pages[0], base), open(pages[1], secondary)]))).ms;
  const created = (await api(pages[0], "/api/v1/sessions", { method: "POST", body: JSON.stringify({ title: "跨端同步验收", agent_id: "default" }) })).body.data;
  owner.sessionId = created.session_id;
  owner.threadId = (await api(pages[0], `/api/v1/sessions/${owner.sessionId}/main-thread`)).body.data.thread_id;
  const opened = await timed(() => Promise.all(pages.map(thread)));
  const [first, second] = opened.value;
  result.sessionReadyMs = opened.ms;
  if (scope === "connection_recovery") {
    const { checkConnections } = await import("./gateway_recovery_check.mjs");
    await checkConnections({ pages, first, second, owner, result, api, timed, observeIdle, thread, showTasks,
      testControl, clients: connectionClients, checkThemes: contrastPort ? checkThemes : undefined });
  }

  if (scope === "file_route") {
    result.phase = "file-route-ready";
    const root = (await api(pages[0], "/api/v1/workspace/files/roots")).body.data.workspace_uri;
    const fileTrees = [first, second].map(pane => pane.getByRole("tree", { name: "工作区文件树", exact: true }));
    const rootStreams = result.fileSubscriptions;
    for (const [index, pane] of [first, second].entries()) {
      const resources = pane.getByRole("button", { name: "切换会话资源", exact: true });
      if (await resources.getAttribute("aria-expanded") !== "true") await resources.click();
      await pane.getByRole("tab", { name: "文件", exact: true }).click();
      const button = fileTrees[index].locator(`button[data-file-uri=${JSON.stringify(root)}]`);
      await expect(button).toBeEnabled();
      if (await button.getAttribute("aria-expanded") !== "true") await button.click();
    }
    await expect.poll(() => rootStreams.every(report => report.ready.length > 0)).toBe(true);
    const ready = rootStreams.map(report => report.ready.length);
    const ownerPath = required("BACKYARD_SYNC_WORKSPACE_PATH");
    const before = "before-ssh-reconnect.txt";
    await writeFile(path.join(ownerPath, before), "替换 SSH 连接前的外部变化\n", { flag: "wx" });
    for (const tree of fileTrees) await expect(tree.getByText(before, { exact: true })).toBeVisible();

    result.phase = "file-route-reconnect";
    const workspaces = (await api(pages[0], "/api/gateway/workspaces")).body.data.items;
    const target = workspaces.find(item => item.gateway_id === owner.gatewayId && item.workspace_id === owner.workspaceId);
    assert.equal(target.remote_gateways.length, 1);
    const connection = target.remote_gateways[0].gateway_connection_id;
    const previous = rootStreams[0].ready.at(-1);
    // 手动恢复会保留健康隧道。先核实没有重复订阅，再中断装具持有的 A→B 转发。
    const healthy = await api(pages[0], `/api/gateway/remote-gateways/${connection}/reconnect`, { method: "POST" });
    expect(rootStreams.map(report => report.ready.length)).toEqual(ready);
    expect(rootStreams[0].closed.some(stream => stream.id === previous)).toBe(false);
    await testControl({ action: "process", name: "file-route", operation: "interrupt" });
    await expect.poll(() => rootStreams[0].closed.some(stream => stream.id === previous), { timeout: 30_000 }).toBe(true);
    const replacement = await api(pages[0], `/api/gateway/remote-gateways/${connection}/reconnect`, { method: "POST" });
    assert(replacement.body.data.items.some(item => item.gateway_id === owner.gatewayId && item.workspace_id === owner.workspaceId));
    await expect.poll(() => rootStreams[0].ready.length, { timeout: 30_000 }).toBeGreaterThan(ready[0]);
    const after = "after-ssh-reconnect.txt";
    await writeFile(path.join(ownerPath, after), "同一目录在新 SSH 连接下继续观察\n", { flag: "wx" });
    for (const tree of fileTrees) await expect(tree.getByText(after, { exact: true })).toBeVisible();
    result.fileRoute = { reopened: true, healthyRequestId: healthy.requestId, requestId: replacement.requestId, connection,
      otherSubscriptionUnchanged: rootStreams[1].ready.length === ready[1] };

    result.fileRouteIdle = [];
    for (const split of [false, true]) {
      if (split) {
        await pages[0].evaluate(() => globalThis.workbench.commands.executeCommand("workbench.action.splitEditorRight"));
        await expect(first).toHaveCount(2);
        await expect(first.first().getByTestId("composer-input")).toBeEditable();
        await expect(first.last().getByTestId("composer-input")).toBeEditable();
      }
      result.phase = split ? "file-route-split-idle" : "file-route-independent-idle";
      // 文件和 Trace 的分屏初始化归入交互阶段，所有计数使用同一空闲窗口。
      const { before, after, ...idle } = await observeIdle(pages, 60_000, async () => ({
        intentReads: await Promise.all(pages.map(page => page.evaluate(() => globalThis.fileIntentReads))),
        subscriptions: rootStreams.map(stream => stream.subscriptions.length),
      }));
      const reopened = rootStreams.map((stream, index) => stream.subscriptions.slice(before.subscriptions[index], after.subscriptions[index]));
      const intentReads = after.intentReads.map((count, index) => count - before.intentReads[index]);
      result.fileRouteIdle.push({ ...idle, split, reopened, intentReads });
      assert.deepEqual(reopened, [[], []], "空闲观察不应重建逻辑订阅");
      assert.deepEqual(intentReads, [0, 0], "空闲观察不应扫描本地文件待办");
    }
  }

  if (scope === "goal_catalog") {
    result.phase = "goal-sync";
    // 暂停 Goal 经产品入口创建，后续真实编辑不会启动不属于本用例的自主执行。
    const goalPath = `/api/v1/sessions/${owner.sessionId}/goal`;
    const goalReadPath = `/api/v1/persistent-tasks?session_id=${encodeURIComponent(owner.sessionId)}`;
    const readGoal = async page => (await api(page, goalReadPath)).body.data.session_goal;
    const empty = await readGoal(pages[0]);
    await api(pages[0], goalPath, { method: "PUT", body: JSON.stringify({
      operation_id: `op_${crypto.randomUUID().replaceAll("-", "")}`, expected_control_revision: empty.control_revision,
      objective: "待编辑的暂停目标", status: "paused",
    }) });
    const firstGoal = await showTasks(first);
    const secondGoal = await showTasks(second);
    await expect(firstGoal).toContainText("待编辑的暂停目标", { timeout: 35_000 });
    await slash(first, "/goal edit");
    const editor = pages[0].getByRole("dialog", { name: "编辑会话目标", exact: true });
    await editor.getByRole("textbox").fill("跨 Gateway 同步目标");
    await editor.getByRole("button", { name: "保存会话目标", exact: true }).click();
    await expect(editor).toHaveCount(0);
    for (const row of [firstGoal, secondGoal]) await expect(row).toContainText("跨 Gateway 同步目标", { timeout: 35_000 });
    await expect(secondGoal).toContainText("暂停", { timeout: 35_000 });
    const before = (await readGoal(pages[0]));
    const operation = { operation_id: `op_${crypto.randomUUID().replaceAll("-", "")}`, expected_control_revision: before.control_revision, objective: "CAS 已应用目标", status: "paused" };
    const applied = (await api(pages[0], goalPath, { method: "PUT", body: JSON.stringify(operation) })).body.data;
    await api(pages[1], goalPath, { method: "PUT", body: JSON.stringify({ ...operation, operation_id: `op_${crypto.randomUUID().replaceAll("-", "")}`, objective: "不得覆盖的旧版本" }) }, 409);
    const retried = (await api(pages[1], goalPath, { method: "PUT", body: JSON.stringify(operation) })).body.data;
    assert.equal(retried.control_revision, applied.control_revision);
    for (const row of [firstGoal, secondGoal]) await expect(row).toContainText("CAS 已应用目标", { timeout: 35_000 });
    await slash(first, "/goal clear");
    for (const row of [firstGoal, secondGoal]) await expect(row).toHaveCount(0, { timeout: 35_000 });
    result.goal = { original: before.control_revision, applied: applied.control_revision, final: (await readGoal(pages[1])) };

    result.phase = "observer-reconnect";
    await pages[1].context().setOffline(true);
    const disconnected = await pages[1].evaluate(async () => {
      try { await fetch("/api/gateway/health"); return false; }
      catch { return true; }
    });
    assert(disconnected, "第二观察者必须确实断网");
    const disconnectedVersion = (await readGoal(pages[0])).control_revision;
    await api(pages[0], goalPath, { method: "PUT", body: JSON.stringify({
      operation_id: `op_${crypto.randomUUID().replaceAll("-", "")}`, expected_control_revision: disconnectedVersion,
      objective: "断网期间提交的目标", status: "paused",
    }) });
    await pages[1].context().setOffline(false);
    await expect(await showTasks(second)).toContainText("断网期间提交的目标", { timeout: 35_000 });
    await slash(first, "/goal clear");
    for (const row of [firstGoal, secondGoal]) await expect(row).toHaveCount(0, { timeout: 35_000 });
    result.reconnect = { actualNetworkFailure: disconnected, converged: true };

    result.phase = "catalog-mutations";
    const rename = await navigation(pages[0], "rename_node", { target_node_id: owner.sessionId, name: "两端确认后的名称" });
    const nodeId = `catalog-node-${JSON.stringify([owner.gatewayId, owner.workspaceId])}-${owner.sessionId}`;
    for (const page of pages) await expect(page.getByTestId(nodeId)).toContainText("两端确认后的名称", { timeout: 35_000 });
    const folder = await navigation(pages[0], "create_folder", { name: "同步目标目录", parent_node_id: null });
    const folderId = folder.created_node_id;
    assert(folderId, JSON.stringify(folder));
    const moved = await navigation(pages[0], "move_node", { target_node_id: owner.sessionId, parent_node_id: folderId });
    result.catalog = { rename, folder, moved };
    for (const page of pages) {
      const pageResult = await api(page, `/api/v1/session-catalog/children?parent_node_id=${folderId}&minimum_catalog_revision=${moved.committed_catalog_revision}`);
      assert(pageResult.body.data.catalog_revision >= moved.committed_catalog_revision);
      assert(pageResult.body.data.items.some(item => item.node_id === owner.sessionId));
      const folderNode = page.getByTestId(`catalog-node-${JSON.stringify([owner.gatewayId, owner.workspaceId])}-${folderId}`);
      await expect(folderNode).toBeVisible({ timeout: 35_000 });
      // 当前会话由产品目录定位链自动展开新祖先；此时再点 chevron 会把它折叠。
      await expect(page.getByTestId(nodeId)).toContainText("两端确认后的名称", { timeout: 35_000 });
    }

    result.phase = "warm-measurements";
    result.samples = {};
    for (const endpoint of [goalReadPath, `/api/v1/sessions/${owner.sessionId}/pending-requests?thread_id=${owner.threadId}`, `/api/v1/session-catalog/children?parent_node_id=${folderId}`]) {
      const samples = [];
      for (let index = 0; index < 21; index++) samples.push(await perf.stage("sync.warm-api", { path: endpoint, sample: index }, () => api(pages[0], endpoint)));
      result.samples[endpoint] = { first: samples[0], warm: samples.slice(1) };
    }
    result.scale = {
      workspaces: (await api(pages[0], "/api/gateway/workspaces")).body.data.items.length,
      catalogNodes: (await api(pages[0], "/api/v1/session-catalog/export")).body.data.items.length,
      scope: "单Session、单目录、空Goal／pending队列；不代表深历史或大型目录",
    };
    result.navigation = [];
    for (let index = 0; index < 21; index++) {
      const measured = await perf.stage("sync.navigation", { sample: index }, () => timed(async () => {
        await perf.stage("sync.navigation.close", {}, async () => {
          await pages[0].evaluate(() => globalThis.workbench.commands.executeCommand("workbench.action.closeActiveEditor"));
          await expect(first).toHaveCount(0);
        });
        const directory = await timed(async () => {
          const responses = [];
          for (const endpoint of ["/api/gateway/workspaces", "/api/v1/workspace", `/api/v1/session-catalog/children?parent_node_id=${folderId}`]) {
            responses.push(await perf.stage("sync.navigation.api", { path: endpoint }, () => api(pages[0], endpoint)));
          }
          return responses.map(({ ms, bytes, requestId }) => ({ ms, bytes, requestId }));
        });
        await perf.stage("sync.navigation.locate", {}, () => expect(pages[0].getByTestId(nodeId)).toBeVisible());
        const composer = await timed(async () => {
          await perf.stage("sync.navigation.click", {}, () => pages[0].getByTestId(nodeId)
            .getByRole("button", { name: "查看会话 两端确认后的名称", exact: true }).click());
          // 按浏览器绘制帧采样可见且可编辑的准确 Thread，避免把 Locator 的退避计入界面耗时。
          const ready = await perf.stage("sync.navigation.editable", {}, () => pages[0].waitForFunction(owner => {
            const thread = document.querySelector(`section.backyard-thread[data-workspace-id="${owner.workspaceId}"][data-session-id="${owner.sessionId}"][data-thread-id="${owner.threadId}"]`);
            const input = thread?.querySelector(".backyard-react-surface")?.shadowRoot
              ?.querySelector('textarea[data-testid="composer-input"]:enabled:not([readonly])');
            return input?.checkVisibility({ visibilityProperty: true }) && input.getBoundingClientRect().height > 0;
          }, owner, { polling: "raf" }));
          await ready.dispose();
        });
        return { directoryMs: directory.ms, composerMs: composer.ms, hops: directory.value };
      }));
      await expect(first.getByTestId("composer-input")).toBeEditable();
      result.navigation.push({ ms: measured.ms, ...measured.value });
    }
  }
  if (scope === "messages") {
    result.phase = "message-response-loss";
    await testControl({ action: "plan_model", session_id: owner.sessionId, thread_id: owner.threadId,
      interactions: JSON.parse(required("BACKYARD_SYNC_MODEL_INTERACTIONS")) });
    const messagePath = `/api/v1/sessions/${owner.sessionId}/threads/${owner.threadId}/messages`;
    let acceptance;
    let posts = 0;
    let blockQuery = true;
    const fault = async route => {
      const request = route.request();
      const pathname = new URL(request.url()).pathname;
      if (pathname === messagePath && request.method() === "POST") {
        posts++;
        const actual = await route.fetch();
        assert.equal(actual.status(), 200, await actual.text());
        acceptance = (await actual.json()).data;
        await route.abort("failed");
      } else if (blockQuery && pathname.includes(`/threads/${owner.threadId}/message-submissions/`)) await route.abort("failed");
      else await route.continue();
    };
    await pages[0].route("**/api/v1/**", fault);
    await first.getByTestId("composer-input").fill("响应丢失仍使用原操作身份 A");
    await first.getByTestId("composer-input").press("Enter");
    await first.getByTestId("composer-input").fill("后来编辑的草稿 B");
    await expect.poll(() => acceptance, { timeout: 30_000 }).toBeTruthy();
    const recovery = first.getByLabel("消息接收对账", { exact: true });
    await expect(recovery).toContainText("响应丢失仍使用原操作身份 A");
    await expect(first.getByTestId("composer-input")).toHaveValue("后来编辑的草稿 B");
    blockQuery = false;
    await pages[0].reload({ waitUntil: "domcontentloaded" });
    const restored = await thread(pages[0]);
    await expect(restored.getByLabel("消息接收对账", { exact: true })).toHaveCount(0, { timeout: 35_000 });
    await expect(restored.getByTestId("composer-input")).toHaveValue("后来编辑的草稿 B");
    await expect(restored).toContainText("原身份消息只执行一次。", { timeout: 35_000 });
    await expect(second).toContainText("原身份消息只执行一次。", { timeout: 35_000 });
    const recovered = (await api(pages[1], `${messagePath.replace(/\/messages$/, "")}/message-submissions/${acceptance.operation_id}`)).body.data.accepted;
    assert.equal(recovered.job_id, acceptance.job_id);
    assert.equal(posts, 1);
    await pages[0].unroute("**/api/v1/**", fault);
    result.message = { acceptance, recovered, posts, draftBPreserved: true };
  }
  if (scope === "transcript") {
    const root = `/api/v1/sessions/${owner.sessionId}/threads/${owner.threadId}`;
    result.phase = "transcript-initial-subscription";
    await expect.poll(() => transcriptFrames.map(frames => frames[0]?.event)).toEqual(
      ["transcript.history_version", "transcript.history_version"],
    );
    assert.deepEqual(transcriptSubscriptions.map(entries => entries.length), [1, 1]);
    transcriptPhase = "activity";

    const plan = async (tag, reply, usage) => (await planChatCalls(owner.sessionId, owner.threadId, [{ label: tag, text: reply, usage }],
      "e2e-stub-model", required("BACKYARD_SYNC_MODEL_ENDPOINT") + "/chat/completions"))[0];
    const send = async tag => {
      const input = first.getByTestId("composer-input");
      await input.fill(tag);
      await expect(first.getByTestId("composer-send")).toBeEnabled();
      const posted = pages[0].waitForResponse(response => response.request().method() === "POST"
        && new URL(response.url()).pathname === root + "/messages");
      await input.press("Enter");
      const response = await posted;
      assert.equal(response.status(), 200, await response.text());
      return (await response.json()).data;
    };
    const display = async (pane, reply) => {
      const value = pane.getByText(reply, { exact: true });
      await expect(value).toBeVisible({ timeout: 35_000 });
      await expect(value).toHaveCount(1);
    };
    const settled = async (index, jobId) => await expect.poll(() => transcriptFrames[index].some(frame =>
      frame.event === "stream.completed" && frame.data.job_id === jobId), { timeout: 35_000 }).toBe(true);

    result.phase = "transcript-send";
    const firstReply = "原订阅送达首轮正文";
    await planChatCalls(owner.sessionId, owner.threadId, [{
      label: "正文观察首轮", reasoning: "首轮的中间过程", text: firstReply,
    }], "e2e-stub-model", required("BACKYARD_SYNC_MODEL_ENDPOINT") + "/chat/completions");
    for (const pane of [first, second]) await pane.locator(".native-thread-conversation").evaluate((element, reply) => {
      const observation = {};
      const root = element.getRootNode();
      const observer = new MutationObserver(() => {
        // 运行中的过程可以暂时折叠。只在 UI 首次显示成功终态时采样。
        const completed = root.querySelector(".chat-turn[data-turn-id] .chat-turn-activity .chat-thinking-toggle .codicon-check");
        if (!completed) return;
        const toggle = completed.closest(".chat-thinking-toggle");
        const turn = toggle.closest(".chat-turn");
        observation.turnId = turn.dataset.turnId;
        observation.expanded = toggle.getAttribute("aria-expanded");
        observation.replies = [...turn.querySelectorAll(".chat-markdown")].filter(node =>
          !node.closest(".chat-turn-activity") && node.textContent.trim() === reply).length;
        observer.disconnect();
      });
      observer.observe(root, { subtree: true, childList: true, attributes: true, attributeFilter: ["class", "aria-expanded"], characterData: true });
      window.firstTranscriptSettlement = observation;
    }, firstReply);
    const firstRun = await send("正文观察首轮");
    await Promise.all([display(first, firstReply), display(second, firstReply)]);
    await settled(0, firstRun.job_id);
    await settled(1, firstRun.job_id);
    const firstTurn = pane => pane.locator(`.chat-turn[data-turn-id="${firstRun.turn_id}"]`);
    const processToggle = pane => firstTurn(pane).locator(".chat-turn-activity .chat-thinking-toggle").first();
    await Promise.all([first, second].map(pane => expect(processToggle(pane)).toHaveAttribute("aria-expanded", "false")));
    result.transcriptSettlement = await Promise.all(pages.map(page => page.evaluate(() => window.firstTranscriptSettlement)));
    assert.deepEqual(result.transcriptSettlement, [0, 1].map(() => ({ turnId: firstRun.turn_id, expanded: "false", replies: 1 })));
    await processToggle(first).click();
    await expect(processToggle(first)).toHaveAttribute("aria-expanded", "true");
    await expect(processToggle(second)).toHaveAttribute("aria-expanded", "false");
    assert.deepEqual(transcriptSubscriptions.map(entries => entries.length), [1, 1]);
    await pages[0].evaluate(() => globalThis.workbench.commands.executeCommand("workbench.action.splitEditorRight"));
    await expect(first).toHaveCount(2);
    await expect(first.last().getByTestId("composer-input")).toBeEditable();
    result.transcriptIdle = await observeIdle(pages, 60_000);
    assert.deepEqual(transcriptSubscriptions.map(entries => entries.length), [1, 1]);
    await pages[0].evaluate(() => globalThis.workbench.commands.executeCommand("workbench.action.closeActiveEditor"));
    await expect(first).toHaveCount(1);

    result.phase = "transcript-missed-settlements";
    await pages[1].context().setOffline(true);
    await pages[1].evaluate(() => window.observedRealtimeSocket.close());
    const frameCount = transcriptFrames[1].length;
    const disconnectedJobs = [];
    for (const number of [1, 2]) {
      const reply = `断线期间权威结果 ${number}`;
      await plan(`断线期间消息 ${number}`, reply);
      const job = await send(`断线期间消息 ${number}`);
      disconnectedJobs.push(job.job_id);
      await settled(0, job.job_id);
      await display(first, reply);
    }
    assert.equal(transcriptFrames[1].length, frameCount);
    const latestVersion = frames => frames.findLast(frame => frame.event === "transcript.history_version");
    const scheduleSettlements = (index, jobId) => transcriptFrames[index].filter(frame =>
      frame.event === "transcript.settled" && frame.data.job_id === jobId);
    await expect.poll(() => latestVersion(transcriptFrames[0])?.data.active_turn_stream_id).toBeNull();
    const lastJobId = disconnectedJobs.at(-1);
    await expect.poll(() => scheduleSettlements(0, lastJobId).length).toBe(1);
    const idleVersion = latestVersion(transcriptFrames[0]);
    transcriptPhase = "recovery";
    await pages[1].context().setOffline(false);
    await Promise.all([display(second, "断线期间权威结果 1"), display(second, "断线期间权威结果 2")]);
    assert(transcriptSubscriptions[1].length >= 2);
    assert(transcriptRequests.recovery.every(request => !request.pathname.endsWith("/bootstrap")),
      "已确认的 Thread 衔接历史窗口，不重新初始化整个会话");
    await expect.poll(() => scheduleSettlements(1, lastJobId).length).toBe(1);
    assert.equal(scheduleSettlements(0, lastJobId).length, 1);
    result.transcriptRecovery = { idleVersion: idleVersion.data, lastJobId, requests: [...transcriptRequests.recovery] };

    result.phase = "transcript-resume-same-turn";
    const phase = "model.response_ready";
    const [lostCall, nextCall] = await planChatCalls(owner.sessionId, owner.threadId, [
      { label: "transcript-before-restart", text: "重启前未交付" },
      { label: "transcript-after-restart", text: "继续原轮次完成" },
    ], "e2e-stub-model", required("BACKYARD_SYNC_MODEL_ENDPOINT") + "/chat/completions");
    await testControl({ action: "arm", operation_id: lostCall, phase });
    await testControl({ action: "arm", operation_id: nextCall, phase });
    const composer = first.getByTestId("composer-input");
    const sendButton = first.getByTestId("composer-send");
    const attachment = first.locator("input.composer-file-input");
    const draft = "后端离线时编辑的草稿";
    const submissionRequests = [];
    pages[0].on("request", request => {
      if (request.method() === "POST" && [root + "/messages", root + "/attachments",
        `${root}/threads/${owner.threadId}/messages`, "/api/v1/workspace/files/transfers/attachments", "/api/v1/jobs/control"]
        .includes(new URL(request.url()).pathname)) submissionRequests.push(request);
    });
    let resumed;
    try {
      const original = await send("跨进程继续的原消息");
      await testControl({ action: "acknowledged", operation_id: lostCall, phase });
      const opened = (frames, jobId) => frames.find(frame => frame.event === "stream.opened" && frame.data.job_id === jobId)?.data;
      await expect.poll(() => transcriptFrames.map(frames => opened(frames, original.job_id)?.turn_id))
        .toEqual([original.turn_id, original.turn_id]);
      const oldStream = opened(transcriptFrames[0], original.job_id);
      const controlPath = `/api/v1/jobs/control?session_id=${owner.sessionId}&thread_id=${owner.threadId}`;
      const change = (action, pause) => api(pages[0], controlPath, { method: "POST", body: JSON.stringify({
        action, ...(action === "pause" ? { operation_id: crypto.randomUUID().replaceAll("-", "") }
          : { expected_execution_id: pause.execution_id, expected_pause_id: pause.pause_id }),
      }) });
      const pausedControl = (await change("pause")).body.data;
      expect(pausedControl.execution_id).toBe(oldStream.execution_id);
      await expect(attachment).toBeEnabled();
      await composer.fill("停机前草稿");
      const mountedComposer = await composer.elementHandle();
      const killed = await testControl({ action: "process", name: "b", operation: "kill" });
      const status = first.locator('[data-status-section="availability"]:not(:has(.codicon-lock))');
      await expect(status).toHaveText("会话状态", { timeout: 20_000 });
      await expect(first.locator('[data-status-panel="availability"] p')).toContainText("仍可编辑草稿");
      await expect(first.locator('[data-status-section="availability"]:has(.codicon-lock)')).toHaveCount(0);
      await expect(composer).toBeEditable();
      await expect(composer).toHaveValue("停机前草稿");
      await expect(attachment).toBeDisabled();
      // 加号也提供离线可用的语音设置，上传权限由实际附件动作决定。
      await first.locator("#attachButton").click();
      await expect(pages[0].getByRole("menuitem", { name: "添加附件", exact: true })).toBeDisabled();
      await expect(pages[0].getByRole("menuitem", { name: "配置语音", exact: true })).toBeEnabled();
      await pages[0].keyboard.press("Escape");
      await expect(sendButton).toHaveAttribute("aria-disabled", "true");
      await api(pages[0], "/api/gateway/health");
      const beforeDraftAttempt = submissionRequests.length;
      await composer.fill(draft);
      await composer.press("Enter");
      await composer.press("Control+Enter");
      await sendButton.evaluate(button => button.click());
      await expect(composer).toHaveValue(draft);
      const oldSelectionCount = selectionFrames[0].length;
      const started = await testControl({ action: "process", name: "b", operation: "start" });
      const restart = { ...started, before_pid: killed.before_pid };
      assert.notEqual(restart.before_pid, restart.after_pid);
      // 可恢复传输靠原 WS 重订阅；终止的观察则使用 Composer 中明确的重试入口。
      if (await status.isVisible() && await status.getAttribute("aria-expanded") === "false") await status.click();
      const retry = first.locator('[data-status-panel="availability"]').getByRole("button", { name: "重试同步" });
      await expect.poll(async () => selectionFrames[0].length > oldSelectionCount || await retry.isVisible(),
        { timeout: 25_000 }).toBe(true);
      if (await retry.isVisible()) await retry.click();
      await expect.poll(() => selectionFrames[0].length, { timeout: 25_000 }).toBeGreaterThan(oldSelectionCount);
      await expect(status).toHaveCount(0);
      await expect(attachment).toBeEnabled();
      await expect(composer).toHaveValue(draft);
      assert(await composer.evaluate((element, original) => element === original, mountedComposer),
        "后端掉线和恢复不得替换输入框");
      assert.equal(submissionRequests.length, beforeDraftAttempt, "离线发送或重连后自动提交了草稿");
      await mountedComposer.dispose();
      const firstRead = await api(pages[0], controlPath);
      const control = firstRead.body.data;
      assert.equal(control.session_id, owner.sessionId);
      assert.equal(control.thread_id, owner.threadId);
      assert.equal(control.execution_id, oldStream.execution_id);
      assert.equal(control.state, "paused");
      assert.equal(control.job_id, null);
      // 计时到浏览器读完并解析真实 Gateway 的响应。暂停门保持原执行，使暖读的负载一致。
      const warm = [];
      for (let index = 0; index < 20; index++) {
        const { body, ...sample } = await api(pages[0], controlPath);
        assert.deepEqual(body.data, control);
        warm.push(sample);
      }
      const { body: _firstBody, ...firstSample } = firstRead;
      result.threadControlReads = { first: firstSample, warm, owner,
        state: control.state };
      await change("resume", pausedControl);
      await testControl({ action: "acknowledged", operation_id: nextCall, phase });
      resumed = (await api(pages[0], controlPath)).body.data;
      assert(resumed.job_id);
      await expect.poll(() => transcriptFrames.map(frames => opened(frames, resumed.job_id)?.turn_id), { timeout: 35_000 })
        .toEqual([original.turn_id, original.turn_id]);
      const newStream = opened(transcriptFrames[0], resumed.job_id);
      assert.notEqual(newStream.turn_stream_id, oldStream.turn_stream_id);
      assert.notEqual(newStream.execution_id, oldStream.execution_id);
      assert.equal(newStream.payload.started_at, oldStream.payload.started_at);
      for (const pane of [first, second]) {
        await expect(pane.locator(`.chat-turn[data-turn-id="${original.turn_id}"]`)).toHaveCount(1);
        await expect(pane.getByText("重启前未交付", { exact: true })).toHaveCount(0);
      }
      result.transcriptResume = { restart, turnId: original.turn_id, originalStream: oldStream.turn_stream_id,
        newStream: newStream.turn_stream_id, originalExecution: oldStream.execution_id, newExecution: newStream.execution_id };
    } finally {
      await testControl({ action: "release", operation_id: lostCall, phase });
      await testControl({ action: "release", operation_id: nextCall, phase });
    }
    await Promise.all([display(first, "继续原轮次完成"), display(second, "继续原轮次完成")]);
    await Promise.all([settled(0, resumed.job_id), settled(1, resumed.job_id)]);
    result.phase = "transcript-send-recovered-draft";
    await plan(draft, "断线草稿已手动发送");
    await expect(sendButton).toBeEnabled();
    const countPosts = () => submissionRequests.filter(request => new URL(request.url()).pathname === root + "/messages").length;
    const beforeManualSend = countPosts();
    const receipt = pages[0].waitForResponse(response => response.request().method() === "POST"
      && new URL(response.url()).pathname === root + "/messages");
    await composer.press("Enter");
    const posted = await receipt;
    assert.equal(posted.status(), 200, await posted.text());
    const payload = await posted.json();
    assert.equal(posted.headers()["x-request-id"], payload.request_id);
    await Promise.all([display(first, "断线草稿已手动发送"), display(second, "断线草稿已手动发送")]);
    await Promise.all([settled(0, payload.data.job_id), settled(1, payload.data.job_id)]);
    assert.equal(countPosts(), beforeManualSend + 1);
    result.offlineComposer = { draft, recoveredJob: payload.data.job_id, requestId: payload.request_id, postedOnce: true };

    result.phase = "transcript-goal-before-first-item";
    transcriptPhase = "activity";
    const gate = await plan("transcript-goal", "Goal 正文已交付", { input: 100, output: 5 });
    await testControl({ action: "arm", operation_id: gate, phase: "model.response_ready" });
    try {
      const before = transcriptFrames.map(frames => frames.length);
      const goal = (await api(pages[0], `/api/v1/persistent-tasks?session_id=${owner.sessionId}`)).body.data.session_goal;
      await api(pages[0], `/api/v1/sessions/${owner.sessionId}/goal`, { method: "PUT", body: JSON.stringify({
        operation_id: `op_${crypto.randomUUID().replaceAll("-", "")}`, expected_control_revision: goal.control_revision,
        objective: "独立 Goal 正文验收", token_budget: 1, status: "active",
      }) });
      await testControl({ action: "acknowledged", operation_id: gate, phase: "model.response_ready" });
      await expect.poll(() => transcriptFrames.map((frames, index) => frames.slice(before[index])
        .find(frame => frame.event === "stream.opened")?.data.payload.started_at)).toEqual([expect.any(String), expect.any(String)]);
      for (const pane of [first, second]) {
        await expect(pane.locator(".chat-turn").last().locator(".chat-activity-duration").first()).toBeVisible();
        await expect(pane.getByText("Goal 正文已交付", { exact: true })).toHaveCount(0);
      }
      await closeObservers[0]?.();
      await pages[0].context().close();
    } finally {
      await testControl({ action: "release", operation_id: gate, phase: "model.response_ready" });
    }
    await display(second, "Goal 正文已交付");
    result.transcriptRequests = transcriptRequests;
    result.transcriptSubscriptions = transcriptSubscriptions;
  }
  if (scope === "thread_availability") {
    result.phase = "thread-action-availability";
    result.availability = await verifyThreadActionAvailability({
      page: pages[0], first, owner, api, openThread: thread, wire: availabilityWire,
      interactions: JSON.parse(required("BACKYARD_SYNC_MODEL_INTERACTIONS")),
      local: { gatewayId: required("BACKYARD_SYNC_LOCAL_GATEWAY"), workspaceId: required("BACKYARD_SYNC_LOCAL_WORKSPACE") },
    });
  }
  if (scope === "composer_notices") {
    result.phase = "composer-notices-confirm";
    const root = `/api/v1/sessions/${owner.sessionId}/threads/${owner.threadId}`;
    const summary = pane => pane.locator('[data-status-section="system"]');
    const failure = pane => pane.locator('[data-status-panel="system"]').getByText('子 Agent 执行 · 处理失败');
    const produceNotice = async label => {
      const reply = `${label} 已完成`;
      await planChatCalls(owner.sessionId, owner.threadId, [
        { label, calls: [{ id: label, name: "task", arguments: { description: "验证跨 Gateway 失败提示", agent_id: "missing-test-agent" } }] },
        { label: `${label}-completed`, text: reply },
      ], "e2e-stub-model", required("BACKYARD_SYNC_MODEL_ENDPOINT") + "/chat/completions");
      const accepted = pages[0].waitForResponse(response => response.request().method() === "POST"
        && new URL(response.url()).pathname === root + "/messages");
      await slash(first, label);
      const response = await accepted;
      assert.equal(response.status(), 200, await response.text());
      const { job_id: job } = (await response.json()).data;
      assert(job, "提示场景必须启动自己的 Job");
      // 回复字节在终态之前就可见；归档前先核对执行已完成，避免中断最后一轮。
      await expect.poll(async () => (await api(pages[0], "/api/v1/jobs/" + job)).body.data.status,
        { timeout: 35_000 }).toBe("completed");
      await expect(first.getByText(reply, { exact: true })).toBeVisible({ timeout: 35_000 });
      for (const pane of [first, second]) await expect(summary(pane)).toHaveText("提示 1", { timeout: 25_000 });
    };
    await produceNotice("notice-across-gateways");
    await summary(first).click();
    const confirmed = pages[0].waitForResponse(response => response.request().method() === "PUT"
      && new URL(response.url()).pathname === root + "/status-notices/acknowledged");
    await first.locator('[data-status-panel="system"]').getByRole("button", { name: "关闭提示" }).click();
    const response = await confirmed;
    assert.equal(response.status(), 200, await response.text());
    const receipt = (await response.json()).data;
    assert.equal(receipt.acknowledged_ids.length, 1);
    for (const pane of [first, second]) await expect(summary(pane)).toHaveCount(0);
    await expect.poll(() => noticeWire.frames[1].at(-1)?.acknowledged_ids).toEqual(receipt.acknowledged_ids);
    const body = JSON.stringify({ notice_ids: receipt.acknowledged_ids });
    await produceNotice("notice-readable-while-archived");
    await summary(first).click();
    await expect(failure(first)).toBeVisible();
    await navigation(pages[1], "archive_session", { target_node_id: owner.sessionId });
    await expect(first.getByTestId("composer-input")).toBeHidden();
    await expect(first.getByText("notice-readable-while-archived 已完成", { exact: true })).toBeVisible();
    await expect(summary(first)).toHaveText("提示 1");
    if (await summary(first).getAttribute("aria-expanded") === "false") await summary(first).click();
    await expect(failure(first)).toBeVisible();
    await expect(first.locator('[data-status-panel="system"]').getByRole("button", { name: "关闭提示" })).toHaveCount(0);
    const archived = await api(pages[1], root + "/status-notices/state", { method: "POST", body });
    assert.deepEqual(archived.body.data.acknowledged_ids, receipt.acknowledged_ids);
    await navigation(pages[1], "restore_session", { target_node_id: owner.sessionId });
    for (const pane of [first, second]) {
      await expect(pane.getByTestId("composer-input")).toBeEditable();
      await expect(summary(pane)).toHaveText("提示 1");
    }

    // 已配对的直连不再按旧 federation.read 规则授权。在原订阅边界注入明确拒绝，
    // 与 archive_route 实际移除连接分开验证，不改另一端，也不伪造成功的响应。
    result.phase = "composer-notices-revoke";
    const marker = "notice-readable-while-archived 已完成";
    if (await summary(first).getAttribute("aria-expanded") !== "true") await summary(first).click();
    await expect(failure(first)).toBeVisible();
    const current = () => [...noticeWire.active[0].keys()];
    const selection = current().find(request => request.path ===
      `/api/v1/sessions/${owner.sessionId}/control/events?thread_id=${owner.threadId}`);
    const priorNotices = current().filter(request => request.path === root + "/status-notices/events");
    assert(selection && priorNotices.length);
    const blockedWrites = [];
    const record = request => {
      if (request.method() === "PUT" && new URL(request.url()).pathname === root + "/status-notices/acknowledged") {
        blockedWrites.push(request.url());
      }
    };
    pages[0].on("request", record);
    const denial = { type: "error", subscription_id: selection.subscription_id, status: 403,
      message: "验收中撤销该 Thread 访问", request_id: "controlled-selection-denied" };
    await pages[0].evaluate(frame => window.observedRealtimeSocket.dispatchEvent(
      new MessageEvent("message", { data: JSON.stringify(frame) })), denial);
    await expect(first.getByText(marker, { exact: true })).toHaveCount(0);
    await expect(failure(first)).toHaveCount(0);
    await expect.poll(() => priorNotices.every(request => !noticeWire.active[0].has(request))).toBe(true);
    await expect(second.getByText(marker, { exact: true })).toBeVisible();
    await expect(summary(second)).toHaveText("提示 1");
    await expect(first.getByRole("button", {name:"关闭提示"})).toHaveCount(0);
    assert.deepEqual(blockedWrites, []);
    pages[0].off("request", record);
    result.phase = "composer-notices-restore-authorization";
    const availability = first.locator('[data-status-section="availability"]');
    if (await availability.getAttribute("aria-expanded") !== "true") await availability.click();
    await first.getByRole("button", { name: "重试同步" }).click();
    await expect(first.getByText(marker, { exact: true })).toBeVisible({ timeout: 25_000 });
    await expect(summary(first)).toHaveText("提示 1");
    await expect(summary(first)).toHaveAttribute("aria-expanded", "false");
    await expect(failure(first)).toBeHidden();
    result.composerNotices = { confirmedRequestId: response.headers()["x-request-id"], archivedAndRestored: true,
      injectedSelectionStatus: denial.status, blockedWrites, revokedObservation: true, survivingObservation: true,
      recoveredWithoutReopeningDetail: true };
  }
  if (scope === "archive") {
    const pageSize = 24;
    const root = `/api/v1/sessions/${owner.sessionId}`;
    const main = owner.threadId;
    const interactions = JSON.parse(required("BACKYARD_SYNC_MODEL_INTERACTIONS"));
    const expectReply = async (pane, content) => {
      const turn = pane.locator(".chat-turn").filter({ hasText: content });
      await expect(turn.getByText("原身份消息只执行一次。", { exact: true })).toBeVisible({ timeout: 35_000 });
    };
    const send = async (page, pane, threadId, content) => {
      await testControl({ action: "plan_model", session_id: owner.sessionId, thread_id: threadId, interactions });
      const input = pane.getByTestId("composer-input");
      await input.fill(content);
      await expect(pane.getByTestId("composer-send")).toBeEnabled({ timeout: 15_000 });
      const posted = page.waitForResponse(response => response.request().method() === "POST"
        && new URL(response.url()).pathname === `${root}/threads/${threadId}/messages`);
      await pane.getByTestId("composer-send").click();
      const accepted = await posted;
      assert.equal(accepted.status(), 200, await accepted.text());
      const { job_id: job } = (await accepted.json()).data;
      await expect.poll(async () => (await api(page, "/api/v1/jobs/" + job)).body.data.status, { timeout: 35_000 }).toBe("completed");
      await expectReply(pane, content);
    };
    const sample = async endpoints => {
      result.samples = {};
      for (const endpoint of endpoints) {
        const samples = [];
        for (let index = 0; index <= 20; index++) {
          const { ms, bytes, requestId, status } = await api(pages[0], endpoint);
          samples.push({ ms, bytes, requestId, status });
        }
        result.samples[endpoint] = { first: samples[0], warm: samples.slice(1) };
      }
    };
    result.phase = "archive-fork";
    await send(pages[0], first, main, "待归档的原消息");
    await first.locator(".chat-user-bubble").filter({ hasText: "待归档的原消息" }).click({ button: "right" });
    await expect(pages[0].getByRole("menuitem", { name: "分支选项…", exact: true })).toBeVisible();
    const [quickResponse] = await Promise.all([
      pages[0].waitForResponse(response => response.request().method() === "POST"
        && new URL(response.url()).pathname === root + "/fork-context"),
      pages[0].getByRole("menuitem", { name: "分支到子会话", exact: true }).click({ delay: 120 }),
    ]);
    assert.equal(quickResponse.status(), 200, await quickResponse.text());
    const quickResult = (await quickResponse.json()).data;
    assert.notEqual(quickResult.session.session_id, owner.sessionId);
    assert.equal(quickResult.creation_kind, "new_session_main");
    assert.equal(quickResult.goal_id, null);
    const quickPane = pages[0].locator(`section.backyard-thread[data-thread-id="${quickResult.thread_id}"]`);
    await expect(quickPane.getByTestId("composer-input")).toBeEditable();
    await expect(quickPane).toContainText("待归档的原消息");
    await expect(quickPane).not.toContainText("原身份消息只执行一次。");
    await thread(pages[0]);
    // 先归档真实 Fork 生成的子会话，父会话操作仍遵循目录的后代约束。
    const { session_id: forkedSession } = quickResult.session;
    await navigation(pages[0], "archive_session", { target_node_id: forkedSession }, quickResult.thread_id);
    const point = (await api(pages[0], root + "/fork-source-point")).body.data;
    const fork = async key => (await api(pages[0], root + "/fork-context", { method: "POST", body: JSON.stringify({
      idempotency_key: key, source_uri: point.source_uri, source_view_id: point.source_view_id,
      source_view_revision: point.source_view_revision, anchor_item_id: point.anchor_item_id,
      target_container_uri: point.child_container_uri, mode: "view_prefix_fork", creation_kind: "new_child_thread",
    }) })).body.data.thread_id;
    const child = await fork("archive-product-child"), sibling = await fork("archive-product-sibling");
    const directory = root + "/thread-directory";
    const setArchive = async (threadId, archived, page = pages[0], verifyReplay = true) => {
      const path = `${root}/threads/${threadId}`;
      const selected = (await api(page, path + "/selection")).body.data;
      const payload = {
        operation_id: `op_${crypto.randomUUID().replaceAll("-", "")}`, archived,
        expected_session_node_revision: selected.session_node_revision,
        expected_thread_catalog_revision: selected.thread_catalog_revision,
      };
      const write = (body = payload, status = 200) => api(page, path + "/archival",
        { method: "PUT", body: JSON.stringify(body) }, status);
      let operation = (await write()).body.data.operation;
      assert.equal(operation.operation_id, payload.operation_id);
      if (operation.state !== "committed") await expect.poll(async () => {
        operation = (await write()).body.data.operation;
        return operation.state;
      }, { intervals: [20, 50, 100] }).toBe("committed");
      if (verifyReplay) await write({ ...payload, archived: !archived }, 409);
    };
    for (const name of ["分支甲", "分支乙"]) {
      await navigation(pages[0], "create_folder", { name, parent_node_id: owner.sessionId });
    }
    const branch = async () => {
      const { catalog_revision: revision } = (await api(pages[0], "/api/v1/session-catalog/version")).body.data;
      return `/api/v1/session-catalog/children?limit=1&parent_node_id=${owner.sessionId}&minimum_catalog_revision=${revision}`;
    };
    const branchPage = (await api(pages[0], await branch())).body.data;
    assert(branchPage.cursor, JSON.stringify(branchPage));
    const saved = (await api(pages[0], directory + "?limit=1")).body.data.cursor;
    assert(saved);
    result.phase = "archive-thread-picker";
    await pages[0].setViewportSize({ width: 760, height: 850 });
    const menu = pages[0].locator(".backyard-search-dropdown");
    const filter = menu.getByRole("combobox");
    const firstMenu = await timed(async () => {
      await first.locator(".native-thread-picker").click();
      await expect(filter).toBeFocused();
      await expect(menu.getByRole("option").filter({ hasText: "主线程" })).toBeVisible();
    });
    const candidate = menu.getByRole("option").filter({ hasText: child });
    const filtered = await timed(async () => {
      await filter.fill(child);
      await expect(candidate).toBeVisible();
      // 目标也可能已在初始页内，等筛选完成再计时和选择。
      await expect(menu.getByRole("option")).toHaveCount(2);
    });
    const domRows = await menu.getByRole("option").count();
    const picked = await timed(async () => {
      await expect(filter).toBeFocused();
      const candidateId = await candidate.getAttribute("id");
      assert(candidateId);
      if (await filter.getAttribute("aria-activedescendant") !== candidateId) {
        await filter.press("ArrowDown");
      }
      await expect(filter).toHaveAttribute("aria-activedescendant", candidateId);
      await filter.press("Enter");
      const pane = pages[0].locator(`section.backyard-thread[data-thread-id="${child}"]`);
      await expect(pane.getByTestId("composer-input")).toBeEditable();
      return pane;
    });
    result.threadPicker = { firstMs: firstMenu.ms, filterMs: filtered.ms, ms: picked.ms,
      domRows, child, sibling, width: 760, keyboard: true };
    await pages[0].setViewportSize({ width: 1600, height: 1000 });
    const childMessage = "归档前可从搜索定位的独立子线程正文";
    await send(pages[0], picked.value, child, childMessage);
    await picked.value.getByTestId("composer-input").fill("归档期间保留的草稿");
    owner.threadId = child;
    const remote = await thread(pages[1]);
    await remote.getByTestId("composer-input").fill("另一个浏览器的独立草稿");
    result.phase = "archive-thread-observers";
    const quick = pages[0].locator(".quick-input-widget");
    await pages[0].evaluate(query => globalThis.workbench.commands.executeCommand("workbench.action.quickOpen", "content " + query), childMessage);
    await quick.locator('[data-quick-input-id="content-category-message"]').click();
    await confirmContentCategories(quick, ["message"]);
    const threadUri = `backyard-thread://${owner.gatewayId}/${owner.workspaceId}/${owner.sessionId}/${child}`;
    const oldHit = quick.locator(`[data-quick-input-id^="${threadUri}#"]`).filter({ hasText: childMessage });
    await expect(oldHit).toHaveCount(1);
    await remote.getByRole("button", { name: "切换会话资源", exact: true }).click();
    await remote.getByRole("tab", { name: "线程", exact: true }).click();
    const archivalRoute = `**${root}/threads/${child}/archival`;
    let droppedArchiveResponse = false;
    await pages[1].route(archivalRoute, async route => {
      const response = await route.fetch();
      assert.equal(response.status(), 200);
      droppedArchiveResponse = true;
      await route.abort("failed");
    }, { times: 1 });
    await remote.locator(`article[data-thread-id="${child}"] .child-thread-main`).click({ button: "right" });
    await pages[1].getByRole("menuitem", { name: "归档线程", exact: true }).click({ delay: 150 });
    await expect(remote).toContainText("线程已归档", { timeout: 15_000 });
    assert(droppedArchiveResponse);
    await remote.getByRole("button", { name: "切换会话资源", exact: true }).click();
    await oldHit.click();
    await expect(picked.value.locator(".chat-message-location mark")).toHaveText(childMessage);
    await picked.value.getByRole("button", { name: "关闭定位原文", exact: true }).click();
    const freshSearch = await api(pages[0], "/api/v1/sessions/history/search", {
      method: "POST", body: JSON.stringify({ query: childMessage }),
    });
    assert.deepEqual(freshSearch.body.data.items, []);
    for (const pane of [picked.value, remote]) {
      await expect(pane).toContainText("线程已归档");
      await expect(pane.getByTestId("composer-input")).toBeHidden();
      await expect(pane.locator(".native-thread-picker .codicon-archive")).toBeVisible();
    }
    await api(pages[0], directory + "?limit=1&cursor=" + encodeURIComponent(saved), {}, 409);
    const active = (await api(pages[0], directory)).body.data.items;
    assert(active.some(item => item.thread_id === sibling));
    assert(!active.some(item => item.thread_id === child));
    const summaries = (await api(pages[0], root + "/child-threads")).body.data.items;
    assert.deepEqual(summaries.map(item => item.thread_id), [sibling]);
    // 在丢失响应的同一标签上反向操作，必须一次恢复而非重发归档。
    await remote.getByRole("button", { name: "恢复线程", exact: true }).click();
    await expect(remote.getByTestId("composer-input")).toHaveValue("另一个浏览器的独立草稿");
    await setArchive(child, true);
    await expect(remote).toContainText("线程已归档");
    result.phase = "archive-scale-setup";
    const archivedThreads = [], archivedSessions = [forkedSession];
    for (let index = 0; index <= pageSize; index++) {
      const threadId = await fork("archive-scale-thread-" + index);
      await setArchive(threadId, true, pages[0], false);
      archivedThreads.push(threadId);
    }
    for (let index = 1; index <= pageSize; index++) {
      const session = (await api(pages[0], "/api/v1/sessions", {
        method: "POST", body: JSON.stringify({ title: `归档分页样本 ${index}` }),
      })).body.data;
      const { thread_id: mainId } = (await api(pages[0], `/api/v1/sessions/${session.session_id}/main-thread`)).body.data;
      await navigation(pages[0], "archive_session", { target_node_id: session.session_id }, mainId);
      archivedSessions.push(session.session_id);
    }
    result.dataset = { archivedThreads: archivedThreads.length, archivedSessions: archivedSessions.length, pageSize };
    await sample([directory, directory + "?scope=archived", "/api/v1/session-catalog/archived?limit=" + pageSize]);
    assert.deepEqual((await api(pages[0], root + "/child-threads")).body.data.items.map(item => item.thread_id), [sibling]);
    result.phase = "archive-thread-pagination";
    await picked.value.getByRole("button", { name: "切换会话资源", exact: true }).click();
    await picked.value.getByRole("tab", { name: "线程", exact: true }).click();
    const threads = picked.value.locator(".child-thread-panel");
    const threadPage = await timed(async () => {
      await threads.getByRole("button", { name: "已归档线程", exact: true }).click();
      await expect(threads.locator("article[data-thread-id]")).toHaveCount(pageSize);
    });
    const nextThreads = await timed(async () => {
      await threads.getByRole("button", { name: "加载更多", exact: true }).click();
      await expect(threads.locator("article[data-thread-id]")).toHaveCount(archivedThreads.length + 1);
    });
    const threadFilter = threads.getByRole("searchbox");
    await threadFilter.fill(child);
    await expect(threads.locator("article[data-thread-id]")).toHaveCount(1);
    await expect(threads.locator(`article[data-thread-id="${child}"]`)).toBeVisible();
    await picked.value.getByRole("button", { name: "切换会话资源", exact: true }).click();
    await pages[1].context().setOffline(true);
    await expect.poll(() => pages[1].evaluate(async () => {
      try { await fetch("/api/gateway/health"); return false; } catch { return true; }
    })).toBe(true);
    await picked.value.getByRole("button", { name: "恢复线程", exact: true }).click();
    await expect(picked.value.getByTestId("composer-input")).toHaveValue("归档期间保留的草稿");
    await pages[1].context().setOffline(false);
    await expect(remote.getByTestId("composer-input")).toHaveValue("另一个浏览器的独立草稿", { timeout: 35_000 });
    result.phase = "archive-session-observers";
    owner.threadId = main;
    const row = pages[0].getByTestId(`catalog-node-${JSON.stringify([owner.gatewayId, owner.workspaceId])}-${owner.sessionId}`);
    await expect(row).toBeVisible();
    await row.getByText("跨端同步验收", { exact: true }).click({ button: "right" });
    await pages[0].getByRole("menuitem", { name: "归档会话", exact: true }).click();
    await expect(row).toHaveCount(0);
    await expect(remote).toContainText("会话已归档");
    await api(pages[0], await branch(), {}, 404);
    const workspace = pages[0].getByTestId(`workspace-node-${JSON.stringify([owner.gatewayId, owner.workspaceId])}`);
    await workspace.click({ button: "right" });
    const archive = pages[0].locator(".archive-session-list");
    const archiveHeader = pages[0].locator(".pane-header").filter({ hasText: "已归档会话" });
    await expect(archiveHeader).toHaveAttribute("aria-expanded", "false");
    const sessionPage = await timed(async () => {
      await pages[0].getByRole("menuitem", { name: "已归档会话", exact: true }).click();
      await expect(archiveHeader).toHaveAttribute("aria-expanded", "true");
      await expect(archive.locator(".archive-session-row")).toHaveCount(pageSize);
      await expect(archive.locator(".archive-session-row").first()).toContainText("跨端同步验收");
      await expect(archive.locator(".archive-session-row").nth(1)).toContainText(`归档分页样本 ${pageSize}`);
    });
    const nextSessions = await timed(async () => {
      await archive.getByRole("button", { name: "加载更多", exact: true }).click();
      await expect(archive.locator(".archive-session-row")).toHaveCount(archivedSessions.length + 1);
    });
    const archiveFilter = archive.getByRole("searchbox");
    await archiveFilter.fill("不存在的会话");
    await expect(archive).toContainText("没有匹配的归档会话");
    await archiveFilter.fill(owner.sessionId);
    await expect(archive).toContainText("跨端同步验收");
    await archive.getByRole("button", { name: "恢复会话", exact: true }).click();
    await expect(remote.getByTestId("composer-input")).toHaveValue("另一个浏览器的独立草稿");
    await expect(row).toBeVisible();
    await api(pages[0], (await branch()) + "&cursor=" + encodeURIComponent(branchPage.cursor), {}, 409);
    await archiveHeader.click();
    await expect(archive).toHaveCount(0);
    await send(pages[1], remote, child, "恢复后从原标签发送");
    await expectReply(picked.value, "恢复后从原标签发送");
    result.archivePages = {
      threads: { firstMs: threadPage.ms, nextMs: nextThreads.ms, domRows: archivedThreads.length + 1 },
      sessions: { firstMs: sessionPage.ms, nextMs: nextSessions.ms, domRows: archivedSessions.length + 1 },
    };
    result.archive = { restoredDrafts: true, oldCursorRejected: true, oldSearchHitLocated: true,
      reopenedThroughSameLabel: true, recoveredAfterLostArchiveResponse: true };
    await thread(pages[1]);
  }

  if (scope === "archive_route") {
    result.phase = "archive-connection-fixtures";
    const pageSize = 24;
    const archivedSessions = [];
    for (let index = 0; index <= pageSize; index++) {
      const { session_id, thread_id } = (await api(pages[0], "/api/v1/sessions", {
        method: "POST", body: JSON.stringify({ title: `归档分页样本 ${index}` }),
      })).body.data;
      await navigation(pages[0], "archive_session", { target_node_id: session_id }, thread_id);
      archivedSessions.push(session_id);
    }
    result.phase = "archive-connection-selection";
    const page = pages[0];
    const workspaceKey = JSON.stringify([owner.gatewayId, owner.workspaceId]);
    const localKey = JSON.stringify([required("BACKYARD_SYNC_LOCAL_GATEWAY"), required("BACKYARD_SYNC_LOCAL_WORKSPACE")]);
    const workspace = page.getByTestId(`workspace-node-${workspaceKey}`);
    const archive = page.locator(".archive-session-list");
    const archiveHeader = page.locator(".pane-header").filter({ hasText: "已归档会话" });
    const workspaceDirectory = (await api(page, "/api/gateway/workspaces")).body.data.items;
    const originalWorkspace = workspaceDirectory.find(item => item.gateway_id === owner.gatewayId && item.workspace_id === owner.workspaceId);
    const [originalConnection] = originalWorkspace.remote_gateways;
    const catalogRoots = "/api/v1/session-catalog/roots";
    await expect.poll(async () => (await api(page, catalogRoots)).body.data.sync.source).toBe("gateway_mirror");
    const added = await api(page, "/api/gateway/remote-gateways", { method: "POST", body: JSON.stringify({
      name: "归档第二条连接", connection_id: originalConnection.gateway_connection_id, remote_gateway_port: originalConnection.remote_gateway_port,
    }) });
    const projection = added.body.data.items.find(item => item.gateway_id === owner.gatewayId && item.workspace_id === owner.workspaceId);
    const alternate = projection.remote_gateways.find(item => item.gateway_connection_id !== originalConnection.gateway_connection_id);
    assert(alternate);
    const connectionId = alternate.gateway_connection_id;
    const routeHeader = "x-backyard-gateway-connection-id";
    const explicitCatalog = await api(page, catalogRoots, { headers: { [routeHeader]: connectionId } });
    assert.equal(explicitCatalog.body.data.sync.workspace_id, owner.workspaceId);
    result.explicitCatalogRequestId = explicitCatalog.requestId;
    const selection = archive.locator(".archive-workspace-select");
    const local = added.body.data.items.find(item => JSON.stringify([item.gateway_id, item.workspace_id]) === localKey);
    assert(local);
    const localLabel = workspaceLabels(added.body.data.items)(local);
    const option = name => page.getByRole("option").filter({ has: page.getByText(name, { exact: true }) });
    const readMatches = response => new URL(response.url()).pathname === "/api/v1/session-catalog/archived";
    const firstPageOn = connection => page.waitForResponse(response =>
      readMatches(response) && response.request().headers()[routeHeader] === connection && response.ok());
    const receipts = [];
    const mutations = request => {
      if (new URL(request.url()).pathname !== "/api/v1/session-catalog/operations:enqueue") return;
      for (const intent of request.postDataJSON().intents) {
        receipts.push({ kind: intent.kind, node: intent.target_node_id, connection: request.headers()[routeHeader] });
      }
    };
    page.on("request", mutations);
    const ambiguous = page.waitForResponse(response => readMatches(response) && !response.request().headers()[routeHeader]);
    await workspace.click({ button: "right" });
    await page.getByRole("menuitem", { name: "已归档会话", exact: true }).click();
    const ambiguity = await ambiguous;
    assert.equal(ambiguity.status(), 409);
    assert.match((await ambiguity.json()).detail, /工作区远端连接不能唯一确定/);
    await expect(archive.getByRole("alert")).toBeVisible();
    await selection.click();
    await expect(option(alternate.name)).toHaveCount(1);
    await page.keyboard.press("Escape");

    const select = async connection => {
      const read = firstPageOn(connection);
      await selection.click();
      await option(projection.remote_gateways.find(item => item.gateway_connection_id === connection).name).click();
      return read;
    };
    await select(originalConnection.gateway_connection_id);
    const rows = archive.locator(".archive-session-row");
    const originalTitle = await rows.first().locator("button").first().innerText();
    const openOn = (sessionId, connection) => page.waitForResponse(response =>
      new URL(response.url()).pathname === `/api/v1/sessions/${sessionId}` &&
      response.request().headers()[routeHeader] === connection && response.ok());
    const originalOpen = openOn(archivedSessions.at(-1), originalConnection.gateway_connection_id);
    await rows.first().locator("button").first().click();
    await originalOpen;
    await select(connectionId);
    const alternateOpen = openOn(archivedSessions.at(-2), connectionId);
    await rows.nth(1).locator("button").first().click();
    await alternateOpen;
    const originalTab = page.getByRole("tab", { name: originalTitle, exact: false });
    await originalTab.click();
    await expect(selection).toContainText(alternate.name);
    const nextRead = page.waitForResponse(response => readMatches(response)
      && new URL(response.url()).searchParams.has("cursor") && response.request().headers()[routeHeader] === connectionId);
    await archive.getByRole("button", { name: "加载更多", exact: true }).click();
    assert((await nextRead).ok());
    await expect(rows).toHaveCount(archivedSessions.length);

    if (contrastPort) {
      await archive.evaluate(element => { element.getRootNode().host.dataset.archiveContrastScope = ""; });
      await checkThemes(page, "archive", "[data-archive-contrast-scope] >> .archive-session-list");
    }

    const archiveSamples = [];
    for (let index = 0; index <= 20; index++) {
      const { body, ms, bytes, requestId } = await api(page, "/api/v1/session-catalog/archived?limit=24",
        { headers: { [routeHeader]: connectionId } });
      assert.equal(body.data.items.length, pageSize);
      assert.equal(body.data.items[0].session_id, archivedSessions.at(-1));
      archiveSamples.push({ ms, bytes, requestId });
    }
    result.archiveSamples = { rows: archivedSessions.length, first: archiveSamples[0], warm: archiveSamples.slice(1) };

    result.phase = "archive-connection-late-page";
    const requested = Promise.withResolvers();
    const release = Promise.withResolvers();
    const settled = Promise.withResolvers();
    const holdOldPage = async route => {
      const response = await route.fetch();
      assert(response.ok());
      requested.resolve();
      await release.promise;
      try {
        await route.fulfill({ response });
      } catch (error) {
        if (!/aborted|already handled|invalid interception/i.test(String(error))) throw error;
      } finally {
        settled.resolve();
      }
    };
    const heldPath = "**/api/v1/session-catalog/archived?limit=24&query=late-archive-route";
    await page.route(heldPath, holdOldPage, { times: 1 });
    await archive.getByRole("searchbox").fill("late-archive-route");
    try {
      await requested.promise;
      await selection.click();
      await option(localLabel).click();
      await expect(archive).toContainText("没有归档会话");
    } finally {
      release.resolve();
    }
    await settled.promise;
    await expect(selection).toContainText(localLabel);
    await expect(archive).toContainText("没有归档会话");
    await expect(rows).toHaveCount(0);
    await select(connectionId);

    result.phase = "archive-connection-rejoin";
    // 健康隧道不会更换登记。主动检索同一目标，核对请求归属和页面可操作性。
    const reconnected = await api(page, `/api/gateway/remote-gateways/${connectionId}/reconnect`, { method: "POST" });
    assert(reconnected.body.data.items.some(item => item.remote_gateways.some(route => route.gateway_connection_id === connectionId)));
    const reconnectRead = firstPageOn(connectionId);
    await archive.getByRole("searchbox").fill("归档分页样本");
    await reconnectRead;
    await expect(rows).toHaveCount(pageSize);
    await rows.nth(1).getByRole("button", { name: "恢复会话", exact: true }).click();
    await expect.poll(() => receipts).toContainEqual({ kind: "restore_session", node: archivedSessions.at(-2), connection: connectionId });
    await expect(rows.filter({ hasText: `归档分页样本 ${pageSize - 1}` })).toHaveCount(0);

    result.phase = "archive-connection-delete-confirmation";
    await rows.first().getByRole("button", { name: "删除会话", exact: true }).click();
    const confirmation = page.getByRole("dialog", { name: "永久删除会话" });
    await expect(confirmation).toBeVisible();
    // 模态确认仍打开时交付改选事件，验证提交沿确认发起时冻结的归属。
    await selection.dispatchEvent("click");
    await option(originalConnection.name).dispatchEvent("click");
    await expect(selection).toContainText(originalConnection.name);
    await confirmation.getByRole("button", { name: "删除", exact: true }).click();
    await expect.poll(() => receipts).toContainEqual({ kind: "delete_session", node: archivedSessions.at(-1), connection: connectionId });
    await expect(rows.filter({ hasText: originalTitle })).toHaveCount(0);

    // 确认激活后的编辑器已订阅。打开途中被撤销会由宿主直接拒绝，无法检验存活的订阅。
    const retiredThread = page.locator(`section.backyard-thread[data-session-id="${archivedSessions.at(-2)}"]`);
    await expect(retiredThread.getByTestId("composer-input")).toBeEditable();
    result.phase = "archive-connection-revoked";
    await select(connectionId);
    await expect.poll(async () => {
      const removed = await api(page, `/api/gateway/remote-gateways/${connectionId}`, { method: "DELETE" }, [200, 409]);
      if (removed.status === 409) assert.match(removed.body.detail, /连接仍有活动请求|仍有代理引用的工作区运行时/);
      return removed.status;
    }, { timeout: 10_000 }).toBe(200);
    // 删除登记后客户端已拒绝新读取，不能把查询改投仍健康的另一条连接。
    const status = retiredThread.locator('[data-status-section="availability"]');
    await expect(status).toBeVisible();
    if (await status.getAttribute("aria-expanded") !== "true") await status.click();
    await expect(retiredThread.locator('[data-status-panel="availability"]')).toContainText("会话读取权限已撤销");
    await expect(retiredThread.locator("input.composer-file-input")).toBeDisabled();
    const popups = await page.locator(".notifications-toasts .notification-list-item-message")
      .filter({hasText:"实时观察目标或授权已变化"}).allTextContents();
    result.routeInvalidation = { popups, sessionId: archivedSessions.at(-2) };
    assert(popups.length <= 1, JSON.stringify(popups));
    const removedReads = [];
    const trackRemoved = request => {
      const url = new URL(request.url());
      if (url.pathname === "/api/v1/session-catalog/archived" && url.searchParams.get("query") === "检查原连接失效") {
        removedReads.push(request.headers()[routeHeader]);
      }
    };
    page.on("request", trackRemoved);
    await archive.getByRole("searchbox").fill("检查原连接失效");
    await expect(archive.getByRole("alert")).toContainText("Gateway 连接已变化");
    await expect(selection).not.toContainText(originalConnection.name);
    await expect(rows).toHaveCount(0);
    await archiveHeader.click();
    await expect(archive).toHaveCount(0);
    page.off("request", trackRemoved);
    assert.deepEqual(removedReads, []);
    page.off("request", mutations);
    result.archiveRoutes = { workspaceKey, connectionId, original: originalConnection.gateway_connection_id, receipts,
      ambiguousRejected: true, reopened: true, appliedAfterSelectionChanged: true, selectedRouteRevoked: true, latePageIgnored: true };
  }
  if (scope === "queue_configuration") {
    result.phase = "queue-sync";
    const controlPath = `/api/v1/jobs/control?session_id=${owner.sessionId}&thread_id=${owner.threadId}`;
    const control = (await api(pages[0], controlPath)).body.data;
    await api(pages[0], controlPath, { method: "POST", body: JSON.stringify({ action: "pause", operation_id: crypto.randomUUID().replaceAll("-", "") }) });
    const queue = pane => pane.locator('.chat-pending-composer-item[role="listitem"]');
    for (const message of ["排队消息 A", "排队消息 B", "排队消息 C"]) {
      await first.getByTestId("composer-input").fill(message);
      await first.getByTestId("composer-input").press("Enter");
      for (const pane of [first, second]) await expect(queue(pane).last()).toContainText(message);
    }
    for (const pane of [first, second]) await expect(queue(pane)).toHaveCount(3);
    await expect(first.locator('[data-status-section="queue"]')).toHaveAttribute("aria-expanded", "true");
    const observingQueue = second.locator('[data-status-section="queue"]');
    await expect(observingQueue).toHaveAttribute("aria-expanded", "false");
    await observingQueue.click();
    const order = pane => queue(pane).locator('.chat-pending-composer-item-content').allTextContents();
    const lostReorder = async route => {
      const request = route.request(), pathname = new URL(request.url()).pathname;
      if (pathname.endsWith(`/threads/${owner.threadId}/pending-requests/order`)
          || request.method() === "GET" && pathname === `/api/v1/sessions/${owner.sessionId}/pending-requests`) await route.abort("failed");
      else await route.continue();
    };
    await pages[0].route("**/api/v1/**", lostReorder);
    await queue(first).nth(2).locator('.chat-pending-drag-handle').press("Alt+ArrowUp");
    await expect.poll(() => order(first)).toEqual(["排队消息 A", "排队消息 B", "排队消息 C"]);
    await expect(queue(first).nth(2).locator('.chat-pending-drag-handle')).toBeEnabled();
    await pages[0].unroute("**/api/v1/**", lostReorder);
    await queue(first).nth(2).locator('.chat-pending-drag-handle').press("Alt+ArrowUp");
    for (const pane of [first, second]) await expect.poll(() => order(pane)).toEqual(["排队消息 A", "排队消息 C", "排队消息 B"]);
    const withdraw = row => row.getByRole("button", { name: "撤回排队消息", exact: true }).click();
    await withdraw(queue(second).nth(1));
    for (const pane of [first, second]) await expect.poll(() => order(pane)).toEqual(["排队消息 A", "排队消息 B"]);
    await pages[1].context().setOffline(true);
    await withdraw(queue(first).nth(0));
    await expect(queue(first)).toHaveCount(1);
    await pages[1].context().setOffline(false);
    await expect.poll(() => order(second)).toEqual(["排队消息 B"]);
    result.queue = { failedReorderRestored: true, reordered: true, withdrawn: true, offlineRecovered: true };

    result.phase = "configuration-sync";
    const sourceKey = "workspace_root_mutable_override";
    const sourcePath = `/api/v1/config/sources/${sourceKey}`;
    const before = (await api(pages[0], sourcePath)).body.data;
    for (const page of pages) await page.evaluate(location => globalThis.workbench.commands.executeCommand("backyard.settings.openSource", { location }),
      { version: 2, gateway_id: owner.gatewayId, workspace_id: owner.workspaceId, source_key: sourceKey, name: "跨端配置" });
    const changed = applyEdits(before.jsonc, modify(before.jsonc, ["settings", "workspace", "ui", "auto_summarize"], !before.effective.ui.auto_summarize,
      { formattingOptions: { insertSpaces: true, tabSize: 2 } })) + "\n// 跨端配置同步标记\n";
    const saved = (await api(pages[0], sourcePath, { method: "PUT", body: JSON.stringify({
      gateway_id: owner.gatewayId, workspace_id: owner.workspaceId, source_key: sourceKey, jsonc: changed,
      base_file_digest: before.file_digest, base_layer_revision: before.layer_revision, base_layer_digest: before.layer_digest,
      expected_active_revision: before.active_revision, expected_active_digest: before.active_digest,
      idempotency_key: `sync_${crypto.randomUUID()}`,
    }) })).body.data;
    assert(saved.edit.source_saved);
    for (const page of pages) await expect.poll(async () => {
      const editor = page.locator('.editor-group-container.active .editor-instance:visible .monaco-editor .view-lines').last();
      await editor.click();
      await page.keyboard.press("Control+A");
      await page.keyboard.press("Control+C");
      return page.evaluate(() => navigator.clipboard.readText());
    }, { timeout: 15_000 }).toContain("跨端配置同步标记");
    const confirmed = (await api(pages[1], sourcePath)).body.data;
    assert.equal(confirmed.file_digest, saved.file_digest);
    assert.equal(confirmed.effective.ui.auto_summarize, !before.effective.ui.auto_summarize);
    result.configuration = { saved: true, bothOpenEditorsUpdated: true, activeValue: confirmed.effective.ui.auto_summarize };
    // 回到原会话，后续继续验证关闭一端及空闲请求预算。
    for (const page of pages) await thread(page);
  }
  if (scope === "archive") {
    result.phase = "dual-observer-idle";
    result.dualIdle = await observeIdle(pages);
  }
  result.phase = "close-one-observer";
  await closeObservers[0]?.();
  if (!pages[0].isClosed()) await pages[0].context().close();
  const survivingGoalPath = `/api/v1/sessions/${owner.sessionId}/goal`;
  const control = (await api(pages[1], `/api/v1/persistent-tasks?session_id=${owner.sessionId}`)).body.data.session_goal;
  await api(pages[1], survivingGoalPath, { method: "PUT", body: JSON.stringify({
    operation_id: `op_${crypto.randomUUID().replaceAll("-", "")}`, expected_control_revision: control.control_revision,
    objective: "关闭另一端后继续更新", status: "paused",
  }) });
  await expect(await showTasks(second)).toContainText("关闭另一端后继续更新", { timeout: 35_000 });
  result.closedObserver = { survivingClientUpdated: true };
  result.phase = "surviving-observer-idle";
  result.idle = await observeIdle([pages[1]]);
  await pages[1].screenshot({ path: path.join(artifacts, "surviving-client.png"), fullPage: true });
  assert.deepEqual(errors, []);
  result.status = "passed";
} catch (error) {
  failure = error;
  result.status = "failed";
  result.error = error.stack ?? String(error);
  for (let index = 0; index < pages.length; index++) {
    try { await pages[index].screenshot({ path: path.join(artifacts, `state-sync-${index}.png`), fullPage: true }); }
    catch (captureError) { console.error("保存失败截图:", captureError); }
  }
} finally {
  result.pageErrors = errors;
  try { await writeFile(path.join(artifacts, "state-sync.json"), JSON.stringify(result, null, 2) + "\n"); }
  finally { await context.close(); }
}
if (failure) throw failure;
