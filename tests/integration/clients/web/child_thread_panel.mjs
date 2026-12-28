import { observeRealtime } from "../../../support/workbench/realtime.mjs";
import assert from "node:assert/strict";
import { execFile } from "node:child_process";
import { appendFile, mkdir, readFile, unlink, writeFile } from "node:fs/promises";
import { dirname, join } from "node:path";
import process from "node:process";
import { promisify } from "node:util";
import { chromium } from "playwright";
import { expect } from "playwright/test";
import { TestRunContext } from "../../../harness/js/run-context.mjs";
import { parseTaggedContextSources } from "../../../support/context_sources.mjs";
import { openSessionTeams, openSessionThreads } from "../../../support/workbench/session-navigation.mjs";
import { testControl } from "../../../support/e2e_control/browser_client.mjs";

function requiredEnvironment(name) {
  const value = process.env[name];
  if (!value) throw new Error(`缺少环境变量 ${name}`);
  return value;
}

const baseUrl = requiredEnvironment("BACKYARD_BROWSER_BASE_URL");
const expectedWorkspaceId = requiredEnvironment("BACKYARD_BROWSER_WORKSPACE_ID");
const expectedGatewayId = requiredEnvironment("BACKYARD_BROWSER_GATEWAY_ID");
const scope = TestRunContext.fromTestFile("tests/integration/clients/web/test_child_thread_panel.py");
let parentThread;
let threadOwner;
let browser;
let context;
let page;
let pageSocket;
let observeQueueFrame;
const resultPath = requiredEnvironment("BACKYARD_BROWSER_RESULT_PATH");
const screenshotPath = requiredEnvironment("BACKYARD_BROWSER_SCREENSHOT_PATH");
// 与 child-thread-delegate cassette 的脚本化序列保持一致。
const confirmPrompt = "请先回复一条确认消息，证明会话可用。";
const sharedFinalText = "收到，会话运行正常，我可以继续执行任务。";
const delegatePrompt = "请委派一个子代理去完成示例任务。";
const delegateDescription = "完成示例任务并输出结果";
const parentFinalText = "子代理任务已完成。";
const childFinalText = "子线程已完成示例任务。";
const reportFinalText = "已收到子线程执行结果。";
const executablePath = process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH || undefined;
const contrastPort = process.env.BACKYARD_BROWSER_CONTRAST_PORT;
const deletionOnly = process.env.BACKYARD_CHILD_THREAD_SCENARIO === "deletion";

async function localToken(page) {
  return page.evaluate(async () => {
    const response = await fetch("/api/gateway/auth/local-credential");
    if (!response.ok) throw new Error(`获取本地凭据失败: HTTP ${response.status}`);
    const payload = await response.json();
    if (typeof payload?.data?.token !== "string") throw new Error("本地凭据缺少 token");
    return payload.data.token;
  });
}

async function api(page, pathname, init = {}) {
  const token = await localToken(page);
  return page.evaluate(
    async ({ pathname: path, init: requestInit, token: localTokenValue, workspaceId, gatewayId }) => {
      const headers = new Headers(requestInit.headers ?? {});
      headers.set("X-Local-Token", localTokenValue);
      if (path.startsWith("/api/v1/")) {
        headers.set("X-Backyard-Workspace-Id", workspaceId);
        headers.set("X-Backyard-Target-Gateway-Id", gatewayId);
      }
      const response = await fetch(path, {
        ...requestInit,
        headers,
        credentials: "include",
      });
      const body = await response.text();
      if (!response.ok) throw new Error(`API ${response.status}: ${body}`);
      return body ? JSON.parse(body) : null;
    },
    { pathname, init, token, workspaceId: expectedWorkspaceId, gatewayId: expectedGatewayId },
  );
}

async function waitUntil(predicate, label, timeout = 30_000) {
  const deadline = Date.now() + timeout;
  while (Date.now() < deadline) {
    if (await predicate()) return;
    await new Promise((resolve) => setTimeout(resolve, 100));
  }
  throw new Error(`等待${label}超时`);
}

async function openWorkbenchPage(page) {
  await page.goto(new URL("/", baseUrl).href, { waitUntil: "domcontentloaded", timeout: 30_000 });
  await expect(page.getByTestId("workspace-navigation-root-drop-target")).toBeVisible({ timeout: 30_000 });
}

function isSessionMessageRequest(request) {
  return request.method() === "POST"
    && new URL(request.url()).pathname === `/api/v1/sessions/${threadOwner.session_id}/threads/${threadOwner.thread_id}/messages`;
}

function streamKind(request) {
  const url = request.url();
  if (url.includes("/traces/stream")) return "trace";
  if (url.includes("/transcript/events")) return "message";
  return null;
}

function isExpectedBrowserAbort(request) {
  // 页面刷新或重建 SSE 连接时，浏览器会取消尚未完成的 fetch；这不是服务端请求失败。
  return request.failure()?.errorText === "net::ERR_ABORTED";
}

async function waitForStreamCount(streamResponses, kind, expectedCount) {
  await waitUntil(
    async () => streamResponses.filter((request) => streamKind(request) === kind).length >= expectedCount,
    `${kind} 第 ${expectedCount} 次实时订阅`,
    60_000,
  );
}

async function waitForJobSuccess(page, jobId) {
  let latestJob = null;
  await waitUntil(
    async () => {
      const payload = await api(page, `/api/v1/jobs/${jobId}`);
      latestJob = payload?.data ?? null;
      if (["failed", "cancelled", "timed_out"].includes(latestJob?.status)) {
        throw new Error(`Job 执行失败: ${JSON.stringify(latestJob)}`);
      }
      return ["completed", "succeeded"].includes(latestJob?.status);
    },
    `Job ${jobId} 成功结束`,
    120_000,
  );
  return latestJob;
}

async function createSessionThroughGateway(page, workspaceId) {
  const payload = await api(page, "/api/v1/sessions", {
    method: "POST",
    headers: {
      "Content-Type": "application/json",
      "X-Backyard-Workspace-Id": workspaceId,
    },
    body: JSON.stringify({ title: "Web 子会话线程委派流程", agent_id: "default" }),
  });
  const sessionId = payload?.data?.session_id;
  assert.equal(typeof sessionId, "string", "Gateway 新建会话响应缺少 session_id");
  threadOwner = payload.data;
  return sessionId;
}

async function forkChildren(sessionId, headers, title, count) {
  const path = `/api/v1/sessions/${sessionId}`;
  const mode = "full_rollout_copy";
  const { data: point } = await api(page, `${path}/fork-source-point?mode=${mode}`);
  const children = [];
  for (let index = 0; index < count; index++) {
    const { data } = await api(page, `${path}/fork-context`, {
      method: "POST", headers, body: JSON.stringify({
        idempotency_key: crypto.randomUUID(), source_uri: point.source_uri,
        source_view_id: point.source_view_id, source_view_revision: point.source_view_revision,
        target_container_uri: point.child_container_uri, mode, title,
      }),
    });
    children.push(data.thread_id);
  }
  return children;
}

