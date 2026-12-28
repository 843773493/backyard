import assert from "node:assert/strict";
import { writeFile } from "node:fs/promises";
import { join } from "node:path";
import { chromium } from "playwright";
import { expect } from "playwright/test";
import { TestRunContext } from "../../../harness/js/run-context.mjs";
import { planChatCalls } from "../../../support/e2e_control/browser_client.mjs";
import { captureRealtimeSocket, observeRealtime } from "../../../support/workbench/realtime.mjs";
import { openWorkbench } from "./persistent_tasks/workbench.mjs";

const run = TestRunContext.fromTestFile("tests/integration/clients/web/test_tool_continuation_panels.py");
const { base, owner, peer, model, file, panels, groups, reloads, config } = JSON.parse(process.env.BACKYARD_PANEL_PLAN);
const views = {
  browser: ['.native-workspace-panel[data-panel-kind="browser"]', "/api/v1/resources/events?kind=browser"],
  persistentTasks: ['.native-workspace-panel[data-panel-kind="persistentTasks"]', "/api/v1/persistent-tasks/events?current=true"],
  mcp: [".part.panel .backyard-mcp-services", "/api/v1/mcp/events"],
  transfers: [".backyard-file-transfers", "/api/v1/workspace/files/transfers/events"],
  channels: [".part.panel .gateway-channels[data-channel-revision]", "/api/gateway/channels/events"],
};
const artifact = name => join(run.artifactsDir, name);
const result = { phase: "init", owner, groups, cases: [], clients: {}, pageErrors: [], idleRequests: [],
  boundary: "真实 Workbench、Gateway 与 Workspace，精确模型 HTTP 回放，SSH 配对命令和隧道采用回环替身，仅延迟真实通道快照" };
const save = () => writeFile(artifact("browser-result.json"), JSON.stringify(result, null, 2));
const command = (page, ...args) => page.evaluate(args => globalThis.workbench.commands.executeCommand(...args), args);
const clients = [];
const pending = new Set();
const errors = [];

function source(request) {
  const headers = request.headers;
  const target = request.path === views.channels[1] ? JSON.parse(request.body).target : null;
  return { path: request.path, gateway: target?.gateway_id ?? headers["x-backyard-target-gateway-id"],
    connection: target?.gateway_connection_id ?? headers["x-backyard-gateway-connection-id"],
    workspace: headers["x-backyard-workspace-id"] };
}

async function client(browser, label) {
  const context = await browser.newContext({ viewport: { width: 1600, height: 1000 } });
  run.addCleanup(label, () => context.close());
  await context.addInitScript(captureRealtimeSocket);
  const page = await context.newPage();
  page.on("pageerror", error => result.pageErrors.push({ label, phase: result.phase, message: error.message }));
  const log = result.clients[label] = { http: [], streams: [], transport: {} };
  const requests = new Map();
  page.on("request", request => {
    const path = new URL(request.url()).pathname;
    if (!path.startsWith("/api/")) return;
    const entry = { phase: result.phase, ...source({ path, headers: request.headers() }), method: request.method() };
    if (entry.phase === "idle") result.idleRequests.push({ label, path });
    log.http.push(entry);
    pending.add(request);
    requests.set(request, entry);
  });
  page.on("response", response => {
    const entry = requests.get(response.request());
    if (entry) Object.assign(entry, { status: response.status(), requestId: response.headers()["x-request-id"] });
  });
  function finish(request) {
    const entry = requests.get(request);
    if (entry && request.failure()) entry.failure = request.failure().errorText;
    pending.delete(request);
    requests.delete(request);
  }
  page.on("requestfinished", finish);
  page.on("requestfailed", finish);
  page.on("websocket", socket => {
    const path = new URL(socket.url()).pathname;
    socket.on("framereceived", ({ payload }) => {
      const key = result.phase + " " + path;
      log.transport[key] = (log.transport[key] ?? 0) + Buffer.byteLength(payload);
    });
  });
  const streams = new Map();
  const observer = observeRealtime(page, {
    subscribe(request) {
      const entry = { ...source(request), phase: result.phase, id: request.subscription_id, received: {} };
      streams.set(request, entry);
      log.streams.push(entry);
    },
    headers(request, frame) {
      Object.assign(streams.get(request), { status: frame.status, requestId: frame.headers?.["x-request-id"] });
    },
    data(request, frame, bytes) {
      const entry = streams.get(request);
      const count = entry.received[result.phase] ??= { bytes: 0, events: 0 };
      count.bytes += bytes;
      if (frame.type === "event") {
        count.events++;
        if (request.path === views.channels[1]) entry.revision = frame.data.revision;
      }
    },
    end(request, frame) {
      Object.assign(streams.get(request), { ended: result.phase, reason: frame?.type ?? "unsubscribe" });
      streams.delete(request);
    },
  });
  run.addCleanup(label + " observer", () => observer.dispose());
  const active = panel => [...observer.active.keys()].filter(request => request.path === views[panel][1])
    .map(request => streams.get(request));
  const item = { context, page, active, streams };
  clients.push(item);
  await openWorkbench(page, base);
  await expect(page.locator(".native-session-navigation")).toBeVisible({ timeout: 30_000 });
  await command(page, "workbench.action.closePanel");
  return item;
}

