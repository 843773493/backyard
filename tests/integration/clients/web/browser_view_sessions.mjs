import assert from "node:assert/strict";
import { writeFile } from "node:fs/promises";
import { chromium } from "playwright";
import { expect } from "playwright/test";
import { TestRunContext } from "../../../harness/js/run-context.mjs";
import { newOperationId } from "../../../support/operation_ids.mjs";
import { testControl } from "../../../support/e2e_control/browser_client.mjs";

function required(name) {
  const value = process.env[name];
  if (!value) throw new Error(`缺少环境变量 ${name}`);
  return value;
}

const baseUrl = required("BACKYARD_BROWSER_BASE_URL");
const workspaceId = required("BACKYARD_BROWSER_WORKSPACE_ID");
const gatewayId = required("BACKYARD_BROWSER_GATEWAY_ID");
const owner = JSON.parse(required("BACKYARD_BROWSER_OWNER"));
const notificationSessionId = required("BACKYARD_BROWSER_NOTIFICATION_SESSION_ID");
const notificationThreadId = required("BACKYARD_BROWSER_NOTIFICATION_THREAD_ID");
const notificationSessionPath = `/api/v1/sessions/${notificationSessionId}`;
const notificationMessagesPath = `${notificationSessionPath}/threads/${notificationThreadId}/messages`;
const notificationTitle = "后台回复会话";
const resultPath = required("BACKYARD_BROWSER_RESULT_PATH");
const screenshotPath = required("BACKYARD_BROWSER_SCREENSHOT_PATH");
const scope = TestRunContext.fromTestFile("tests/integration/clients/web/test_browser_view_sessions.py");
const threadSelector = `section.backyard-thread[data-workspace-id="${owner.workspace_id}"][data-session-id="${owner.session_id}"][data-thread-id="${owner.thread_id}"]`;
const draftA = "仅浏览器 A 保存的草稿";
const draftB = "仅浏览器 B 保存的草稿";
const pageErrors = [];
const serverViewWrites = [];
const requests = [];
const bodySubscriptions = [];
const receivedEvents = [];
const scrollMeasurements = [];
const historyRecovery = [];
const unreadReadProof = {};
let pageA;
let failure;

function activeProjection(pane) {
  return pane.evaluate(element => {
    const shadow = element.querySelector('.backyard-react-surface').shadowRoot;
    const mount = shadow.querySelector('.react-session-content');
    const rootKey = Object.keys(mount).find(key => key.startsWith('__reactContainer$'));
    const visit = fiber => {
      if (!fiber) return;
      for (let hook = fiber.memoizedState; hook && 'memoizedState' in hook; hook = hook.next) {
        const state = hook.memoizedState;
        if (state?.messageStreamsByTurnStream instanceof Map) return state.messageStreamsByTurnStream;
      }
      return visit(fiber.child) ?? visit(fiber.sibling);
    };
    const streams = visit(mount[rootKey].stateNode.current);
    if (!streams) throw new Error('缺少实际消息流镜像');
    const encoder = new TextEncoder();
    const current = [...streams.values()];
    const bytes = current.reduce((sum, stream) => sum + stream.blocks.reduce((size, block) => size + (block.historySource ? 0
      : encoder.encode(block.text).byteLength + (block.items.length ? encoder.encode(JSON.stringify(block.items)).byteLength : 0)), 0), 0);
    const tools = current.flatMap(stream => Object.entries(stream.toolCalls).map(([id, call]) => ({
      id, resultItem: call.result_anchor?.item_id ?? null,
      hasResultBody: stream.toolExecutions.some(execution => execution.tool_call_id === id && execution.result != null),
    })));
    return { bytes, tools };
  });
}

async function api(page, pathname, init = {}) {
  return page.evaluate(async ({ pathname, init, workspaceId, gatewayId }) => {
    const credential = await fetch("/api/gateway/auth/local-credential");
    if (!credential.ok) throw new Error(`读取本地凭据失败 ${credential.status}`);
    const token = (await credential.json()).data.token;
    const headers = new Headers(init.headers ?? {});
    headers.set("X-Local-Token", token);
    if (pathname.startsWith("/api/v1/")) {
      headers.set("X-Backyard-Workspace-Id", workspaceId);
      headers.set("X-Backyard-Target-Gateway-Id", gatewayId);
    }
    const response = await fetch(pathname, { ...init, headers, credentials: "include" });
    const payload = await response.json();
    if (!response.ok) throw new Error(`API ${response.status}: ${JSON.stringify(payload)}`);
    if (!payload.request_id || response.headers.get("X-Request-ID") !== payload.request_id) {
      throw new Error(`响应 request_id 不一致：${pathname}`);
    }
    return payload.data;
  }, { pathname, init, workspaceId, gatewayId });
}

async function waitUntil(predicate, label, timeout = 30_000) {
  const deadline = Date.now() + timeout;
  while (Date.now() < deadline) {
    if (await predicate()) return;
    await new Promise(resolve => setTimeout(resolve, 100));
  }
  throw new Error(`等待${label}超时`);
}

function observe(page, name) {
  page.on("pageerror", error => pageErrors.push({ page: name, error: error.message }));
  page.on("request", request => {
    const path = new URL(request.url()).pathname;
    if (/(?:\/view-state|\/ui-settings)$/.test(path) && ["PUT", "PATCH", "POST"].includes(request.method())) {
      serverViewWrites.push({ page: name, path, method: request.method() });
    }
    if (path.startsWith("/api/")) requests.push({ page: name, path, method: request.method() });
  });
  page.on("websocket", socket => {
    if (new URL(socket.url()).pathname !== "/api/gateway/realtime") return;
    socket.on("framesent", ({ payload }) => {
      if (typeof payload !== "string") return;
      const frame = JSON.parse(payload);
      if (typeof frame.path === "string") requests.push({ page: name, path: frame.path.split("?")[0], method: "WS" });
      if (frame.type === "subscribe" || frame.type === "unsubscribe") bodySubscriptions.push({ page: name, frame });
    });
    socket.on("framereceived", ({ payload }) => {
      if (typeof payload !== "string") return;
      const frame = JSON.parse(payload);
      if (frame.type !== "headers" && frame.type !== "event") return;
      receivedEvents.push({ page: name, subscriptionId: frame.subscription_id,
        event: frame.event, sequence: frame.id, bytes: Buffer.byteLength(payload),
        requestId: frame.headers?.["x-request-id"] });
    });
  });
}

