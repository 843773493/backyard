import { observeRealtime } from "../../../support/workbench/realtime.mjs";
import { readFile, writeFile } from "node:fs/promises";
import process from "node:process";
import { fileURLToPath } from "node:url";
import { chromium } from "playwright";
import { expect } from "playwright/test";
import { testControl } from "../../../support/e2e_control/browser_client.mjs";
import { webSelectors } from "../../../clients/selectors/web-selectors.mjs";
import { TestRunContext } from "../../../harness/js/run-context.mjs";
import { Perf } from "../../../harness/js/performance.mjs";
import { observePage } from "../../../harness/js/browser-performance.mjs";
import { openSessionThreads } from "../../../support/workbench/session-navigation.mjs";

function requiredEnvironment(name) {
  const value = process.env[name];
  if (!value) throw new Error(`缺少环境变量 ${name}`);
  return value;
}

const baseUrl = requiredEnvironment("BACKYARD_BROWSER_BASE_URL");
const expectedWorkspaceId = requiredEnvironment("BACKYARD_BROWSER_WORKSPACE_ID");
const resultPath = requiredEnvironment("BACKYARD_BROWSER_RESULT_PATH");
const screenshotPath = requiredEnvironment("BACKYARD_BROWSER_SCREENSHOT_PATH");
const userMessage = "请读取 README.md，然后告诉我工具调用是否完成。";
const expectedFinalText = "浏览器 SSE 工具调用已完成。";
const executablePath =
  process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH || undefined;

async function localToken(page) {
  return page.evaluate(async () => {
    const response = await fetch("/api/gateway/auth/local-credential");
    if (!response.ok) {
      throw new Error(`获取本地凭据失败: HTTP ${response.status}`);
    }
    const payload = await response.json();
    if (typeof payload?.data?.token !== "string") {
      throw new Error("本地凭据缺少 token");
    }
    return payload.data.token;
  });
}