async function show(client, panel, target) {
  const { page, active } = client;
  if (panel === "channels") await command(page, "backyard.gateway.channels", target ?? { gateway_id: owner.gateway_id });
  else await command(page, "backyard." + panel + ".focus");
  await expect(page.locator(views[panel][0])).toBeVisible({ timeout: 30_000 });
  await expect.poll(() => active(panel).map(row => row.status), { timeout: 30_000 }).toEqual([200]);
  if (panel === "browser") {
    const view = page.locator(views.browser[0]);
    const row = view.locator('.resource-tree-item[data-resource-kind="browser"]');
    await expect(row).toHaveCount(1);
    const toggle = row.locator(".resource-tree-chevron");
    if (await toggle.getAttribute("aria-expanded") === "false") await toggle.click();
    await row.locator("details.resource-details > summary").click();
    await expect(row.getByText("ID " + result.browserId, { exact: true })).toBeVisible();
    await row.locator(".resource-tree-main").click();
    await expect(view.frameLocator("iframe.workspace-runtime-preview-frame.browser")
      .locator("#attach-toggle[data-mode=attached]")).toBeAttached({ timeout: 30_000 });
  }
  const [entry] = active(panel);
  assert(entry.requestId);
  assert.equal(entry.gateway, target?.gateway_id ?? owner.gateway_id);
  if (target) assert.equal(entry.connection, target.gateway_connection_id);
  if (panel !== "channels") assert.equal(entry.workspace, owner.workspace_id);
  return entry;
}

async function hide({ page, active }, panel) {
  await command(page, "workbench.action.closePanel");
  await expect(page.locator(views[panel][0])).toBeHidden();
  await expect.poll(() => active(panel).length, { timeout: 15_000 }).toBe(0);
}

// 在该客户端的真实 WebSocket 入口暂扣原通道快照，其他逻辑订阅及另一端继续正常收发。
async function holdChannel(page) {
  await page.evaluate(() => {
    const socket = window.observedRealtimeSocket;
    const held = window.heldSnapshots = [];
    const receive = socket.onmessage;
    socket.onmessage = event => {
      const frame = JSON.parse(event.data);
      if (frame.type === "event" && frame.event === "snapshot" && frame.data?.gateway_id && "deliveries" in frame.data) {
        held.push(event);
      } else receive.call(socket, event);
    };
    window.releaseSnapshots = id => {
      const pending = held.filter(event => id === undefined || JSON.parse(event.data).subscription_id === id);
      for (const event of pending) {
        receive.call(socket, event);
        held.splice(held.indexOf(event), 1);
      }
      if (!held.length) socket.onmessage = receive;
      return pending.length;
    };
  });
}