async function initialize(page) {
  await page.goto(new URL("/", baseUrl).href, { waitUntil: "domcontentloaded" });
  await expect(page.getByTestId("workspace-navigation-root-drop-target")).toBeVisible({ timeout: 30_000 });
  const workspaces = await api(page, "/api/gateway/workspaces");
  assert.deepEqual(workspaces.active_workspace, { gateway_id: gatewayId, workspace_id: workspaceId });
  assert.equal((await api(page, "/api/v1/workspace")).workspace_id, workspaceId);
  await expect(page.getByRole("button", { name: "用户视图", exact: true })).toHaveCount(0);
}

async function openThread(page) {
  await page.locator(`button[data-session-id="${owner.session_id}"]`).dblclick();
  const thread = page.locator(threadSelector);
  await expect(thread).toBeVisible();
  await expect(thread.locator("#input")).toBeVisible({ timeout: 30_000 });
  await expect(thread.locator('.chat-turn').first()).toBeVisible();
  return thread;
}

/** 只读 Workbench 自己生成的编辑器 memento，定位当前 Thread 的资源条目。 */
async function readView(page) {
  const resource = `backyard-thread://${gatewayId}/${workspaceId}/${owner.session_id}/${owner.thread_id}`;
  return page.evaluate(async resource => {
    const databases = (await indexedDB.databases()).filter(({ name }) => name?.startsWith("vscode-web-state-db-"));
    for (const { name } of databases) {
      const value = await new Promise((resolve, reject) => {
        const opening = indexedDB.open(name);
        opening.onerror = () => reject(opening.error);
        opening.onsuccess = () => {
          const database = opening.result;
          const transaction = database.transaction("ItemTable", "readonly");
          const request = transaction.objectStore("ItemTable").get("memento/backyard.editor.threadPane");
          transaction.oncomplete = () => { database.close(); resolve(request.result); };
          transaction.onabort = () => { database.close(); reject(transaction.error); };
        };
      });
      if (!value) continue;
      const entry = JSON.parse(value).threadViewState?.find(([key]) => key === resource);
      const views = entry ? Object.values(entry[1]) : [];
      return views.find(view => view.threadLocation?.kind === "viewport")?.threadLocation.position ?? null;
    }
    return null;
  }, resource);
}

async function assertRestored(thread, saved) {
  await expect(thread.locator("#input")).toHaveValue(draftA);
  await expect(thread.getByRole("button", { name: "切换会话资源", exact: true })).toHaveAttribute("aria-expanded", "true");
  await expect(thread.getByRole("tab", { name: "任务", exact: true })).toHaveAttribute("aria-selected", "true");
  const scroller = thread.locator(".chat-virtual-list");
  assert.ok(saved.reading_anchor?.node_key);
  let measured;
  try {
    await waitUntil(async () => {
      measured = await scroller.evaluate((element, anchor) => {
    const node = [...element.querySelectorAll('[data-transcript-node]')]
      .find(node => node.dataset.transcriptNode === JSON.stringify(anchor.node_key));
    const turns = [...element.querySelectorAll('[data-turn-id]')].map(turn => turn.dataset.turnId);
    if (!node || !node.getBoundingClientRect().height) return { turns, delta: null };
    const blocks = [...node.querySelectorAll('p, pre, li, blockquote, h1, h2, h3, h4, table, img')]
      .filter(block => block.closest('[data-transcript-node]') === node
        && !block.parentElement?.closest('p, pre, li, blockquote, h1, h2, h3, h4, table, img')?.closest('[data-transcript-node]')?.isSameNode(node));
    const target = blocks[anchor.content_position.block] ?? node;
    const box=target.getBoundingClientRect(), viewport=element.getBoundingClientRect();
    const point=box.top+Math.min(anchor.content_position.offset_px,box.height);
    return { turns, delta: point-viewport.top-anchor.viewport_offset_px,
      top: element.scrollTop, max: element.scrollHeight - element.clientHeight };
      }, saved.reading_anchor);
      return measured.delta !== null && Math.abs(measured.delta) < 5;
    }, "真实展示节点和节点内位置恢复");
  } finally {
    scrollMeasurements.push({ phase: "restore", saved: saved.reading_anchor, ...measured });
  }
}