async function api(page, pathname, init = {}) {
  const token = await localToken(page);
  return page.evaluate(
    async ({ pathname: path, init: requestInit, token: localTokenValue }) => {
      const headers = new Headers(requestInit.headers ?? {});
      headers.set("X-Local-Token", localTokenValue);
      const response = await fetch(path, {
        ...requestInit,
        headers,
        credentials: "include",
      });
      const body = await response.text();
      if (!response.ok) throw new Error(`API ${response.status}: ${body}`);
      return body ? JSON.parse(body) : null;
    },
    { pathname, init, token },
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
  const target = new URL(baseUrl);
  await page.goto(target.href, { waitUntil: "domcontentloaded", timeout: 30_000 });
  await page.waitForFunction(() => performance.getEntriesByName("code/didRestoreEditors", "mark").length > 0);
}

function isSessionMessageRequest(request) {
  return request.method() === "POST"
    && /\/api\/v1\/sessions\/[^/]+\/threads\/[^/]+\/messages$/.test(new URL(request.url()).pathname);
}

function ownerHeaders(owner) {
  return { "X-Backyard-Target-Gateway-Id": owner.gatewayId, "X-Backyard-Workspace-Id": owner.workspaceId };
}

function hasWorkspaceOwner(request, owner) {
  const headers = request.headers();
  return headers["x-backyard-target-gateway-id"] === owner.gatewayId
    && headers["x-backyard-workspace-id"] === owner.workspaceId;
}

function workspaceSelectionKey(owner) {
  return JSON.stringify([owner.gatewayId, owner.workspaceId]);
}

function sessionRow(page, owner, sessionId = owner.sessionId) {
  return page.getByTestId(`catalog-node-${workspaceSelectionKey(owner)}-${sessionId}`)
    .locator(`button[data-session-id="${sessionId}"]`);
}

async function waitForCompletedJob(page, jobId, headers) {
  await waitUntil(async () => {
    const job = (await api(page, `/api/v1/jobs/${jobId}`, { headers })).data;
    if (["failed", "cancelled", "timed_out", "execution_lost"].includes(job.status)) throw new Error(JSON.stringify(job));
    return job.status === "completed";
  }, `Job ${jobId} 结算`);
}

async function verifyPreviewTabs(page, owner) {
  const headers = { "Content-Type": "application/json", ...ownerHeaders(owner) };
  const group = page.locator(".editor-group-container");
  await expect(group).toHaveCount(1);
  const tab = threadId => group.locator(`.tabs-container .tab[data-resource-name="${threadId}"]`);
  const mainTab = tab(owner.threadId);
  await expect(mainTab.locator(".tab-label.italic")).toBeVisible();

  const spare = (await api(page, "/api/v1/sessions", {
    method: "POST", headers, body: JSON.stringify({ title: "原版预览标签验证", agent_id: "default" }),
  })).data;
  expect(spare.workspace_id).toBe(owner.workspaceId);
  const spareThread = (await api(page, `/api/v1/sessions/${spare.session_id}/main-thread`, { headers })).data;
  expect(spareThread.session_id).toBe(spare.session_id);
  const spareRow = sessionRow(page, owner, spare.session_id);
  const mainRow = sessionRow(page, owner);
  const spareTab = tab(spareThread.thread_id);
  await spareRow.click();
  await expect(spareTab.locator(".tab-label.italic")).toBeVisible();
  await expect(mainTab).toHaveCount(0);

  await spareRow.dblclick();
  await expect(spareTab.locator(".tab-label.italic")).toHaveCount(0);
  await mainRow.click();
  await expect(mainTab.locator(".tab-label.italic")).toBeVisible();
  await expect(spareTab).toBeVisible();
  await mainTab.dblclick();
  await expect(mainTab.locator(".tab-label.italic")).toHaveCount(0);

  // 只延迟携带主 Thread 身份的真实 Session 查询：用户随后选择原版 Tab，迟到导航不能抢回活动编辑器。
  const held = [];
  let release;
  const gate = new Promise(resolve => { release = resolve; });
  const navigationUrl = url => url.pathname === `/api/v1/sessions/${owner.sessionId}`;
  const holdNavigation = async route => {
    const request = route.request();
    if (request.method() !== "GET" || !hasWorkspaceOwner(request, owner)) {
      await route.continue();
      return;
    }
    const pending = gate.then(() => route.continue());
    held.push(pending);
    await pending;
  };
  await page.route(navigationUrl, holdNavigation);
  try {
    await mainRow.click();
    await expect.poll(() => held.length).toBe(1);
    await spareTab.click();
    await expect(spareTab).toHaveClass(/\bactive\b/);
    const responsePromise = page.waitForResponse(response => navigationUrl(new URL(response.url()))
      && hasWorkspaceOwner(response.request(), owner));
    release();
    const response = await responsePromise;
    expect(response.status()).toBe(200);
    const payload = await response.json();
    expect(payload.request_id).toBe(response.headers()["x-request-id"]);
    expect(payload.data.session_id).toBe(owner.sessionId);
    expect(payload.data.workspace_id).toBe(owner.workspaceId);
    expect(payload.data.thread_id).toBe(owner.threadId);
    await expect(mainRow).not.toHaveAttribute("aria-busy", "true");
    await expect(spareTab).toHaveClass(/\bactive\b/);
    await expect(mainTab).not.toHaveClass(/\bactive\b/);
  } finally {
    release();
    await Promise.all(held);
    await page.unroute(navigationUrl, holdNavigation);
  }

  // 通过原版关闭按钮释放 EditorPane，再从导航重开；关闭不能变成删除业务会话。
  for (const current of [spareTab, mainTab]) {
    await current.hover();
    await current.getByRole("button", { name: /^(?:Close|关闭)(?: \(|$)/ }).click();
    await expect(current).toHaveCount(0);
  }
  await expect(group.locator("section.backyard-thread")).toHaveCount(0);
  for (const sessionId of [owner.sessionId, spare.session_id]) {
    const session = (await api(page, `/api/v1/sessions/${sessionId}`, { headers })).data;
    expect(session.session_id).toBe(sessionId);
    expect(session.workspace_id).toBe(owner.workspaceId);
  }
  await mainRow.click();
  const restored = group.locator(`section.backyard-thread[data-workspace-id="${owner.workspaceId}"][data-session-id="${owner.sessionId}"][data-thread-id="${owner.threadId}"]`);
  await expect(restored.locator(webSelectors.composer)).toBeVisible();
  await expect(mainTab.locator(".tab-label.italic")).toBeVisible();
  return { spareSessionId: spare.session_id, spareThreadId: spareThread.thread_id,
    previewReplaced: true, treeDoubleClickPinned: true, tabDoubleClickPinned: true,
    closePreservedSessions: true, reopenedThreadId: owner.threadId,
    lateNavigationPreservedActiveTab: true };
}

async function verifyClipboardFailure(page, owner, composer, codeBlock) {
  const detail = "fixture-clipboard-operation-rejected";
  const draft = "右键操作失败后保留的聊天草稿";
  await composer.fill(draft);
  // 只替换浏览器剪贴板能力及其既有兼容复制；Gateway和业务API保持真实。
  await page.evaluate(detail => {
    const target = navigator.clipboard;
    if (!target) throw new Error("本场景要求浏览器真实提供Clipboard API");
    const writeDescriptor = Object.getOwnPropertyDescriptor(target, "writeText");
    const copyDescriptor = Object.getOwnPropertyDescriptor(document, "execCommand");
    const counts = { write: 0, fallback: 0 };
    Object.defineProperty(target, "writeText", { configurable: true, value: async () => {
      counts.write += 1; throw new Error(detail);
    } });
    Object.defineProperty(document, "execCommand", { configurable: true, value: command => {
      if (command !== "copy") throw new Error(`未声明的剪贴板装具命令：${command}`);
      counts.fallback += 1; return false;
    } });
    globalThis.clipboardFailureFixture = { counts, acceptDiagnostic() {
      Object.defineProperty(target, "writeText", { configurable: true, value: async (text) => {
        this.diagnostic = text;
      } });
    }, restore() {
      if (writeDescriptor) Object.defineProperty(target, "writeText", writeDescriptor);
      else delete target.writeText;
      if (copyDescriptor) Object.defineProperty(document, "execCommand", copyDescriptor);
      else delete document.execCommand;
    } };
  }, detail);
  try {
    await sessionRow(page, owner).click({ button: "right" });
    await page.getByRole("menuitem", { name: "复制 URI", exact: true }).click();
    const message = `复制 URI 失败 (backyard://${owner.gatewayId}/workspace/${owner.workspaceId}/resources/session/${owner.sessionId}): Clipboard API 失败：${detail}；兼容复制失败：浏览器拒绝复制文本`;
    const notice = page.locator(".notifications-toasts .notification-list-item")
      .filter({ hasText: owner.sessionId });
    await expect(notice).toBeVisible();
    await expect(notice).toContainText(`复制 URI 失败 (backyard://${owner.gatewayId}/workspace/${owner.workspaceId}/resources/session/${owner.sessionId})`);
    const counts = await page.evaluate(() => ({ ...globalThis.clipboardFailureFixture.counts }));
    expect(counts).toEqual({ write: 1, fallback: 1 });
    const copy = codeBlock.getByRole("button", { name: "复制代码", exact: true });
    const height = await codeBlock.evaluate(block => block.offsetHeight);
    await copy.click();
    const copyError = page.getByRole("alert").filter({ hasText: /复制代码失败/ });
    await expect(copyError).toContainText(detail);
    await expect(codeBlock.getByRole("alert")).toHaveCount(0);
    expect(await codeBlock.evaluate(block => block.offsetHeight)).toBe(height);
    await page.keyboard.press("Escape");
    await expect(copyError).toHaveCount(0);
    await page.evaluate(() => globalThis.clipboardFailureFixture.acceptDiagnostic());
    await copy.click();
    await expect.poll(() => page.evaluate(() => globalThis.clipboardFailureFixture.diagnostic?.trimEnd())).toBe("echo Backyard");
    await expect(copy.locator(".codicon-check")).toBeVisible();
    expect(await codeBlock.evaluate(block => block.offsetHeight)).toBe(height);
    await notice.hover();
    await notice.getByRole("button", { name: /^(?:More Actions|更多操作)/ }).click();
    await page.getByRole("menuitem", { name: "复制安全诊断", exact: true }).click();
    await expect.poll(() => page.evaluate(() => globalThis.clipboardFailureFixture.diagnostic)).toContain(message);
    await expect(composer).toHaveValue(draft);
    await composer.fill("");
    return { boundary: "浏览器Clipboard API及兼容复制为显式拒绝替身，无业务HTTP替身", codeBlockHeight: height,
      gatewayId: owner.gatewayId, workspaceId: owner.workspaceId, sessionId: owner.sessionId,
      message, counts, errorVisible: true, draftPreserved: true };
  } finally {
    await page.evaluate(() => { globalThis.clipboardFailureFixture.restore(); delete globalThis.clipboardFailureFixture; });
  }
}

async function verifyParallelThreads(page, owner, initialJobId) {
  const headers = { "Content-Type": "application/json", ...ownerHeaders(owner) };
  await waitForCompletedJob(page, initialJobId, headers);
  const source = (await api(page, `/api/v1/sessions/${owner.sessionId}/fork-source-point`, { headers })).data;
  const fork = (await api(page, `/api/v1/sessions/${owner.sessionId}/fork-context`, {
    method: "POST", headers, body: JSON.stringify({
      idempotency_key: "workbench-parallel-child", source_uri: source.source_uri,
      source_view_id: source.source_view_id, source_view_revision: source.source_view_revision,
      anchor_item_id: source.anchor_item_id, target_container_uri: source.child_container_uri,
      mode: "view_prefix_fork", creation_kind: "new_child_thread",
    }),
  })).data;
  expect(fork.session.session_id).toBe(owner.sessionId);
  expect(fork.session.workspace_id).toBe(owner.workspaceId);
  expect(fork.thread_id).not.toBe(owner.threadId);

  // 固定主 Tab，再通过原版分屏命令和真实资源面板打开 child。
  await sessionRow(page, owner).dblclick();
  await page.evaluate(() => globalThis.workbench.commands.executeCommand("workbench.action.splitEditorRight"));
  const groups = page.locator(".editor-group-container");
  await expect(groups).toHaveCount(2);
  const threadSelector = `section.backyard-thread[data-workspace-id="${owner.workspaceId}"][data-session-id="${owner.sessionId}"]`;
  const main = groups.nth(0).locator(`${threadSelector}[data-thread-id="${owner.threadId}"]`);
  const mainResourceToggle = main.getByRole("button", { name: "切换会话资源", exact: true });
  await expect(mainResourceToggle).toHaveAttribute("aria-expanded", "false");
  const right = groups.nth(1).locator(threadSelector);
  await expect(right).toBeVisible();
  const resourceToggle = right.getByRole("button", { name: "切换会话资源", exact: true });
  if (await resourceToggle.getAttribute("aria-expanded") !== "true") await resourceToggle.click();
  await right.getByRole("tab", { name: "运行与连接", exact: true }).click();
  await expect(mainResourceToggle).toHaveAttribute("aria-expanded", "false");
  await expect(main.getByRole("tab", { name: "运行与连接", exact: true })).toHaveCount(0);
  const threads = await openSessionThreads(page, owner);
  await threads.locator(`.child-thread-item[data-thread-id="${fork.thread_id}"] .child-thread-main`).click();
  const child = groups.nth(1).locator(`${threadSelector}[data-thread-id="${fork.thread_id}"]`);
  await expect(main).toBeVisible();
  await expect(child).toBeVisible();
  const mainComposer = main.locator(webSelectors.composer);
  const childComposer = child.locator(webSelectors.composer);
  const messages = ["仅主线程输入：alpha", "仅子线程输入：beta"];
  const replies = ["主线程独立回复 alpha", "子线程独立回复 beta"];
  await mainComposer.fill(messages[0]);
  await childComposer.fill(messages[1]);
  await mainComposer.click();
  await expect(mainComposer).toHaveValue(messages[0]);
  await expect(childComposer).toHaveValue(messages[1]);

  const calls = [];
  const armed = [];
  const receipts = [];
  const targets = [main, child];
  try {
    for (const [index, threadId] of [owner.threadId, fork.thread_id].entries()) {
      const planned = await testControl({ action: "plan_model", session_id: owner.sessionId, thread_id: threadId,
        interactions: [JSON.parse(requiredEnvironment("BACKYARD_BROWSER_PARALLEL_INTERACTIONS"))[index]] });
      expect(planned).toHaveLength(1);
      calls.push({ threadId, callId: planned[0], message: messages[index], reply: replies[index] });
      await testControl({ action: "arm", operation_id: planned[0], phase: "model.response_ready" });
      armed.push(planned[0]);
    }
    for (const [index, target] of targets.entries()) {
      const path = `/api/v1/sessions/${owner.sessionId}/threads/${calls[index].threadId}/messages`;
      const response = page.waitForResponse(entry => entry.request().method() === "POST"
        && new URL(entry.url()).pathname === path);
      await target.locator(webSelectors.sendButton).click();
      const sent = await response;
      expect(sent.status()).toBe(200);
      expect(sent.request().headers()["x-backyard-workspace-id"]).toBe(owner.workspaceId);
      expect(sent.request().headers()["x-backyard-target-gateway-id"]).toBe(owner.gatewayId);
      expect(sent.request().postDataJSON().message.content).toBe(messages[index]);
      const receipt = (await sent.json()).data;
      expect(receipt.thread_id).toBe(calls[index].threadId);
      receipts.push(receipt);
      await testControl({ action: "acknowledged", operation_id: calls[index].callId, phase: "model.response_ready" });
    }
    // 两个模型调用同时被精确 owner 屏障持有，证明 child 没有排在 main 后面。
    for (const receipt of receipts) {
      const job = (await api(page, `/api/v1/jobs/${receipt.job_id}`, { headers })).data;
      expect(job.status).toBe("running");
    }
    const interruptFailure = await verifyInterruptFailure(page, owner, main, child, receipts[0]);
    await testControl({ action: "release", operation_id: calls[1].callId, phase: "model.response_ready" });
    const childTurn = child.locator(`.chat-turn[data-turn-id="${receipts[1].turn_id}"]`);
    await expect(childTurn.getByText(replies[1], { exact: true })).toBeVisible();
    await expect(main.getByText(replies[1], { exact: true })).toHaveCount(0);
    await expect(main.getByText(replies[0], { exact: true })).toHaveCount(0);
    await testControl({ action: "release", operation_id: calls[0].callId, phase: "model.response_ready" });
    const mainTurn = main.locator(`.chat-turn[data-turn-id="${receipts[0].turn_id}"]`);
    await expect(mainTurn.getByText(replies[0], { exact: true })).toBeVisible();
    await expect(child.getByText(replies[0], { exact: true })).toHaveCount(0);
    await expect(main.locator(`.chat-turn[data-turn-id="${receipts[1].turn_id}"]`)).toHaveCount(0);
    await expect(child.locator(`.chat-turn[data-turn-id="${receipts[0].turn_id}"]`)).toHaveCount(0);
    for (const receipt of receipts) await waitForCompletedJob(page, receipt.job_id, headers);
    return { sessionId: owner.sessionId, calls, receipts, draftsIsolated: true, concurrentCalls: true,
      repliesIsolated: true, groupResourcesIsolated: true, interruptFailure };
  } finally {
    for (const callId of armed) await testControl({ action: "release", operation_id: callId, phase: "model.response_ready" });
  }
}

async function verifyInterruptFailure(page, owner, main, child, receipt) {
  const detail = "停止被拒绝（显式 HTTP 拒绝装具）";
  const path = "/api/v1/jobs/control";
  const query = new URLSearchParams({ session_id: owner.sessionId, thread_id: owner.threadId });
  const url = new URL(`${path}?${query}`, baseUrl).href;
  const interceptions = [];
  let rejectedAt;
  const reject = async route => {
    const request = route.request();
    if (request.method() !== "POST") return route.fallback();
    expect(request.headers()["x-backyard-workspace-id"]).toBe(owner.workspaceId);
    expect(request.headers()["x-backyard-target-gateway-id"]).toBe(owner.gatewayId);
    const payload = request.postDataJSON();
    expect(payload).toEqual({ action: "interrupt", operation_id: expect.stringMatching(/^[0-9a-f]{32}$/) });
    rejectedAt = Date.now();
    const target = new URL(request.url());
    interceptions.push({ path, sessionId: target.searchParams.get("session_id"), threadId: target.searchParams.get("thread_id"),
      operationId: payload.operation_id,
      gatewayId: request.headers()["x-backyard-target-gateway-id"],
      workspaceId: request.headers()["x-backyard-workspace-id"] });
    await route.fulfill({ status: 409, contentType: "application/json", body: JSON.stringify({ detail }) });
  };
  await page.route(url, reject);
  try {
    const draft = "停止失败后保留的下一条输入";
    await main.locator(webSelectors.composer).fill(draft);
    const recovery = page.waitForResponse(response => {
      const request = response.request(), target = new URL(request.url());
      return rejectedAt && request.timing().startTime >= rejectedAt && request.method() === "GET"
        && target.pathname === path && target.searchParams.get("session_id") === owner.sessionId
        && target.searchParams.get("thread_id") === owner.threadId
        && hasWorkspaceOwner(request, owner) && response.status() === 200;
    });
    await main.locator("#interruptButton").click({ button: "right" });
    await page.getByRole("menu", { name: "执行控制", exact: true })
      .getByRole("menuitem", { name: "打断", exact: true }).click();
    const response = await recovery, snapshot = await response.json();
    expect(response.headers()["x-request-id"]).toBe(snapshot.request_id);
    expect(snapshot.request_id).toBeTruthy();
    expect(snapshot.data.session_id).toBe(owner.sessionId);
    expect(snapshot.data.thread_id).toBe(owner.threadId);
    expect(snapshot.data.job_id).toBe(receipt.job_id);
    expect(snapshot.data.execution_id).toBeTruthy();
    expect(snapshot.data.state).toBe("running");
    const notices = main.locator("button[data-status-section=system]");
    await expect(notices).toBeVisible();
    if (await notices.getAttribute("aria-expanded") !== "true") await notices.click();
    const notice = main.locator("section[data-status-panel=system]").getByRole("listitem")
      .filter({ hasText: detail });
    await expect(notice).toBeVisible();
    await expect(notice.locator("strong")).toHaveText("执行控制失败");
    await expect(child.getByText(detail, { exact: false })).toHaveCount(0);
    await expect(main.locator(webSelectors.composer)).toHaveValue(draft);
    await expect(main.locator("#interruptButton")).toBeVisible();
    expect(interceptions).toHaveLength(1);
    return { boundary: "仅精确 main Thread 的执行控制 POST 使用409替身；控制重读和双Thread模型执行经过真实Gateway",
      interceptions, requestId: snapshot.request_id, sessionId: snapshot.data.session_id,
      threadId: snapshot.data.thread_id, activeJobId: snapshot.data.job_id, executionId: snapshot.data.execution_id,
      errorVisible: true, errorIsolated: true, draftPreserved: true };
  } finally {
    await page.unroute(url, reject);
  }
}

async function verifyNativeFileEditor(page, owner) {
  const headers = ownerHeaders(owner);
  const listing = (await api(page, "/api/v1/workspace/files", { headers })).data;
  const file = listing.items.find(item => item.name === "README.md");
  expect(file).toBeDefined();
  const group = page.locator(".editor-group-container").nth(0);
  const main = group.locator(`section.backyard-thread[data-workspace-id="${owner.workspaceId}"][data-session-id="${owner.sessionId}"][data-thread-id="${owner.threadId}"]`);
  const toggle = main.getByRole("button", { name: "切换会话资源", exact: true });
  if (await toggle.getAttribute("aria-expanded") !== "true") await toggle.click();
  await main.getByRole("tab", { name: "文件", exact: true }).click();
  // 根按钮本身承载 title，避免查询另一个工作区或文件系统根。
  const rootRow = main.locator("[data-file-uri=" + JSON.stringify(listing.path) + "]").and(main.locator("button.root"));
  await expect(rootRow).toBeVisible();
  if (await rootRow.getAttribute("aria-expanded") !== "true") await rootRow.click();
  const row = main.locator("[data-file-uri=" + JSON.stringify(file.path) + "]").and(main.locator("button.files-tree-item"));
  const tabs = group.locator(".tabs-container .tab");
  const before = await tabs.count();
  await row.click();
  await expect(main.locator('[aria-label="文件代码预览区"]:visible')).toContainText("统一测试工作区");
  await expect(tabs).toHaveCount(before);
  await main.getByRole("button", { name: "返回文件树", exact: true }).click();
  await row.click({ button: "right" });
  // 原版 Menu 延迟 100ms 安装 mouseup，防止打开菜单的那次点击误触动作。
  await page.getByRole("menuitem", { name: "在编辑器中打开", exact: true }).click({ delay: 120 });
  await expect(tabs).toHaveCount(before + 1);
  // 原版 Monaco 在 Chromium 中使用 EditContext，按文本输入语义定位。
  const editor = group.locator(".monaco-editor:visible").getByRole("textbox");
  await expect(editor).toBeVisible();
  const query = new URLSearchParams({ scope: "workspace", path: file.path });
  const original = (await api(page, `/api/v1/workspace/files/content?${query}`, { headers })).data;
  const content = `${original.content}\nWorkbench 原生编辑器保存验证\n`;
  await editor.press("ControlOrMeta+A");
  await page.keyboard.insertText(content);
  const response = page.waitForResponse(entry => entry.request().method() === "PUT"
    && new URL(entry.url()).pathname === "/api/v1/workspace/files/content"
    && new URL(entry.url()).searchParams.get("path") === file.path);
  await editor.press("ControlOrMeta+S");
  const saved = await response;
  expect(saved.status()).toBe(200);
  expect(saved.request().headers()["x-backyard-workspace-id"]).toBe(owner.workspaceId);
  expect(saved.request().headers()["x-backyard-target-gateway-id"]).toBe(owner.gatewayId);
  expect(saved.request().postDataJSON()).toEqual({ content, expected_revision: original.revision });
  const result = (await saved.json()).data;
  expect(result.path).toBe(file.path);
  expect(result.content).toBe(content);
  expect(result.revision).not.toBe(original.revision);
  return { path: file.path, content, revision: result.revision, inlinePreviewFirst: true, nativeEditorSaved: true };
}

async function verifyReplayFailure(page, owner, turnId, messageId, jobId) {
  const headers = ownerHeaders(owner);
  await waitForCompletedJob(page, jobId, headers);
  expect(typeof messageId).toBe("string");
  expect(messageId.length).toBeGreaterThan(0);
  const thread = page.locator(`section.backyard-thread[data-workspace-id="${owner.workspaceId}"][data-session-id="${owner.sessionId}"][data-thread-id="${owner.threadId}"]`);
  const turn = thread.locator(`.chat-turn[data-turn-id="${turnId}"]`);
  const composer = thread.locator(webSelectors.composer);
  const draft = "编辑失败后仍保留的下一条草稿";
  const edited = "被拒绝的编辑内容，不能进入后端历史";
  const detail = "上下文窗口已失效，无法回放（显式 HTTP 拒绝装具）";
  const replayPath = `/api/v1/sessions/${owner.sessionId}/threads/${owner.threadId}/turns/${turnId}/replay`;
  const bootstrapPath = `/api/v1/sessions/${owner.sessionId}/bootstrap`;
  const before = (await api(page, `${bootstrapPath}?thread_id=${owner.threadId}`, { headers })).data;
  const interceptions = [];
  // 只替代这一条编辑请求的拒绝响应；后续历史重读和继续发送仍经过真实 Gateway。
  const rejectReplay = async route => {
    const request = route.request();
    expect(request.method()).toBe("POST");
    expect(request.headers()["x-backyard-workspace-id"]).toBe(owner.workspaceId);
    expect(request.headers()["x-backyard-target-gateway-id"]).toBe(owner.gatewayId);
    expect(request.postDataJSON()).toEqual({
      action: "edit_and_continue", content: edited, acknowledge_context_only: true,
      operation_id: expect.stringMatching(/^op_/),
      attachment_selection: { attachments: [] },
      selection_revision: before.thread_selection.revision,
    });
    interceptions.push({ method: request.method(), path: new URL(request.url()).pathname,
      gatewayId: request.headers()["x-backyard-target-gateway-id"],
      workspaceId: request.headers()["x-backyard-workspace-id"], payload: request.postDataJSON() });
    await route.fulfill({ status: 409, contentType: "application/json", body: JSON.stringify({ detail }) });
  };
  const replayUrl = new URL(replayPath, baseUrl).href;
  await page.route(replayUrl, rejectReplay);
  try {
    await composer.fill(draft);
    await turn.locator(".chat-user-bubble").click({ button: "right" });
    // 原生菜单保留 100ms 的防误触窗口，鼠标松开须晚于此窗口。
    await page.getByRole("menuitem", { name: "编辑并从此处继续", exact: true }).click({ delay: 120 });
    const form = turn.locator(".chat-request-edit-form");
    const edit = form.getByRole("textbox", { name: "编辑用户消息", exact: true });
    const submit = form.getByRole("button", { name: "编辑并从此处继续", exact: true });
    await expect(edit).toHaveValue(userMessage);
    await edit.fill(edited);
    const editor = await edit.elementHandle();
    const recovery = page.waitForResponse(response => {
      const request = response.request();
      const url = new URL(request.url());
      return request.method() === "GET" && url.pathname === bootstrapPath
        && url.searchParams.get("thread_id") === owner.threadId
        && hasWorkspaceOwner(request, owner) && response.status() === 200;
    }, { timeout: 30_000 });
    const [response] = await Promise.all([
      recovery, submit.click(),
    ]);
    const refreshed = await response.json();
    expect(response.headers()["x-request-id"]).toBe(refreshed.request_id);
    expect(refreshed.request_id).toBeTruthy();
    expect(refreshed.data.session.session_id).toBe(owner.sessionId);
    expect(refreshed.data.session.workspace_id).toBe(owner.workspaceId);
    expect(refreshed.data.thread_id).toBe(owner.threadId);
    expect(refreshed.data.latest_turn.turn_id).toBe(turnId);
    expect(refreshed.data.latest_turn.source_view_revision).toBe(before.latest_turn.source_view_revision);
    expect(refreshed.data.projection_epoch).toBe(before.projection_epoch);
    expect(refreshed.data.active_job_id ?? null).toBeNull();
    await expect(form.getByRole("alert")).toContainText(detail);
    await expect(turn.locator(".chat-assistant-content").getByRole("alert")).toHaveCount(0);
    await expect(turn.getByText(expectedFinalText, { exact: true })).toBeVisible();
    await expect(edit).toHaveValue(edited);
    expect(await edit.evaluate((element, originalEditor) => element === originalEditor, editor)).toBe(true);
    await editor.dispose();
    await expect(edit).toBeEnabled();
    await expect(submit).toBeEnabled();
    await expect(composer).toHaveValue(draft);
    await expect(composer).toBeEnabled();
    await expect(thread.locator(webSelectors.sendButton)).toBeEnabled();
    await expect(thread.locator(".app-fatal-error,.error-state")).toHaveCount(0);
    expect(interceptions).toHaveLength(1);
    await turn.getByRole("button", { name: "取消", exact: true }).click();
    await expect(edit).toHaveCount(0);
    await expect(turn.getByRole("alert")).toHaveCount(0);
    await expect(composer).toHaveValue(draft);
    return { boundary: "仅精确 replay POST 使用显式 409 替身；真实 Gateway 重读与后续发送不拦截",
      interceptions, requestId: refreshed.request_id, threadId: refreshed.data.thread_id, turnId,
      errorVisible: true, editPreserved: true, draftPreserved: true, authoritativeHistoryReloaded: true,
      chatOperable: true, projectionEpoch: refreshed.data.projection_epoch };
  } finally {
    await page.unroute(replayUrl, rejectReplay);
  }
}

async function verifyDeletionRefresh(page, owner, tabs) {
  const headers = { "Content-Type": "application/json", ...ownerHeaders(owner) };
  const source = { sessionId: tabs.spareSessionId, threadId: tabs.spareThreadId };
  const row = sessionRow(page, owner, source.sessionId);
  await page.evaluate(() => globalThis.workbench.commands.executeCommand("workbench.action.joinAllGroups"));
  const groups = page.locator(".editor-group-container");
  await expect(groups).toHaveCount(1);
  await row.dblclick();
  await expect(groups.nth(0).locator(`section.backyard-thread[data-workspace-id="${owner.workspaceId}"][data-session-id="${source.sessionId}"][data-thread-id="${source.threadId}"]`)
    .getByTestId("composer-input")).toBeVisible();
  await page.evaluate(() => globalThis.workbench.commands.executeCommand("workbench.action.splitEditorRight"));
  await expect(groups).toHaveCount(2);
  const sourceTabs = page.locator(`.tabs-container .tab[data-resource-name="${source.threadId}"]`);
  await expect(sourceTabs).toHaveCount(2);
  // 先将两个原版标签真实持久化，后续立即刷新不能靠恰好尚未保存而通过。
  await page.evaluate(() => globalThis.backyardWorkbenchLifecycle.prepareToClose());
  const snapshot = (await api(page, "/api/v1/session-catalog/snapshot", { headers })).data;
  const operationId = `op_${Bun.randomUUIDv7().replaceAll("-", "")}`;
  const acceptance = await api(page, "/api/v1/session-catalog/operations:enqueue", {
    method: "POST", headers, body: JSON.stringify({ intents: [{
      client_operation_id: operationId, client_sequence: 1, base_catalog_revision: snapshot.catalog_revision,
      kind: "delete_session", target_node_id: source.sessionId,
    }] }),
  });
  expect(acceptance.data.accepted_count).toBe(1);
  let receipt;
  await waitUntil(async () => {
    receipt = (await api(page, `/api/v1/session-catalog/operations?operation_id=${operationId}`, { headers })).data.items[0];
    return receipt?.state === "committed" && receipt.settlement === "settled";
  }, "删除会话完整提交");
  await expect(sourceTabs).toHaveCount(0);
  await expect(page.locator(`section.backyard-thread[data-session-id="${source.sessionId}"]`)).toHaveCount(0);
  const restoredReads = [];
  const record = request => {
    if (new URL(request.url()).pathname === `/api/v1/sessions/${source.sessionId}`) {
      restoredReads.push({ url: request.url(), gatewayId: request.headers()["x-backyard-target-gateway-id"],
        workspaceId: request.headers()["x-backyard-workspace-id"] });
    }
  };
  page.on("request", record);
  try {
    // 此处验证用户直接刷新，不能提前 flush 替产品保存删除后的展示态。
    await page.reload({ waitUntil: "domcontentloaded" });
    await expect(page.locator("#workbench .monaco-workbench")).toBeVisible();
    await expect(sessionRow(page, owner)).toBeVisible();
    await page.evaluate(() => globalThis.workbench.commands.executeCommand("workbench.action.focusFirstEditorGroup"));
    await sessionRow(page, owner).dblclick();
    await expect(groups.nth(0).locator(`section.backyard-thread[data-workspace-id="${owner.workspaceId}"][data-session-id="${owner.sessionId}"][data-thread-id="${owner.threadId}"]`)
      .getByTestId("composer-input")).toBeVisible();
    await expect(sourceTabs).toHaveCount(0);
    expect(restoredReads, "删除后立即刷新不得从旧布局恢复已删除 Session").toEqual([]);
    return { ...source, operationId, receipt, removedFromBothGroups: true, restoredReads, survivorOperable: true };
  } finally { page.off("request", record); }
}

const runContext = TestRunContext.fromTestFile(fileURLToPath(import.meta.url));
const perf = new Perf(runContext);
let page;
let executionError;
let heldFinalCall;
const pageErrors = [];
const streamResponses = [];
const traceStreams = [];
let result = { phase: "browser-setup" };

try {
  const browser = await chromium.launch({ executablePath, headless: true });
  runContext.addCleanup("聊天 Chromium", () => browser.close());
  const context = await browser.newContext({
    viewport: { width: 1920, height: 1100 },
  });
  runContext.addCleanup("聊天 context", () => context.close());
  page = await context.newPage();
  const observer = await observePage(page, perf, context);
  if (observer.close) runContext.addCleanup("页面性能观察", () => observer.close());
  page.on("pageerror", (error) => pageErrors.push(String(error)));
  observeRealtime(page, { headers(request, response) {
    if (response.status !== 200) return;
    if (request.path.includes('/traces/stream') || request.path.includes('/transcript/events')) streamResponses.push(request.url);
    const match = new URL(request.url).pathname.match(/\/sessions\/([^/]+)\/traces\/stream$/);
    if (match && response.headers['content-type']?.split(';', 1)[0] === 'application/x-ndjson') traceStreams.push({
      session_id: match[1], thread_id: new URL(request.url).searchParams.get('thread_id'),
      gatewayId: request.headers['x-backyard-target-gateway-id'], workspaceId: request.headers['x-backyard-workspace-id'],
    });
  } });
  result.phase = "gateway-bootstrap";
  await openWorkbenchPage(page);
  const gatewayId = requiredEnvironment("BACKYARD_BROWSER_GATEWAY_ID");
  const workspaces = await api(page, "/api/gateway/workspaces");
  const workspaceId = expectedWorkspaceId;
  expect(workspaces.data.active_workspace).toEqual({ gateway_id: gatewayId, workspace_id: workspaceId });
  expect(workspaces.data.items.filter(item => item.gateway_id === gatewayId && item.workspace_id === workspaceId)).toHaveLength(1);

  const workspaceHeaders = {
    "Content-Type": "application/json",
    ...ownerHeaders({ gatewayId, workspaceId }),
  };
  result.phase = "session-create";
  Object.assign(result, { gatewayId, workspaceId });
  const created = await api(page, "/api/v1/sessions", {
    method: "POST",
    headers: workspaceHeaders,
    body: JSON.stringify({ title: "新会话", agent_id: "default" }),
  });
  const sessionId = created?.data?.session_id;
  if (typeof sessionId !== "string" || !sessionId) {
    throw new Error("创建浏览器工具循环会话缺少 session_id");
  }
  expect(created.data.workspace_id).toBe(workspaceId);
  const mainThread = created.data.initial_thread_selection;
  expect(mainThread.model_plan_id).toEqual("default");
  expect(mainThread.session_id).toBe(sessionId);
  const threadId = mainThread.thread_id;
  const owner = { gatewayId, workspaceId, sessionId, threadId };
  Object.assign(result, { sessionId, threadId });
  const modelCallIds = await testControl({
    action: "plan_model", session_id: sessionId, thread_id: threadId,
    interactions: JSON.parse(requiredEnvironment("BACKYARD_BROWSER_MODEL_INTERACTIONS")),
  });
  result.modelCallIds = modelCallIds;

  result.phase = "thread-open";
  await page.reload({ waitUntil: "domcontentloaded" });
  await page.waitForFunction(() => performance.getEntriesByName("code/didRestoreEditors", "mark").length > 0);
  await expect(page.getByTestId(`workspace-node-${workspaceSelectionKey(owner)}`)).toBeVisible({timeout:30_000});
  const sessionButton = sessionRow(page, owner);
  await sessionButton.waitFor({ state: "visible", timeout: 30_000 });
  await sessionButton.click();
  const thread = page.locator(`section.backyard-thread[data-workspace-id="${workspaceId}"][data-session-id="${sessionId}"][data-thread-id="${threadId}"]`);
  await thread.waitFor({ state: "visible", timeout: 30_000 });
  const composer = thread.locator(webSelectors.composer);
  await composer.waitFor({ state: "visible", timeout: 30_000 });
  const composerToolbar = thread.locator(".sessions-chat-config-toolbar");
  await expect(composerToolbar.locator(".composer-model-pill")).toBeVisible();
  await expect(composerToolbar.getByRole("button", { name: /^(思考强度|Reasoning effort)/ })).toHaveCount(0);
  const catalogRow = target => target.getByTestId(`catalog-node-${workspaceSelectionKey(owner)}-${sessionId}`);
  const tabLabel = target => target.locator(`.tabs-container .tab[data-resource-name="${threadId}"] .tab-label`);
  const threadTitle = target => target.locator(`section.backyard-thread[data-thread-id="${threadId}"] .native-thread-picker .button-label`);
  await expect(tabLabel(page)).toHaveText(/^新会话/);
  await expect(threadTitle(page)).toHaveText("新会话");
  await waitUntil(
    async () => traceStreams.some(entry => entry.gatewayId === gatewayId && entry.workspaceId === workspaceId && entry.session_id === sessionId),
    "会话 Trace 实时订阅",
  );
  result.phase = "tab-lifecycle";
  const tabs = await verifyPreviewTabs(page, owner);
  await observer.checkpoint("tabs.after_switches");
  result.tabs = tabs;

  // 持有真实第二次模型响应：过程已运行，终态尚未提交。
  heldFinalCall = modelCallIds[1];
  expect(typeof heldFinalCall).toBe("string");
  await testControl({ action: "arm", operation_id: heldFinalCall, phase: "model.response_ready" });
  runContext.addCleanup("最终响应屏障", async () => {
    if (heldFinalCall) await testControl({ action: "release", operation_id: heldFinalCall, phase: "model.response_ready" });
  });
  result.phase = "send-message";
  const sendRequestPromise = page.waitForRequest(isSessionMessageRequest, {
    timeout: 30_000,
  });
  const sendResponsePromise = page.waitForResponse(
    (response) => isSessionMessageRequest(response.request()) && response.status() === 200,
    { timeout: 30_000 },
  );
  await composer.fill(userMessage);
  const sendStarted = performance.now();
  await thread.locator(webSelectors.sendButton).click();
  const [sendRequest, sendResponse] = await Promise.all([
    sendRequestPromise,
    sendResponsePromise,
  ]);
  const sentPayload = sendRequest.postDataJSON();
  if (!hasWorkspaceOwner(sendRequest, owner)
    || new URL(sendRequest.url()).pathname !== `/api/v1/sessions/${sessionId}/threads/${threadId}/messages`) {
    throw new Error(`Composer 发送 owner 不一致: ${JSON.stringify(sentPayload)}`);
  }
  if (sentPayload?.message?.content !== userMessage) {
    throw new Error(`Composer 发送内容不一致: ${JSON.stringify(sentPayload)}`);
  }
  if (sendResponse.status() !== 200) {
    throw new Error(`Composer 发送失败: HTTP ${sendResponse.status()}`);
  }
  const accepted = (await sendResponse.json()).data;
  perf.record("end", "ui.send.accepted", { stage_id: crypto.randomUUID(), status: "passed", inclusive: true,
    elapsed_ns: Math.round((performance.now() - sendStarted) * 1e6) });
  if (accepted.thread_id !== threadId) throw new Error("Composer acceptance Thread 归属不一致");
  const turnId = accepted?.turn_id;
  if (typeof turnId !== "string" || !turnId) {
    throw new Error("Composer acceptance 缺少 turn_id");
  }
  Object.assign(result, { turnId, jobId: accepted.job_id });
  const turn = thread.locator(`.chat-turn[data-turn-id="${turnId}"]`);

  result.phase = "message-stream";
  await waitUntil(
    async () => streamResponses.some((url) => url.includes("/transcript/events")),
    "Turn 消息实时订阅",
  );
  await testControl({ action: "acknowledged", operation_id: heldFinalCall, phase: "model.response_ready" });
  result.phase = "rename-open-session";
  const autoTitle = "请读取 README.md，然后告诉";
  await expect(catalogRow(page)).toContainText(autoTitle);
  await expect(tabLabel(page)).toContainText(autoTitle);
  await expect(threadTitle(page)).toHaveText(autoTitle);
  // 第二端是独立配置；在同一次执行仍进行时改名，两个已经打开的标签须即时更新。
  const renameContext = await browser.newContext();
  try {
    const renamePage = await renameContext.newPage();
    await openWorkbenchPage(renamePage);
    await sessionRow(renamePage, owner).click();
    await expect(tabLabel(renamePage)).toContainText(autoTitle);
    await catalogRow(renamePage).click({ button: "right" });
    await renamePage.getByRole("menuitem", { name: "重命名", exact: true }).click();
    const rename = renamePage.getByRole("dialog", { name: "重命名会话", exact: true });
    const manualTitle = "两个已打开标签同步改名";
    await rename.getByLabel("会话名称", { exact: true }).fill(manualTitle);
    await rename.getByRole("button", { name: "保存", exact: true }).click();
    for (const target of [page, renamePage]) {
      await expect(catalogRow(target)).toContainText(manualTitle);
      await expect(tabLabel(target)).toContainText(manualTitle);
      await expect(threadTitle(target)).toHaveText(manualTitle);
    }
    result.sessionTitleSync = { auto: autoTitle, renamed: manualTitle, contexts: 2 };
  } finally {
    await renameContext.close();
  }
  result.phase = "message-stream";
  const liveHeader = turn.locator(".chat-turn-activity > .chat-process-header > .chat-thinking-toggle");
  await expect(liveHeader).toHaveAttribute("aria-expanded", "true");
  await expect(turn.getByText(expectedFinalText, { exact: true })).toHaveCount(0);
  const pendingDraft = "这条草稿不能被终态收起清除或抢走焦点";
  await composer.fill(pendingDraft);
  await expect(composer).toBeFocused();
  await testControl({ action: "release", operation_id: heldFinalCall, phase: "model.response_ready" });
  heldFinalCall = undefined;
  result.phase = "final-reply";
  await waitUntil(
    async () => turn.getByText(expectedFinalText, { exact: true }).isVisible(),
    "浏览器最终回复",
  );
  await expect(liveHeader).toHaveAttribute("aria-expanded", "false");
  await expect(composer).toBeFocused();
  await expect(composer).toHaveValue(pendingDraft);
  result.autoFoldPreservedComposer = true;
  await composer.fill("");
  result.phase = "chat-file-download";
  const downloadBinding = () => page.waitForResponse(response =>
    new URL(response.url()).pathname === "/api/gateway/files/download-binding" && hasWorkspaceOwner(response.request(), owner));
  for (const [label, filename, fromMenu] of [
    ["查看说明", "README.md", true],
    ["交付报告", "交付 报告.bin", false],
  ]) {
    const link = turn.locator("button.chat-file-reference").filter({ hasText: label });
    if (fromMenu) await link.click({ button: "right" });
    const download = page.waitForEvent("download");
    const binding = downloadBinding();
    const button = fromMenu ? page.getByRole("menuitem", { name: "下载", exact: true }) : link;
    await button.click({ delay: fromMenu ? 120 : 0 });
    const response = await binding;
    expect(response.ok()).toBe(true);
    const path = new URL(response.url()).searchParams.get("path");
    expect(path).toMatch(/^backyard:\/\//u);
    expect(decodeURIComponent(path.split("/").at(-1))).toBe(filename);
    const file = await download;
    expect(file.suggestedFilename()).toBe(filename);
    const bytes = await readFile(await file.path());
    if (fromMenu) expect(bytes.toString("utf8")).toContain("统一测试工作区");
    else expect(bytes).toEqual(Buffer.from([0, ...Buffer.from("Backyard"), 255]));
  }
  result.phase = "tool-details";
  perf.record("end", "ui.send.final_visible", { stage_id: crypto.randomUUID(), status: "passed", inclusive: true,
    elapsed_ns: Math.round((performance.now() - sendStarted) * 1e6) });
  await observer.checkpoint("send.final_visible");
  const thinkingToggle = turn.locator(".chat-turn-activity > .chat-process-header > .chat-thinking-toggle");
  await thinkingToggle.waitFor({ state: "visible", timeout: 30_000 });
  await thinkingToggle.click();
  await expect(turn.locator(".chat-activity-group").first()).toBeVisible();
  for (const group of await turn.locator('.chat-activity-group > button').all()) {
    if (await group.getAttribute('aria-expanded') === 'false') await group.click();
  }
  const completedTool = turn.locator(".chat-tool-row.is-complete").filter({
    hasText: "已运行 read_file",
  });
  await completedTool.waitFor({ state: "visible", timeout: 30_000 });
  await completedTool.locator(".chat-tool-summary").click();
  await completedTool.getByText("README.md", { exact: false }).waitFor({
    state: "visible",
    timeout: 30_000,
  });
  const completedToolText = await completedTool.innerText();
  if (
    completedToolText.includes("未完成")
    || completedToolText.includes("失败")
    || completedToolText.includes("未知")
  ) {
    throw new Error(`read_file 工具执行状态异常: ${completedToolText}`);
  }
  if (!completedToolText.includes("README.md")) {
    throw new Error(`read_file 工具详情缺少输入参数: ${completedToolText}`);
  }

  const completedToolVisible = await completedTool.isVisible();
  result.phase = "last-model-request-history";
  await waitForCompletedJob(page, accepted.job_id, workspaceHeaders);
  const historyContext = await browser.newContext({ viewport: { width: 1920, height: 1100 } });
  try {
    const historyPage = await historyContext.newPage();
    await openWorkbenchPage(historyPage);
    const bootstrapPath = `/api/v1/sessions/${sessionId}/bootstrap`;
    const bootstrap = (await api(historyPage, `${bootstrapPath}?thread_id=${threadId}`, { headers: workspaceHeaders })).data;
    expect(bootstrap.latest_turn).toMatchObject({
      turn_id: turnId,
      last_model_request: {
        model: "browser-chat-tool-loop-stub",
        usage: {
          input_tokens: 13_245, output_tokens: 25, total_tokens: 13_270,
          cache_read_input_tokens: 11_904, model_calls: 1, reported_model_calls: 1,
        },
      },
    });
    await sessionRow(historyPage, owner).click();
    const historyTurn = historyPage.locator(`section.backyard-thread[data-thread-id="${threadId}"] .chat-turn[data-turn-id="${turnId}"]`);
    await expect(historyTurn.getByText(expectedFinalText, { exact: true })).toBeVisible();
    await expect(historyTurn.locator(".chat-usage-total")).toHaveText("Token 13.3k");
    await expect(historyTurn.locator(".chat-usage-cache")).toHaveText("缓存命中 89.9%");
    await expect(historyTurn.locator(".chat-usage-model")).toContainText("browser-chat-tool-loop-stub");
    result.lastModelRequestHistory = bootstrap.latest_turn.last_model_request;
  } finally {
    await historyContext.close();
  }
  result.phase = "clipboard-failure";
  result.clipboardFailure = await verifyClipboardFailure(page, owner, composer, turn.locator(".chat-code-block").filter({ hasText: "echo Backyard" }));
  result.phase = "replay-failure";
  result.replayFailure = await verifyReplayFailure(page, owner, turnId, accepted.message_id, accepted.job_id);
  result.phase = "parallel-threads";
  const parallel = await verifyParallelThreads(page, owner, accepted.job_id);
  result.parallel = parallel;
  result.phase = "native-file-editor";
  const file = await verifyNativeFileEditor(page, owner);
  result.phase = "deletion-refresh";
  result.deletionRefresh = await verifyDeletionRefresh(page, owner, tabs);
  result = {
    ...result,
    phase: "complete",
    workspaceId,
    sessionId,
    threadId,
    turnId,
    modelCallIds,
    composerSendRequest: true,
    sentMessage: sentPayload.message.content,
    traceSubscribed: traceStreams.some(entry => entry.gatewayId === gatewayId && entry.workspaceId === workspaceId && entry.session_id === sessionId),
    messageSubscribed: streamResponses.some((url) => url.includes("/transcript/events")),
    completedToolVisible,
    completedToolText,
    finalTextVisible: true,
    pageErrors,
    noPageErrors: pageErrors.length === 0,
    workbenchLoaded: await page.locator("#workbench .monaco-workbench").count() === 1,
    tabs,
    parallel,
    file,
  };
  await writeFile(resultPath, JSON.stringify(result, null, 2));
} catch (error) {
  executionError = error;
  const diagnostics = await Promise.allSettled([
    writeFile(resultPath, JSON.stringify({ ...result, error: String(error),
      pageUrl: page?.url(), pageErrors, streamResponses, traceStreams }, null, 2)),
    ...(page ? [Promise.resolve().then(() => page.screenshot({ path: screenshotPath, fullPage: true }))] : []),
  ]);
  const failures = diagnostics.filter(entry => entry.status === "rejected").map(entry => entry.reason);
  if (failures.length) executionError = new AggregateError([error, ...failures], "聊天执行与诊断保存均失败");
  throw executionError;
} finally {
  try {
    await runContext.close();
  } catch (cleanupError) {
    if (executionError) throw new AggregateError([executionError, cleanupError], "聊天执行与清理均失败");
    throw cleanupError;
  }
}