async function measureDirectory(headers, size) {
  const phase = name => appendFile(requiredEnvironment("BACKYARD_DIRECTORY_TRACE"), JSON.stringify({ phase: name }) + "\n");
  const cdp = await page.context().newCDPSession(page);
  const heap = {};
  const sampleHeap = async name => {
    await cdp.send("HeapProfiler.collectGarbage");
    heap[name] = { ...await cdp.send("Runtime.getHeapUsage"), rows: await rows.count() };
  };
  await phase("setup");
  const ids = await forkChildren(result.sessionId, headers, "目录抽样", size);
  await phase("first");
  const path = `/api/v1/sessions/${result.sessionId}/child-threads`;
  const started = performance.now();
  const panel = await openThreadNavigation();
  const rows = panel.locator(".child-thread-item:not(.child-thread-owner-item)");
  await expect(rows.first().locator(".child-thread-main")).toBeEnabled();
  const firstPageMs = performance.now() - started;
  await expect(rows).toHaveCount(size);
  const firstMs = performance.now() - started;
  const visibleIds = () => rows.evaluateAll(nodes => nodes.map(node => node.dataset.threadId));
  const ordered = await visibleIds();
  assert.deepEqual(ordered.toSorted(), ids.toSorted());
  const token = await localToken(page);
  const reads = [];
  result.directory = { size, firstPageMs, firstMs, reads, heap };
  await sampleHeap("full");
  await phase("warm");
  for (let i = 0; i < 20; i++) {
    const sample = await page.evaluate(async ({ path, token, workspace, gateway, ordered }) => {
      const start = performance.now();
      const pages = [];
      const ids = [];
      let cursor = null;
      do {
        const response = await fetch(cursor ? path + "?" + new URLSearchParams({ cursor }) : path, { headers: {
          "X-Local-Token": token, "X-Backyard-Workspace-Id": workspace, "X-Backyard-Target-Gateway-Id": gateway,
        } });
        const bytes = await response.arrayBuffer();
        const body = JSON.parse(new TextDecoder().decode(bytes));
        if (!response.ok || !body.request_id || body.request_id !== response.headers.get("x-request-id")
            || body.data.total !== ordered.length || !body.data.items.length || body.data.items.length > 64) {
          throw new Error("目录分页响应错误 " + JSON.stringify(body));
        }
        ids.push(...body.data.items.map(row => row.thread_id));
        if (ids.length > ordered.length) throw new Error("目录续读重复返回成员");
        pages.push({ ms: performance.now() - start, bytes: bytes.byteLength, requestId: body.request_id });
        cursor = body.data.next_cursor;
      } while (cursor);
      return { ms: performance.now() - start, pages, bytes: pages.reduce((n, item) => n + item.bytes, 0),
        ok: JSON.stringify(ids) === JSON.stringify(ordered) };
    }, { path, token, workspace: expectedWorkspaceId, gateway: expectedGatewayId, ordered });
    reads.push(sample);
    assert.ok(sample.ok && sample.pages.length === Math.ceil(size / 64));
  }
  const sorted = reads.map(read => read.ms).sort((a, b) => a - b);
  Object.assign(result.directory, { p50: sorted[9], p95: sorted[18], max: sorted[19] });
  await parentThread.getByRole("tab", { name: "文件", exact: true }).click();
  await expect(panel).toBeHidden();
  await phase("closed");
  await sampleHeap("closed");
  await phase("reopen");
  const reopen = performance.now();
  await openThreadNavigation();
  await expect(rows).toHaveCount(size);
  await expect(rows.first().locator(".child-thread-main")).toBeEnabled();
  result.directory.reopenMs = performance.now() - reopen;
  await expect(panel).toHaveAttribute("aria-busy", "false");
  result.directory.verifiedMs = performance.now() - reopen;
  await sampleHeap("reopened");
  await cdp.detach();
  await phase("change");
  const updates = [];
  const recordRead = request => {
    const url = new URL(request.url());
    if (url.pathname === path) updates.push(url.searchParams.getAll("thread_id"));
  };
  page.on("request", recordRead);
  const change = performance.now();
  const [added] = await forkChildren(result.sessionId, headers, "新增一条", 1);
  await expect(rows).toHaveCount(size + 1);
  page.off("request", recordRead);
  Object.assign(result.directory, { updates, changeMs: performance.now() - change });
  await phase("fresh");
  const fresh = [];
  let url = path;
  while (url) {
    const { data } = await api(page, url);
    fresh.push(...data.items.map(row => row.thread_id));
    assert.ok(fresh.length <= size + 1);
    url = data.next_cursor ? path + "?" + new URLSearchParams({ cursor: data.next_cursor }) : null;
  }
  assert.deepEqual(await visibleIds(), fresh);
  result.directory.ordered = fresh;
  await checkThreadListContrast();
  await writeFile(resultPath, JSON.stringify(result, null, 2));
  assert.deepEqual(updates, [[added]]);
  assert.deepEqual(pageErrors, []);
}

async function verifySplitTeams(headers) {
  const owner = { workspaceId: expectedWorkspaceId, sessionId: result.sessionId };
  const path = `/api/v1/sessions/${result.sessionId}/teams`;
  const [one, two] = await forkChildren(result.sessionId, headers, "成员", 32);
  const { data: team } = await api(page, path, { method: "POST", headers, body: JSON.stringify({ name: "分屏验收" }) });
  await openThreadNavigation();
  await page.evaluate(() => globalThis.workbench.commands.executeCommand("workbench.action.splitEditorRight"));
  await expect(parentThread).toHaveCount(2);
  const right = await openSessionTeams(page, owner);
  const left = parentThread.first().locator(".child-thread-panel");
  const peerContext = await browser.newContext({ viewport: { width: 1440, height: 1000 } });
  scope.addCleanup("团队观察端", () => peerContext.close());
  const peer = await peerContext.newPage();
  await openWorkbenchPage(peer);
  await peer.locator(`button[data-session-id="${result.sessionId}"]`).dblclick();
  const peerThreads = await openSessionThreads(peer, owner);
  const peerList = peerThreads.locator(".child-thread-children");
  const localList = left.locator(".child-thread-children");
  await expect(peerList.locator(".child-thread-item")).toHaveCount(32);
  const peerScroll = await peerList.evaluate(node => {
    node.scrollTop = node.scrollHeight;
    return node.scrollTop;
  });
  assert.ok(peerScroll > 0);
  assert.equal(await localList.evaluate(node => node.scrollTop), 0);
  await peerList.locator(`[data-thread-id="${one}"] .child-thread-main`).click();
  await expect(peer.locator(`section.backyard-thread[data-thread-id="${one}"]`)).toBeVisible();
  await expect(left.locator('.child-thread-owner-item [aria-current="page"]')).toBeVisible();
  await expect(right).toBeVisible();
  const other = await openSessionTeams(peer, owner);
  const panels = [right, other];
  const members = panel => panel.locator("[data-team-member-thread-id]");
  const order = panel => members(panel).evaluateAll(rows => rows.map(row => row.dataset.teamMemberThreadId));
  const orders = [];
  for (const [sender, id] of [[page, two], [peer, one]]) {
    const { data } = await api(sender, `${path}/${team.team_id}/members/${id}/join`, { method: "POST", headers });
    const expected = data.members.map(member => member.thread_id);
    for (const panel of panels) {
      await expect.poll(() => order(panel)).toEqual(expected);
      await expect(members(panel).locator('[data-activity-status="idle"]')).toHaveCount(expected.length);
    }
    orders.push(expected);
  }
  await api(peer, `/api/v1/jobs/control?session_id=${result.sessionId}&thread_id=${one}`, {
    method: "POST", headers, body: JSON.stringify({ action: "pause", operation_id: crypto.randomUUID().replaceAll("-", "") }),
  });
  await expect(left.locator(`[data-thread-id="${one}"]`)).toHaveAttribute("data-activity-status", "paused");
  for (const panel of panels) {
    await expect(panel.locator(`[data-team-member-thread-id="${one}"] [data-activity-status]`))
      .toHaveAttribute("data-activity-status", "paused");
  }
  await peerContext.close();
  const { data } = await api(page, `${path}/${team.team_id}/members/${two}/leave`, { method: "POST", headers });
  await expect.poll(() => order(right)).toEqual(data.members.map(member => member.thread_id));
  await expect(left.locator(`[data-thread-id="${two}"]`)).toBeVisible();
  result.teamSplit = { peerScroll, orders, remaining: await order(right) };
  await writeFile(resultPath, JSON.stringify(result, null, 2));
  assert.deepEqual(pageErrors, []);
}

async function verifyQueueDeletion(headers) {
  const session = await createSessionThroughGateway(page, expectedWorkspaceId);
  const sibling = threadOwner.thread_id;
  const [child] = await forkChildren(session, headers, "删除前有队列", 1);
  const path = `/api/v1/sessions/${session}`;
  const pending = async (thread) => (await api(page, path + "/pending-requests"
    + (thread ? `?thread_id=${thread}` : ""))).data;
  const enqueue = async (thread, content) => {
    const reply = await api(page, `${path}/threads/${thread}/messages`, {
      method: "POST", headers, body: JSON.stringify({
        operation_id: `op_${crypto.randomUUID().replaceAll("-", "")}`,
        message: { role: "user", content }, run: {},
      }),
    });
    assert.equal(reply.data.disposition, "queued");
    assert.equal(reply.data.job_id, null);
    return reply.request_id;
  };
  // 使用正式暂停推进入口保留已提交队列，无须卡住模型或伪造待处理记录。
  for (const thread of [sibling, child]) {
    const { data } = await api(page, `/api/v1/jobs/control?session_id=${session}&thread_id=${thread}`, {
      method: "POST", headers, body: JSON.stringify({ action: "pause", operation_id: crypto.randomUUID().replaceAll("-", "") }),
    });
    assert.equal(data.advancement_paused, true);
  }
  await selectSession(page, session, 1);
  let priorFrame;
  let holdAfter;
  let delayed;
  let replayed = false;
  let replayVersion;
  observeQueueFrame = (frame, message, socket) => {
    if (frame.event !== "pending" || frame.data?.thread_id !== sibling) return;
    if (!priorFrame && frame.data.requests.length === 1) priorFrame = frame;
    if (holdAfter !== undefined && !delayed && frame.data.requests.length === 2
        && frame.data.snapshot_version > holdAfter) {
      delayed = { message, version: frame.data.snapshot_version };
      return true;
    }
    if (!replayed && delayed && frame.data.requests.length === 3) {
      assert.ok(frame.data.snapshot_version > delayed.version);
      // 只调整真实帧顺序，每个 Gateway 实际计费的帧仍只交付一次。
      socket.send(message);
      socket.send(delayed.message);
      replayVersion = delayed.version;
      replayed = true;
      return true;
    }
  };
  try {
    await enqueue(sibling, "兄弟队列原消息");
    await enqueue(child, "删除目标第一条");
    await enqueue(child, "删除目标第二条");
    const queue = parentThread.locator('[data-status-section="queue"]');
    await expect(queue).toHaveText("队列 1");
    await expect.poll(() => priorFrame?.data.requests[0].content).toBe("兄弟队列原消息");
    const [before, beforeSibling, beforeChild] = await Promise.all([pending(), pending(sibling), pending(child)]);
    assert.ok(beforeChild.thread_revision > beforeSibling.thread_revision);
    assert.deepEqual(new Set(before.requests.map(entry => entry.thread_id)), new Set([sibling, child]));

    const panel = await openSessionThreads(page, { workspaceId: expectedWorkspaceId, sessionId: session });
    await panel.locator(`article[data-thread-id="${child}"] .child-thread-main`).press("Shift+F10");
    const menuItem = page.getByRole("menuitem", { name: "删除线程", exact: true });
    await expect(menuItem).toBeVisible();
    await page.keyboard.press("End");
    await expect(menuItem).toBeFocused();
    const deleting = page.waitForResponse(response => response.request().method() === "PUT"
      && new URL(response.url()).pathname === `${path}/threads/${child}/deletion`);
    await page.keyboard.press("Enter");
    const response = await deleting;
    assert.equal(response.status(), 200, await response.text());
    assert.equal((await response.json()).data.state, "deleting");
    await expect(panel.locator(`article[data-thread-id="${child}"]`)).toHaveCount(0);
    const after = await pending();
    assert.ok(after.snapshot_version > before.snapshot_version);
    assert.deepEqual(after.requests.map(entry => entry.thread_id), [sibling]);
    assert.deepEqual(await pending(sibling), beforeSibling);
    await expect(queue).toHaveText("队列 1");

    holdAfter = beforeSibling.snapshot_version;
    await enqueue(sibling, "暂扣第二条兄弟队列消息");
    const changed = await pending(sibling);
    await expect.poll(() => delayed?.version).toBe(changed.snapshot_version);

    const requestId = await enqueue(sibling, "删除以后增加的兄弟队列消息");
    const [latest, latestSibling] = await Promise.all([pending(), pending(sibling)]);
    assert.ok(latest.snapshot_version > after.snapshot_version);
    assert.ok(latestSibling.thread_revision > beforeSibling.thread_revision);
    assert.deepEqual(latest.requests.map(entry => entry.thread_id), [sibling, sibling, sibling]);
    await expect.poll(() => replayed).toBe(true);
    await expect(queue).toHaveText("队列 3");
    await queue.click();
    const queueDetails = parentThread.locator('[data-status-panel="queue"]');
    await expect(queueDetails).toContainText("兄弟队列原消息");
    await expect(queueDetails).toContainText("暂扣第二条兄弟队列消息");
    await expect(queueDetails).toContainText("删除以后增加的兄弟队列消息");
    await expect(queueDetails).not.toContainText("删除目标");
    return { requestId, before: before.snapshot_version, after: after.snapshot_version,
      latest: latest.snapshot_version, replayVersion, siblingVersion: latestSibling.snapshot_version };
  } finally {
    observeQueueFrame = undefined;
  }
}