/** 只暂停真实请求；新页面没有旧 JS 内存，先显内容只能来自浏览器持久缓存。 */
async function verifyHistoryBootstrap(page, expectCache, open) {
  const pathname = `/api/v1/sessions/${owner.session_id}/bootstrap`;
  const matches = url => url.pathname === pathname && url.searchParams.get("thread_id") === owner.thread_id;
  const heldRequests = [];
  const evidence = { expectCache, heldRequests, sessionId: owner.session_id,
    workspaceId: owner.workspace_id, threadId: owner.thread_id };
  historyRecovery.push(evidence);
  let release;
  const released = new Promise(resolve => { release = resolve; });
  const intercept = async route => {
    const request = route.request();
    if (request.method() !== "GET" || request.headers()["x-backyard-workspace-id"] !== workspaceId
      || request.headers()["x-backyard-target-gateway-id"] !== gatewayId) {
      await route.continue();
      return;
    }
    heldRequests.push({ url: request.url(), gatewayId: request.headers()["x-backyard-target-gateway-id"], workspaceId: request.headers()["x-backyard-workspace-id"],
      threadId: new URL(request.url()).searchParams.get("thread_id") });
    await released;
    await route.continue();
  };
  await page.route(matches, intercept);
  try {
    await open();
    const thread = page.locator(threadSelector);
    await expect(thread).toBeVisible();
    await waitUntil(() => heldRequests.length > 0, "精确 Thread 历史 bootstrap 请求进入延迟点");
    const cached = thread.locator(".native-thread-cached-history");
    const composer = thread.getByTestId("composer-input");
    const offlineDraft = "历史校准前编辑的本地草稿";
    let initialDraft;
    let mountedComposer;
    let cachedTurnIds = [];
    let cachedControlCount = 0;
    if (expectCache) {
      await expect(cached).toBeVisible();
      const sync = thread.locator('[data-status-section="availability"]');
      await expect(sync).toBeVisible();
      await expect(thread.getByTestId("thread-status")).toHaveCount(1);
      await expect(thread.locator('[data-status-section="system"]')).toHaveCount(0);
      assert.equal(await cached.getByTestId("thread-status").count(), 0, "同步状态不插入 transcript 顶部");
      await expect(cached.locator(".chat-turn").first()).toBeVisible();
      const userMessage = cached.getByRole("group", { name: "用户消息", exact: true }).first();
      await userMessage.click({ button: "right" });
      await expect(page.getByRole("menuitem", { name: "复制此项", exact: true })).toBeEnabled();
      for (const name of ["分支到子线程", "分支到子会话", "分支选项…"]) {
        await expect(page.getByRole("menuitem", { name, exact: true })).toBeDisabled();
        cachedControlCount += 1;
      }
      await expect(page.getByRole("menuitem", { name: "编辑并从此处继续", exact: true })).toHaveCount(0);
      await page.keyboard.press("Escape");
      cachedTurnIds = await cached.locator(".chat-turn").evaluateAll(turns => turns.map(turn => turn.dataset.turnId));
      assert.ok(cachedTurnIds.length > 0);
      assert.ok(cachedTurnIds.every(id => /^job-000[1-8]$/.test(id)), "缓存正文必须来自当前 owner 已加载的真实历史");
      assert.match(await cached.innerText(), /用户问题 [1-8]/);
      if (process.env.BACKYARD_BROWSER_VIEW_SCENARIO === "cached-composer") {
        const failure = cached.locator('.chat-turn[data-turn-id="job-0007"]');
        const failureDetails = thread.locator('[data-status-panel="system"]').getByText('该记录未保存失败详情', { exact: true });
        await expect(failureDetails).toBeHidden();
        const failureToggle = failure.getByRole('button', { name: '在系统提示中查看原因', exact: true });
        await failureToggle.focus();
        await expect(failureToggle).toBeFocused();
        await page.keyboard.press('Enter');
        await expect(failureDetails).toBeVisible();
        await thread.locator('[data-status-section="system"]').click();
        await expect(failureDetails).toBeHidden();
      }
      await expect(composer).toBeEditable();
      initialDraft = await composer.inputValue();
      mountedComposer = await composer.elementHandle();
      await composer.fill(offlineDraft);
      await expect(thread.getByTestId("composer-send")).toHaveAttribute("aria-disabled", "true");
      if (process.env.BACKYARD_BROWSER_VIEW_SCENARIO === "cached-composer") {
        // 首次校准尚未完成时切走，检查面板仍应独立显示，回到对话必须重新校准。
        const chooseView = async label => {
          await thread.locator("#viewModeButton").click();
          await page.getByRole("menuitemradio", { name: new RegExp("^" + label) }).click();
        };
        for (const [label, panel] of [["请求视图", ".request-log-panel"], ["上下文状态", ".agent-state-panel"], ["事件视图", ".event-queue-panel"]]) {
          await chooseView(label);
          await expect(thread.locator(panel)).toBeVisible();
          await expect(cached).toBeHidden();
          await expect(thread.getByText(/正在显示本机历史缓存/)).toBeHidden();
          await expect(thread.getByTestId("composer-send")).toHaveAttribute("aria-disabled", "true");
        }
        const previousRequests = heldRequests.length;
        await chooseView("默认视图");
        await waitUntil(() => heldRequests.length > previousRequests, "返回对话后重新读取未确认的历史");
        await expect(cached).toBeVisible();
        await expect(sync).toBeVisible();
      }
    } else {
      await expect(cached).toHaveCount(0);
      await expect(thread.locator(".chat-turn")).toHaveCount(0);
      await expect(thread.locator('[data-status-section="availability"]')).toBeVisible();
    }
    const responseReady = page.waitForResponse(response => {
      const request = response.request();
      return matches(new URL(response.url())) && request.method() === "GET"
        && request.headers()["x-backyard-workspace-id"] === workspaceId
        && request.headers()["x-backyard-target-gateway-id"] === gatewayId;
    });
    release();
    const response = await responseReady;
    assert.equal(response.status(), 200, await response.text());
    const payload = await response.json();
    assert.equal(payload.data.session.session_id, owner.session_id);
    assert.equal(payload.data.session.workspace_id, owner.workspace_id);
    assert.equal(payload.data.thread_id, owner.thread_id);
    assert.ok(payload.request_id);
    assert.equal(response.headers()["x-request-id"], payload.request_id);
    await expect(composer).toBeVisible({ timeout: 30_000 });
    await expect(cached).toHaveCount(0);
    await expect(thread.locator(".chat-turn").first()).toBeVisible();
    if (mountedComposer) {
      await expect(composer).toHaveValue(offlineDraft);
      assert(await composer.evaluate((element, original) => element === original, mountedComposer));
      await mountedComposer.dispose();
      await expect(thread.getByTestId("composer-send")).toHaveAttribute("aria-disabled", "false");
      await composer.fill(initialDraft);
      evidence.draftPreserved = true;
    }
    Object.assign(evidence, { cachedTurnIds, cachedControlCount, requestId: payload.request_id,
      cachedActionsDisabled: expectCache ? true : null, liveAfterSync: true });
    return thread;
  } finally {
    release();
    await page.unrouteAll({ behavior: "wait" });
  }
}

async function openWithColdHistory(context) {
  const page = await context.newPage();
  observe(page, "B");
  const thread = await verifyHistoryBootstrap(page, false, async () => {
    await initialize(page);
    // 初次启动的欢迎页完成激活后，再从导航树打开 Thread。
    await expect(page.locator('.gettingStartedContainer:visible')).toBeVisible({ timeout: 30_000 });
    await page.locator(`button[data-session-id="${owner.session_id}"]`).dblclick();
  });
  return { page, thread };
}

async function reopenWithCachedHistory(context) {
  await pageA.evaluate(() => globalThis.backyardWorkbenchLifecycle.prepareToClose());
  await pageA.close();
  pageA = await context.newPage();
  observe(pageA, "A-reopened");
  return verifyHistoryBootstrap(pageA, true, () => initialize(pageA));
}