try {
  const browser = await chromium.launch({ executablePath: process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH,
    args: ["--no-sandbox", "--disable-dev-shm-usage"] });
  run.addCleanup("Chromium", () => browser.close());
  const a = await client(browser, "A");
  const b = await client(browser, "B");
  const page = a.page;
  const headers = {};
  const api = async (path, body, method = body ? "POST" : "GET") => page.evaluate(async ({ path, body, method, headers }) => {
    const response = await fetch(path, { method, headers: { ...headers, "Content-Type": "application/json" },
      body: JSON.stringify(body) });
    const receipt = await response.json();
    if (!response.ok || receipt.code !== 0 || !receipt.request_id || receipt.request_id !== response.headers.get("x-request-id")) {
      throw new Error(path + " " + response.status + " " + receipt.request_id + " " + receipt.message);
    }
    return receipt.data;
  }, { path, body, method, headers });
  headers["X-Local-Token"] = (await api("/api/gateway/auth/local-credential")).token;
  assert.deepEqual((await api("/api/gateway/workspaces")).active_workspace, owner);
  headers["X-Backyard-Workspace-Id"] = owner.workspace_id;
  headers["X-Backyard-Target-Gateway-Id"] = owner.gateway_id;
  const resource = await api("/api/v1/resources/browsers", { retention_scope: "workspace",
    url: "data:text/html,<title>panel-observation</title>panel-observation" });
  result.browserId = resource.resource_id;
  result.browserRevision = resource.owner_revision;
  assert(result.browserId);

  async function loop(name) {
    if (!groups.includes(name)) return;
    result.phase = name;
    const { session_id, thread_id } = await api("/api/v1/sessions", { agent_id: "default" });
    const responses = Array.from({ length: 21 }, (_, i) => ({
      label: "read_" + i, calls: [{ id: "read_" + i, name: "read_file", arguments: { path: file } }],
    }));
    const reply = "已完成。";
    const calls = await planChatCalls(session_id, thread_id, [...responses, { label: "done", text: reply }],
      model, process.env.BACKYARD_BROWSER_MODEL_ENDPOINT);
    const entry = { name, calls, target: { session_id, thread_id } };
    result.cases.push(entry);
    await command(page, "_workbench.open",
      `backyard://${owner.gateway_id}/workspace/${owner.workspace_id}/resources/session/${session_id}/threads/${thread_id}`);
    const view = page.locator(`.backyard-thread[data-workspace-id="${owner.workspace_id}"][data-session-id="${session_id}"][data-thread-id="${thread_id}"]`);
    await view.getByTestId("composer-input").fill("请读取指定文件。");
    const snapshot = () => clients.map(client => [...client.streams.keys()].map(source));
    entry.before = snapshot();
    const [response] = await Promise.all([
      page.waitForResponse(r => r.request().method() === "POST" &&
        new URL(r.url()).pathname === `/api/v1/sessions/${session_id}/threads/${thread_id}/messages`),
      view.getByTestId("composer-send").click(),
    ]);
    const receipt = await response.json();
    assert(response.ok() && receipt.code === 0 && receipt.request_id && receipt.data?.message_id);
    assert.equal(receipt.request_id, response.headers()["x-request-id"]);
    const { operation_id } = response.request().postDataJSON();
    const { message_id } = receipt.data;
    let accepted = receipt.data;
    const checkIdentity = () => {
      assert.equal(accepted.session_id, session_id);
      assert.equal(accepted.thread_id, thread_id);
      assert.equal(accepted.operation_id, operation_id);
      assert.equal(accepted.message_id, message_id);
    };
    checkIdentity();
    if (accepted.disposition === "queued") {
      const path = `/api/v1/sessions/${session_id}/threads/${thread_id}/message-submissions/${operation_id}`;
      await expect.poll(async () => {
        accepted = (await api(path)).accepted;
        checkIdentity();
        return accepted.disposition;
      }, { timeout: 30_000 }).not.toBe("queued");
    }
    assert.equal(accepted.disposition, "opened");
    assert(accepted.job_id && accepted.turn_id && accepted.execution_id);
    Object.assign(entry, { requestId: receipt.request_id, operation_id, message_id, job: accepted.job_id, turn: accepted.turn_id });
    await expect(view.locator(`.chat-turn[data-turn-id="${entry.turn}"]`).getByText(reply, { exact: true }))
      .toBeVisible({ timeout: 180_000 });
    await expect.poll(async () => (await api("/api/v1/jobs/" + entry.job)).status, { timeout: 60_000 }).toBe("completed");
    entry.after = snapshot();
    // 活动 Thread 也观察 MCP 和 Goal。组间关掉本次编辑器，再核对面板独占订阅是否收回。
    await command(page, "workbench.action.closeActiveEditor");
    await expect(view).toBeHidden();
    await save();
  }

  await loop("hidden");
  for (const panel of panels) {
    result.phase = panel + "-open-A";
    const first = await show(a, panel);
    await loop(panel + "-single");
    result.phase = panel + "-open-B";
    let second = await show(b, panel);
    assert.notEqual(first.requestId, second.requestId);
    await loop(panel + "-both");
    assert.deepEqual(b.active(panel), [second]);
    if (panel === "channels") {
      result.phase = "idle-settle";
      await expect.poll(() => pending.size, { timeout: 30_000 }).toBe(0);
      await page.waitForTimeout(2000);
      await expect.poll(() => pending.size).toBe(0);
      result.phase = "idle";
      const start = performance.now();
      await page.waitForTimeout(61_000);
      result.idleMs = performance.now() - start;
      result.phase = "blocking";
      await hide(b, panel);
      await holdChannel(b.page);
      await command(b.page, "backyard.gateway.channels", { gateway_id: owner.gateway_id });
      await b.page.waitForFunction(() => window.heldSnapshots.length > 0);
      await expect(b.page.locator(views.channels[0])).toBeHidden();
      await loop("blocked");
      await expect(b.page.locator(views.channels[0])).toBeHidden();
      assert.deepEqual(a.active(panel), [first]);
      assert(await b.page.evaluate(() => window.releaseSnapshots()) > 0);
      await expect(b.page.locator(views.channels[0])).toBeVisible();
      const [prior] = b.active(panel);
      result.phase = "reconnecting";
      await b.context.setOffline(true);
      await b.page.evaluate(() => window.observedRealtimeSocket.close());
      await expect.poll(() => b.active(panel).length).toBe(0);
      assert.deepEqual(a.active(panel), [first]);
      await b.context.setOffline(false);
      await expect.poll(() => b.active(panel)[0]?.revision, { timeout: 30_000 }).toBeDefined();
      [second] = b.active(panel);
      assert.equal(second.status, 200);
      assert.equal(second.gateway, owner.gateway_id);
      assert(second.requestId && second.requestId !== prior.requestId);
      await expect(b.page.locator(views.channels[0])).toHaveAttribute("data-channel-revision", second.revision);
      await loop("recovered");
    }
    result.phase = panel + "-close-A";
    assert.deepEqual(a.active(panel), [first]);
    await hide(a, panel);
    assert.deepEqual(b.active(panel), [second]);
    await loop(panel + "-remaining");
    assert.deepEqual(b.active(panel), [second]);
    result.phase = panel + "-close-B";
    await hide(b, panel);
    await loop(panel + "-closed");
    if (panel === "browser") {
      const current = await api("/api/v1/resources/" + result.browserId + "?include_output=false");
      assert.equal(current.resource_id, result.browserId);
      assert.equal(current.status, "running");
      result.afterCloseRevision = current.owner_revision;
    }
  }

  result.phase = "pairing";
  let remote;
  for (const username of ["panel-first", "panel-second"]) {
    const registered = await api("/api/gateway/remote-gateways", { ...peer, username, name: username });
    remote = registered.items.find(item => item.gateway_id !== owner.gateway_id);
    assert(remote);
  }
  const targets = remote.remote_gateways.map(route => ({
    gateway_id: remote.gateway_id, gateway_connection_id: route.gateway_connection_id,
  }));
  assert.equal(new Set(targets.map(target => target.gateway_connection_id)).size, 2);
  const [first, second] = targets;
  await show(b, "channels", first);
  await loop("remote-first");
  await hide(b, "channels");
  await holdChannel(b.page);
  await command(b.page, "backyard.gateway.channels", first);
  await b.page.waitForFunction(() => window.heldSnapshots.length > 0);
  const [oldStream] = b.active("channels");
  assert.equal(oldStream.connection, first.gateway_connection_id);
  await command(b.page, "backyard.gateway.channels", second);
  await expect.poll(() => b.active("channels").map(item => item.connection)).toEqual([second.gateway_connection_id]);
  const [newStream] = b.active("channels");
  await b.page.waitForFunction(id => window.heldSnapshots.some(event => JSON.parse(event.data).subscription_id === id), newStream.id);
  assert(await b.page.evaluate(id => window.releaseSnapshots(id), oldStream.id) > 0);
  await b.page.evaluate(() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve))));
  await expect(b.page.locator(views.channels[0])).toBeHidden();
  assert(await b.page.evaluate(() => window.releaseSnapshots()) > 0);
  await expect(b.page.locator(views.channels[0])).toBeVisible();
  await expect(b.page.locator(views.channels[0])).toHaveAttribute("data-channel-revision", newStream.revision);
  await loop("remote-second");
  await api("/api/gateway/remote-gateways/" + first.gateway_connection_id, undefined, "DELETE");
  const requestId = crypto.randomUUID();
  const stale = await page.request.post(base + "/api/gateway/channels/snapshot", {
    headers: { "X-Local-Token": headers["X-Local-Token"], "X-Request-ID": requestId }, data: { target: first },
  });
  result.revoked = { status: stale.status(), requestId, responseId: stale.headers()["x-request-id"],
    bodyId: (await stale.json()).request_id };
  const surviving = await api("/api/gateway/channels/snapshot", { target: second });
  assert.equal(surviving.gateway_id, second.gateway_id);
  result.surviving = { ...second, revision: surviving.revision };
  assert.equal(b.active("channels")[0].connection, second.gateway_connection_id);
  await hide(b, "channels");
  // 两端面板均已隐藏，沿用同一文件、模型、轮数和接收端，发布成本单列。
  const sourceURL = "/api/v1/config/sources/workspace_root_mutable_override";
  result.reloads = {};
  for (const [name, change] of Object.entries(reloads)) {
    if (!groups.includes(name)) continue;
    result.phase = name + "-publish";
    const before = await api(sourceURL);
    const payload = JSON.parse(before.jsonc);
    const workspace = payload.settings.workspace;
    if ("turns" in change) workspace.session_history = { loading: { initial: change } };
    else workspace.llm.model_plans.default.primary.request_options = { parameters: change };
    const jsonc = JSON.stringify(payload, null, 2) + "\n";
    const started = performance.now();
    if (name.startsWith("settings-")) {
      const edit = { ...owner, source_key: before.source_key, jsonc, idempotency_key: crypto.randomUUID(),
        base_file_digest: before.file_digest, base_layer_revision: before.layer_revision, base_layer_digest: before.layer_digest,
        expected_active_revision: before.active_revision, expected_active_digest: before.active_digest };
      assert((await api(sourceURL + "/preflight", edit)).changed_paths.length);
      const saved = await api(sourceURL, edit, "PUT");
      assert(saved.edit.source_saved && saved.edit.state === "active");
    } else {
      await writeFile(config, jsonc);
    }
    await expect.poll(async () => (await api("/api/v1/config/reload-status")).revision, { timeout: 30_000 })
      .not.toBe(before.active_digest);
    const publishedMs = performance.now() - started;
    const after = await api(sourceURL);
    assert(after.status.healthy && after.active_revision > before.active_revision);
    assert(after.jsonc === jsonc && after.active_digest !== before.active_digest);
    if ("turns" in change) assert.equal(after.effective.session_history.loading.initial.turns, change.turns);
    result.reloads[name] = { publishedMs, from: before.active_digest, to: after.active_digest };
    await loop(name);
  }
  assert.deepEqual(result.pageErrors, []);
} catch (error) {
  errors.push(error);
  result.error = error.stack;
} finally {
  if (errors.length) for (const [index, { page }] of clients.entries()) {
    if (!page.isClosed()) await page.screenshot({ path: artifact("failed-" + index + ".png") }).catch(error => errors.push(error));
  }
  await save().catch(error => errors.push(error));
  await run.close().catch(error => errors.push(error));
  if (errors.length) throw new AggregateError(errors, "五面板验收或清理失败");
}