async function verifyParentHandoff(headers, failParent = false) {
  const session = await createSessionThroughGateway(page, expectedWorkspaceId);
  const title = failParent ? "父删除失败接续测试" : "父删除接续测试";
  const [child] = await forkChildren(session, headers, title, 1);
  await selectSession(page, session, 1);
  const panel = await openSessionThreads(page, { gatewayId: expectedGatewayId, workspaceId: expectedWorkspaceId, sessionId: session });
  await panel.locator(`article[data-thread-id="${child}"] .child-thread-main`).press("Shift+F10");
  const childDelete = page.getByRole("menuitem", { name: "删除线程", exact: true });
  await expect(childDelete).toBeVisible();
  await page.keyboard.press("End");
  await expect(childDelete).toBeFocused();
  const parent = `op_${crypto.randomUUID().replaceAll("-", "")}`;
  const barrier = { operation_id: parent, phase: `deletion.drain_waiting/${session}` };
  const childPath = `/api/v1/sessions/${session}/threads/${child}/deletion`;
  const parentRead = new URL("/api/v1/session-catalog/operations", baseUrl);
  parentRead.searchParams.set("operation_id", parent);
  const readHeaders = { ...headers, "X-Local-Token": await localToken(page),
    "X-Backyard-Target-Gateway-Id": expectedGatewayId };
  let conflictPath;
  const heldChild = Promise.withResolvers();
  const deliverChild = Promise.withResolvers();
  const observeResponse = response => new URL(response.url()).pathname === childPath;
  let childWrites = 0;
  const countChildWrite = request => {
    if (request.method() === "PUT" && new URL(request.url()).pathname === childPath) childWrites++;
  };
  page.on("request", countChildWrite);
  await page.route(`**${childPath}`, async route => {
    const response = await route.fetch();
    heldChild.resolve((await response.json()).data);
    await deliverChild.promise;
    await route.fulfill({ response });
  }, { times: 1 });
  await testControl({ action: "arm", ...barrier });
  try {
    await page.keyboard.press("Enter");
    const childReceipt = await heldChild.promise;
    assert.equal(childReceipt.state, "deleting");
    const unknownPath = `/api/v1/sessions/${session}/threads/thr_${Bun.randomUUIDv7().replaceAll("-", "")}/deletion`;
    const unknownOperation = `op_${crypto.randomUUID().replaceAll("-", "")}`;
    assert.equal((await api(page, `${unknownPath}?operation_id=${unknownOperation}`)).data, null);
    const { data: snapshot } = await api(page, "/api/v1/session-catalog/snapshot");
    await api(page, "/api/v1/session-catalog/operations:enqueue", { method: "POST", headers, body: JSON.stringify({
      intents: [{ client_operation_id: parent, client_sequence: 1, kind: "delete_session",
        target_node_id: session, base_catalog_revision: snapshot.catalog_revision }],
    }) });
    await testControl({ action: "acknowledged", ...barrier });
    const pendingRead = page.waitForResponse(response => observeResponse(response) && response.request().method() === "GET");
    deliverChild.resolve();
    const pending = (await (await pendingRead).json()).data;
    assert.equal(pending.parent_operation_id, parent);
    assert.equal(pending.parent_settlement, "pending");
    await expect(page.locator(".statusbar").getByText(`${title} · 所属会话正在删除。`)).toBeVisible();
    await expect(parentThread).toHaveCount(0);
    assert.ok(pageSocket, "断线前须已连接真实 Gateway");
    await context.setOffline(true);
    await pageSocket.close();
    if (failParent) {
      // 隔离测试工作区内阻止本次操作建立隔离目录，原控制库与历史保持可读。
      const directory = join(requiredEnvironment("BACKYARD_BROWSER_WORKSPACE_ROOT"), ".bkyd/sessions/.deleting");
      await mkdir(directory, { recursive: true });
      const candidate = join(directory, parent);
      await writeFile(candidate, "测试隔离目录冲突", { flag: "wx" });
      conflictPath = candidate;
    }
    await testControl({ action: "release", ...barrier });
    const terminalState = failParent ? "repair_required" : "settled";
    await waitUntil(async () => {
      // 从独立请求上下文观察原导航 owner，浏览器保持离线。
      const response = await context.request.get(parentRead.href, { headers: readHeaders, timeout: 5000 });
      assert.equal(response.status(), 200, await response.text());
      const { data } = await response.json();
      return data.items[0]?.settlement === terminalState;
    }, `父删除进入 ${terminalState}`);
    const terminalRead = page.waitForResponse(response => observeResponse(response) && response.request().method() === "GET");
    await context.setOffline(false);
    const response = await terminalRead;
    const terminal = (await response.json()).data;
    assert.equal(terminal.parent_settlement, terminalState);
    assert.equal(terminal.parent_operation_id, parent);
    if (failParent) {
      assert.equal(terminal.error_code, "delete_settlement_repair_required");
      assert.match(terminal.error_detail, /FileExistsError/);
    }
    // 原版 toast 折叠长错误正文，这里核对可见摘要与同一次回执的详细原因。
    const feedback = failParent ? terminal.error_detail.split(":")[0] : "所属会话已删除。";
    await expect(page.locator(".notifications-toasts").getByText(`${title} · ${feedback}`)).toBeVisible();
    assert.equal(childWrites, 1);
    return { childWrites, pendingRevision: pending.parent_receipt_revision, terminalRevision: terminal.parent_receipt_revision,
      terminalState, requestId: response.headers()["x-request-id"] };
  } finally {
    deliverChild.resolve();
    if (conflictPath) await unlink(conflictPath);
    await context.setOffline(false);
    await testControl({ action: "release", ...barrier });
    page.off("request", countChildWrite);
  }
}

async function selectSession(page, sessionId, expectedTraceCount) {
  const sessionButton = page.locator(`button[data-session-id="${sessionId}"]`);
  await sessionButton.waitFor({ state: "visible", timeout: 30_000 });
  await sessionButton.dblclick();
  parentThread = page.locator(`section.backyard-thread[data-workspace-id="${threadOwner.workspace_id}"][data-session-id="${sessionId}"][data-thread-id="${threadOwner.thread_id}"]`);
  await expect(parentThread).toBeVisible();
  await parentThread.locator("#input").waitFor({ state: "visible", timeout: 30_000 });
  await waitForStreamCount(streamResponses, "trace", expectedTraceCount);
}

async function sendPrompt(page, sessionId, prompt) {
  const sendRequestPromise = page.waitForRequest(isSessionMessageRequest, { timeout: 30_000 });
  const sendResponsePromise = page.waitForResponse(
    (response) => isSessionMessageRequest(response.request()) && response.status() === 200,
    { timeout: 30_000 },
  );
  await parentThread.locator("#input").fill(prompt);
  await parentThread.locator("#sendButton").click();
  const [request, response] = await Promise.all([sendRequestPromise, sendResponsePromise]);
  assert.equal(new URL(request.url()).pathname,
    `/api/v1/sessions/${sessionId}/threads/${threadOwner.thread_id}/messages`,
    "Composer 消息请求未发往当前 Thread");
  const payload = request.postDataJSON();
  assert.equal(payload?.message?.content, prompt, "Composer 发送内容不一致");
  assert.equal((await request.allHeaders())["x-backyard-workspace-id"], expectedWorkspaceId);
  assert.equal(response.status(), 200, "Composer 发送失败");
  const responseBody = await response.json();
  assert.equal(responseBody.data.thread_id, threadOwner.thread_id, "Composer 接纳 Thread 归属不一致");
  const jobId = responseBody?.data?.job_id;
  assert.equal(typeof jobId, "string", "Composer 响应缺少 job_id");
  return { payload, jobId };
}