function notificationRow(page) {
  return page.locator(`button[data-session-id="${notificationSessionId}"]`);
}

function notificationBadge(page) {
  return notificationRow(page).locator("..").locator(".session-status-icon.session-status-unread");
}

async function completeNotificationJob(page, content) {
  const accepted = await api(page, notificationMessagesPath, {
    method: "POST", headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ operation_id: newOperationId(), message: { role: "user", content }, run: { mode: "single_agent", agent_id: "default" } }),
  });
  assert.equal(accepted.thread_id, notificationThreadId);
  await waitUntil(async () => {
    const job = await api(page, `/api/v1/jobs/${accepted.job_id}`);
    if (["failed", "cancelled", "timed_out"].includes(job.status)) throw new Error(`通知执行失败：${JSON.stringify(job)}`);
    return ["completed", "succeeded"].includes(job.status);
  }, "后台任务完成", 60_000);
  return accepted.job_id;
}

async function assertUnreadSearch(page) {
  const header = page.getByRole("button", { name: "会话部分", exact: true });
  const searchButton = page.getByRole("toolbar", { name: "会话操作", exact: true })
    .getByRole("button", { name: "搜索会话", exact: true });
  await header.hover();
  await searchButton.click();
  const searchReady = page.waitForResponse(response => {
    const url = new URL(response.url());
    return response.request().method() === "POST" && url.pathname === "/api/gateway/search"
      && response.request().postDataJSON().queries.some(query => query.category === "catalog" && query.query === notificationSessionId);
  });
  const searchBox = page.getByRole("searchbox", { name: "查找会话", exact: true });
  await expect(searchBox).toBeFocused();
  await searchBox.fill(notificationSessionId);
  const response = await searchReady;
  assert.equal(response.status(), 200, await response.text());
  const events = (await response.text()).split("\n").filter(line => line.startsWith("data: ")).map(line => JSON.parse(line.slice(6)));
  const { request_id: requestId } = events.at(-1);
  assert.ok(requestId);
  assert.equal(response.headers()["x-request-id"], requestId);
  assert.ok(events.every(event => event.request_id === requestId));
  const foundItems = events.filter(event => event.type === "page" && event.page.category === "catalog")
    .flatMap(event => event.page.catalog.items.map(item => ({ node: item.node, owner: event.branch.branch.owner })));
  assert.equal(foundItems.length, 1, "精确 Session ID 必须只返回所属会话");
  const { node, owner: foundOwner } = foundItems[0];
  assert.deepEqual(foundOwner, { gateway_id: gatewayId, workspace_id: workspaceId });
  assert.equal(node.session_id, notificationSessionId);
  assert.equal(node.kind, "session");
  const searchedOwner = events.find(event => event.type === "scope").scope.branches
    .find(branch => branch.owner.workspace_id === workspaceId && branch.owner.gateway_id === gatewayId);
  assert.deepEqual(searchedOwner.owner, foundOwner);
  const searchResult = page.getByRole("region", { name: "跨工作区搜索结果", exact: true })
    .getByRole("button").filter({ has: page.locator("strong", { hasText: node.name }) });
  await expect(searchResult).toHaveCount(1);
  await expect(searchResult.getByRole("status", { name: "会话有待看内容", exact: true })).toBeVisible();
  unreadReadProof.search = { requestId, gatewayId, workspaceId, sessionId: node.session_id };
  await header.hover();
  await searchButton.click();
  await expect(searchBox).toBeHidden();
  await expect(notificationRow(page)).toBeVisible();
  await header.hover();
  await searchButton.click();
  await expect(searchBox).toBeFocused();
  await expect(searchBox).toHaveValue("");
  await searchBox.press("Escape");
  await expect(searchBox).toBeHidden();
}

async function verifyUnreadReplies(pageB) {
  const selector = `section.backyard-thread[data-workspace-id="${workspaceId}"][data-session-id="${notificationSessionId}"][data-thread-id="${notificationThreadId}"]`;
  const userContent = "未打开会话的保密正文";
  const firstReply = "未打开时生成的回复。";
  const nextReply = "已打开会话的后台回复。";
  for (const page of [pageA, pageB]) {
    await expect(notificationRow(page)).toBeVisible();
    await expect(page.locator(selector)).toHaveCount(0);
  }
  await completeNotificationJob(pageB, userContent);
  let event;
  await waitUntil(async () => {
    const activity = await api(pageB, "/api/v1/session-catalog/events?after=0&limit=100");
    event = activity.items.find(item => item.session_id === notificationSessionId && item.status === "reply_ready");
    return Boolean(event);
  }, "取得未打开会话的完成事件");
  const activityText = JSON.stringify(event);
  for (const privateValue of [userContent, firstReply, "tool_call", "tool_result"]) assert.ok(!activityText.includes(privateValue));
  for (const page of [pageA, pageB]) {
    await expect(notificationBadge(page)).toBeVisible();
    await expect(page.locator(selector)).toHaveCount(0);
  }
  await expect.poll(() => pageA.evaluate(() => globalThis.taskbarBadgeUpdates)).toEqual([0, 1]);
  assert.equal(event.thread_id, notificationThreadId);
  assert.ok(event.job_id);
  assert.ok(!requests.some(({ method, path }) => (path === notificationSessionPath || path.startsWith(`${notificationSessionPath}/`))
    && (path !== notificationMessagesPath || method !== "POST")),
    "未打开的会话不应随工作区活动事件读取详情或历史");
  unreadReadProof.unopenedEventId = event.event_id;

  // A 使用桌面桥接的 Profile；B 保持浏览器默认设置并取得站点通知权限。
  await pageA.evaluate(async () => { await globalThis.workbench.commands.executeCommand("workbench.action.openSettings"); });
  const settings = pageA.locator(".settings-editor.backyard-settings:visible");
  await settings.locator(".settings-toc-container").getByText("通知", { exact: true }).click();
  const sound = settings.getByRole("checkbox", { name: "播放通知声音", exact: true });
  await expect(settings.getByRole("checkbox", { name: "显示新回复通知", exact: true })).toBeChecked();
  await expect(sound).toBeChecked();
  await sound.click();
  await expect(sound).not.toBeChecked();
  await pageA.evaluate(() => globalThis.workbench.commands.executeCommand("workbench.action.closeModalEditor"));
  await expect(settings).toBeHidden();
  await pageB.context().grantPermissions(["notifications"], { origin: new URL(baseUrl).origin });

  const responseReady = pageB.waitForResponse(response => new URL(response.url()).pathname === notificationSessionPath
    && response.request().method() === "GET" && response.request().headers()["x-backyard-workspace-id"] === workspaceId
    && response.request().headers()["x-backyard-target-gateway-id"] === gatewayId);
  await notificationRow(pageB).dblclick();
  const response = await responseReady;
  assert.equal(response.status(), 200, await response.text());
  const payload = await response.json();
  assert.equal(payload.data.session_id, notificationSessionId);
  assert.equal(payload.data.workspace_id, workspaceId);
  assert.equal(payload.data.thread_id, notificationThreadId);
  assert.ok(payload.request_id);
  assert.equal(response.headers()["x-request-id"], payload.request_id);
  unreadReadProof.opened = { requestId: payload.request_id, workspaceId, gatewayId,
    sessionId: payload.data.session_id, threadId: payload.data.thread_id };
  await notificationRow(pageA).dblclick();

  for (const page of [pageA, pageB]) {
    const thread = page.locator(selector);
    await expect(thread.getByTestId("composer-input")).toBeVisible({ timeout: 30_000 });
    await expect(thread.getByText(firstReply, { exact: true })).toBeVisible();
    await expect(notificationBadge(page)).toHaveCount(0);
    // 切到另一个编辑器，目标 Thread 保留标签并停止正文观察。
    await page.getByRole("tab", { name: owner.title, exact: true }).click();
    await expect(page.locator(threadSelector).getByTestId("composer-input")).toBeVisible();
    await expect(page.getByRole("tab", { name: notificationTitle, exact: true })).toHaveAttribute("aria-selected", "false");
  }
  await expect.poll(() => pageA.evaluate(() => globalThis.taskbarBadgeUpdates)).toEqual([0, 1, 0]);
  await pageA.evaluate(() => { globalThis.taskbarBadgeUpdates.length = 0; globalThis.desktopReplyNotifications.length = 0; });
  await pageB.evaluate(() => { globalThis.browserReplyNotifications.length = 0; });
  const backgroundRequestStart = requests.length;
  // Headless Chromium 中只模拟窗口可见性，消息和浏览器通知仍走真实入口。
  await pageB.evaluate(() => {
    Object.defineProperty(document, "visibilityState", { configurable: true, value: "hidden" });
    document.dispatchEvent(new Event("visibilitychange"));
  });
  try {
    await pageA.context().setOffline(true);
    try {
      await pageA.evaluate(() => globalThis.activityConnection.close());
      await completeNotificationJob(pageB, "已打开但在后台的测试消息");
      await expect(notificationBadge(pageB)).toBeVisible({ timeout: 30_000 });
      assert.deepEqual(await pageA.evaluate(() => globalThis.desktopReplyNotifications), []);
    } finally {
      await pageA.context().setOffline(false);
    }
    for (const page of [pageA, pageB]) {
      await expect(notificationBadge(page)).toBeVisible({ timeout: 30_000 });
      await expect(notificationRow(page)).toHaveAttribute("aria-description", "会话有待看内容");
      await expect(page.getByRole("tab", { name: `${notificationTitle}, 有新回复`, exact: true })).toBeVisible();
    }
    const desktop = () => pageA.evaluate(() => globalThis.desktopReplyNotifications);
    const browser = () => pageB.evaluate(() => globalThis.browserReplyNotifications);
    await expect.poll(desktop).toEqual([{ title: "有新回复", body: notificationTitle, sound: false }]);
    await expect.poll(browser).toEqual([{ title: "有新回复", body: notificationTitle, silent: false }]);
    unreadReadProof.delivery = { desktopReconnected: true, browserVisibility: "emulated-hidden", desktop: await desktop(), browser: await browser() };
    assert.ok(!requests.slice(backgroundRequestStart).some(({ path }) => path === `${notificationSessionPath}/threads/${notificationThreadId}/transcript/events`));
  } finally {
    await pageB.evaluate(() => {
      delete document.visibilityState;
      document.dispatchEvent(new Event("visibilitychange"));
    });
  }
  assert.deepEqual(await pageA.evaluate(() => globalThis.taskbarBadgeUpdates), [1]);
  await pageB.bringToFront();
  await expect(notificationBadge(pageB)).toBeVisible();
  await assertUnreadSearch(pageB);
  await pageB.getByRole("tab", { name: `${notificationTitle}, 有新回复`, exact: true }).click();
  await expect(pageB.locator(selector).getByText(nextReply, { exact: true })).toBeVisible();
  await expect(notificationBadge(pageB)).toHaveCount(0);
  await expect(pageB.getByRole("tab", { name: notificationTitle, exact: true })).toHaveAttribute("aria-selected", "true");
  await expect(notificationBadge(pageA)).toBeVisible();
  const unreadTabA = pageA.getByRole("tab", { name: `${notificationTitle}, 有新回复`, exact: true });
  await expect(unreadTabA).toBeVisible();
  assert.deepEqual(await pageA.evaluate(() => globalThis.taskbarBadgeUpdates), [1]);
  await pageA.bringToFront();
  await expect(unreadTabA).toBeVisible();
  await unreadTabA.click();
  await expect(notificationBadge(pageA)).toHaveCount(0);
  await expect.poll(() => pageA.evaluate(() => globalThis.taskbarBadgeUpdates)).toEqual([1, 0]);
}