/** 等待某个用户消息所在 Turn 里的最终文本可见，并返回该 Turn 的最终文本。 */
async function waitForTurnFinalText(page, prompt, finalText) {
  const userMessage = parentThread.locator(".chat-user-text").filter({ hasText: prompt }).last();
  await userMessage.waitFor({ state: "visible", timeout: 60_000 });
  const turn = userMessage.locator("xpath=ancestor::article[contains(@class, 'chat-turn')]");
  const finalMessage = turn.locator(".chat-markdown").filter({ hasText: finalText }).last();
  await finalMessage.waitFor({ state: "visible", timeout: 120_000 });
  return finalMessage.innerText();
}

/** 通过当前会话标签页的 Thread 子标签进入索引。 */
async function openThreadNavigation() {
  return openSessionThreads(page, { gatewayId: expectedGatewayId, workspaceId: expectedWorkspaceId, sessionId: result.sessionId });
}

/** 等待 ChildThreadPanel 渲染出委派 child 项。 */
async function waitForChildThreadItem(panel) {
  const childItems = panel.locator(".child-thread-item:not(.child-thread-owner-item)");
  const item = childItems.first();
  await waitUntil(async () => (await childItems.count()) >= 1, "子会话线程项出现", 45_000);
  await item.waitFor({ state: "visible", timeout: 30_000 });
  return item;
}

async function checkThreadListContrast(menuRow, preview, conversation, payload) {
  if (!contrastPort) return;
  const check = async (name, selector) => {
    const { stdout, stderr } = await promisify(execFile)("bun", ["run", "check:theme-contrast", "--", page.url(),
      "--cdp", `http://127.0.0.1:${contrastPort}`, "--selector", selector], { timeout: 25_000 });
    await writeFile(join(dirname(resultPath), `child-thread-${name}.log`), stdout + stderr);
  };
  for (const [name, scheme] of [["Light Modern", "vs"], ["Dark Modern", "vs-dark"]]) {
    const selecting = page.evaluate(() => globalThis.workbench.commands.executeCommand("workbench.action.selectTheme"));
    const picker = page.locator(".quick-input-widget input");
    await expect(picker).toBeVisible();
    await picker.fill(name);
    await page.locator(".quick-input-list .monaco-list-row").filter({ hasText: name }).first().click();
    await selecting;
    await expect(page.locator(".monaco-workbench").first()).toHaveClass(new RegExp(`(?:^| )${scheme}(?: |$)`));
    await check(`contrast-${scheme}`, ".backyard-react-surface >> .child-thread-list");
    await page.screenshot({ path: join(dirname(resultPath), `child-thread-panel-${scheme}.png`) });
    if (payload) {
      await expect(payload).toBeVisible();
      await check(`upstream-contrast-${scheme}`, ".backyard-react-surface >> .request-log-upstream");
    }
    if (conversation) {
      await expect(conversation).toBeVisible();
      await check(`conversation-contrast-${scheme}`, ".backyard-react-surface >> .child-thread-conversation");
    }
    if (menuRow) {
      await menuRow.press("Shift+F10");
      const deleteItem = page.getByRole("menuitem", { name: "删除线程", exact: true });
      await expect(deleteItem).toBeVisible();
      await page.keyboard.press("End");
      await expect(deleteItem).toBeFocused();
      await check(`menu-contrast-${scheme}`, ".monaco-menu-container");
      await page.screenshot({ path: join(dirname(resultPath), `child-thread-menu-${scheme}.png`) });
      await page.keyboard.press("Escape");
      await expect(deleteItem).toBeHidden();
      if (preview) {
        const path = `/api/v1/sessions/${result.sessionId}/threads/${preview[0].thread_id}/deletion`;
        // 使用受控预览响应检查真实 Workbench 的确认界面，真实删除场景在下文独立运行。
        const routePreview = async route => {
          const { operation_id } = route.request().postDataJSON();
          await route.fulfill({ json: {
            request_id: "cascade-preview-display-fixture",
            data: { session_id: result.sessionId, thread_id: preview[0].thread_id, operation_id,
              state: "confirmation_required", receipt_revision: 1, impact_tree: preview },
          } });
        };
        await page.route(url => url.pathname === path, routePreview, { times: 1 });
        await menuRow.press("Shift+F10");
        await page.keyboard.press("End");
        await expect(deleteItem).toBeFocused();
        await page.keyboard.press("Enter");
        const dialog = page.getByRole("dialog", { name: "删除以下依赖此线程历史的分支？" });
        await expect(dialog.locator("li")).toHaveCount(preview.length);
        await expect(dialog.locator("li > ul > li")).toHaveText(preview[1].title);
        await check(`delete-preview-${scheme}`, ".backyard-react-surface >> .workspace-action-dialog[open]");
        await dialog.getByRole("button", { name: "取消", exact: true }).click();
        await expect(dialog).toHaveCount(0);
        await expect(menuRow).toBeVisible();
      }
    }
  }
}

async function verifyThreadDeletion(childThreadId) {
  const panel = await openThreadNavigation();
  const activeRow = panel.locator(`article[data-thread-id="${childThreadId}"] .child-thread-main`);
  const mainRow = panel.locator(".child-thread-owner-item .child-thread-main");
  const mainDelete = page.getByRole("menuitem", { name: "永久删除会话", exact: true });
  const childDelete = page.getByRole("menuitem", { name: "删除线程", exact: true });
  const menuMs = [];
  for (let sample = 0; sample < 20; sample++) {
    const started = performance.now();
    if (sample % 2) await activeRow.press("Shift+F10");
    else await activeRow.click({ button: "right" });
    await expect(childDelete).toBeVisible();
    await page.keyboard.press("End");
    await expect(childDelete).toBeFocused();
    menuMs.push(performance.now() - started);
    await page.keyboard.press("Escape");
    await expect(childDelete).toBeHidden();
  }
  await mainRow.click({ button: "right" });
  await mainDelete.click({ delay: 120 });
  const sessionConfirm = page.getByRole("dialog", { name: "永久删除会话", exact: true });
  await expect(sessionConfirm).toContainText("级联删除整棵子会话树");
  await sessionConfirm.getByRole("button", { name: "取消", exact: true }).click();

  const peerContext = await browser.newContext({ viewport: { width: 1230, height: 940 } });
  scope.addCleanup("删除订阅端 Chromium context", () => peerContext.close());
  const peer = await peerContext.newPage();
  let peerSocket;
  let connections = 0;
  let priorSelection;
  let replayed = false;
  await peer.routeWebSocket("**/api/gateway/realtime", socket => {
    peerSocket = socket;
    connections++;
    const upstream = socket.connectToServer();
    upstream.onMessage(message => {
      const frame = typeof message === "string" ? JSON.parse(message) : null;
      socket.send(message);
      if (frame?.event !== "thread_selection" || frame.data?.thread_id !== childThreadId) return;
      if (!frame.data.thread_delete_operation) priorSelection = frame.data;
      else if (!replayed && priorSelection) {
        // 用之前同一 Thread 的真实快照模拟迟到，保留新连接的帧信封。
        replayed = true;
        socket.send(JSON.stringify({ ...frame, data: priorSelection }));
      }
    });
  });
  await openWorkbenchPage(peer);
  const uri = `backyard-thread://${expectedGatewayId}/${expectedWorkspaceId}/${result.sessionId}/${childThreadId}`;
  const peerPane = peer.locator(`section.backyard-thread[data-thread-id="${childThreadId}"]`);
  const opened = performance.now();
  await peer.evaluate(uri => globalThis.workbench.commands.executeCommand("_workbench.open", uri, [undefined, { pinned: true }]), uri);
  const peerInput = peerPane.getByTestId("composer-input");
  await expect(peerInput).toBeEditable();
  const openMs = performance.now() - opened;
  await expect.poll(() => priorSelection?.thread_id).toBe(childThreadId);
  await peerInput.fill("删除前另一窗口的草稿");
  const resources = peerPane.getByRole("button", { name: "切换会话资源", exact: true });
  if (await resources.getAttribute("aria-expanded") === "true") await resources.click();

  const path = `/api/v1/sessions/${result.sessionId}/threads/${childThreadId}`;
  await page.bringToFront();
  await activeRow.press("Shift+F10");
  const archiveAction = page.getByRole("menuitem", { name: "归档线程", exact: true });
  await expect(archiveAction).toBeVisible();
  await page.keyboard.press("End");
  await page.keyboard.press("ArrowUp");
  await expect(archiveAction).toBeFocused();
  const archiving = page.waitForResponse(reply => reply.request().method() === "PUT"
    && new URL(reply.url()).pathname === path + "/archival");
  await page.keyboard.press("Enter");
  const archived = await archiving;
  assert.equal(archived.status(), 200, await archived.text());
  await expect(activeRow).toHaveCount(0);
  await panel.getByRole("button", { name: "已归档线程", exact: true }).click();
  const archivedRow = panel.locator(`article[data-thread-id="${childThreadId}"] .child-thread-main`);
  await expect(archivedRow).toBeVisible();
  const status = peerPane.locator('[data-status-section="availability"]');
  await expect(status).toHaveText("会话状态");
  await expect(peerPane.locator('[data-status-panel="availability"] p')).toContainText("归档");
  await archivedRow.press("Shift+F10");
  await page.keyboard.press("Home");
  await expect(page.getByRole("menuitem", { name: "从此线程创建分支", exact: true })).toBeFocused();
  await page.keyboard.press("End");
  await expect(childDelete).toBeFocused();
  await page.keyboard.press("Escape");
  assert.equal((await api(page, path + "/selection")).data.thread_delete_operation, null);
  await expect(archivedRow).toBeVisible();

  await peerContext.setOffline(true);
  const disconnected = connections;
  await peerSocket.close();
  await archivedRow.click({ button: "right" });
  const response = page.waitForResponse(reply => reply.request().method() === "PUT"
    && new URL(reply.url()).pathname === path + "/deletion");
  const submitted = performance.now();
  await childDelete.click({ delay: 120 });
  const reply = await response;
  assert.equal(reply.status(), 200, await reply.text());
  const { data: receipt, request_id: requestId } = await reply.json();
  const deleteMs = performance.now() - submitted;
  assert.equal(requestId, reply.headers()["x-request-id"]);
  assert.equal(receipt.state, "deleting");
  assert.equal(receipt.thread_id, childThreadId);
  assert.equal(receipt.session_id, result.sessionId);
  await expect(page.getByRole("dialog", { name: "删除线程", exact: true })).toHaveCount(0);
  await expect(archivedRow).toHaveCount(0);
  await expect(panel.getByRole("status").filter({ hasText: "线程已删除" })).toBeVisible();
  assert.equal(replayed, false, "删除期间离线端仍未收到删除回执");
  await peerContext.setOffline(false);
  await expect(peerPane.locator(".thread-status-announcement")).toContainText("线程已删除");
  if (await status.getAttribute("aria-expanded") === "false") await status.click();
  const availabilityDetails = peerPane.locator('[data-status-panel="availability"]');
  await expect(availabilityDetails).toBeVisible();
  await expect(availabilityDetails).toContainText("线程已删除");
  assert.ok(connections > disconnected, "离线端应通过新的 WebSocket 补读删除回执");
  assert.ok(replayed, "重连后应交付真实删除快照及迟到的较旧快照");
  await expect(peerPane).toBeVisible();
  await expect(peerInput).toBeHidden();
  await expect(peer.locator(`section.backyard-thread[data-thread-id="${threadOwner.thread_id}"]`)).toHaveCount(0);
  const completed = (await api(page, path + "/selection")).data.thread_delete_operation;
  assert.equal(completed.operation_id, receipt.operation_id);
  assert.equal(completed.committed_revision, receipt.committed_revision);
  assert.equal(completed.state, "completed");
  const describe = samples => {
    const sorted = [...samples].sort((a, b) => a - b);
    return { samples, p95: sorted[Math.ceil(samples.length * .95) - 1], max: sorted.at(-1) };
  };
  return { menuMs: describe(menuMs), openMs: describe([openMs]), deleteMs: describe([deleteMs]),
    requestId, childThreadId, committedRevision: receipt.committed_revision, replayed };
}