async function verifyUnreadAtStreamSettlement() {
  const thread = pageA.locator(`section.backyard-thread[data-thread-id="${notificationThreadId}"]:visible`);
  const badgeUpdates = () => pageA.evaluate(() => globalThis.taskbarBadgeUpdates);
  const running = notificationRow(pageA).locator("..").locator(".session-status-icon.session-status-running");
  const proofs = [];
  for (const returnBeforeSettlement of [false, true]) {
    const label = returnBeforeSettlement ? "切回原会话" : "停留在另一会话";
    const partial = `${label}的流式正文。`;
    const [callId] = await testControl({ action: "plan_chat", session_id: notificationSessionId,
      thread_id: notificationThreadId, model: "e2e-stub-model", url: required("BACKYARD_BROWSER_MODEL_URL"),
      responses: [{ response_id: `unread-settlement-${returnBeforeSettlement}`, deltas: [
        { role: "assistant", content: partial }, { content: "正文继续输出。" },
      ], finish_reason: "stop" }] });
    const barrier = { operation_id: callId, phase: "model.response_frame/1", timeout: 25 };
    await testControl({ action: "arm", ...barrier });
    await pageA.bringToFront();
    const before = await badgeUpdates();
    const completion = completeNotificationJob(pageA, label);
    void completion.catch(() => {});
    try {
      await testControl({ action: "acknowledged", ...barrier });
      await expect(thread.getByText(partial, { exact: true })).toBeVisible();
      await expect(running).toBeVisible();
      await pageA.getByRole("tab", { name: owner.title, exact: true }).click();
      await expect(pageA.locator(threadSelector).getByTestId("composer-input")).toBeVisible();
      await expect(notificationBadge(pageA)).toHaveCount(0);
      if (returnBeforeSettlement) {
        // 运行状态也是标签页可访问名称的一部分，按对应会话行返回。
        await notificationRow(pageA).dblclick();
        await expect(thread.getByText(partial, { exact: true })).toBeVisible();
      }
    } finally {
      await testControl({ action: "release", ...barrier });
    }
    const jobId = await completion;
    await expect(running).toHaveCount(0);
    if (returnBeforeSettlement) {
      await expect(thread.getByText(`${partial}正文继续输出。`, { exact: true })).toBeVisible();
      await expect(notificationBadge(pageA)).toHaveCount(0);
      assert.deepEqual(await badgeUpdates(), before);
    } else {
      await expect(notificationBadge(pageA)).toBeVisible();
      await expect.poll(badgeUpdates).toEqual([...before, 1]);
      await pageA.getByRole("tab", { name: `${notificationTitle}, 有新回复`, exact: true }).click();
      await expect(notificationBadge(pageA)).toHaveCount(0);
      await expect.poll(badgeUpdates).toEqual([...before, 1, 0]);
    }
    proofs.push({ jobId, callId, returnBeforeSettlement, unreadOnSettlement: !returnBeforeSettlement });
  }
  unreadReadProof.streamSettlement = proofs;
}

async function verifySharedBodyObservation(pageB) {
  const path = `${notificationSessionPath}/threads/${notificationThreadId}/transcript/events`;
  const selector = `section.backyard-thread[data-thread-id="${notificationThreadId}"]:visible`;
  const panes = pageA.locator(selector), independent = pageB.locator(selector);
  const subscriptions = (name) => {
    const active = new Set();
    for (const {page, frame} of bodySubscriptions) {
      if (page !== name) continue;
      if (frame.type === "subscribe" && frame.path.split("?")[0] === path) active.add(frame.subscription_id);
      if (frame.type === "unsubscribe") active.delete(frame.subscription_id);
    }
    return [...active];
  };
  await expect.poll(() => [subscriptions("A-reopened").length, subscriptions("B").length]).toEqual([1, 1]);
  const first = subscriptions("A-reopened")[0], second = subscriptions("B")[0];
  const frameStart = bodySubscriptions.length;
  await pageA.evaluate(() => globalThis.workbench.commands.executeCommand("workbench.action.splitEditorRight"));
  await expect(panes).toHaveCount(2);
  for (const pane of await panes.all()) await expect(pane.getByTestId("composer-input")).toBeEditable();

  const toolIds = ["visible-read-first", "visible-read-held"];
  const [toolCallId, callId] = await testControl({ action: "plan_chat", session_id: notificationSessionId, thread_id: notificationThreadId,
    model: "e2e-stub-model", url: required("BACKYARD_BROWSER_MODEL_URL"),
    responses: [{ response_id: "shared-visible-tools", deltas: [{ role: "assistant", tool_calls: toolIds.map((id, index) => ({
      index, id, type: "function", function: { name: "read_file", arguments: JSON.stringify({path: index ? "test.md" : "README.md"}) },
    })) }], finish_reason: "tool_calls" }, { response_id: "shared-visible-transcript", deltas: [
      {role: "assistant", content: "两处可见正文。"}, {content: "第一个视图关闭后继续。"},
      {content: "长正文。".repeat(12_000) + "最后一个视图关闭后，独立客户端继续。"},
    ], finish_reason: "stop" }] });
  const barrier = (index, action) => testControl({action, operation_id: callId, phase: `model.response_frame/${index}`, timeout: 45});
  const heldResult = action => testControl({action, operation_id: `${toolCallId}:tool-call:${toolIds[1]}`,
    phase: "agent.tool.before_invoke", timeout: 25});
  for (const index of [1, 2, 3]) await barrier(index, "arm");
  await heldResult("arm");
  let resultHeld = true;
  const blocked = new Set([1, 2, 3]);
  const release = async index => { await barrier(index, "release"); blocked.delete(index); };
  const completion = completeNotificationJob(pageB, "分屏可见性的实时验证");
  void completion.catch(() => {});
  try {
    await heldResult("acknowledged");
    const inspectTools = async () => (await activeProjection(independent)).tools;
    await expect.poll(inspectTools).toEqual([
      {id: expect.stringMatching(/visible-read-first$/), resultItem: expect.any(String), hasResultBody: false},
      {id: expect.stringMatching(/visible-read-held$/), resultItem: null, hasResultBody: expect.any(Boolean)},
    ]);
    const parallelHandoff = await inspectTools();
    const running = independent.locator('.chat-turn').filter({ hasText: '分屏可见性的实时验证' });
    const processHeading = running.locator('.chat-process-header > .chat-thinking-toggle');
    await expect(processHeading).toHaveAttribute('aria-expanded', 'true');
    await running.locator('.chat-activity-group > .chat-thinking-toggle').first().click();
    const selectedResult = parallelHandoff[0].resultItem;
    const firstTool = running.locator(`.chat-tool-row[data-response-sources*=${JSON.stringify(selectedResult)}]`);
    const detailResponse = pageB.waitForResponse(response => {
      const request = response.request();
      return request.method() === 'POST' && new URL(response.url()).pathname.endsWith('/history') &&
        request.postDataJSON().item_ids?.includes(selectedResult);
    });
    await firstTool.locator('.chat-tool-summary').click();
    const detail = await detailResponse;
    const detailBody = await detail.json();
    assert.equal(detail.status(), 200, JSON.stringify(detailBody));
    const resultPart = detailBody.data.items[0].response_items.find(part => part.source.item_id === selectedResult);
    assert.equal(resultPart?.projection, 'detail');
    assert.equal(detailBody.request_id, detail.headers()['x-request-id']);
    await expect(firstTool.locator('.chat-tool-summary')).not.toHaveAttribute('aria-busy', 'true');
    await firstTool.locator('.chat-tool-summary').click();
    await heldResult("release");
    resultHeld = false;
    await barrier(1, "acknowledged");
    for (const pane of await panes.all()) await expect(pane).toContainText("两处可见正文。");
    await expect(independent).toContainText("两处可见正文。");
    await pageA.evaluate(() => globalThis.workbench.commands.executeCommand("workbench.action.closeActiveEditor"));
    await expect(panes).toHaveCount(1);
    assert.deepEqual(subscriptions("A-reopened"), [first]);
    await release(1);
    await barrier(2, "acknowledged");
    await expect(panes).toContainText("第一个视图关闭后继续。");
    await expect(independent).toContainText("第一个视图关闭后继续。");
    await panes.getByTestId("composer-input").focus();
    await pageA.evaluate(uri => globalThis.workbench.commands.executeCommand('_workbench.open', uri),
      `backyard-thread://${gatewayId}/${workspaceId}/${owner.session_id}/${owner.thread_id}`);
    await expect(panes).toHaveCount(0);
    await expect.poll(() => subscriptions("A-reopened")).toEqual([]);
    assert.deepEqual(subscriptions("B"), [second]);
    await release(2);
    await barrier(3, "acknowledged");
    await expect(independent).toContainText("最后一个视图关闭后，独立客户端继续。");
    const active = await activeProjection(independent);
    const activeBytes = active.bytes;
    assert.ok(active.tools.length === 2 && active.tools.every(tool => tool.resultItem && !tool.hasResultBody));
    assert.ok(activeBytes >= 140_000, `单项活动正文尚未载入: ${activeBytes}`);
    await expect(processHeading).toHaveAttribute('aria-expanded', 'true');
    await processHeading.click();
    await expect(running.locator('.chat-turn-activity > .chat-thinking-body')).toHaveCount(0);
    assert.equal((await activeProjection(independent)).bytes, activeBytes);
    assert.deepEqual(subscriptions("B"), [second]);
    await processHeading.click();
    await expect(independent).toContainText("最后一个视图关闭后，独立客户端继续。");
    const cancellations = [first, second].map((id, index) => bodySubscriptions.slice(frameStart).filter(({page, frame}) =>
      page === ["A-reopened", "B"][index] && frame.type === "unsubscribe" && frame.subscription_id === id).length);
    assert.deepEqual(cancellations, [1, 0]);
    const receivedBeforeResume = receivedEvents.length;
    const resumedAt = performance.now();
    await pageA.getByRole("tab", { name: notificationTitle, exact: false }).first().click();
    await expect(panes.getByTestId("composer-input")).toBeEditable();
    await expect(panes).toContainText("最后一个视图关闭后，独立客户端继续。");
    const [resumedSubscription] = subscriptions("A-reopened");
    assert.ok(resumedSubscription);
    assert.notEqual(resumedSubscription, first);
    const activeResumeMs = performance.now() - resumedAt;
    const resumedFrames = receivedEvents.slice(receivedBeforeResume).filter(frame => frame.page === "A-reopened"
      && frame.subscriptionId === resumedSubscription);
    const streamFrames = resumedFrames.filter(frame => !frame.event?.startsWith("transcript.") && frame.event);
    assert.deepEqual(streamFrames.map(frame => frame.event), ["stream.snapshot"]);
    const snapshot = streamFrames[0];
    const requestId = resumedFrames.find(frame => frame.requestId)?.requestId;
    assert.ok(requestId && Number(snapshot.sequence) > 0);
    assert.ok(activeResumeMs <= 2000, JSON.stringify({ activeResumeMs, requestId, snapshot }));
    await release(3);
    await completion;
    await expect.poll(() => activeProjection(independent)).toEqual({bytes: 0, tools: []});
    await expect(panes).toContainText("最后一个视图关闭后，独立客户端继续。");
    for (const pane of [panes, independent]) {
      await expect(pane.getByText("同一调用存在多个结果", { exact: false })).toHaveCount(0);
    }
    return {callId, toolCallId, parallelHandoff, detailRequestId: detailBody.request_id, subscriptions: [1, 1], cancellations, restored: true, activeResumeMs, activeBytes, requestId, snapshot,
      foldedWhileActive: true, settledActiveBytes: 0};
  } finally {
    if (resultHeld) await heldResult("release");
    for (const index of blocked) await release(index);
    await completion;
  }
}