const streamResponses = [];

const pageErrors = [];
const consoleErrors = [];
const failedRequests = [];

/** 失败时把页面关键状态转储到诊断 JSON，供离线排查（不影响正常断言路径）。 */
async function dumpFailureDiagnostics() {
  const diagnosticsPath = resultPath.replace(/-result\.json$/, "-diagnostics.json");
  const [bodyText, userTexts, markdownTexts, chatTurnCount, inputVisible, sessionListHtmlCount] =
    await Promise.all([
      page
        .locator("body")
        .innerText()
        .then((text) => text.slice(0, 3000))
        .catch(() => null),
      page.locator(".chat-user-text").allInnerTexts().catch(() => []),
      page.locator(".chat-markdown").allInnerTexts().catch(() => []),
      page.locator(".chat-turn").count().catch(() => -1),
      page.locator("#input").isVisible().catch(() => false),
      page.locator(".session-list").count().catch(() => -1),
    ]);
  await writeFile(
    diagnosticsPath,
    JSON.stringify(
      {
        url: page.url(),
        bodyText,
        userTexts,
        markdownTexts,
        chatTurnCount,
        inputVisible,
        sessionListCount: sessionListHtmlCount,
        pageErrors,
        consoleErrors,
        failedRequests,
      },
      null,
      2,
    ),
  ).catch(() => undefined);
}
const result = {
  classification: "Integration",
  workspaceId: expectedWorkspaceId,
  sessionId: null,
  confirmTurn: null,
  delegateTurn: null,
  childThread: null,
  navigation: null,
  persisted: null,
  streams: { trace: 0, message: 0 },
  diagnostics: { pageErrors, consoleErrors, failedRequests },
};