async function verifyBrowserViews(contextA, contextB, threadA) {
  await threadA.getByRole("button", { name: "切换会话资源", exact: true }).click();
  await threadA.getByRole("tab", { name: "任务", exact: true }).click();
  const scroller = threadA.locator(".chat-virtual-list");
  // 资源列重排后以用户仍可见的最新回合为基准。
  await expect(scroller.locator('.chat-turn[data-turn-id="job-0008"]')).toBeInViewport();
  await scroller.hover();
  const readScroll = () => scroller.evaluate(node => ({ top: node.scrollTop, height: node.scrollHeight, viewport: node.clientHeight }));
  const before = await readScroll();
  scrollMeasurements.push({ phase: "before-wheel", ...before });
  assert.ok(before.top > 40, "装具必须允许在当前历史页内滚动");
  const initialBottomGap = before.height - before.viewport - before.top;
  // 只在当前历史页内移动，避免触及顶部后又等待另一段历史加载。
  await pageA.mouse.wheel(0, -before.top / 2);
  await waitUntil(async () => {
    const position = await readScroll();
    scrollMeasurements.push({ phase: "after-wheel", ...position });
    // 虚拟列表向顶部插入历史时会补偿 scrollTop，距底部的变化仍反映滚动方向。
    return position.height - position.viewport - position.top > initialBottomGap + 20;
  }, "鼠标滚轮上移");
  await pageA.evaluate(() => globalThis.backyardWorkbenchLifecycle.prepareToClose());
  const saved = await readView(pageA);
  assert.equal(saved?.follow_latest, false);
  assert.ok(saved?.reading_anchor?.node_key);
  await pageA.reload({ waitUntil: "domcontentloaded" });
  threadA = pageA.locator(threadSelector);
  await expect(threadA.locator("#input")).toBeVisible({ timeout: 30_000 });
  await assertRestored(threadA, saved);

  const { page: pageB, thread: threadB } = await openWithColdHistory(contextB);
  await expect(threadB.locator('.chat-turn[data-turn-id="job-0008"]')).toBeVisible();
  await expect(threadB.locator("#input")).toHaveValue("");
  await expect(threadB.getByRole("button", { name: "切换会话资源", exact: true })).toHaveAttribute("aria-expanded", "false");
  assert.notDeepEqual(await readView(pageB), saved, "独立浏览器不应继承 A 的滚动位置");
  await threadB.locator("#input").fill(draftB);
  await expect(threadA.locator("#input")).toHaveValue(draftA);

  threadA = await reopenWithCachedHistory(contextA);
  await assertRestored(threadA, saved);
  await expect(threadB.locator("#input")).toHaveValue(draftB);

  await verifyUnreadReplies(pageB);
  await verifyUnreadAtStreamSettlement();
  const sharedBodyObservation = await verifySharedBodyObservation(pageB);
  assert.deepEqual(serverViewWrites, [], "展示态不应写回 Gateway 的用户视图档案");
  assert.deepEqual(pageErrors, [], "浏览器出现页面异常");
  await writeFile(resultPath, JSON.stringify({ classification: "Integration", localCredentialAccess: true,
    viewRestoredAfterReload: true, viewRestoredInNewPage: true, browserContextsIsolated: true,
    historyCacheBeforeSync: true, historyCacheContextsIsolated: true,
    unopenedSessionUnread: true, backgroundReplyUnread: true, unreadPagesIsolated: true,
    noPrivateActivityContent: true, noServerViewWrites: true,
    owner, gatewayId, workspaceId, savedView: saved, historyRecovery, unreadReadProof, sharedBodyObservation, pageErrors, requests, scrollMeasurements }, null, 2));
}

try {
  const browser = await chromium.launch({ executablePath: required("PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH"), headless: true });
  scope.addCleanup("视图 Chromium", () => browser.close());
  const contextA = await browser.newContext({ viewport: { width: 1440, height: 700 } });
  scope.addCleanup("浏览器 A", () => contextA.close());
  await contextA.addInitScript(() => {
    // 保留 Chromium 原生传输，只记录活动连接供断线恢复场景关闭。
    globalThis.WebSocket = new Proxy(WebSocket, {
      construct(target, args) {
        const socket = new target(...args);
        if (new URL(socket.url).pathname === "/api/gateway/realtime") globalThis.activityConnection = socket;
        return socket;
      },
    });
    globalThis.taskbarBadgeUpdates = [];
    globalThis.desktopReplyNotifications = [];
    globalThis.backyardThreadAttention = {
      setUnreadSessions: async count => { globalThis.taskbarBadgeUpdates.push(count); return true; },
      notifyUnreadSession: (title, body, sound) => globalThis.desktopReplyNotifications.push({ title, body, sound }),
    };
  });
  const contextB = await browser.newContext({ viewport: { width: 1440, height: 700 } });
  scope.addCleanup("浏览器 B", () => contextB.close());
  await contextB.addInitScript(() => {
    globalThis.browserReplyNotifications = [];
    // 保留浏览器原生构造行为，只记录 Workbench 交给浏览器的公开参数。
    const Notification = globalThis.Notification;
    if (!Notification) return;
    globalThis.Notification = new Proxy(Notification, {
      construct(target, [title, options]) {
        const notification = new target(title, options);
        globalThis.browserReplyNotifications.push({ title, body: options.body, silent: options.silent });
        return notification;
      },
    });
  });
  pageA = await contextA.newPage();
  observe(pageA, "A");
  await initialize(pageA);
  assert.equal((await api(pageA, "/api/gateway/health")).gateway_id, gatewayId);
  const threadA = await openThread(pageA);
  await expect(threadA.locator('.chat-turn[data-turn-id="job-0008"]')).toBeVisible();
  await threadA.locator("#input").fill(draftA);
  if (process.env.BACKYARD_BROWSER_VIEW_SCENARIO === "cached-composer") {
    const { thread: cold } = await openWithColdHistory(contextB);
    await expect(cold.getByTestId("composer-input")).toHaveValue("");
    const warm = await reopenWithCachedHistory(contextA);
    await expect(warm.getByTestId("composer-input")).toHaveValue(draftA);
    await writeFile(resultPath, JSON.stringify({ classification: "Integration", historyRecovery, pageErrors }, null, 2));
  } else {
    await verifyBrowserViews(contextA, contextB, threadA);
  }
} catch (error) {
  failure = error;
} finally {
  const errors = failure ? [failure] : [];
  if (failure && pageA) {
    try {
      await pageA.screenshot({ path: screenshotPath, fullPage: true });
      await writeFile(resultPath.replace(/-result\.json$/, "-diagnostics.json"), JSON.stringify({ error: String(failure), pageErrors, serverViewWrites, requests, scrollMeasurements, historyRecovery, unreadReadProof,
        text: await pageA.locator("section.backyard-thread:visible").first().innerText({ timeout: 1500 }).catch(() => "") }, null, 2));
    } catch (error) { errors.push(error); }
  }
  try { await scope.close(); } catch (error) { errors.push(error); }
  if (errors.length) throw new AggregateError(errors, "浏览器持久视图验收失败");
}