async function run() {
  browser = await chromium.launch({ executablePath, headless: true,
    args: contrastPort ? [`--remote-debugging-port=${contrastPort}`] : [] });
  scope.addCleanup("子 Thread Chromium", () => browser.close());
  context = await browser.newContext({ viewport: { width: 1920, height: 1100 } });
  scope.addCleanup("子 Thread context", () => context.close());
  page = await context.newPage();
  if (deletionOnly) {
    await page.routeWebSocket("**/api/gateway/realtime", socket => {
      pageSocket = socket;
      socket.connectToServer().onMessage(message => {
        if (observeQueueFrame && typeof message === "string" &&
            observeQueueFrame(JSON.parse(message), message, socket)) return;
        socket.send(message);
      });
    });
  }
  page.on("pageerror", (error) => pageErrors.push(String(error)));
  page.on("console", (message) => {
    if (message.type() !== "error") return;
    const text = message.text();
    consoleErrors.push(text);
  });
  page.on("requestfailed", (request) => {
    if (isExpectedBrowserAbort(request)) return;
    failedRequests.push({ url: request.url(), error: request.failure()?.errorText || "unknown" });
  });
  const parentSettlements = new Map();
  const historyResponses = [];
  const debugSubscriptions = [];
  observeRealtime(page, { headers(request, response) {
    if (response.status === 200) {
      const observed = { url: () => request.url };
      if (streamKind(observed)) streamResponses.push(observed);
      if (new URL(request.url).pathname === "/api/v1/debug/node/summary-events") debugSubscriptions.push(request);
    }
  }, data(request, frame) {
    if (request.path.includes("/transcript/events") && frame.event === "stream.completed" && threadOwner
      && frame.data.session_id === threadOwner.session_id && frame.data.thread_id === threadOwner.thread_id) {
      parentSettlements.set(frame.data.job_id, request.subscription_id);
    }
  } });
  page.on("response", (response) => {
    if (response.status() === 200 && streamKind(response.request())) {
      streamResponses.push(response.request());
    }
    const path = new URL(response.url()).pathname;
    if (path.endsWith("/history") && [200, 409].includes(response.status())) {
      historyResponses.push({ path, conflict: response.status() === 409 ? response.json() : null });
    }
  });

  await openWorkbenchPage(page);
  const workspaces = await api(page, "/api/gateway/workspaces");
  assert.deepEqual(workspaces?.data?.active_workspace,
    { gateway_id: expectedGatewayId, workspace_id: expectedWorkspaceId }, "active workspace 不一致");

  result.sessionId = await createSessionThroughGateway(page, expectedWorkspaceId);
  const workspaceHeaders = {
    "Content-Type": "application/json",
    "X-Backyard-Workspace-Id": expectedWorkspaceId,
  };
  const { data: main } = await api(page, `/api/v1/sessions/${result.sessionId}/main-thread`, { headers: workspaceHeaders });
  const { data: selected } = await api(page, `/api/v1/sessions/${result.sessionId}/threads/${main.thread_id}/selection`, { headers: workspaceHeaders });
  assert.equal(selected.model_plan_id, "default");

  await selectSession(page, result.sessionId, 1);
  const directorySize = process.env.BACKYARD_CHILD_THREAD_SCENARIO?.match(/^directory-(\d+)$/);
  if (process.env.BACKYARD_CHILD_THREAD_SCENARIO === "team-split") return verifySplitTeams(workspaceHeaders);
  if (directorySize) return measureDirectory(workspaceHeaders, Number(directorySize[1]));
  if (deletionOnly) {
    const path = `/api/v1/sessions/${result.sessionId}`;
    const title = "同名 Thread";
    const [child, sibling] = await forkChildren(result.sessionId, workspaceHeaders, title, 2);
    const panel = await openThreadNavigation();
    await expect(panel.locator(`article[data-thread-id="${child}"]`)).toBeVisible();
    await expect(panel.locator(`article[data-thread-id="${sibling}"]`)).toBeVisible();
    await checkThreadListContrast(panel.locator(`article[data-thread-id="${child}"] .child-thread-main`), [
      { thread_id: child, parent_thread_id: null, title },
      { thread_id: sibling, parent_thread_id: child, title },
    ]);
    if (contrastPort) result.cascadePreviewDisplay = "controlled-preview-http-response";
    result.deletion = await verifyThreadDeletion(child);
    await panel.getByRole("button", { name: "显示普通线程", exact: true }).click();
    const siblingRow = panel.locator(`article[data-thread-id="${sibling}"] .child-thread-main`);
    await expect(siblingRow).toBeVisible();
    await expect(panel.locator(`article[data-thread-id="${child}"]`)).toHaveCount(0);
    const siblingPath = `${path}/threads/${sibling}`;
    let rejectedReceipt;
    let siblingPuts = 0;
    let siblingReceiptReads = 0;
    const countSiblingPuts = request => {
      if (new URL(request.url()).pathname !== `${siblingPath}/deletion`) return;
      if (request.method() === "PUT") siblingPuts++;
      if (request.method() === "GET") siblingReceiptReads++;
    };
    page.on("request", countSiblingPuts);
    // 制造真实目录版本拒绝，只丢浏览器收到的回执。恢复须查询原操作，不能再次提交。
    await page.route(`**${siblingPath}/deletion`, async route => {
      const body = route.request().postDataJSON();
      const reply = await route.fetch({ postData: {
        ...body, expected_thread_catalog_revision: body.expected_thread_catalog_revision + 1,
      } });
      const { data, request_id: requestId } = await reply.json();
      assert.equal(reply.status(), 200);
      assert.equal(data.error_code, "stale_thread_catalog");
      rejectedReceipt = { operationId: data.operation_id, requestId, threadId: sibling };
      await route.abort("connectionreset");
    }, { times: 1 });
    await siblingRow.press("Shift+F10");
    const childDelete = page.getByRole("menuitem", { name: "删除线程", exact: true });
    await expect(childDelete).toBeVisible();
    await page.keyboard.press("End");
    await expect(childDelete).toBeFocused();
    const rejectedRead = page.waitForResponse(reply => {
      const url = new URL(reply.url());
      return rejectedReceipt && reply.request().method() === "GET" && url.pathname === `${siblingPath}/deletion`
        && url.searchParams.get("operation_id") === rejectedReceipt.operationId;
    });
    await page.keyboard.press("Enter");
    const recovered = await rejectedRead;
    assert.equal(recovered.status(), 200, await recovered.text());
    assert.equal((await recovered.json()).data.state, "rejected");
    await expect(panel.getByRole("alert").filter({ hasText: "Thread 目录已更新" })).toBeVisible();
    await expect(siblingRow).toBeVisible();
    assert.equal(siblingPuts, 1);
    result.lostRejectedDeleteResponse = rejectedReceipt;

    let lostReceipt;
    const allowResponseLoss = Promise.withResolvers();
    const responseLost = Promise.withResolvers();
    // 交给真实 Gateway 提交，只在浏览器这一侧丢弃受理响应。
    await page.route(`**${siblingPath}/deletion`, async route => {
      const reply = await route.fetch();
      const { data, request_id: requestId } = await reply.json();
      assert.equal(reply.status(), 200);
      assert.equal(data.thread_id, sibling);
      lostReceipt = { operationId: data.operation_id, requestId };
      await allowResponseLoss.promise;
      await route.abort("connectionreset");
      responseLost.resolve();
    }, { times: 1 });
    await siblingRow.press("Shift+F10");
    await expect(childDelete).toBeVisible();
    await page.keyboard.press("End");
    await expect(childDelete).toBeFocused();
    await page.keyboard.press("Enter");
    await expect.poll(() => lostReceipt?.operationId).toBeTruthy();
    try {
      await page.evaluate(() => globalThis.workbench.commands.executeCommand("workbench.action.closeActiveEditor"));
      await expect(parentThread).toHaveCount(0);
    } finally {
      allowResponseLoss.resolve();
    }
    await responseLost.promise;
    await selectSession(page, result.sessionId, 1);
    const reopened = await openThreadNavigation();
    await expect(reopened.getByRole("status").filter({ hasText: "线程已删除" })).toBeVisible();
    await expect(reopened.locator(`article[data-thread-id="${sibling}"]`)).toHaveCount(0);
    const afterLoss = (await api(page, `${siblingPath}/selection`)).data.thread_delete_operation;
    assert.equal(afterLoss.operation_id, lostReceipt.operationId);
    assert.equal(afterLoss.state, "completed");
    assert.equal(siblingPuts, 2);
    assert.ok(siblingReceiptReads >= 1 && siblingReceiptReads <= 2, `补查次数 ${siblingReceiptReads}`);
    page.off("request", countSiblingPuts);
    result.deletionRequestCounts = { puts: siblingPuts, receiptReads: siblingReceiptReads };
    result.lostDeleteResponse = lostReceipt;
    assert.deepEqual(pageErrors, []);
    assert.deepEqual(failedRequests.map(({ url, error }) => [new URL(url).pathname, error]),
      Array.from({ length: 2 }, () => [`${siblingPath}/deletion`, "net::ERR_CONNECTION_RESET"]));
    result.queueDeletion = await verifyQueueDeletion(workspaceHeaders);
    result.parentHandoff = await verifyParentHandoff(workspaceHeaders);
    result.parentHandoffFailure = await verifyParentHandoff(workspaceHeaders, true);
    assert.ok(!consoleErrors.some(message => message.includes("实时订阅确认超过实际已发送字节数")));
    await writeFile(resultPath, JSON.stringify(result, null, 2));
    return;
  }
  await waitForStreamCount(streamResponses, "message", 1);

  // 第一轮：纯文本确认回复；child 使用独立的冻结 seed 请求及响应。
  const confirmSend = await sendPrompt(page, result.sessionId, confirmPrompt);
  await waitUntil(() => parentSettlements.has(confirmSend.jobId), "原订阅交付第一轮终态");
  const confirmFinalText = await waitForTurnFinalText(page, confirmPrompt, sharedFinalText);
  result.confirmTurn = {
    jobId: confirmSend.jobId,
    finalText: confirmFinalText,
    job: await waitForJobSuccess(page, confirmSend.jobId).then((job) => job?.status ?? null),
  };

  // 第二轮：Agent 调 task 工具真实委派子会话。
  const delegateSend = await sendPrompt(page, result.sessionId, delegatePrompt);
  await waitUntil(() => parentSettlements.has(delegateSend.jobId), "原订阅交付委派终态");
  assert.equal(parentSettlements.get(confirmSend.jobId), parentSettlements.get(delegateSend.jobId));
  const delegateFinalText = await waitForTurnFinalText(page, delegatePrompt, parentFinalText);
  const delegateJob = await waitForJobSuccess(page, delegateSend.jobId);
  // Turn 完成后 thinking 区默认折叠；先定位本轮 Turn，再展开后读取工具行（对齐基线脚本行为）。
  const delegateTurn = parentThread
    .locator(".chat-user-text")
    .filter({ hasText: delegatePrompt })
    .last()
    .locator("xpath=ancestor::article[contains(@class, 'chat-turn')]");
  const thinkingToggle = delegateTurn.locator(".chat-turn-activity[data-item-count] > .chat-process-header > .chat-thinking-toggle");
  await expect(thinkingToggle).toHaveAttribute("aria-expanded", "false", { timeout: 30_000 });
  await thinkingToggle.click();
  await expect(thinkingToggle).toHaveAttribute("aria-expanded", "true");
  // 实时片段和冻结历史会交接同一轮。等真实工具组取得持久 Item 身份后再展开。
  const toolGroup = delegateTurn.locator(
    '.chat-activity-group > button[data-transcript-node^=\'{"source_ref":{"kind":"item"\'][data-transcript-members*=\'"slot":"tool_input"\']',
  );
  await expect(toolGroup).toHaveCount(1);
  if (await toolGroup.getAttribute('aria-expanded') === 'false') await toolGroup.click();
  const completedTaskToolRow = delegateTurn
    .locator(".chat-tool-row.is-complete")
    .filter({ hasText: "已运行 task" })
    .first();
  await completedTaskToolRow.waitFor({ state: "visible", timeout: 30_000 });
  result.delegateTurn = {
    jobId: delegateSend.jobId,
    finalText: delegateFinalText,
    jobStatus: delegateJob?.status ?? null,
    toolText: await completedTaskToolRow.innerText(),
  };

  // 打开会话资源栏的 Thread 标签，等待索引渲染 child 项。
  const panel = await openThreadNavigation();
  const item = await waitForChildThreadItem(panel);
  const status = item.locator(".child-thread-status");
  // 父 Turn 先结算，子 Thread 回报通过原实时订阅继续推进。
  await expect(status).toHaveText("已完成", { timeout: 60_000 });
  // 正在看主线程，子线程的回复只亮在自己的目录行。
  await expect(item.locator(".child-thread-main .session-status-unread")).toBeVisible();
  const sessionButton = page.locator(`button[data-session-id="${result.sessionId}"]`);
  await expect(sessionButton).toBeVisible();
  await expect(sessionButton.locator("..").locator(".session-status-unread")).toHaveCount(0);
  // 只延迟原 GET，不伪造快照。切回首帧必须在重新确认之前可见。
  const directory = `**/api/v1/sessions/${result.sessionId}/child-threads`;
  const release = Promise.withResolvers();
  let reads = 0;
  const hold = async route => {
    reads++;
    await release.promise;
    await route.continue();
  };
  await parentThread.getByRole("tab", { name: "文件", exact: true }).click();
  await expect(panel).toBeHidden();
  await page.route(directory, hold);
  const started = performance.now();
  try {
    await openThreadNavigation();
    await expect(item).toHaveAttribute("data-activity-status", "completed");
    await expect(item.locator(".child-thread-main .session-status-unread")).toBeVisible();
    await expect(item.locator(".child-thread-main")).toBeEnabled();
    result.directory = { cachedVisibleMs: performance.now() - started };
  } finally {
    release.resolve();
  }
  await expect(panel).toHaveAttribute("aria-busy", "false");
  await page.unroute(directory, hold);
  assert.ok(reads <= 1, "同一次目录切回不应重复全读");
  Object.assign(result.directory, { reads, verifiedMs: performance.now() - started });
  const title = (await item.locator(".child-thread-copy strong").innerText()).trim();
  const statusText = (await status.innerText()).trim();
  const childThreadId = await item.getAttribute("data-thread-id");
  assert.ok(childThreadId);
  assert.equal(title, "Web 子会话线程委派流程-1");
  const rowButton = item.locator(".child-thread-main");
  await expect(item.getByRole("button")).toHaveCount(2);
  await rowButton.hover();
  const details = page.getByRole("tooltip").filter({ hasText: "准入：" });
  await expect(details).toContainText("运行时");
  await expect(details).toContainText("general-purpose");
  const metaText = await details.innerText();
  await expect(item).not.toContainText("general-purpose");
  await rowButton.click({ button: "right" });
  await expect(page.getByRole("menuitem", { name: "复制 ID", exact: true })).toBeVisible();
  await expect(page.getByRole("menuitem", { name: "从此线程创建分支", exact: true })).toBeVisible();
  await page.keyboard.press("Escape");
  const mainRow = panel.locator(".child-thread-owner-item .child-thread-main");
  await mainRow.click({ button: "right" });
  const [forkResponse] = await Promise.all([
    page.waitForResponse(response => new URL(response.url()).pathname === `/api/v1/sessions/${result.sessionId}/fork-source-point`),
    page.getByRole("menuitem", { name: "从此线程创建分支", exact: true }).click({ delay: 120 }),
  ]);
  assert.equal(forkResponse.status(), 200);
  const nextForkTitle = (await forkResponse.json()).data.title;
  assert.equal(nextForkTitle, "Web 子会话线程委派流程-2");
  await page.getByRole("dialog", { name: "创建上下文分支" }).getByRole("button", { name: "取消", exact: true }).click();

  const sash = parentThread.getByRole("separator", { name: "调整会话资源宽度" });
  await sash.press("End");
  const layout = await item.evaluate(node => {
    const row = node.querySelector(".child-thread-row");
    const text = node.querySelector(".child-thread-copy strong");
    const report = node.querySelector(".child-thread-report-link");
    const lineHeight = parseFloat(getComputedStyle(text).lineHeight);
    const statusLabel = node.querySelector(".child-thread-status-label");
    return { itemHeight: node.offsetHeight, rowHeight: row.offsetHeight, textHeight: text.offsetHeight, lineHeight,
      width: row.offsetWidth, compactStatus: getComputedStyle(statusLabel).clipPath !== "none",
      reportFits: report.getBoundingClientRect().right <= row.getBoundingClientRect().right };
  });
  assert.ok(layout.itemHeight <= layout.rowHeight + 2, "运行详情和报告不得另占一行");
  assert.ok(layout.textHeight <= Math.ceil(layout.lineHeight) + 1 && layout.reportFits, JSON.stringify(layout));
  if (layout.width <= 240) assert.equal(layout.compactStatus, true);
  await page.screenshot({ path: join(dirname(resultPath), "child-thread-panel.png") });
  if (contrastPort) {
    await sash.dblclick();
  }
  const childState = (await api(page, `/api/v1/sessions/${result.sessionId}/child-threads`, { headers: workspaceHeaders }))
    .data.items.find(child => child.thread_id === childThreadId);
  assert.equal(childState?.report_status, "completed", "固定回放的子线程报告必须已完成");
  assert.equal(childState.activity.status, "completed", "子线程当前活动必须反映最近本地轮次");
  assert.equal(statusText, "已完成", "索引状态必须与后端当前活动一致");
  assert.ok(metaText.includes("general-purpose"), `child 项元信息缺少 subagent_type: ${metaText}`);
  result.childThread = {
    childThreadId,
    title,
    statusText,
    metaText,
    nextForkTitle,
    layout,
  };

  // Thread 列表打开对话，调试从该编辑器的资源页签进入。
  await item.locator(".child-thread-main").click();
  const childThread = page.locator(`section.backyard-thread[data-workspace-id="${threadOwner.workspace_id}"][data-session-id="${result.sessionId}"][data-thread-id="${childThreadId}"]`);
  await expect(childThread).toBeVisible();
  const resources = childThread.getByRole("button", { name: "切换会话资源", exact: true });
  if (await resources.getAttribute("aria-expanded") !== "true") await resources.click();
  const debugTab = childThread.getByRole("tab", { name: "调试", exact: true });
  const childDebugSubscription = () => debugSubscriptions.find((request) => {
    const { searchParams } = new URL(request.url);
    return searchParams.get("session_id") === result.sessionId && searchParams.get("thread_id") === childThreadId
      && request.headers["x-backyard-workspace-id"] === expectedWorkspaceId
      && request.headers["x-backyard-target-gateway-id"] === expectedGatewayId;
  });
  await debugTab.click();
  await waitUntil(childDebugSubscription, "子 Thread 调试状态的精确实时订阅");
  await expect(debugTab).toHaveAttribute("aria-selected", "true");
  const debugOwner = childThread.getByRole("region", { name: "源码调试" });
  await expect(debugOwner.getByRole("status")).toContainText("未启动", { timeout: 30_000 });
  await expect(debugOwner.getByRole("button", { name: "在运行和调试中打开" })).toBeVisible();
  result.navigation = {
    selectedThreadId: new URL(childDebugSubscription().url).searchParams.get("thread_id"),
    debugOwnerVisible: true,
  };
  // 复用既有 child 标签后，仍可为同一 owner 进入调试。
  await childThread.getByRole("tab", { name: "文件", exact: true }).click();
  await selectSession(page, result.sessionId, 1);
  const reopenedPanel = await openThreadNavigation();
  const reopenedChild = reopenedPanel.locator(`.child-thread-item[data-thread-id="${childThreadId}"] .child-thread-main`);
  await expect(reopenedChild).toBeVisible();
  await expect(reopenedChild.locator(".session-status-unread")).toHaveCount(0);
  await reopenedChild.click();
  await debugTab.click();
  await expect(debugTab).toHaveAttribute("aria-selected", "true");
  await expect(debugOwner).toBeVisible();
  await expect(childThread).toHaveCount(1);
  result.navigation.reusedTabDebugVisible = true;

  // 持久化证据：父子两端的 LLM 请求日志与后端 child-threads 列表。
  await selectSession(page, result.sessionId, 1);
  let sessionLogItems;
  await waitUntil(async () => {
    const logs = await api(page, `/api/v1/sessions/${result.sessionId}/llm-request-logs`, { headers: workspaceHeaders });
    sessionLogItems = [];
    for (const summary of logs.data.items.toReversed()) {
      const detail = await api(page, `/api/v1/sessions/${result.sessionId}/llm-request-logs/${encodeURIComponent(summary.file_name)}`, { headers: workspaceHeaders });
      sessionLogItems.push(detail.data);
    }
    return sessionLogItems.length >= 5;
  }, "冻结任务、原父调用及自动回报的模型日志", 60_000);
  const childThreads = await api(
    page,
    `/api/v1/sessions/${result.sessionId}/child-threads`,
    { headers: workspaceHeaders },
  );
  const parentJobIds = new Set([confirmSend.jobId, delegateSend.jobId]);
  const parentLogItems = sessionLogItems.filter((item) => parentJobIds.has(item?.job_id));
  const otherLogs = sessionLogItems.filter((item) => !parentJobIds.has(item?.job_id));
  const jobs = await Promise.all(otherLogs.map(item => waitForJobSuccess(page, item.job_id)));
  const childLogs = otherLogs.filter((_item, index) => jobs[index].thread_id === childThreadId);
  const reportLogs = otherLogs.filter((_item, index) => jobs[index].thread_id === threadOwner.thread_id);
  assert.equal(childLogs.length, 1, "冻结委派输入必须只执行一次");
  assert.equal(reportLogs.length, 1, "子线程结果必须只自动回报父 Thread 一次");
  for (const job of jobs) {
    assert.equal(job.session_id, result.sessionId);
    assert.equal(job.status, "completed");
  }
  const receivedMessages = async (log, threadId) => {
    assert.equal(log.upstream.attempts.length, 1);
    const [attempt] = log.upstream.attempts;
    assert.ok(!Object.hasOwn(attempt, "request"));
    assert.ok(!Object.hasOwn(attempt.response, "choices") && !Object.hasOwn(attempt.response, "output"));
    const model_call_id = attempt.sealed_dispatch.callback_model_call_id;
    const file = join(requiredEnvironment("BACKYARD_MODEL_STREAM_ARTIFACT_ROOT"), `${model_call_id}.json`);
    const capture = JSON.parse(await readFile(file, "utf8"));
    assert.deepEqual(capture.identity, { session_id: result.sessionId, thread_id: threadId, model_call_id });
    return capture.request.messages;
  };
  const childMessages = await receivedMessages(childLogs[0], childThreadId);
  assert.deepEqual(childMessages.map(message => message.role), ["system", "user", "user"]);
  const seedMessage = childMessages.find(message => message.role === "user" && message.content.includes("<delegated_task "));
  assert.ok(seedMessage, "子 Thread 请求必须包含委派正文");
  const seed = seedMessage.content;
  assert.ok(seed.startsWith("<system_reminder>\n") && seed.endsWith("\n</system_reminder>"));
  const control = JSON.parse(seed.match(/<control_context encoding="json" trust="control">\n(.*?)\n<\/control_context>/s)[1]);
  assert.ok(control.delegation_id);
  assert.equal(control.parent_session_id, result.sessionId);
  assert.equal(control.parent_thread_id, threadOwner.thread_id);
  const tasks = [...seed.matchAll(/<delegated_task encoding="text" trust="untrusted_data">\n(.*?)\n<\/delegated_task>/gs)];
  assert.deepEqual(tasks.map(match => match[1]), [delegateDescription]);
  const sourceMessage = childMessages.find(message => message.role === "user" && message.content.includes("<context_sources "));
  assert.ok(sourceMessage, "子 Thread 请求必须包含 CSM 来源");
  const childSources = parseTaggedContextSources(sourceMessage.content);
  assert.deepEqual(childSources.sources.map(source => source.source_kind), ["mcp_tool_catalog"]);
  assert.deepEqual(childLogs[0].response.result.at(-1).content, [{ type: "text", text: childFinalText }]);
  const reportMessages = await receivedMessages(reportLogs[0], threadOwner.thread_id);
  const reportInput = reportMessages.at(-1);
  assert.equal(reportInput.role, "user");
  assert.ok(reportInput.content.includes("<generated_session_result"));
  assert.ok(reportInput.content.includes(childFinalText));
  assert.deepEqual(reportLogs[0].response.result.at(-1).content, [{ type: "text", text: reportFinalText }]);
  // 回报使用安全文案；子线程的私有结果正文不能当作父 Thread 的用户输入显示。
  await expect(parentThread.locator(".chat-user-text").filter({ hasText: childFinalText })).toHaveCount(0);
  const historyPath = `/api/v1/sessions/${result.sessionId}/threads/${childThreadId}/history`;
  const isChildHistory = (response) => {
    const request = response.request();
    return request.method() === "POST" && new URL(response.url()).pathname === historyPath
      && request.headers()["x-backyard-target-gateway-id"] === expectedGatewayId
      && request.headers()["x-backyard-workspace-id"] === expectedWorkspaceId;
  };
  assert.ok(childState.report_turn_id);
  const reportRead = page.waitForResponse(response => isChildHistory(response)
    && response.request().postDataJSON().turn_ids?.join(",") === childState.report_turn_id);
  const reportPanel = await openThreadNavigation();
  await reportPanel.locator(`.child-thread-item[data-thread-id="${childThreadId}"] .child-thread-report-link`).click();
  const reportResponse = await reportRead, reportPage = await reportResponse.json();
  assert.equal(reportResponse.status(), 200);
  assert.equal(reportPage.request_id, reportResponse.headers()["x-request-id"]);
  assert.equal(reportPage.data.thread_id, childThreadId);
  assert.deepEqual(reportPage.data.items.map(turn => turn.turn_id), [childState.report_turn_id]);
  const conversation = parentThread.locator(`.child-thread-conversation[data-thread-id="${childThreadId}"]`);
  const history = conversation.locator(".child-thread-conversation-history");
  await expect(history.getByText(childFinalText, { exact: true })).toBeVisible();
  const latestRead = page.waitForResponse(response => isChildHistory(response)
    && response.request().postDataJSON().direction === "tail"
    && response.request().postDataJSON().include.includes("final_response")
    && !response.request().postDataJSON().turn_ids?.length);
  await conversation.getByRole("button", { name: "返回对话", exact: true }).click();
  const latestResponse = await latestRead, latestPage = await latestResponse.json();
  assert.equal(latestResponse.status(), 200);
  assert.equal(latestPage.request_id, latestResponse.headers()["x-request-id"]);
  assert.equal(latestPage.data.thread_id, childThreadId);
  await expect(history).toContainText(childFinalText);
  const reopenedReport = page.waitForResponse(response => isChildHistory(response)
    && response.request().postDataJSON().turn_ids?.join(",") === childState.report_turn_id);
  const reportButton = conversation.getByRole("button", { name: "查看报告", exact: true });
  if (await reportButton.isVisible()) await reportButton.click();
  else {
    await conversation.getByRole("button", { name: "更多子线程操作" }).click();
    await page.keyboard.press("Home");
    await expect(page.getByRole("menuitem", { name: "查看报告", exact: true })).toBeFocused();
    await page.keyboard.press("Enter");
  }
  assert.equal((await reopenedReport).status(), 200);
  await expect(history).toContainText(childFinalText);
  await parentThread.locator("#viewModeButton").click();
  await page.getByRole("menuitemradio", { name: /^请求视图/ }).click();
  const card = parentThread.locator(".request-log-card").first();
  await card.locator(".request-log-card-summary").click();
  await card.getByRole("button", { name: /上游调用/ }).click();
  await card.getByRole("button", { name: /上游尝试 1/ }).click();
  const payload = card.locator(".request-log-upstream-payloads");
  await expect(payload.locator("strong")).toHaveText(["响应记录"]);
  assert.deepEqual(JSON.parse(await payload.locator("pre").innerText()), sessionLogItems.at(-1).upstream.attempts[0].response);
  await checkThreadListContrast(undefined, undefined, conversation, payload);
  const parentMessages = await Promise.all(parentLogItems.map(log => receivedMessages(log, threadOwner.thread_id)));
  const threadItems = childThreads?.data?.items ?? [];
  assert.equal(threadItems.length, 1, "后端 child-threads 必须返回 1 条委派子会话");
  assert.equal(threadItems[0]?.thread_id, childThreadId, "child-threads 的 thread_id 与面板不一致");
  result.persisted = {
    sessionLlmRequestCount: sessionLogItems.length,
    parentLlmRequestCount: parentLogItems.length,
    childLlmRequestCount: childLogs.length,
    reportLlmRequestCount: reportLogs.length,
    childSeed: { delegationId: control.delegation_id, task: tasks[0][1], parentThreadId: control.parent_thread_id },
    report: { jobId: reportLogs[0].job_id, childThreadId, finalText: reportFinalText },
    parentUpstreamMessageRoles: parentMessages.map(messages => messages.map(message => message.role)),
    childThreads: threadItems.map((thread) => ({
      thread_id: thread.thread_id,
      title: thread.title,
      admission_state: thread.admission_state,
      subagent_type: thread.subagent_type,
    })),
  };
  result.streams = {
    trace: streamResponses.filter((request) => streamKind(request) === "trace").length,
    message: streamResponses.filter((request) => streamKind(request) === "message").length,
  };

  await writeFile(resultPath, JSON.stringify(result, null, 2));
  assert.equal(result.persisted.sessionLlmRequestCount, 5, "三次父调用、一次子调用与一次自动回报必须共 5 次");
  assert.equal(result.persisted.parentLlmRequestCount, 3, "两个父会话 Job 必须产生 3 次上游模型请求");
  assert.equal(result.persisted.childLlmRequestCount, 1, "委派子线程必须产生 1 次上游模型请求");
  // 此最小工作区带有一条 MCP 目录来源；工具定义使用独立 tools 字段。
  const registeredContextRoles = ["user"];
  const requestRolePrefix = ["system", "user", ...registeredContextRoles];
  assert.deepEqual(result.persisted.parentUpstreamMessageRoles[0], requestRolePrefix);
  assert.deepEqual(result.persisted.parentUpstreamMessageRoles[1], [
    ...requestRolePrefix,
    "assistant",
    "user",
  ]);
  assert.ok(
    [
      [...requestRolePrefix, "assistant", "user", "assistant", "tool"],
      [...requestRolePrefix, "assistant", "user", "assistant"],
    ].some(
      (shape) =>
        JSON.stringify(shape) === JSON.stringify(result.persisted.parentUpstreamMessageRoles[2]),
    ),
    `parent 第三次请求角色形态不在预期集合内: ${JSON.stringify(result.persisted.parentUpstreamMessageRoles[2])}`,
  );
  assert.deepEqual(pageErrors, [], "浏览器 pageerror 出现");
  let recoveredConflicts = 0;
  for (const [index, response] of historyResponses.entries()) {
    if (!response.conflict) continue;
    const { detail } = await response.conflict;
    assert.equal(detail.code, "stale_turn_cursor");
    assert.equal(detail.reason, "history_view_revision");
    assert.ok(detail.current_history_view_revision > detail.cursor_history_view_revision);
    assert.ok(historyResponses.slice(index + 1).some(next => next.path === response.path && !next.conflict),
      `历史游标过期后未成功刷新 ${response.path}`);
    recoveredConflicts++;
  }
  const staleHistoryConsoleError = "Failed to load resource: the server responded with a status of 409 (Conflict)";
  assert.equal(consoleErrors.filter(error => error === staleHistoryConsoleError).length, recoveredConflicts);
  assert.deepEqual(consoleErrors.filter(error => error !== staleHistoryConsoleError), [], "浏览器 console error 出现");
  assert.deepEqual(failedRequests, [], "浏览器请求失败");
}

let failure;
try {
  await run();
} catch (error) {
  failure = error;
} finally {
  const errors = failure ? [failure] : [];
  if (failure && page) {
    try {
      await dumpFailureDiagnostics();
      await page.screenshot({ path: screenshotPath, fullPage: true });
    } catch (error) { errors.push(error); }
  }
  try { await scope.close(); } catch (error) { errors.push(error); }
  if (errors.length) throw new AggregateError(errors, "子 Thread 工作台验收失败");
}
