import assert from "node:assert/strict";
import { execFile } from "node:child_process";
import { promisify } from "node:util";
import { readFile, writeFile } from "node:fs/promises";
import { chromium } from "playwright";
import { expect } from "playwright/test";
import { planChatCalls } from "../../../support/e2e_control/browser_client.mjs";

const phase = process.argv[2];
assert.ok(["before-unload", "after-unload", "workspace-browser", "management-open", "shell-retention", "terminal-drag", "persistent-profile", "browser-handoff", "resource-menus", "clipboard-handoff"].includes(phase));
const required = (name) => {
  const value = process.env[name];
  assert.ok(value, `缺少环境变量 ${name}`);
  return value;
};
const baseUrl = required("BACKYARD_BROWSER_BASE_URL");
const workspaceId = required("BACKYARD_BROWSER_WORKSPACE_ID");
const gatewayId = required("BACKYARD_BROWSER_GATEWAY_ID");
const artifacts = required("BACKYARD_BROWSER_ARTIFACT_ROOT");
const contrastPort = process.env.BACKYARD_BROWSER_CONTRAST_PORT;
const result = { phase, started_at: new Date().toISOString(), checks: [], page_errors: [], console_errors: [], failed_requests: [], http_errors: [], deleted_sessions: [] };
const pendingResponses = new Set();
let step = "initialize";
const browser = await chromium.launch({
  executablePath: required("PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH"),
  headless: true, downloadsPath: artifacts,
  args: contrastPort ? [`--remote-debugging-port=${contrastPort}`] : [],
});
const context = await browser.newContext({ hasTouch: phase === "resource-menus", viewport: { width: 1440, height: 1000 } });
context.on("page", (opened) => {
  opened.on("pageerror", (error) => result.page_errors.push(error.message));
  opened.on("console", (message) => {
    if (message.type() === "error") result.console_errors.push(message.text());
  });
  opened.on("requestfailed", (request) => result.failed_requests.push({
    path: new URL(request.url()).pathname, error: request.failure()?.errorText,
  }));
});
const page = await context.newPage();
page.setDefaultTimeout(30000);
const panelToolbar = page.locator(".part.panel > .title");
const toolbarAction = name => panelToolbar.getByRole("button", { name, exact: true })
  .and(panelToolbar.locator(":not([aria-haspopup])"));
let activeOwner;
let activeThread;
let pendingDeletion;

function recordHttpError(response) {
  if (response.status() < 400) return;
  const request = response.request();
  const record = {
    phase, step, method: request.method(), path: new URL(response.url()).pathname,
    query: new URL(response.url()).search, status: response.status(),
    gateway_id: gatewayId, workspace_id: workspaceId,
    active_owner: activeOwner ? { ...activeOwner } : null,
    request_id: response.headers()["x-request-id"],
  };
  const matchesSession = item => record.method === "GET" && (
    record.path === `/api/v1/sessions/${item.session_id}` || record.path === `/api/v1/session-catalog/breadcrumb/${item.session_id}`);
  const deletion = result.deleted_sessions.find(matchesSession);
  // 只冻结响应发生时已经取得的删除回执，禁止以之后的删除追认较早的404。
  record.deletion_proof = deletion ? { ...deletion } : null;
  record.deletion_intent = pendingDeletion && matchesSession(pendingDeletion) ? { ...pendingDeletion } : null;
  result.http_errors.push(record);
  // 异步响应采集必须排空；正文读取失败也保留，不能仅凭状态码放行。
  const capture = (async () => {
    const headers = await request.allHeaders();
    record.request_workspace_id = headers["x-backyard-workspace-id"] ?? null;
    record.request_gateway_id = headers["x-backyard-target-gateway-id"] ?? null;
    record.request_body = request.postData();
    record.body = await response.text();
  })().catch((error) => { record.collection_error = error.stack || String(error); });
  pendingResponses.add(capture);
  void capture.then(() => pendingResponses.delete(capture));
}
context.on("response", recordHttpError);

async function api(path, method = "GET", body, expectedStatus = 200, caller = page) {
  const reply = await caller.evaluate(async ({ path, method, body, workspaceId, gatewayId }) => {
    const credential = await fetch("/api/gateway/auth/local-credential");
    if (!credential.ok) throw new Error(`凭据读取失败 ${credential.status}`);
    const token = (await credential.json()).data.token;
    const response = await fetch(path, {
      method, credentials: "include",
      headers: { "X-Local-Token": token, "X-Backyard-Workspace-Id": workspaceId, "X-Backyard-Target-Gateway-Id": gatewayId,
        ...(body === undefined ? {} : { "Content-Type": "application/json" }) },
      ...(body === undefined ? {} : { body: JSON.stringify(body) }),
    });
    return { status: response.status, request_id: response.headers.get("X-Request-ID"),
      body: await response.json() };
  }, { path, method, body, workspaceId, gatewayId });
  assert.equal(reply.status, expectedStatus, `${path}: ${JSON.stringify(reply.body)}`);
  assert.equal(reply.body.request_id, reply.request_id, `${path}: request_id 不一致`);
  return reply.body.data;
}
async function waitUntil(label, predicate, timeout = 30000) {
  const deadline = Date.now() + timeout;
  while (Date.now() < deadline) {
    if (await predicate()) return;
    await new Promise((resolve) => setTimeout(resolve, 150));
  }
  throw new Error(`等待超时：${label}`);
}
async function ownedResourceReply(reply, expectedWorkspaceId = workspaceId) {
  assert.equal(reply.status(), 200, await reply.text());
  const headers = await reply.request().allHeaders();
  assert.equal(headers["x-backyard-workspace-id"], expectedWorkspaceId);
  assert.equal(headers["x-backyard-target-gateway-id"], gatewayId);
  const body = await reply.json();
  assert.ok(body.request_id);
  assert.equal(body.request_id, reply.headers()["x-request-id"]);
  assert.equal(body.data.workspace_id, expectedWorkspaceId);
  result.checks.push({ method: reply.request().method(), path: new URL(reply.url()).pathname,
    query: new URL(reply.url()).search, gateway_id: gatewayId, workspace_id: expectedWorkspaceId,
    request_id: body.request_id, resource_ids: body.data.items?.map(item => item.resource_id) });
  return body.data;
}
async function selectSession(sessionId) {
  // 等原生初始编辑器恢复。欢迎标签迟到打开会取消更早发出的目录选择。
  await page.locator(".tabs-container .tab.active").first().waitFor({ state: "visible" });
  const main = await api(`/api/v1/sessions/${sessionId}/main-thread`);
  activeOwner = { session_id: sessionId, thread_id: main.thread_id };
  const workspace = page.getByTestId(`workspace-node-${JSON.stringify([gatewayId, workspaceId])}`);
  const toggle = workspace.locator("button.session-resource-expand-toggle");
  if (await toggle.getAttribute("aria-expanded") !== "true") await toggle.click();
  await page.locator(`button[data-session-id="${sessionId}"]`).click();
  activeThread = page.locator(`section.backyard-thread[data-workspace-id="${workspaceId}"][data-session-id="${sessionId}"][data-thread-id="${main.thread_id}"]`);
  await activeThread.locator("#input").waitFor({ state: "visible" });
}
async function createSession(title) {
  const session = await api("/api/v1/sessions", "POST", { title, agent_id: "default" });
  const main = await api(`/api/v1/sessions/${session.session_id}/main-thread`);
  return { session_id: session.session_id, thread_id: main.thread_id };
}
async function terminalPanel() {
  await page.evaluate(() => globalThis.workbench.commands.executeCommand("backyard.terminal.focus"));
  const panel = page.locator(`.native-workspace-panel[data-panel-kind="terminal"][data-workspace-id="${workspaceId}"] .native-workspace-panel-content:not([hidden])`)
    .getByTestId("terminal-panel");
  await panel.waitFor({ state: "visible" });
  return panel;
}
async function chooseNativeMenuItem(page, label) {
  // Code OSS 菜单显示 100 ms 后才接收 mouseup，避免打开菜单时误选。
  await page.getByRole("menuitem", { name: label, exact: true }).click({ delay: 150 });
}
async function command(surface, label, action, resourceId, {
  expectedStatus = 200, beforeConfirm, expectedRevision, menuTrigger,
} = {}) {
  const page = surface.page();
  if (!menuTrigger && await surface.evaluate(node => node.matches(".resource-tree-item"))) {
    menuTrigger = surface.locator(".resource-tree-shortcut[aria-haspopup=menu]").first();
  }
  if (menuTrigger) await menuTrigger.click();
  const [response, operation] = await Promise.allSettled([
    page.waitForResponse((reply) => reply.request().method() === "POST"
      && new URL(reply.url()).pathname === `/api/v1/resources/${resourceId}/${action}`),
    (async () => {
      if (menuTrigger) {
        const item = page.getByRole("menuitem", { name: label, exact: true });
        await item.hover();
        await expect(item).toBeFocused();
        await page.keyboard.press("Enter");
      } else {
        await surface.getByRole("button", { name: label, exact: true }).click();
      }
      if (action === "delete") {
        const dialog = page.locator(".monaco-dialog-box");
        await dialog.waitFor({ state: "visible" });
        if (beforeConfirm) await beforeConfirm();
        await dialog.getByRole("button", { name: "删除资源", exact: true }).click();
      }
    })(),
  ]);
  if (operation.status === "rejected") throw operation.reason;
  if (response.status === "rejected") throw response.reason;
  const reply = response.value;
  const requestOwner = reply.request().postDataJSON();
  assert.ok(!("thread" in requestOwner));
  if (expectedRevision !== undefined) assert.equal(requestOwner.expected_revision, expectedRevision);
  assert.equal(reply.status(), expectedStatus, await reply.text());
  const payload = await reply.json();
  assert.equal(payload.request_id, reply.headers()["x-request-id"]);
  result.checks.push({ resource_id: resourceId, action, status: reply.status(),
    request_revision: requestOwner.expected_revision });
  return payload.data;
}
function terminalRow(panel, resourceId) {
  return panel.locator(`.terminal-panel-list-row[data-resource-id="${resourceId}"]`);
}
function terminalMenu(panel, resourceId) {
  return terminalRow(panel, resourceId).getByRole("button", { name: /^终端操作 · / });
}
async function browserRow(popup, resourceId) {
  const row = popup.locator(`.resource-tree-item[data-resource-kind="browser"][data-resource-id="${resourceId}"]`);
  await row.waitFor({ state: "visible" });
  return row;
}
async function browserPanel() {
  await page.getByTestId("workspace-navigation-root-drop-target").waitFor();
  await page.evaluate(() => globalThis.workbench.commands.executeCommand("backyard.browser.focus"));
  const panel = page.locator(`.native-workspace-panel[data-panel-kind="browser"][data-workspace-id="${workspaceId}"]`).getByRole("region", { name: "工作区浏览器", exact: true });
  await panel.waitFor({ state: "visible" });
  return panel;
}
async function openBrowser(resourceId, sessionId) {
  if (sessionId) await selectSession(sessionId);
  const panel = await browserPanel();
  await (await browserRow(panel, resourceId)).locator(".resource-tree-main").click();
  await attachedBrowser(panel);
  return panel;
}
async function terminalInput(marker, decoration = "") {
  const frame = (await terminalPanel()).frameLocator(".terminal-panel-frame");
  const moduleFailures = () => result.failed_requests.filter((request) =>
    request.path.startsWith("/api/gateway/attach/terminal/")
    && request.error === "net::ERR_NETWORK_CHANGED");
  await waitUntil("终端连接或模块网络失败", async () =>
    await frame.locator("#attach-toggle.is-attached").count() > 0 || moduleFailures().length > 0);
  if (!(await frame.locator("#attach-toggle.is-attached").count())) {
    assert.equal(result.terminal_initialization_recovery, undefined, "一次页面重新加载后终端仍未连接");
    const sessionId = activeOwner.session_id;
    assert.ok(sessionId);
    await page.screenshot({ path: `${artifacts}/${phase}-terminal-network-failure.png`, fullPage: true });
    result.terminal_initialization_recovery = { action: "user_page_reload", failed_requests: moduleFailures() };
    // 实际页面重载并通过可见会话入口恢复；不拦截模块响应或重放业务请求。
    await page.reload({ waitUntil: "domcontentloaded" });
    await selectSession(sessionId);
    await terminalPanel();
  }
  await frame.locator("#attach-toggle.is-attached").waitFor({ state: "attached" });
  const input = frame.locator(".xterm-helper-textarea");
  await input.focus();
  // 参数分开拼接，断言目标不会只因命令回显而命中。
  const reset = decoration ? "\\033[0m" : "";
  await input.pressSequentially(`printf '${decoration}PERSIST_%s_%s${reset}\\n' 'READY' '${marker}'`, { delay: 1 });
  await input.press("Enter");
  await waitUntil("真实 PTY 输出", async () => (await frame.locator(".xterm-rows").innerText()).includes(`PERSIST_READY_${marker}`));
}
async function terminalPid(frame, marker) {
  await expect(frame.locator("#attach-toggle")).toHaveClass(/is-attached/);
  const input = frame.locator(".xterm-helper-textarea");
  const command = process.platform === "win32"
    ? `node -p "'BACK'+'YARD_${marker}_'+process.ppid"`
    : `printf 'BACK%s_${marker}_%s\\n' 'YARD' "$$"`;
  await input.pressSequentially(command);
  await input.press("Enter");
  const output = frame.locator(".xterm-rows");
  const pattern = new RegExp(`BACKYARD_${marker}_(\\d+)`);
  await expect(output).toContainText(pattern);
  return Number((await output.innerText()).match(pattern)[1]);
}
async function dragTerminalBetween(source, target) {
  await source.hover();
  const [origin, destination] = await Promise.all([source.boundingBox(), target.boundingBox()]);
  assert.ok(origin && destination);
  const { mouse } = source.page();
  const x = destination.x + destination.width / 2;
  const y = destination.y + destination.height / 2;
  await mouse.down();
  try {
    await mouse.move(x, y, { steps: 12 });
    // 第一次进入目标会创建原生落点遮罩，再移动一次才会命中遮罩。
    await mouse.move(x + 1, y);
  } finally {
    await mouse.up();
  }
}
async function terminalReadingState(frame) {
  return frame.locator(".xterm").evaluate(node => {
    const clipboardData = new DataTransfer();
    node.dispatchEvent(new ClipboardEvent("copy", { clipboardData, bubbles: true, cancelable: true }));
    return {
      documentStart: node.ownerDocument.defaultView.performance.timeOrigin,
      selected: clipboardData.getData("text/plain"),
      topLine: node.querySelector(".xterm-rows > div")?.textContent?.trim(),
    };
  });
}
async function selectTerminalHistory(iframe, frame) {
  const rows = frame.locator(".xterm-rows > div");
  const top = async () => (await rows.first().textContent()).trim();
  const input = frame.locator(".xterm-helper-textarea");
  // 阅读位置要留出足够的后续内容，避免编辑器变高时被滚动区底部钳住。
  for (let n = 0; n < 3; n++) await input.press("Shift+PageUp");
  await expect.poll(top).toMatch(/^10[01][0-9]{2}$/);
  await expect.poll(async () => Number(await top())).toBeLessThanOrEqual(10155);
  const cell = await rows.nth(2).evaluate(row => {
    const text = row.firstChild;
    const range = row.ownerDocument.createRange();
    range.selectNodeContents(text);
    const rect = range.getBoundingClientRect();
    return { x: rect.left + 14, y: rect.top + rect.height / 2 };
  });
  const outer = await iframe.boundingBox();
  assert.ok(outer);
  await page.mouse.dblclick(outer.x + cell.x, outer.y + cell.y);
  const reading = await terminalReadingState(frame);
  assert.match(reading.selected, /^10[01][0-9]{2}$/);
  return reading;
}
async function terminalEditorAction(tab, label) {
  await tab.click({ button: "right" });
  await chooseNativeMenuItem(page, "终端操作…");
  await page.locator(".quick-input-widget .quick-input-list").getByText(label, { exact: true }).click();
}
async function moveToWindow() {
  const child = context.waitForEvent("page");
  await page.evaluate(() => globalThis.workbench.commands.executeCommand("workbench.action.moveEditorToNewWindow"));
  const auxiliary = await child;
  await auxiliary.locator(".tabs-container .tab.active").waitFor();
  await auxiliary.bringToFront();
  // Playwright 对每个页面模拟常驻焦点。若两边同时有焦点，补发切换窗口的 focus 事件。
  result.dualFocus = await page.evaluate(() => document.hasFocus()) && await auxiliary.evaluate(() => document.hasFocus());
  if (result.dualFocus) await auxiliary.evaluate(() => window.dispatchEvent(new FocusEvent("focus")));
  return auxiliary;
}

async function testResourceMenus() {
  await page.getByTestId("workspace-navigation-root-drop-target").waitFor();
  await context.grantPermissions(["clipboard-read", "clipboard-write"], { origin: new URL(page.url()).origin });
  const source = await createSession("资源菜单");
  await selectSession(source.session_id);
  const panel = await terminalPanel();
  const record = result.menus = { themes: [], requests: [] };
  context.on("request", request => {
    const path = new URL(request.url()).pathname;
    if (path.startsWith("/api/v1/resources")) record.requests.push(request.method() + " " + path);
  });
  const create = async () => {
    const [response] = await Promise.all([
      page.waitForResponse(reply => new URL(reply.url()).pathname === "/api/v1/resources/terminals"),
      toolbarAction("新建交互终端").click(),
    ]);
    const terminal = await ownedResourceReply(response);
    const row = terminalRow(panel, terminal.resource_id).locator(".terminal-panel-list-item");
    await expect(row).toHaveAttribute("aria-pressed", "true");
    await expect(panel.frameLocator(".terminal-panel-frame").locator("#attach-toggle")).toHaveClass(/is-attached/);
    return { id: terminal.resource_id, row, menu: terminalMenu(panel, terminal.resource_id),
      uri: `backyard://${gatewayId}/workspace/${workspaceId}/resources/terminal/${terminal.resource_id}` };
  };
  const a = await create();
  const b = await create();
  const actions = page.locator(".monaco-menu .action-label");
  const clipboard = host => host.evaluate(() => navigator.clipboard.readText());
  for (const [name, scheme] of [["Light Modern", "light"], ["Dark Modern", "dark"], ["Dark High Contrast", "hc-black"]]) {
    step = "theme-" + scheme;
    await chooseColorTheme(name);
    if (scheme === "hc-black") await expect(page.locator(".monaco-workbench")).toHaveClass(/hc-black/);
    await expect(page.locator(".quick-input-widget")).toBeHidden();
    await b.menu.tap();
    await expect(page.getByRole("menuitem", { name: "断开终端连接" })).toBeVisible();
    const labels = await actions.allTextContents();
    record.themes.push({ scheme, labels });
    assert.deepEqual(labels.filter(Boolean), ["复制 URI", "断开终端连接", "搜索终端内容", "刷新终端内容",
      "重命名终端", "更改图标", "将终端移到编辑器区域", "停止", "删除"]);
    await page.screenshot({ path: `${artifacts}/resource-menu-${scheme}.png` });
    const contrast = await promisify(execFile)("bun", ["run", "check:theme-contrast", "--", page.url(),
      "--cdp", `http://127.0.0.1:${contrastPort}`, "--selector", ".monaco-menu"], { timeout: 35000 });
    await writeFile(`${artifacts}/resource-menu-${scheme}.log`, contrast.stdout + contrast.stderr);
    await page.keyboard.press("Escape");
    await expect(b.menu).toBeFocused();
  }
  step = "terminal-refresh";
  const more = panelToolbar.locator(".title-actions .codicon-toolbar-more");
  await more.click();
  await expect(page.getByRole("menuitemcheckbox", { name: /显示临时终端/ })).toHaveAttribute("aria-checked", "false");
  record.toolbar = await actions.allTextContents();
  assert.deepEqual(record.toolbar, ["复制 URI", "", "刷新终端列表", "显示临时终端", "", "停止"]);
  const start = record.requests.length;
  await Promise.all([
    page.waitForResponse(response => response.url().endsWith("/api/v1/resources?kind=terminal&retention_scope=workspace")),
    chooseNativeMenuItem(page, "刷新终端列表"),
  ]);
  await b.row.click({ button: "right" });
  await chooseNativeMenuItem(page, "刷新终端内容");
  await expect(b.row).toHaveAttribute("aria-pressed", "true");
  assert.deepEqual(record.requests.slice(start).filter(path => path.startsWith("POST")), []);
  step = "narrow-touch";
  const sash = panel.locator(".terminal-panel-sash");
  for (let i = 0; i < 7; ++i) await sash.press("ArrowRight");
  const list = panel.locator(".terminal-panel-list");
  record.compact = await list.evaluate(node => [node.clientWidth, node.scrollWidth]);
  assert.ok(record.compact[0] < 100 && record.compact[0] === record.compact[1]);
  await expect(b.menu).toHaveCSS("opacity", "1");
  await b.menu.tap();
  await expect(page.getByRole("menuitem", { name: "复制 URI" })).toBeVisible();
  await page.screenshot({ path: `${artifacts}/terminal-narrow-touch.png` });
  await page.keyboard.press("Escape");
  for (let i = 0; i < 7; ++i) await sash.press("ArrowLeft");
  step = "inactive-row";
  await a.row.click({ button: "right" });
  await chooseNativeMenuItem(page, "复制 URI");
  await expect.poll(() => clipboard(page)).toBe(a.uri);
  await expect(b.row).toHaveAttribute("aria-pressed", "true");
  await a.menu.tap();
  await chooseNativeMenuItem(page, "将终端移到编辑器区域");
  const editor = page.locator(".backyard-terminal-editor");
  await expect(editor).toBeVisible();
  await expect(b.row).toHaveAttribute("aria-pressed", "true");
  const verifyTerminal = async host => {
    const tab = host.locator(".tabs-container .tab.active");
    await expect(host.locator(".backyard-terminal-editor")).toBeVisible();
    await host.bringToFront();
    await host.evaluate(() => navigator.clipboard.writeText(""));
    await tab.click({ button: "right" });
    await chooseNativeMenuItem(host, "复制 URI");
    await expect.poll(() => clipboard(host)).toBe(a.uri);
    await host.evaluate(() => navigator.clipboard.writeText(""));
    await tab.click();
    await page.evaluate(() => { void globalThis.workbench.commands.executeCommand("workbench.action.showCommands"); });
    const picker = host.locator(".quick-input-widget");
    await picker.locator("input").fill(">复制当前终端 URI");
    await picker.locator(".quick-input-list .monaco-list-row").filter({ hasText: "复制当前终端 URI" }).first().click();
    await expect.poll(() => clipboard(host)).toBe(a.uri);
  };
  step = "terminal-main";
  await verifyTerminal(page);
  step = "terminal-inactive-group";
  await page.evaluate(() => globalThis.workbench.commands.executeCommand("workbench.action.newGroupRight"));
  const original = page.locator(".editor-group-container").filter({ has: editor });
  await expect(original).not.toHaveClass(/\bactive\b/);
  const tab = original.locator(".tabs-container .tab.active");
  await page.evaluate(() => navigator.clipboard.writeText(""));
  await tab.click({ button: "right" });
  await chooseNativeMenuItem(page, "复制 URI");
  await expect.poll(() => clipboard(page)).toBe(a.uri);
  await tab.click();
  step = "terminal-focus-change";
  await page.evaluate(() => navigator.clipboard.writeText("unchanged"));
  await tab.click({ button: "right" });
  const copyItem = page.getByRole("menuitem", { name: "复制 URI", exact: true });
  await expect(copyItem).toBeVisible();
  await copyItem.hover();
  await expect(copyItem).toBeFocused();
  // 失焦时原生菜单可能立即把焦点还给编辑器，记录触发行实际收到的焦点事件。
  record.focusMoved = await b.row.evaluate(node => {
    let moved = false;
    node.addEventListener("focus", () => { moved = true; }, { once: true });
    node.focus();
    return moved;
  });
  assert.equal(record.focusMoved, true);
  // 原生菜单失焦可关闭；若菜单仍可执行，目标只能是原标签。
  await page.evaluate(() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve))));
  record.focusDismissed = !(await copyItem.isVisible());
  if (record.focusDismissed) assert.equal(await clipboard(page), "unchanged");
  else {
    await chooseNativeMenuItem(page, "复制 URI");
    await expect.poll(() => clipboard(page)).toBe(a.uri);
  }
  await tab.click();
  step = "terminal-aux";
  const auxiliary = await moveToWindow();
  await verifyTerminal(auxiliary);
  await auxiliary.close();
  await page.bringToFront();
  step = "terminal-delete";
  const dialog = page.locator(".monaco-dialog-box");
  const deletes = () => record.requests.filter(item => item === "POST /api/v1/resources/" + b.id + "/delete");
  const cancelDelete = async () => {
    await expect(dialog).toHaveCount(1);
    await dialog.getByRole("button", { name: "取消", exact: true }).click();
    await expect(dialog).toBeHidden();
    assert.deepEqual(deletes(), []);
    await expect(b.row).toBeVisible();
  };
  await toolbarAction("删除终端").click();
  await cancelDelete();
  await b.row.press("Delete");
  await cancelDelete();
  await b.row.click({ button: "right" });
  await chooseNativeMenuItem(page, "删除");
  await cancelDelete();
  const stopped = await command(panel, "停止", "stop", b.id, { menuTrigger: b.menu });
  assert.ok(!stopped.available_actions.includes("stop"));
  await expect(panel.locator(".terminal-panel-final-output")).toBeVisible();
  await b.menu.tap();
  await expect(page.getByRole("menuitem", { name: "删除", exact: true })).toBeVisible();
  record.stopped = await actions.allTextContents();
  assert.ok(!record.stopped.some(label => /停止|连接/.test(label)));
  await chooseNativeMenuItem(page, "删除");
  await cancelDelete();
  await command(panel, "删除", "delete", b.id, { menuTrigger: b.menu });
  await expect(b.row).toHaveCount(0);
  assert.equal(deletes().length, 1);
  record.verified = a.uri;
}

async function measureResourceList(listPath, id) {
  const samples = await page.evaluate(async ({ workspaceId, gatewayId, listPath, id }) => {
    const token = (await (await fetch("/api/gateway/auth/local-credential")).json()).data.token;
    const samples = [];
    for (let index = 0; index < 20; ++index) {
      const started = performance.now();
      const response = await fetch(listPath, { headers: {
        "X-Local-Token": token, "X-Backyard-Workspace-Id": workspaceId, "X-Backyard-Target-Gateway-Id": gatewayId,
      } });
      const data = await response.arrayBuffer();
      const ms = performance.now() - started;
      const payload = JSON.parse(new TextDecoder().decode(data));
      if (!response.ok || payload.request_id !== response.headers.get("X-Request-ID")
          || payload.data.items.length !== 1 || payload.data.items[0].resource_id !== id) throw Error("暖列表响应与目标不一致");
      samples.push({ ms, bytes: data.byteLength, request_id: payload.request_id });
    }
    return samples;
  }, { workspaceId, gatewayId, listPath, id });
  assert.equal(new Set(samples.map(sample => sample.request_id)).size, samples.length);
  const sorted = samples.map(sample => sample.ms).sort((a, b) => a - b);
  return { samples, p50: sorted[9], p95: sorted[18], max: sorted[19] };
}

async function testBrowserHandoff() {
  const trace = [];
  const start = performance.now();
  context.on("response", response => {
    const url = new URL(response.url());
    if (!url.pathname.startsWith("/api/v1/resources")) return;
    trace.push({ path: url.pathname + url.search, method: response.request().method(), status: response.status(),
      id: response.headers()["x-request-id"], ms: performance.now() - start });
  });
  await context.grantPermissions(["clipboard-read", "clipboard-write"], { origin: new URL(page.url()).origin });
  const panel = await browserPanel();
  const popup = panelToolbar.locator(".title-actions .codicon-toolbar-more");
  step = "browser-workspace-menu";
  await popup.click();
  await expect(page.getByRole("menuitem", { name: "刷新浏览器列表" })).toBeVisible();
  await page.keyboard.press("Escape");
  const first = performance.now();
  const [response] = await Promise.all([
    page.waitForResponse(reply => new URL(reply.url()).pathname === "/api/v1/resources/browsers"),
    toolbarAction("新建浏览器").click(),
  ]);
  const current = await ownedResourceReply(response);
  const id = current.resource_id;
  const frame = await attachedBrowser(panel);
  const row = await browserRow(panel, id);
  const uri = `backyard://${gatewayId}/workspace/${workspaceId}/resources/browser/${id}`;
  const tabId = () => frame.locator("html").getAttribute("data-active-page-id");
  await expect(frame.locator("html")).toHaveAttribute("data-active-page-id", /^page_[0-9a-f]{32}$/);
  const firstTab = await tabId();
  const address = frame.locator("#address-input");
  const target = `${baseUrl}/api/gateway/health`;
  const go = async () => {
    await address.fill(target);
    await address.press("Enter");
    await expect(frame.locator("#copy-current-url")).toBeEnabled();
    await expect(frame.locator("#screen-overlay")).toBeHidden();
  };
  await go();
  result.handoff = { id, firstTab, trace, firstMs: performance.now() - first };
  const copy = async (host, action, value) => {
    await host.bringToFront();
    await host.evaluate(() => navigator.clipboard.writeText(""));
    await action();
    await expect.poll(() => host.evaluate(() => navigator.clipboard.readText())).toBe(value);
  };
  step = "copy-committed-only";
  await address.fill("https://unsent.invalid");
  await copy(page, async () => {
    await frame.locator("#browser-tools > summary").click();
    await frame.locator("#copy-current-url").click();
  }, target);
  await frame.locator("#browser-pages > summary").click();
  await frame.locator("#new-tab-button").click();
  await expect.poll(tabId).not.toBe(firstTab);
  const second = await tabId();
  await go();
  step = "copy-inactive-tab";
  await frame.locator("#browser-pages > summary").click();
  const inactive = frame.locator(".browser-tab:not(.is-active)");
  await copy(page, () => inactive.click({ button: "right" }), uri + "/tabs/" + firstTab);
  assert.equal(await tabId(), second);
  await inactive.locator(".browser-tab-close").click();
  await expect(frame.locator(".browser-tab")).toHaveCount(1);
  await expect(frame.locator(".browser-tab-close")).toBeDisabled();
  if (await frame.locator("#browser-pages[open]").count()) await frame.locator("#browser-pages > summary").click();
  const previous = await api(`/api/v1/resources/${id}`);
  await popup.click();
  const listPath = "/api/v1/resources?kind=browser";
  await Promise.all([
    page.waitForResponse(reply => reply.url().endsWith(listPath)),
    chooseNativeMenuItem(page, "刷新浏览器列表"),
  ]);
  const refreshed = await api(`/api/v1/resources/${id}`);
  assert.equal(refreshed.metadata.active_page_id, second);
  assert.equal(refreshed.metadata.document_revision, previous.metadata.document_revision);
  assert.equal(trace.filter(event => event.path.endsWith("/transport-grant")).length, 1);
  step = "browser-row";
  await row.locator(".resource-tree-main").click({ button: "right" });
  await expect(page.getByRole("menuitemcheckbox", { name: /后台保持运行/ })).toHaveAttribute("aria-checked", "false");
  await chooseNativeMenuItem(page, "复制浏览器 URI");
  await expect.poll(() => page.evaluate(() => navigator.clipboard.readText())).toBe(uri);
  await row.locator(".resource-tree-main").click({ button: "right" });
  await page.getByRole("menuitemcheckbox", { name: /后台保持运行/ }).click({ delay: 150 });
  await expect.poll(async () => (await api(`/api/v1/resources/${id}`)).metadata.resource_policy).toBe("keep_alive");
  await row.locator(".resource-tree-main").click({ button: "right" });
  await expect(page.getByRole("menuitemcheckbox", { name: /后台保持运行/ })).toHaveAttribute("aria-checked", "true");
  const mainStart = performance.now();
  await chooseNativeMenuItem(page, "在编辑器中打开");
  const verifyEditor = async (host, started) => {
    const tab = host.locator(`.tabs-container .tab[data-resource-name="${id}"]`);
    await expect(tab).toBeVisible({ timeout: 15000 });
    const editor = host.frameLocator(`.editor-instance iframe[src*="browserId=${id}"]`);
    await expect(editor.locator("#attach-toggle")).toHaveAttribute("data-mode", "attached", { timeout: 15000 });
    await expect(editor.locator("#copy-tab-uri")).toBeEnabled();
    await expect(editor.locator("#screen-overlay")).toBeHidden();
    (result.handoff.reconnects ??= []).push({ ms: performance.now() - started,
      request_id: trace.findLast(event => event.path.endsWith("/transport-grant")).id });
    await copy(host, async () => {
      await tab.click({ button: "right" });
      await chooseNativeMenuItem(host, "复制浏览器 URI");
    }, uri);
    await copy(host, async () => {
      await tab.click();
      await page.evaluate(() => { void globalThis.workbench.commands.executeCommand("workbench.action.showCommands"); });
      const picker = host.locator(".quick-input-widget");
      await picker.locator("input").fill(">复制当前标签页 URI");
      await picker.locator(".quick-input-list .monaco-list-row").filter({ hasText: "复制当前标签页 URI" }).first().click();
    }, uri + "/tabs/" + second);
    await copy(host, () => editor.locator("#copy-tab-uri").click(), uri + "/tabs/" + second);
  };
  step = "browser-main-editor";
  await verifyEditor(page, mainStart);
  step = "browser-aux-editor";
  const auxiliaryStart = performance.now();
  const auxiliary = await moveToWindow();
  await verifyEditor(auxiliary, auxiliaryStart);
  await auxiliary.close();
  await page.bringToFront();
  assert.ok(!trace.some(event => /\/(stop|delete)$/.test(event.path)));
  assert.equal((await api(`/api/v1/resources/${id}`)).status, "running");
  step = "warm-list";
  Object.assign(result.handoff, await measureResourceList(listPath, id));
  step = "idle";
  const atRest = trace.length;
  await page.waitForTimeout(3000);
  assert.deepEqual(trace.slice(atRest), []);
  await command(row, "停止浏览器", "stop", id);
  await command(row, "删除", "delete", id);
  assert.deepEqual(trace.filter(event => /\/(stop|delete)$/.test(event.path)).map(event => event.path.split("/").at(-1)), ["stop", "delete"]);
}

async function testPersistentProfile() {
  const second = await browser.newContext({ viewport: { width: 1250, height: 850 } });
  const peer = await second.newPage();
  const seen = [];
  const fixture = Bun.serve({
    hostname: "127.0.0.1", port: 0,
    fetch(request) {
      const path = new URL(request.url).pathname;
      if (path === "/login" || path.startsWith("/account")) {
        seen.push([path, request.headers.get("cookie")?.includes("account=synthetic") ?? false]);
      }
      const headers = { "Content-Type": "text/html", "Cache-Control": "no-store" };
      if (path === "/login") headers["Set-Cookie"] = "account=synthetic; Path=/; Max-Age=3600; HttpOnly";
      return new Response("<title>Profile</title><p>synthetic fixture</p>", { headers });
    },
  });
  try {
    await peer.goto(baseUrl, { waitUntil: "domcontentloaded" });
    await peer.getByTestId("workspace-navigation-root-drop-target").waitFor();
    const panel = await browserPanel();
    await peer.evaluate(() => globalThis.workbench.commands.executeCommand("backyard.browser.focus"));
    const other = peer.getByRole("region", { name: "工作区浏览器", exact: true });
    await other.waitFor();
    const open = async () => {
      const [response] = await Promise.all([
        page.waitForResponse(reply => new URL(reply.url()).pathname === "/api/v1/resources/browsers/persistent/open"),
        toolbarAction("打开工作区 Chromium").click(),
      ]);
      const current = await ownedResourceReply(response);
      assert.equal(current.metadata.persistent, true);
      assert.equal(current.source_thread ?? null, null);
      const frame = await attachedBrowser(panel);
      const navigate = async (path, expected) => {
        await frame.locator("#address-input").fill(new URL(path, fixture.url).href);
        await frame.locator("#address-input").press("Enter");
        await expect.poll(() => seen.filter(([p]) => p === path), { timeout: 12000 }).toEqual([[path, expected]]);
      };
      return { id: current.resource_id, frame, navigate };
    };
    step = "persistent-login";
    const original = await open();
    await original.navigate("/login", false);
    await original.navigate("/account1", true);
    const tab = await original.frame.locator("html").getAttribute("data-active-page-id");
    assert.match(tab, /^page_[a-f0-9]{32}$/);
    const row = await browserRow(panel, original.id);
    const otherRow = await browserRow(other, original.id);
    const deletes = [];
    for (const client of [peer, page]) client.on("request", request => {
      if (new URL(request.url()).pathname === `/api/v1/resources/${original.id}/delete`) deletes.push(request.postDataJSON());
    });
    const checkWarning = async client => {
      const dialog = client.locator(".monaco-dialog-box");
      await expect(dialog).toContainText("此工作区的浏览器资料");
      await expect(dialog).toContainText("已保存的登录状态、密码和扩展将被删除");
    };
    for (const [client, target] of [[peer, otherRow], [page, row]]) {
      await target.locator(".resource-tree-main").click({ button: "right" });
      await chooseNativeMenuItem(client, "删除");
      await checkWarning(client);
      await client.locator(".monaco-dialog-box").getByRole("button", { name: "取消", exact: true }).click();
    }
    assert.deepEqual(deletes, []);
    step = "persistent-reopen";
    await command(row, "停止浏览器", "stop", original.id);
    const reopened = await open();
    assert.equal(reopened.id, original.id);
    await reopened.navigate("/account2", true);
    const nextTab = await reopened.frame.locator("html").getAttribute("data-active-page-id");
    assert.match(nextTab, /^page_[a-f0-9]{32}$/);
    assert.notEqual(nextTab, tab);
    step = "persistent-protect-recording";
    const recorder = reopened.frame.locator("#browser-recording");
    await reopened.frame.locator("#browser-tools > summary").click();
    await reopened.frame.locator('[data-recording-action="start"]').click();
    await expect(recorder).toHaveAttribute("data-phase", "recording", { timeout: 15000 });
    const before = await api(`/api/v1/resources/${original.id}`);
    await command(otherRow, "删除", "delete", original.id, { expectedStatus: 409, beforeConfirm: () => checkWarning(peer) });
    await expect(other.getByRole("alert")).toContainText("正在录制");
    assert.equal(deletes.length, 1);
    const after = await api(`/api/v1/resources/${original.id}`);
    assert.equal(after.owner_revision, before.owner_revision);
    assert.equal(after.status, "running");
    await expect(recorder).toHaveAttribute("data-phase", "recording");
    await expect(reopened.frame.locator("#attach-toggle")).toHaveAttribute("data-mode", "attached");
    await recorder.locator("summary").click();
    await recorder.locator('[data-recording-action="stop"]').click();
    await expect(recorder).toHaveAttribute("data-phase", "saved", { timeout: 15000 });
    step = "persistent-delete";
    await command(otherRow, "删除", "delete", original.id, { beforeConfirm: () => checkWarning(peer) });
    assert.equal(deletes.length, 2);
    await expect(row).toHaveCount(0);
    await expect(otherRow).toHaveCount(0);
    const fresh = await open();
    assert.notEqual(fresh.id, original.id);
    await fresh.navigate("/account3", false);
    await command(await browserRow(panel, fresh.id), "删除", "delete", fresh.id);
    result.profile = { seen, tab, nextTab, deletes };
  } finally {
    fixture.stop(true);
    await second.close();
  }
}

async function testClipboardHandoff() {
  await context.grantPermissions(["clipboard-read", "clipboard-write"], { origin: new URL(page.url()).origin });
  const source = await createSession("交出资源");
  const receiver = await createSession("接收资源");
  await selectSession(source.session_id);
  step = "handoff-copy-page";
  const instance = await api("/api/v1/resources/browsers", "POST", {
    ...source, retention_scope: "thread", url: "data:text/html,<title>Shared</title><p>SHARED_PAGE_719</p>",
  });
  const browserView = await openBrowser(instance.resource_id);
  const preview = await attachedBrowser(browserView);
  await preview.locator("#copy-tab-uri").click();
  const prefix = 'backyard://' + gatewayId + '/workspace/' + workspaceId + '/resources/';
  const tab = await page.evaluate(() => navigator.clipboard.readText());
  assert.equal(tab, prefix + "browser/" + instance.resource_id + "/tabs/" + instance.metadata.active_page_id);
  step = "handoff-copy-terminal";
  const terminal = await api("/api/v1/resources/terminals", "POST", { ...source, retention_scope: "thread" });
  const id = terminal.resource_id;
  await api('/api/v1/resources/' + id + '/promote', "POST", { expected_revision: terminal.owner_revision });
  const panel = await terminalPanel();
  await terminalRow(panel, id).locator(".terminal-panel-list-item").click();
  const pid = await terminalPid(panel.frameLocator(".terminal-panel-frame"), "SHARE");
  await terminalMenu(panel, id).click();
  await chooseNativeMenuItem(page, "复制 URI");
  const uri = await page.evaluate(() => navigator.clipboard.readText());
  assert.equal(uri, prefix + "terminal/" + id);
  const other = await browser.newContext();
  try {
    step = "handoff-two-readers";
    const peer = await other.newPage();
    await peer.goto(baseUrl, { waitUntil: "domcontentloaded" });
    await peer.getByTestId("workspace-navigation-root-drop-target").waitFor();
    await peer.evaluate(() => globalThis.workbench.commands.executeCommand("backyard.terminal.focus"));
    const observer = peer.getByTestId("terminal-panel");
    await terminalRow(observer, id).locator(".terminal-panel-list-item").click();
    await expect(observer.frameLocator(".terminal-panel-frame").locator("#attach-toggle")).toHaveClass(/is-attached/);
    await page.bringToFront();
    await selectSession(receiver.session_id);
    const call = (id, name, args) => ({ label: id, calls: [{ id, name, arguments: args }] });
    const planned = await planChatCalls(receiver.session_id, receiver.thread_id, [
      call("discover", "search_tools", { tool_ids: ["readPage", "kill_terminal"] }),
      call("snapshot", "read_file", { path: uri }),
      call("input", "write_stdin", { uri, chars: "echo SHARED_SHELL_719\r", yield_time_ms: 1000 }),
      call("page", "invoke_extension_tool", { tool_name: "readPage", arguments: { uri: tab } }),
      call("stop", "invoke_extension_tool", { tool_name: "kill_terminal", arguments: { uri } }),
      { label: "finished", text: "交接验收完成。" },
    ]);
    step = "terminal-warm-list";
    const warm = await measureResourceList("/api/v1/resources?kind=terminal&retention_scope=workspace", id);
    result.clipboard = { source, receiver, planned, uri, tab, pid, warm };
    step = "handoff-model";
    await activeThread.locator("#input").fill("读取终端快照、输入测试行、读取指定页面并停止终端。\n" + uri + "\n" + tab);
    await activeThread.locator("#sendButton").click();
    await expect(activeThread.getByText("交接验收完成。", { exact: true })).toBeVisible({ timeout: 65000 });
    step = "handoff-receipt";
    const final = await api("/api/v1/resources/" + id);
    assert.equal(final.status, "terminated");
    assert.deepEqual(final.source_thread, source);
    for (const view of [panel, observer]) {
      await expect(view.locator(".terminal-panel-final-output .xterm-rows")).toContainText("SHARED_SHELL_719");
      await expect(view.locator(".terminal-panel-frame")).toHaveCount(0);
    }
  } finally {
    await other.close();
  }
}

async function testTerminalDrag() {
  await page.waitForFunction(() => typeof globalThis.workbench?.commands?.executeCommand === "function");
  const panel = await terminalPanel();
  const opening = performance.now();
  const [created] = await Promise.all([
    page.waitForResponse(reply => reply.request().method() === "POST"
      && new URL(reply.url()).pathname === "/api/v1/resources/terminals"),
    toolbarAction("新建交互终端").click(),
  ]);
  const terminal = await ownedResourceReply(created);
  const id = terminal.resource_id;
  result.terminal_drag = { resource_id: id };
  const row = terminalRow(panel, id).locator(".terminal-panel-list-item");
  const panelFrame = panel.frameLocator(".terminal-panel-frame");
  const pid = await terminalPid(panelFrame, "PANEL");
  assert.ok(pid > 0);
  result.terminal_drag.pty_pid = pid;
  result.terminal_drag.first = { ms: performance.now() - opening, request_id: created.headers()["x-request-id"], title: terminal.metadata.title };

  await context.grantPermissions(["clipboard-read", "clipboard-write"], { origin: new URL(page.url()).origin });
  const terminalUri = `backyard://${gatewayId}/workspace/${workspaceId}/resources/terminal/${id}`;
  const inlineName = terminalRow(panel, id).getByRole("textbox", { name: "重命名终端" });
  const appearancePath = `/api/v1/resources/${id}/terminal-appearance`;
  const nameWrites = [];
  const recordName = request => {
    if (request.method() === "PATCH" && new URL(request.url()).pathname === appearancePath) nameWrites.push(request.postDataJSON().title);
  };
  page.on("request", recordName);
  for (const [theme, scheme] of [["Light Modern", "light"], ["Dark Modern", "dark"]]) {
    step = "copy-terminal-uri";
    await chooseColorTheme(theme);
    await row.click({ button: "right" });
    await expect(page.getByRole("menuitem", { name: "复制 URI", exact: true })).toBeVisible();
    if (contrastPort) {
      const contrast = await promisify(execFile)("bun", ["run", "check:theme-contrast", "--", page.url(),
        "--cdp", `http://127.0.0.1:${contrastPort}`, "--selector", ".monaco-menu"], { timeout: 35000 });
      await writeFile(`${artifacts}/terminal-menu-contrast-${scheme}.log`, contrast.stdout + contrast.stderr);
      await page.screenshot({ path: `${artifacts}/terminal-menu-${scheme}.png` });
    }
    await chooseNativeMenuItem(page, "复制 URI");
    await expect.poll(() => page.evaluate(() => navigator.clipboard.readText())).toBe(terminalUri);
    step = "rename-terminal-inline-" + scheme;
    await row.click({ button: "right" });
    await chooseNativeMenuItem(page, "重命名终端");
    await expect(inlineName).toBeFocused();
    await expect(page.locator(".quick-input-widget input:visible")).toHaveCount(0);
    assert.ok(await inlineName.evaluate(input => input.value.length && input.selectionStart === 0 && input.selectionEnd === input.value.length));
    if (contrastPort) {
      const contrast = await promisify(execFile)("bun", ["run", "check:theme-contrast", "--", page.url(),
        "--cdp", `http://127.0.0.1:${contrastPort}`, "--selector", ".part.panel .backyard-react-surface >> .terminal-panel-list-row"], { timeout: 35000 });
      await writeFile(`${artifacts}/terminal-rename-contrast-${scheme}.log`, contrast.stdout + contrast.stderr);
      await panel.locator(".terminal-panel-list").screenshot({ path: `${artifacts}/terminal-rename-${scheme}.png` });
    }
    await inlineName.fill("不保存的名称");
    await inlineName.press("Escape");
    await expect(row).toBeFocused();
  }
  const copied = await page.evaluate(() => navigator.clipboard.readText());
  const snapshot = await api(`/api/v1/workspaces/${workspaceId}/resources/navigation`, "POST", { uri: copied, operation: "read" });
  assert.ok(snapshot.content.includes(`BACKYARD_PANEL_${pid}`));
  assert.deepEqual(snapshot.node.operations, ["describe", "read"]);
  result.terminal_drag.uri = copied;

  step = "rename-terminal-f2";
  const sash = panel.locator(".terminal-panel-sash");
  const list = panel.locator(".terminal-panel-list");
  for (let i = 0; i < 7; i++) await sash.press("ArrowRight");
  const compactWidth = await list.evaluate(node => node.clientWidth);
  assert.ok(compactWidth < 100);
  await row.press("F2");
  await expect(inlineName).toBeFocused();
  assert.ok(await inlineName.evaluate(input => input.clientWidth > 100));
  for (const invalid of ["   ", "😀".repeat(121)]) {
    await inlineName.fill(invalid);
    await inlineName.press("Enter");
    await expect(inlineName).toBeFocused();
  }
  assert.deepEqual(nameWrites, []);
  await inlineName.fill("  面板验收终端  ");
  const saved = page.waitForResponse(reply => reply.request().method() === "PATCH" && new URL(reply.url()).pathname === appearancePath);
  await inlineName.press("Enter");
  assert.equal((await ownedResourceReply(await saved)).resource_id, id);
  await expect.poll(() => list.evaluate(node => node.clientWidth)).toBe(compactWidth);
  for (let i = 0; i < 7; i++) await sash.press("ArrowLeft");
  await expect(row.locator(".terminal-panel-list-name")).toHaveText("面板验收终端");
  page.off("request", recordName);
  assert.deepEqual(nameWrites, ["面板验收终端"]);

  step = "cancel-terminal-drag";
  const point = await row.boundingBox();
  assert.ok(point);
  await page.mouse.move(point.x + point.width / 2, point.y + point.height / 2);
  await page.mouse.down();
  await page.mouse.move(point.x + point.width / 2 - 20, point.y + point.height / 2, { steps: 5 });
  await page.keyboard.press("Escape");
  await page.mouse.up();
  await expect(row).toBeVisible();
  await expect(page.locator(".backyard-terminal-editor")).toHaveCount(0);

  step = "drag-panel-terminal-into-editor-group";
  await page.evaluate(() => globalThis.workbench.commands.executeCommand("workbench.action.newGroupRight"));
  const groups = page.locator(".part.editor .editor-group-container");
  await expect(groups).toHaveCount(2);
  const group = groups.last();
  const writes = [];
  const recordWrites = request => {
    const path = new URL(request.url()).pathname;
    if (["POST", "PATCH", "DELETE"].includes(request.method())
      && /^\/api\/v1\/resources\/(terminals(?:\/|$)|term_)/.test(path)
      && path !== `/api/v1/resources/${id}/transport-grant`) {
      writes.push({ method: request.method(), path });
    }
  };
  page.on("request", recordWrites);
  const panelInput = panelFrame.locator(".xterm-helper-textarea");
  await panelInput.pressSequentially(process.platform === "win32"
    ? `node -e "console.log('0'.repeat(180));for(let i=10000;i<=10200;i++)console.log(i)"`
    : "printf '%0180d\\n' 1 2 3; seq 10000 10200", { delay: 12 });
  await panelInput.press("Enter");
  await expect(panelFrame.locator(".xterm-rows")).toContainText("10199");
  const attachedScreen = frame => frame.locator(".xterm-screen").evaluate(node => node.clientWidth);
  const panelScreenWidth = await attachedScreen(panelFrame);
  const beforeDrag = await selectTerminalHistory(panel.locator(".terminal-panel-frame"), panelFrame);
  const grants = [];
  const recordGrants = request => {
    if (request.method() === "POST" && new URL(request.url()).pathname === `/api/v1/resources/${id}/transport-grant`) grants.push(request);
  };
  page.on("request", recordGrants);
  await dragTerminalBetween(row, group);
  await expect(row).toHaveCount(0);
  await expect(panel.locator(".terminal-panel-frame")).toHaveCount(0);
  const editor = group.locator(".backyard-terminal-editor");
  const editorFrame = editor.frameLocator(".terminal-panel-frame");
  let tab = group.getByRole("tab", { name: /面板验收终端/ });
  await expect(tab).toBeVisible();
  await expect(editorFrame.locator("#attach-toggle")).toHaveClass(/is-attached/);
  await expect.poll(() => attachedScreen(editorFrame)).not.toBe(panelScreenWidth);
  await expect.poll(() => terminalReadingState(editorFrame)).toEqual(beforeDrag);
  page.off("request", recordGrants);
  assert.equal(grants.length, 0, "拖入编辑器期间不得重新申请传输授权");
  result.terminal_drag.live_move = { into_editor: beforeDrag };
  const editorInput = editorFrame.locator(".xterm-helper-textarea");
  await tab.click();
  await expect(editorInput).toBeFocused();
  assert.equal(await terminalPid(editorFrame, "EDITOR"), pid);

  step = "editor-terminal-theme";
  const frameUrl = new URL(await editor.locator("iframe").getAttribute("src"), baseUrl);
  assert.equal(frameUrl.searchParams.get("terminalId"), id);
  assert.equal(frameUrl.searchParams.get("target_gateway_id"), gatewayId);
  assert.equal(frameUrl.searchParams.get("workspaceId"), workspaceId);
  result.terminal_drag.scrollbar = {};
  for (const [theme, scheme] of [["Light Modern", "light"], ["Dark Modern", "dark"]]) {
    await chooseColorTheme(theme);
    await expect.poll(() => editorFrame.locator("html").evaluate(node => getComputedStyle(node).colorScheme)).toBe(scheme);
    const slider = await editor.evaluate(node => {
      const sample = node.ownerDocument.createElement("span");
      sample.style.backgroundColor = "var(--vscode-scrollbarSlider-background)";
      node.append(sample);
      const color = getComputedStyle(sample).backgroundColor;
      sample.remove();
      return color;
    });
    assert.notEqual(slider, "rgba(0, 0, 0, 0)");
    await expect(editorFrame.locator(".xterm-scrollbar.xterm-vertical > .xterm-slider")).toHaveCSS("background-color", slider);
    result.terminal_drag.scrollbar[scheme] = slider;
    if (contrastPort) {
      const contrast = await promisify(execFile)("bun", ["run", "check:theme-contrast", "--", page.url(),
        "--cdp", `http://127.0.0.1:${contrastPort}`, "--selector", ".backyard-terminal-editor"], { timeout: 35000 });
      await writeFile(`${artifacts}/terminal-editor-contrast-${scheme}.log`, contrast.stdout + contrast.stderr);
      // 透明 iframe 的最终底色来自 Workbench，保留合成画面以复核扫描告警。
      await editor.screenshot({ path: `${artifacts}/terminal-editor-${scheme}.png` });
    }
  }

  await page.evaluate(() => navigator.clipboard.writeText(""));
  await terminalEditorAction(tab, "复制 URI");
  await expect.poll(() => page.evaluate(() => navigator.clipboard.readText())).toBe(terminalUri);
  step = "editor-terminal-search-theme";
  await terminalEditorAction(tab, "搜索终端内容");
  const search = editorFrame.locator("#terminal-search-input");
  const searchResult = editorFrame.locator("#terminal-search-result");
  await search.fill("1019");
  await expect(searchResult).toHaveText("1/10");
  await search.press("Enter");
  await expect(searchResult).toHaveText("2/10");
  const visibleOutput = await editorFrame.locator(".xterm-rows").textContent();
  const documentStart = await editorFrame.locator("html").evaluate(node => node.ownerDocument.defaultView.performance.timeOrigin);
  await chooseColorTheme("Dark High Contrast");
  const findBorder = await editor.evaluate(node => {
    const sample = node.ownerDocument.createElement("span");
    sample.style.outlineColor = "var(--vscode-terminal-findMatchBorder)";
    node.append(sample);
    const color = getComputedStyle(sample).outlineColor;
    sample.remove();
    return color;
  });
  assert.notEqual(findBorder, "rgba(0, 0, 0, 0)");
  const activeMatch = editorFrame.locator(".xterm-decoration-top-layer.xterm-find-result-decoration").first();
  await expect(activeMatch).toHaveCSS("outline-style", "solid");
  await expect(activeMatch)
    .toHaveCSS("outline-color", findBorder);
  await expect(searchResult).toHaveText("2/10");
  await expect(search).toHaveValue("1019");
  await expect.poll(() => editorFrame.locator(".xterm-rows").textContent()).toBe(visibleOutput);
  assert.equal(await editorFrame.locator("html").evaluate(node => node.ownerDocument.defaultView.performance.timeOrigin), documentStart);
  result.terminal_drag.searchTheme = { activeMatchBorder: findBorder, activeResult: await searchResult.textContent() };
  await chooseColorTheme("Dark Modern");
  await editorFrame.locator("#terminal-search-close").click();

  step = "rename-and-disconnect-terminal-in-editor";
  await terminalEditorAction(tab, "重命名终端");
  const nameInput = page.locator(".quick-input-widget input:visible");
  await nameInput.fill("拖放验收终端");
  const renamed = page.waitForResponse(reply => reply.request().method() === "PATCH"
    && new URL(reply.url()).pathname === `/api/v1/resources/${id}/terminal-appearance`);
  await nameInput.press("Enter");
  assert.equal((await ownedResourceReply(await renamed)).resource_id, id);
  tab = group.getByRole("tab", { name: /拖放验收终端/ });
  await expect(tab).toBeVisible();

  step = "terminal-editor-uri";
  const thread = await createSession("编辑器终端交接目标");
  await tab.click({ button: "right" });
  await chooseNativeMenuItem(page, "复制 URI");
  assert.equal(await page.evaluate(() => navigator.clipboard.readText()), terminalUri);
  await page.evaluate(() => globalThis.workbench.commands.executeCommand("backyard.terminal.copyCurrent"));
  assert.equal(await page.evaluate(() => navigator.clipboard.readText()), terminalUri);

  step = "drag-connected-editor-terminal-back-to-panel";
  await page.setViewportSize({ width: 900, height: 760 });
  const editorScreenWidth = await attachedScreen(editorFrame);
  const beforeReturn = await selectTerminalHistory(editor.locator(".terminal-panel-frame"), editorFrame);
  page.on("request", recordGrants);
  await dragTerminalBetween(tab, panel.locator(".terminal-panel-viewer"));
  await expect(tab).toHaveCount(0);
  await expect(row).toBeFocused();
  await expect(panelFrame.locator("#attach-toggle")).toHaveClass(/is-attached/);
  await expect.poll(() => attachedScreen(panelFrame)).not.toBe(editorScreenWidth);
  await expect.poll(() => terminalReadingState(panelFrame)).toEqual(beforeReturn);
  assert.equal(grants.length, 0, "双向移动保持原终端字节连接");
  page.off("request", recordGrants);
  Object.assign(result.terminal_drag.live_move, { back_to_panel: beforeReturn, new_grant_requests: grants.length });
  assert.equal(await terminalPid(panelFrame, "RETURN"), pid);

  step = "move-disconnected-terminal-by-menu";
  await row.click({ button: "right" });
  await chooseNativeMenuItem(page, "将终端移到编辑器区域");
  tab = page.getByRole("tab", { name: /拖放验收终端/ });
  await expect(tab).toBeVisible();
  const menuFrame = page.locator(".backyard-terminal-editor").frameLocator("iframe");
  await terminalEditorAction(tab, "断开终端连接");
  await expect(menuFrame.locator("#attach-toggle")).toHaveAttribute("aria-label", "连接终端");
  const disconnected = await terminalReadingState(menuFrame);
  step = "disconnected-editor-selector";
  await expect(panel.getByText("可见终端均已在编辑器中打开")).toBeVisible();
  const selector = panelToolbar.locator('[data-scope-command$=".product.terminal"]');
  page.on("request", recordGrants);
  await selector.click();
  await page.getByRole("option", { name: /拖放验收终端.*编辑器/ }).click();
  await expect(tab).toHaveClass(/active/);
  await expect(panel.locator(".terminal-panel-frame")).toHaveCount(0);
  await expect(menuFrame.locator("#attach-toggle")).toHaveAttribute("aria-label", "连接终端");
  assert.equal((await terminalReadingState(menuFrame)).documentStart, disconnected.documentStart);
  page.off("request", recordGrants);
  assert.equal(grants.length, 0);
  await tab.click({ button: "right" });
  await chooseNativeMenuItem(page, "将终端移到底部面板");
  await expect(tab).toHaveCount(0);
  await expect(panelFrame.locator("#attach-toggle")).toHaveAttribute("aria-label", "连接终端");
  assert.equal((await terminalReadingState(panelFrame)).documentStart, disconnected.documentStart);
  await row.click({ button: "right" });
  await expect(selector).toContainText("拖放验收终端");
  const reconnectRequests = [];
  const grantPath = `/api/v1/resources/${id}/transport-grant`;
  const recordReconnect = request => {
    const path = new URL(request.url()).pathname;
    if (path.startsWith("/api/")) reconnectRequests.push({ method: request.method(), path });
  };
  page.on("request", recordReconnect);
  const grantReply = page.waitForResponse(reply => reply.request().method() === "POST"
    && new URL(reply.url()).pathname === grantPath);
  const reconnectStarted = performance.now();
  await chooseNativeMenuItem(page, "连接终端");
  assert.equal(await terminalPid(panelFrame, "RECONNECT"), pid);
  const interactiveMs = performance.now() - reconnectStarted;
  page.off("request", recordReconnect);
  const grant = await grantReply;
  const grantBody = await grant.body();
  const requestId = grant.headers()["x-request-id"];
  assert.ok(grant.ok() && requestId);
  assert.equal(JSON.parse(grantBody).request_id, requestId);
  assert.equal(reconnectRequests.filter(request => request.path === grantPath).length, 1);
  assert.ok(!reconnectRequests.some(request => request.path === "/api/gateway/auth/local-credential"));
  result.terminal_drag.warm_attach = { interactiveMs, requestId, bytes: grantBody.length, requests: reconnectRequests };
  page.off("request", recordWrites);
  assert.deepEqual(writes, [
    { method: "PATCH", path: `/api/v1/resources/${id}/terminal-appearance` },
  ]);
  const after = await api(`/api/v1/resources/${id}?include_output=false`);
  assert.equal(after.resource_id, id);
  assert.equal(after.retention_scope, terminal.retention_scope);
  assert.equal(after.source_thread ?? null, null);
  assert.ok(!("thread_associations" in after));

  step = "switch-away-from-disconnected-terminal";
  await row.click({ button: "right" });
  await chooseNativeMenuItem(page, "断开终端连接");
  await expect(panelFrame.locator("#attach-toggle")).toHaveAttribute("aria-label", "连接终端");
  const beforeOrdinarySwitch = (await terminalReadingState(panelFrame)).documentStart;
  await page.setViewportSize({ width: 1440, height: 1000 });
  await selectSession(thread.session_id);
  await terminalPanel();
  const createdTemporary = page.waitForResponse(reply => reply.request().method() === "POST"
    && new URL(reply.url()).pathname === "/api/v1/resources/terminals");
  await panelToolbar.getByRole("button", { name: "新建交互终端", exact: true })
    .and(panelToolbar.locator("[aria-haspopup]")).click();
  await chooseNativeMenuItem(page, "新建交互终端（随当前线程释放）");
  const temporary = await ownedResourceReply(await createdTemporary);
  assert.equal(temporary.retention_scope, "thread");
  assert.deepEqual(temporary.source_thread, thread);
  const temporaryRow = terminalRow(panel, temporary.resource_id).locator(".terminal-panel-list-item");
  await expect(temporaryRow).toHaveAttribute("aria-pressed", "true");
  await row.click();
  const afterSwitch = new URL(await panel.locator("iframe").getAttribute("src"), baseUrl);
  assert.equal(afterSwitch.searchParams.get("terminalId"), id);
  assert.equal(afterSwitch.searchParams.get("autoAttach"), "0");
  await expect(panelFrame.locator("#attach-toggle")).toHaveAttribute("aria-label", "连接终端");
  assert.notEqual((await terminalReadingState(panelFrame)).documentStart, beforeOrdinarySwitch,
    "普通列表切换释放旧显示，只有移动交接会保留");

  step = "promote-thread-terminal-in-editor";
  await temporaryRow.click();
  await expect(panelFrame.locator("#attach-toggle")).toHaveClass(/is-attached/);
  const temporaryPanelDocument = (await terminalReadingState(panelFrame)).documentStart;
  await temporaryRow.click({ button: "right" });
  await chooseNativeMenuItem(page, "将终端移到编辑器区域");
  const temporaryTab = page.getByRole("tab", { name: temporary.metadata.title, exact: true });
  const temporaryEditor = page.locator(".backyard-terminal-editor");
  const temporaryFrame = temporaryEditor.frameLocator("iframe");
  await expect(temporaryFrame.locator("#attach-toggle")).toHaveClass(/is-attached/);
  const temporaryDocument = (await terminalReadingState(temporaryFrame)).documentStart;
  assert.equal(temporaryDocument, temporaryPanelDocument);
  const temporaryUrl = new URL(await temporaryEditor.locator("iframe").getAttribute("src"), baseUrl);
  assert.ok(!temporaryUrl.searchParams.has("sessionId"));
  assert.ok(!temporaryUrl.searchParams.has("threadId"));
  const promoted = page.waitForResponse(reply => reply.request().method() === "POST"
    && new URL(reply.url()).pathname === `/api/v1/resources/${temporary.resource_id}/promote`);
  await terminalEditorAction(temporaryTab, "保留到工作区");
  const retained = await ownedResourceReply(await promoted);
  assert.equal(retained.retention_scope, "workspace");
  assert.deepEqual(retained.source_thread, thread);
  await expect(temporaryEditor.locator("iframe")).not.toHaveAttribute("src", /threadId=/);
  await expect(temporaryFrame.locator("#attach-toggle")).toHaveClass(/is-attached/);
  const removed = page.waitForResponse(reply => reply.request().method() === "POST"
    && new URL(reply.url()).pathname === `/api/v1/resources/${temporary.resource_id}/delete`);
  await terminalEditorAction(temporaryTab, "删除");
  await page.locator(".monaco-dialog-box").getByRole("button", { name: "删除资源", exact: true }).click();
  assert.equal((await ownedResourceReply(await removed)).status, "deleted");
  await expect(temporaryTab).toHaveCount(0);

  step = "stop-and-delete-terminal-in-editor";
  await page.setViewportSize({ width: 900, height: 760 });
  await row.click({ button: "right" });
  await chooseNativeMenuItem(page, "将终端移到编辑器区域");
  const reopened = page.getByRole("tab", { name: /拖放验收终端/ });
  await expect(reopened).toBeVisible();
  const stopped = page.waitForResponse(reply => reply.request().method() === "POST"
    && new URL(reply.url()).pathname === `/api/v1/resources/${id}/stop`);
  await terminalEditorAction(reopened, "停止");
  assert.notEqual((await ownedResourceReply(await stopped)).status, "running");
  const finalOutput = page.locator(".backyard-terminal-editor .terminal-panel-final-output");
  await expect(finalOutput).toHaveAttribute("aria-busy", "false");
  await expect(finalOutput.locator(".xterm-rows")).toContainText(`BACKYARD_EDITOR_${pid}`);
  await expect(finalOutput.locator(".xterm-viewport")).toHaveCSS("overflow-y", "visible");
  await expect(finalOutput.locator(".xterm-scrollbar.xterm-vertical > .xterm-slider"))
    .toHaveCSS("background-color", result.terminal_drag.scrollbar.dark);
  await expect(finalOutput.locator(".xterm-rows")).toContainText(`BACKYARD_RETURN_${pid}`);
  const { metadata } = await api(`/api/v1/resources/${id}`);
  assert.ok(new Set(metadata.display_dimensions.map(size => size.cols)).size > 1);
  const deleted = page.waitForResponse(reply => reply.request().method() === "POST"
    && new URL(reply.url()).pathname === `/api/v1/resources/${id}/delete`);
  await terminalEditorAction(reopened, "删除");
  await page.locator(".monaco-dialog-box").getByRole("button", { name: "删除资源", exact: true }).click();
  assert.equal((await ownedResourceReply(await deleted)).status, "deleted");
  await expect(reopened).toHaveCount(0);
}
async function attachedBrowser(popup) {
  const frame = popup.frameLocator("iframe.workspace-runtime-preview-frame.browser");
  const overlay = frame.locator("#screen-overlay");
  const initializationFailed = overlay.filter({ hasText: "初始化失败" });
  await frame.locator("#attach-toggle[data-mode=attached]").or(initializationFailed).first().waitFor({ state: "attached" });
  if (await initializationFailed.isVisible()) {
    const failures = result.failed_requests.filter((request) => request.path.startsWith("/api/gateway/attach/")
      && request.error === "net::ERR_NETWORK_CHANGED");
    assert.ok(failures.length > 0, "Browser 初始化失败，未发现模块请求的网络变更证据");
    // 只执行一次产品已有的用户重新加载，保留首次失败和恢复操作证据。
    result.browser_initialization_recovery = { action: "user_reload", failed_requests: failures };
    await initializationFailed.click();
  }
  await expect(frame.locator("#attach-toggle")).toHaveAttribute("data-mode", "attached");
  await expect(overlay).toBeHidden();
  return frame;
}

async function chooseColorTheme(name) {
  const selection = page.evaluate(() => globalThis.workbench.commands.executeCommand("workbench.action.selectTheme"));
  const picker = page.locator(".quick-input-widget");
  await picker.locator("input").fill(name);
  await picker.locator(".quick-input-list .monaco-list-row").filter({ hasText: name }).first().click();
  await selection;
}

async function checkAttachAppearance(frame, attachUrl, control, assertStandaloneReady) {
  const root = frame.locator("html");
  const appearance = () => root.evaluate(node => ({
    scheme: node.style.colorScheme,
    background: node.style.getPropertyValue("--bkyd-reading-background").trim(),
    foreground: node.style.getPropertyValue("--bkyd-reading-foreground").trim(),
  }));
  const samples = [];
  for (const [theme, scheme] of [["Light Modern", "light"], ["Dark Modern", "dark"]]) {
    await chooseColorTheme(theme);
    await expect.poll(async () => (await appearance()).scheme).toBe(scheme);
    samples.push(await appearance());
    await expect(frame.locator(control)).toBeAttached();
  }
  assert.ok(samples.every(sample => sample.background && sample.foreground));
  assert.notEqual(samples[0].background, samples[1].background);
  const previousDocument = await root.evaluate(() => performance.timeOrigin);
  const attached = frame.locator(control);
  const reloadUrl = url => url.href === attachUrl.href;
  let releaseReload;
  const pendingReload = new Promise(resolve => { releaseReload = resolve; });
  const delayReload = async route => { await pendingReload; await route.continue(); };
  await page.route(reloadUrl, delayReload);
  try {
    const navigation = page.waitForRequest(request => request.isNavigationRequest() && reloadUrl(new URL(request.url())));
    await frame.locator(control).evaluate(node => {
      const view = node.ownerDocument.defaultView;
      view.setTimeout(() => view.location.reload(), 0);
    });
    await navigation;
    await chooseColorTheme("Light Modern");
    const reloadStarted = performance.now();
    releaseReload();
    await expect.poll(() => root.evaluate(() => performance.timeOrigin)).not.toBe(previousDocument);
    // 等到新文档完成模块加载和重新附着，再核对该代收到的主题。
    await attached.waitFor({ state: "attached" });
    result.attachReloadMs ??= {};
    result.attachReloadMs[new URL(attachUrl).pathname] = performance.now() - reloadStarted;
  } finally {
    releaseReload();
    await page.unroute(reloadUrl, delayReload);
  }
  await expect.poll(appearance).toEqual(samples[0]);
  const standalone = await context.newPage({ colorScheme: "light" });
  const standaloneUrl = new URL(attachUrl);
  standaloneUrl.searchParams.delete("embedded");
  try {
    await standalone.emulateMedia({ colorScheme: "light" });
    await standalone.goto(standaloneUrl.href);
    await expect(standalone.locator(control)).toBeAttached();
    if (assertStandaloneReady) await assertStandaloneReady(standalone);
    else await expect(standalone.locator(control)).toBeVisible();
    assert.equal(await standalone.locator("html").evaluate(node => node.style.getPropertyValue("--bkyd-reading-background")), "");
    const colors = async scheme => {
      await standalone.emulateMedia({ colorScheme: scheme });
      return standalone.locator("body").evaluate(node => [getComputedStyle(node).backgroundColor, getComputedStyle(node).color]);
    };
    const light = await colors("light"), dark = await colors("dark");
    assert.notDeepEqual(light, dark);
    return { samples, reloadedProjection: await appearance(), standalone: { light, dark } };
  } finally { await standalone.close(); }
}
async function deleteSession(sessionId) {
  const snapshot = await api("/api/v1/session-catalog/snapshot");
  const operationId = `op_${Bun.randomUUIDv7().replaceAll("-", "")}`;
  pendingDeletion = { session_id: sessionId, operation_id: operationId };
  const accepted = await api("/api/v1/session-catalog/operations:enqueue", "POST", {
    intents: [{ client_operation_id: operationId, client_sequence: 1, kind: "delete_session",
      base_catalog_revision: snapshot.catalog_revision, target_node_id: sessionId }],
  }, 202);
  assert.equal(accepted.accepted_count, 1);
  await waitUntil("正式 Session 删除", async () => {
    const operations = await api(`/api/v1/session-catalog/operations?operation_id=${operationId}`);
    const receipt = operations.items.find((item) => item.operation_id === operationId);
    assert.ok(receipt);
    assert.ok(!["rejected", "cancelled", "dependency_failed"].includes(receipt.state), JSON.stringify(receipt));
    assert.notEqual(receipt.settlement, "repair_required", `删除排空需修复: ${receipt.error_detail}`);
    const settled = receipt.state === "committed" && receipt.settlement === "settled";
    if (settled) result.deleted_sessions.push({ session_id: sessionId, operation_id: operationId,
      state: receipt.state, settlement: receipt.settlement });
    return settled;
  });
  pendingDeletion = undefined;
}
async function auditHttpErrors() {
  context.off("response", recordHttpError);
  await Promise.all([...pendingResponses]);
  for (const error of result.http_errors) {
    assert.equal(error.collection_error, undefined, JSON.stringify(error));
    if (!error.body) {
      const abortedAttachAsset = error.method === "GET" && error.status === 404
        && error.path === "/api/gateway/attach/browser/vendor/codicon/codicon.css"
        && error.request_id === null;
      assert.ok(abortedAttachAsset, JSON.stringify(error));
      error.audit = "aborted_attach_asset_request";
      continue;
    }
    const body = JSON.parse(error.body);
    assert.ok(typeof error.request_id === "string" && error.request_id.length > 0, JSON.stringify(error));
    assert.equal(body.request_id, error.request_id, JSON.stringify(error));
    const conflict = phase === "after-unload" && error.method === "POST"
      && error.path === `/api/v1/resources/${result.conflict_concurrent_owner_change?.id}/delete` && error.status === 409;
    if (conflict) {
      assert.match(body.detail, /版本冲突/);
      assert.equal(error.request_workspace_id, workspaceId);
      assert.equal(error.request_gateway_id, gatewayId);
      assert.equal(JSON.parse(error.request_body).expected_revision,
        result.conflict_concurrent_owner_change.before_revision);
      assert.deepEqual(error.active_owner, result.conflict_concurrent_owner_change.thread);
    }
    const deleted = error.method === "GET" && error.status === 404
      && error.deletion_proof?.state === "committed" && error.deletion_proof.settlement === "settled"
      && typeof error.deletion_proof.operation_id === "string" && error.deletion_proof.operation_id.length > 0
      && error.request_workspace_id === workspaceId && error.request_gateway_id === gatewayId
      && (error.path === `/api/v1/sessions/${error.deletion_proof.session_id}`
        || error.path === `/api/v1/session-catalog/breadcrumb/${error.deletion_proof.session_id}`);
    const deleting = error.status === 409 && body.detail?.code === "session_deletion_pending"
      && error.request_workspace_id === workspaceId && error.request_gateway_id === gatewayId
      && result.deleted_sessions.some(receipt => receipt.operation_id === error.deletion_intent?.operation_id
        && receipt.session_id === error.deletion_intent.session_id);
    error.audit = conflict ? "explicit_browser_revision_conflict" : deleted ? "committed_session_deleted"
      : deleting ? "session_deletion_admission_closed" : "unclassified";
  }
  assert.deepEqual(result.http_errors.filter((error) => error.audit === "unclassified"), [],
    "存在未归因的HTTP错误，保留正文与精确请求身份，不按时序豁免");
}
try {
  await page.goto(new URL("/", baseUrl).href, { waitUntil: "domcontentloaded" });
  assert.equal((await api("/api/gateway/health")).gateway_id, gatewayId);
  assert.deepEqual((await api("/api/gateway/workspaces")).active_workspace,
    { gateway_id: gatewayId, workspace_id: workspaceId });
  assert.equal((await api("/api/v1/workspace")).workspace_id, workspaceId);
  if (phase === "clipboard-handoff") {
    await testClipboardHandoff();
  } else if (phase === "resource-menus") {
    await testResourceMenus();
  } else if (phase === "browser-handoff") {
    await testBrowserHandoff();
  } else if (phase === "persistent-profile") {
    await testPersistentProfile();
  } else if (phase === "terminal-drag") {
    step = "new-pty-for-terminal-drag";
    await testTerminalDrag();
  } else if (phase === "shell-retention") {
    step = "keep-shell-terminal-from-transcript";
    const source = await createSession("Shell 终端保留");
    await planChatCalls(source.session_id, source.thread_id, [
      { label: "shell-start", calls: [{ id: "call_keep_shell", name: "exec_command",
        arguments: { cmd: `node -e "console.log('BACKYARD_RETAINED_'+'SHELL');process.stdin.once('data',()=>process.exit(0))"`, yield_time_ms: 250 } }] },
      { label: "shell-ready", text: "终端已就绪。" },
    ]);
    await selectSession(source.session_id);
    const sent = page.waitForResponse(reply => reply.request().method() === "POST"
      && new URL(reply.url()).pathname === `/api/v1/sessions/${source.session_id}/threads/${source.thread_id}/messages`);
    await activeThread.locator("#input").fill("启动一个测试终端。");
    await activeThread.locator("#sendButton").click();
    const accepted = await sent;
    assert.equal(accepted.status(), 200, await accepted.text());
    const { job_id: jobId } = (await accepted.json()).data;
    await expect(activeThread.getByText("终端已就绪。", { exact: true })).toBeVisible({ timeout: 45000 });
    await waitUntil("测试命令所在回合已结束", async () => {
      const job = await api(`/api/v1/jobs/${jobId}`);
      assert.ok(!["failed", "cancelled", "timed_out"].includes(job.status), JSON.stringify(job));
      return ["completed", "succeeded"].includes(job.status);
    });
    // 从已保存的回合打开工具卡，不依赖直播转历史时短暂的 DOM。
    await page.reload({ waitUntil: "domcontentloaded" });
    await selectSession(source.session_id);
    await expect(activeThread.getByText("终端已就绪。", { exact: true })).toBeVisible();
    const terminals = await api(`/api/v1/resources?kind=terminal&session_id=${source.session_id}&thread_id=${source.thread_id}`);
    const [temporary] = terminals.items;
    assert.equal(temporary.retention_scope, "thread");
    assert.equal(temporary.status, "running");
    const filtered = page.waitForResponse(reply => reply.request().method() === "GET"
      && new URL(reply.url()).pathname === "/api/v1/resources"
      && new URL(reply.url()).search === "?kind=terminal&retention_scope=workspace");
    const panel = await terminalPanel();
    assert.deepEqual((await ownedResourceReply(await filtered)).items, []);
    await expect(terminalRow(panel, temporary.resource_id)).toHaveCount(0);
    const more = panelToolbar.locator(".title-actions .codicon-toolbar-more");
    const all = page.waitForResponse(reply => reply.request().method() === "GET"
      && new URL(reply.url()).pathname === "/api/v1/resources" && new URL(reply.url()).search === "?kind=terminal");
    await more.click();
    const includeTemporary = page.locator('[role="menuitemcheckbox"]').filter({ hasText: "显示临时终端" });
    await expect(includeTemporary).toHaveAttribute("aria-checked", "false");
    await includeTemporary.click({ delay: 150 });
    assert.ok((await ownedResourceReply(await all)).items.some(item => item.resource_id === temporary.resource_id));
    await expect(terminalRow(panel, temporary.resource_id)).toBeVisible();
    await more.click();
    await expect(includeTemporary).toHaveAttribute("aria-checked", "true");
    await includeTemporary.click({ delay: 150 });
    await expect(terminalRow(panel, temporary.resource_id)).toHaveCount(0);
    const process = activeThread.locator(".chat-turn-activity > .chat-process-header > .chat-thinking-toggle").last();
    if (await process.getAttribute("aria-expanded") === "false") await process.click();
    await expect(activeThread.locator(".chat-activity-group").first()).toBeVisible();
    for (const group of await activeThread.locator(".chat-activity-group > button").all()) {
      if (await group.getAttribute("aria-expanded") === "false") await group.click();
    }
    const card = activeThread.locator(".chat-tool-row");
    await expect(card).toHaveCount(1);
    await card.click({ button: "right" });
    const promoted = page.waitForResponse(reply => reply.request().method() === "POST"
      && new URL(reply.url()).pathname === `/api/v1/resources/${temporary.resource_id}/promote`);
    const keepTerminal = page.getByRole("menuitem", { name: "保留执行和输出", exact: true });
    await keepTerminal.hover();
    await expect(page.locator(".monaco-hover").getByText("离开当前线程后，正在运行的命令会继续。命令结束后保留结果和输出，不保留交互 Shell。", { exact: true })).toBeVisible();
    await expect(keepTerminal).toBeFocused();
    await page.keyboard.press("Enter");
    const retained = await ownedResourceReply(await promoted);
    assert.equal(retained.resource_id, temporary.resource_id);
    assert.equal(retained.retention_scope, "workspace");
    await expect(terminalRow(panel, temporary.resource_id)).toBeVisible();
    await expect(terminalRow(panel, temporary.resource_id).locator("button.active")).toBeFocused();
    result.shell_terminal_retained = retained.resource_id;
    step = "show-completed-command-output-without-shell";
    const frame = panel.frameLocator(".terminal-panel-frame");
    await expect(frame.locator("#attach-toggle.is-attached")).toBeAttached();
    await expect(frame.locator(".xterm-rows")).toContainText("BACKYARD_RETAINED_SHELL");
    await frame.locator(".xterm-helper-textarea").press("Enter");
    // 底部面板等待 owner 核实 PTY 退出，不以子命令的退出码提前切走。
    await expect(terminalRow(panel, retained.resource_id)).toContainText("命令已结束", { timeout: 20000 });
    await expect(panel.locator(".terminal-panel-frame")).toHaveCount(0);
    const output = panel.getByRole("region", { name: "终端历史输出（只读）", exact: true });
    await expect(output).toHaveAttribute("aria-busy", "false");
    await expect(output.locator(".xterm-rows")).toContainText("BACKYARD_RETAINED_SHELL");
    result.completed_command_output = true;
  } else if (phase === "before-unload") {
    const source = await createSession("持久资源真实卸载验收");
    await planChatCalls(source.session_id, source.thread_id, [{ label: "resource-ready", text: "就绪" }]);
    await selectSession(source.session_id);
    const sentPromise = page.waitForResponse((reply) => reply.request().method() === "POST"
      && new URL(reply.url()).pathname === `/api/v1/sessions/${source.session_id}/threads/${source.thread_id}/messages`);
    await activeThread.locator("#input").fill("只回复“就绪”，不要调用工具。");
    await activeThread.locator("#sendButton").click();
    const sent = await sentPromise;
    assert.equal(sent.status(), 200, await sent.text());
    const jobId = (await sent.json()).data.job_id;
    await waitUntil("真实模型 Job 完成并使 Thread 驻留", async () => {
      const job = await api(`/api/v1/jobs/${jobId}`);
      assert.ok(!["failed", "cancelled", "timed_out"].includes(job.status), JSON.stringify(job));
      return ["completed", "succeeded"].includes(job.status);
    }, 120000);
    result.real_model_job_completed = true;
    result.source = source;
    result.job_id = jobId;
    const initialList = page.waitForResponse(reply => reply.request().method() === "GET"
      && new URL(reply.url()).pathname === "/api/v1/resources"
      && new URL(reply.url()).searchParams.get("kind") === "terminal");
    const panel = await terminalPanel();
    assert.deepEqual((await ownedResourceReply(await initialList)).items, []);
    // 资源回执先于原生 ViewTitle 的菜单重建到达。确认可刷新后再打开分体按钮。
    await panelToolbar.locator(".title-actions .codicon-toolbar-more").click();
    await expect(page.getByRole("menuitem", { name: "刷新终端列表", exact: true })).toBeEnabled();
    await page.keyboard.press("Escape");
    await panelToolbar.getByRole("button", { name: "新建交互终端", exact: true })
      .and(panelToolbar.locator("[aria-haspopup]")).press("Enter");
    const createThread = page.getByRole("menuitem", { name: "新建交互终端（随当前线程释放）", exact: true });
    await createThread.hover();
    await expect(createThread).toBeFocused();
    const [terminalReply] = await Promise.all([
      page.waitForResponse(reply => reply.request().method() === "POST"
        && new URL(reply.url()).pathname === "/api/v1/resources/terminals"),
      page.keyboard.press("Enter"),
    ]);
    const terminal = await ownedResourceReply(terminalReply);
    assert.deepEqual(terminal.source_thread, source);
    assert.equal(terminal.retention_scope, "thread");
    result.terminal_id = terminal.resource_id;
    await terminalInput("BEFORE");
    assert.equal((await command(panel, "保留到工作区", "promote", terminal.resource_id, {
      menuTrigger: terminalMenu(panel, terminal.resource_id),
    })).retention_scope, "workspace");
    const toggle = activeThread.getByRole("button", { name: "切换会话资源", exact: true });
    if (await toggle.getAttribute("aria-expanded") !== "true") await toggle.click();
    await activeThread.getByRole("tab", { name: "运行与连接", exact: true }).click();
    const connections = activeThread.locator(".resource-panel");
    await connections.getByRole("button", { name: "新建连接", exact: true }).click();
    const createdPromise = page.waitForResponse((reply) => reply.request().method() === "POST"
      && new URL(reply.url()).pathname === "/api/v1/resources/browsers");
    await chooseNativeMenuItem(page, /新建浏览器/);
    const created = await createdPromise;
    assert.equal(created.status(), 200, await created.text());
    const resource = (await created.json()).data;
    assert.deepEqual(resource.source_thread, source);
    result.browser_id = resource.resource_id;
    const frame = await attachedBrowser(activeThread);
    const targetUrl = `${baseUrl}/api/gateway/health`;
    const browserOperationRevision = await frame.locator("html").getAttribute("data-browser-operation-revision");
    await frame.locator("#address-input").fill(targetUrl);
    await frame.locator("#address-input").press("Enter");
    await waitUntil("真实 Browser 导航 operationAck", async () => {
      const revision = await frame.locator("html").getAttribute("data-browser-operation-revision");
      return revision !== null && revision !== browserOperationRevision;
    });
    await waitUntil("真实 Browser 导航", async () => (await api(`/api/v1/resources/${resource.resource_id}`)).metadata.url === targetUrl);
    await frame.getByLabel("切换会话资源", { exact: true }).click();
    await frame.getByRole("button", { name: "运行与连接", exact: true }).click();
    const promoted = await command(await browserRow(activeThread, resource.resource_id), "保留到工作区", "promote", resource.resource_id);
    assert.equal(promoted.resource_id, resource.resource_id);
    assert.equal(promoted.retention_scope, "workspace");
    result.kinds = ["terminal", "browser"];
  } else if (phase === "after-unload") {
    step = "restore-retained-resources";
    const previous = JSON.parse(await readFile(`${artifacts}/before-unload.json`, "utf8"));
    assert.equal(previous.passed, true);
    Object.assign(result, { source: previous.source, terminal_id: previous.terminal_id,
      browser_id: previous.browser_id, real_model_job_completed: previous.real_model_job_completed,
      kinds: previous.kinds });
    for (const resourceId of [result.terminal_id, result.browser_id]) {
      const resource = await api(`/api/v1/resources/${resourceId}`);
      assert.equal(resource.resource_id, resourceId);
      assert.equal(resource.retention_scope, "workspace");
      assert.equal(resource.status, "running");
      assert.ok(!("thread_associations" in resource));
      assert.deepEqual(resource.source_thread, result.source);
    }
    result.unload_source_preserved = true;
    const other = await createSession("持久资源另一 Thread");
    await selectSession(other.session_id);
    const panel = await terminalPanel();
    await terminalRow(panel, result.terminal_id).locator(".terminal-panel-list-item").click();
    await terminalInput("AFTER");
    step = "resolve-source-thread";
    await terminalMenu(panel, result.terminal_id).click();
    await chooseNativeMenuItem(page, "查看来源会话");
    const sourceTab = page.locator(`.tabs-container .tab[data-resource-name="${result.source.thread_id}"]`);
    await expect(sourceTab).toHaveClass(/active/);
    await expect(sourceTab).toContainText((await api(`/api/v1/sessions/${result.source.session_id}`)).title);
    await selectSession(other.session_id);
    const popup = await openBrowser(result.browser_id);
    const peer = await browser.newContext();
    try {
      const peerPage = await peer.newPage();
      await peerPage.goto(new URL("/", baseUrl).href, { waitUntil: "domcontentloaded" });
      const beforeConflict = await api("/api/v1/resources/browsers", "POST", {
        ...other, retention_scope: "thread", url: "about:blank", title: "并发保留",
      }, 200, peerPage);
      const id = beforeConflict.resource_id;
      const row = await browserRow(popup, id);
      const refreshPromise = page.waitForResponse(reply => new URL(reply.url()).pathname === "/api/v1/resources"
        && new URL(reply.url()).searchParams.get("kind") === "browser" && reply.status() === 200);
      await command(row, "删除", "delete", id, {
        expectedStatus: 409, expectedRevision: beforeConflict.owner_revision, beforeConfirm: async () => {
          const changed = await api(`/api/v1/resources/${id}/promote`, "POST", {
            expected_revision: beforeConflict.owner_revision,
          }, 200, peerPage);
          assert.equal(changed.retention_scope, "workspace");
          assert.ok(changed.owner_revision > beforeConflict.owner_revision);
          result.conflict_concurrent_owner_change = {
            id, before_revision: beforeConflict.owner_revision, after_revision: changed.owner_revision, thread: other,
          };
        },
      });
      await refreshPromise;
      await expect(page.getByText(/外部资源 版本冲突/).first()).toBeVisible();
      const saved = await api(`/api/v1/resources/${id}`);
      assert.equal(saved.status, "running");
      assert.equal(saved.retention_scope, "workspace");
      await api(`/api/v1/resources/${id}/delete`, "POST", { expected_revision: saved.owner_revision }, 200, peerPage);
      result.conflict_shown_and_owner_refetched = true;
    } finally { await peer.close(); }
    result.other_thread_direct_access = true;
    step = "delete-source-session";
    await deleteSession(result.source.session_id);
    await selectSession(other.session_id);
    await terminalPanel();
    await terminalInput("SESSION_DELETED");
    const retained = await openBrowser(result.browser_id);
    const frame = await attachedBrowser(retained);
    step = "deleted-source-no-editor";
    const originalTabCount = await page.locator(".tabs-container .tab").count();
    const retainedRow = await browserRow(retained, result.browser_id);
    await retainedRow.locator(".resource-tree-main").click({ button: "right" });
    await chooseNativeMenuItem(page, "查看来源会话");
    await expect(page.getByText("来源会话或线程已不可用。", { exact: true }).first()).toBeVisible();
    await expect(page.locator(".tabs-container .tab")).toHaveCount(originalTabCount);
    await expect(sourceTab).toHaveCount(0);
    for (const resourceId of [result.terminal_id, result.browser_id]) {
      assert.equal((await api(`/api/v1/resources/${resourceId}`)).status, "running");
    }
    result.session_deleted_resources_accessible = true;
    step = "open-retained-browser-editor";
    await frame.getByLabel("浏览器操作", { exact: true }).click();
    await frame.getByRole("button", { name: "在编辑器中打开" }).click();
    const browserIframe = page.locator(`iframe.workspace-runtime-preview-frame.browser[src*="browserId=${result.browser_id}"]:visible`);
    await expect(retained.locator("iframe.workspace-runtime-preview-frame.browser")).toHaveCount(0);
    await expect(browserIframe).toHaveCount(1);
    await expect(browserIframe.contentFrame().locator("#attach-toggle")).toHaveAttribute("data-mode", "attached");
    assert.deepEqual((await api(`/api/v1/resources/${result.browser_id}`)).source_thread, result.source);
    result.retained_browser_editor = true;
    step = "move-and-restore-browser-editor";
    const groups = page.locator(".editor-group-container");
    const browserTab = page.locator(`.tabs-container .tab[data-resource-name="${result.browser_id}"]`);
    await expect(browserTab).toHaveCount(1);
    const originalBrowserUrl = await browserIframe.getAttribute("src");
    await page.evaluate(() => globalThis.workbench.commands.executeCommand("workbench.action.newGroupRight"));
    await expect(groups).toHaveCount(2);
    const destination = groups.nth(1);
    const bounds = await destination.boundingBox();
    assert.ok(bounds, "目标编辑器组必须可见");
    const drop = { x: bounds.x + bounds.width / 2, y: bounds.y + bounds.height / 2 };
    await browserTab.hover();
    await page.mouse.down();
    try {
      // 首次进入编辑器组只创建原生拖放层；移动到已显示的拖放层后再放下。
      await page.mouse.move(drop.x, drop.y, { steps: 12 });
      await expect(destination.locator("#monaco-workbench-editor-drop-overlay")).toBeAttached();
      await page.mouse.move(drop.x + 1, drop.y + 1);
    } finally {
      await page.mouse.up();
    }
    await expect(destination.locator(browserTab)).toHaveCount(1);
    await expect(browserTab).toHaveCount(1);
    await expect(browserIframe.contentFrame().locator("#screen-overlay")).toBeHidden();
    await page.evaluate(() => globalThis.backyardWorkbenchLifecycle.prepareToClose());
    await page.reload({ waitUntil: "domcontentloaded" });
    await expect(groups).toHaveCount(2);
    await expect(groups.nth(1).locator(browserTab)).toHaveCount(1);
    await expect(browserIframe).toHaveAttribute("src", originalBrowserUrl);
    await expect(browserIframe.contentFrame().locator("#attach-toggle")).toHaveAttribute("data-mode", "attached");
    await expect(browserIframe.contentFrame().locator("#screen-overlay")).toBeHidden();
    assert.deepEqual((await api(`/api/v1/resources/${result.browser_id}`)).source_thread, result.source);
    result.restored_browser_editor = { movedToGroup: 2, resource_id: result.browser_id };
    step = "stop-retained-resources";
    await expect(browserIframe.contentFrame().locator("#close-browser")).toHaveCount(0);
    await command(await browserRow(await browserPanel(), result.browser_id), "停止浏览器", "stop", result.browser_id);
    await waitUntil("真实 Browser 停止", async () => (await api(`/api/v1/resources/${result.browser_id}`)).status === "closed");
    const stoppedTerminals = await terminalPanel();
    await command(stoppedTerminals, "停止", "stop", result.terminal_id, {
      menuTrigger: terminalMenu(stoppedTerminals, result.terminal_id),
    });
    step = "delete-retained-resources";
    for (const resourceId of [result.terminal_id, result.browser_id]) {
      const resource = await api(`/api/v1/resources/${resourceId}`);
      await api(`/api/v1/resources/${resourceId}/delete`, "POST", { expected_revision: resource.owner_revision });
    }
    step = "restore-deleted-browser-without-replacement";
    await page.evaluate(() => globalThis.backyardWorkbenchLifecycle.prepareToClose());
    await page.reload({ waitUntil: "domcontentloaded" });
    await browserTab.click();
    await expect(groups.nth(1).getByRole("alert")).toContainText("来源浏览器已删除或不再可用");
    await expect(browserIframe).toHaveCount(0);
    assert.deepEqual((await api("/api/v1/resources?kind=browser")).items, []);
    result.no_browser_replacement = true;
    step = "delete-other-session";
    // 这是装具清理，不测试删除仍在观察团队状态的 Thread；先关闭其原生编辑器。
    const otherTab = page.locator(`.tabs-container .tab[data-resource-name="${other.thread_id}"]`);
    await otherTab.click();
    await page.evaluate(() => globalThis.workbench.commands.executeCommand("workbench.action.closeActiveEditor"));
    await expect(otherTab).toHaveCount(0);
    await deleteSession(other.session_id);
  } else {
    const other = await createSession("工作区浏览器创建和删除");
    await selectSession(other.session_id);
    if (phase === "management-open") {
      step = "open-terminal-management";
      const listReply = page.waitForResponse(reply => reply.request().method() === "GET"
        && new URL(reply.url()).pathname === "/api/v1/resources"
        && new URL(reply.url()).searchParams.get("kind") === "terminal");
      const terminals = await terminalPanel();
      assert.deepEqual((await ownedResourceReply(await listReply)).items, []);
      const panelWorkspaceId = required("BACKYARD_BROWSER_PANEL_WORKSPACE_ID");
      const panelRoot = page.locator('.native-workspace-panel[data-panel-kind="terminal"]');
      await panelToolbar.locator('[data-scope-command="backyard.panel.selectWorkspace"]').click();
      await page.getByRole("option", { name: "终端面板工作区", exact: true }).click();
      await expect(panelRoot).toHaveAttribute("data-workspace-id", panelWorkspaceId);
      const terminalCreated = reply => reply.request().method() === "POST"
        && new URL(reply.url()).pathname === "/api/v1/resources/terminals";
      const [panelReply] = await Promise.all([
        page.waitForResponse(terminalCreated),
        toolbarAction("新建交互终端").click(),
      ]);
      const panelTerminal = await ownedResourceReply(panelReply, panelWorkspaceId);
      assert.equal(panelTerminal.source_thread ?? null, null);
      await expect(panelRoot).toHaveAttribute("data-workspace-id", panelWorkspaceId);

      step = "top-terminal-menu-active-workspace";
      const menu = page.locator(".part.titlebar").getByRole("menubar").getByRole("menuitem", { name: "终端", exact: true });
      const newTerminal = page.getByRole("menuitem", { name: "新建终端", exact: true });
      for (const theme of ["Light Modern", "Dark Modern"]) {
        await chooseColorTheme(theme);
        await menu.click({ delay: 150 });
        await expect(newTerminal).toBeVisible();
        await page.locator(".menubar-menu-items-holder").filter({ has: newTerminal }).first().screenshot({
          path: `${artifacts}/terminal-menu-${theme.startsWith("Light") ? "light" : "dark"}.png`,
        });
        if (contrastPort) {
          const contrast = await promisify(execFile)("bun", ["run", "check:theme-contrast", "--", page.url(),
            "--cdp", `http://127.0.0.1:${contrastPort}`, "--selector", ".menubar-menu-items-holder"], { timeout: 35000 });
          await writeFile(`${artifacts}/terminal-menu-contrast-${theme.startsWith("Light") ? "light" : "dark"}.log`, contrast.stdout + contrast.stderr);
        }
        if (theme.startsWith("Light")) await page.keyboard.press("Escape");
      }
      const [createdReply] = await Promise.all([
        page.waitForResponse(terminalCreated), newTerminal.click({ delay: 150 }),
      ]);
      const terminal = await ownedResourceReply(createdReply);
      await expect(panelRoot).toHaveAttribute("data-workspace-id", workspaceId);
      assert.equal(terminal.source_thread ?? null, null);
      assert.ok(!("thread_associations" in terminal));
      assert.equal(terminal.retention_scope, "workspace");
      await terminals.locator(".terminal-panel-list button.active").waitFor({ state: "visible" });
      const terminalList = await api("/api/v1/resources?kind=terminal");
      assert.deepEqual(terminalList.items.map(item => item.resource_id), [terminal.resource_id]);
      assert.equal(terminalList.items[0].metadata.display_buffer, undefined);
      await terminalInput("MANAGEMENT");
      const terminalUrl = new URL(await terminals.locator(".terminal-panel-frame").getAttribute("src"), baseUrl);
      assert.equal(terminalUrl.searchParams.get("workspaceId"), workspaceId);
      assert.equal(terminalUrl.searchParams.get("target_gateway_id"), gatewayId);
      assert.equal(terminalUrl.searchParams.get("terminalId"), terminal.resource_id);
      assert.equal(terminalUrl.searchParams.get("sessionId"), null);
      assert.equal(terminalUrl.searchParams.get("threadId"), null);
      step = "terminal-appearance-in-attach";
      result.terminalAppearance = await checkAttachAppearance(terminals.frameLocator(".terminal-panel-frame"),
        terminalUrl, "#attach-toggle.is-attached");
      await terminalInput("AFTER_THEME_RELOAD", "\\033[38;5;4;48;2;151;151;151m");
      step = "read-selected-terminal-output";
      const outputReply = page.waitForResponse(reply => reply.request().method() === "GET"
        && new URL(reply.url()).pathname === `/api/v1/resources/${terminal.resource_id}`);
      const stopped = await command(terminals, "停止", "stop", terminal.resource_id, {
        menuTrigger: terminalMenu(terminals, terminal.resource_id),
      });
      assert.equal(stopped.status, "terminated");
      const detail = await ownedResourceReply(await outputReply);
      assert.equal(detail.resource_id, terminal.resource_id);
      assert.ok(detail.metadata.display_buffer.includes("PERSIST_READY_MANAGEMENT"));
      const stoppedOutput = terminals.locator(".terminal-panel-final-output");
      await expect(stoppedOutput).toHaveAttribute("aria-busy", "false");
      const rows = stoppedOutput.locator(".xterm-rows");
      await expect(rows).toContainText("PERSIST_READY_AFTER_THEME_RELOAD");
      assert.ok(detail.metadata.display_buffer.includes("\x1b[38;5;4;48;2;151;151;151mPERSIST_READY_AFTER_THEME_RELOAD"));
      const outputMarker = rows.getByText("PERSIST_READY_AFTER_THEME_RELOAD", { exact: true });
      await expect(outputMarker).toHaveCSS("background-color", "rgba(0, 0, 0, 0)");
      result.stoppedOutput = { visibleMarker: "PERSIST_READY_AFTER_THEME_RELOAD", earlierMarkerInDetail: true };

      step = "delete-running-terminal-from-list";
      const disposable = await api("/api/v1/resources/terminals", "POST", { retention_scope: "workspace" });
      assert.equal(disposable.status, "running");
      const disposableRow = terminalRow(terminals, disposable.resource_id);
      await disposableRow.hover();
      const writes = [];
      const recordWrite = request => {
        const path = new URL(request.url()).pathname;
        if (request.method() === "POST" && path.startsWith(`/api/v1/resources/${disposable.resource_id}/`)) writes.push(path);
      };
      page.on("request", recordWrite);
      const deleted = await command(terminals, "删除", "delete", disposable.resource_id, {
        menuTrigger: terminalMenu(terminals, disposable.resource_id), expectedRevision: disposable.owner_revision,
      });
      assert.equal(deleted.status, "deleted");
      await expect(disposableRow).toHaveCount(0);
      await expect(stoppedOutput).toBeVisible();
      page.off("request", recordWrite);
      assert.deepEqual(writes, [`/api/v1/resources/${disposable.resource_id}/delete`]);
      result.runningTerminalDeleted = true;
      result.terminal_management = { resource_id: terminal.resource_id, source_thread: null,
        list_ids: terminalList.items.map(item => item.resource_id), list_omits_output: true,
        real_pty_marker: "PERSIST_READY_MANAGEMENT", selected_output_visible: true, attach_url: terminalUrl.href };
    }
    step = "open-browser-management";
    const browserListReply = phase === "management-open" ? page.waitForResponse(reply => reply.request().method() === "GET"
      && new URL(reply.url()).pathname === "/api/v1/resources"
      && new URL(reply.url()).searchParams.get("kind") === "browser") : null;
    const workspaceBrowsers = await browserPanel();
    if (browserListReply) assert.deepEqual((await ownedResourceReply(await browserListReply)).items, []);
    const [workspaceCreated] = await Promise.all([
      page.waitForResponse(reply => reply.request().method() === "POST"
        && new URL(reply.url()).pathname === "/api/v1/resources/browsers"),
      toolbarAction("新建浏览器").click(),
    ]);
    const request = workspaceCreated.request().postDataJSON();
    assert.ok(!("session_id" in request) && !("thread_id" in request));
    const createdBrowser = await ownedResourceReply(workspaceCreated);
    assert.equal(createdBrowser.retention_scope, "workspace");
    assert.equal(createdBrowser.source_thread ?? null, null);
    assert.ok(!("thread_associations" in createdBrowser));
    const attached = await attachedBrowser(workspaceBrowsers);
    await context.grantPermissions(["clipboard-read", "clipboard-write"], { origin: new URL(page.url()).origin });
    const instanceUri = `backyard://${gatewayId}/workspace/${workspaceId}/resources/browser/${createdBrowser.resource_id}`;
    const copyAddress = async (selector, expected, fromMenu = true) => {
      await page.evaluate(() => navigator.clipboard.writeText(""));
      if (fromMenu) await attached.locator("#browser-tools > summary").click();
      await attached.locator(selector).click();
      await expect.poll(() => page.evaluate(() => navigator.clipboard.readText())).toBe(expected);
    };
    const tabId = await attached.locator("html").getAttribute("data-active-page-id");
    assert.match(tabId, /^page_[a-f0-9]{32}$/);
    const detail = await api(`/api/v1/resources/${createdBrowser.resource_id}`);
    assert.equal(detail.metadata.active_page_id, tabId);
    await copyAddress("#copy-tab-uri", `${instanceUri}/tabs/${tabId}`, false);
    await copyAddress("#copy-browser-uri", instanceUri);
    await expect(attached.locator("#copy-current-url")).toBeDisabled();
    await expect(attached.locator("#close-browser, #delete-browser")).toHaveCount(0);
    const navigatedUrl = `${baseUrl}/api/gateway/health`;
    await attached.locator("#address-input").fill(navigatedUrl);
    await attached.locator("#address-input").press("Enter");
    await expect(attached.locator("#copy-current-url")).toBeEnabled();
    await copyAddress("#copy-current-url", navigatedUrl);
    await copyAddress("#copy-current-tab-uri", `${instanceUri}/tabs/${tabId}`);
    result.browser_clipboard = { instanceUri, tabId, navigatedUrl };
    if (phase === "management-open") {
      const browserUrl = new URL(await workspaceBrowsers.locator("iframe.workspace-runtime-preview-frame.browser").getAttribute("src"), baseUrl);
      assert.equal(browserUrl.searchParams.get("workspaceId"), workspaceId);
      assert.equal(browserUrl.searchParams.get("target_gateway_id"), gatewayId);
      assert.equal(browserUrl.searchParams.get("browserId"), createdBrowser.resource_id);
      const browserList = await api("/api/v1/resources?kind=browser");
      assert.deepEqual(browserList.items.map(item => item.resource_id), [createdBrowser.resource_id]);
      step = "browser-appearance-in-attach";
      const browserFrame = workspaceBrowsers.frameLocator("iframe.workspace-runtime-preview-frame.browser");
      const address = await browserFrame.locator("#address-input").inputValue();
      result.browserAppearance = await checkAttachAppearance(browserFrame, browserUrl, "#attach-toggle.is-attached",
        async standalone => expect(standalone.locator("#screen-overlay")).toBeHidden());
      assert.equal(await browserFrame.locator("#address-input").inputValue(), address);
      result.browser_management = { resource_id: createdBrowser.resource_id, source_thread: null,
        list_ids: browserList.items.map(item => item.resource_id), attached: true, attach_url: browserUrl.href };

      step = "browser-create-preserves-selection";
      const preview = workspaceBrowsers.locator("iframe.workspace-runtime-preview-frame.browser");
      await workspaceBrowsers.locator(".workspace-runtime-preview-close").click();
      await expect(preview).toHaveCount(0);
      const createPath = "**/api/v1/resources/browsers";
      const unblock = Promise.withResolvers();
      await page.route(createPath, async route => {
        await unblock.promise;
        await route.continue();
      }, { times: 1 });
      const creating = page.waitForResponse(reply => reply.request().method() === "POST"
        && new URL(reply.url()).pathname === "/api/v1/resources/browsers");
      try {
        await toolbarAction("新建浏览器").click();
        await expect(toolbarAction("新建浏览器")).toBeDisabled();
        const existing = await browserRow(workspaceBrowsers, createdBrowser.resource_id);
        await existing.locator(".resource-tree-main").click();
        await expect(preview).toHaveAttribute("src", new RegExp(`browserId=${createdBrowser.resource_id}`));
      } finally { unblock.resolve(); }
      const additional = await ownedResourceReply(await creating);
      const additionalRow = await browserRow(workspaceBrowsers, additional.resource_id);
      await expect(additionalRow).not.toHaveClass(/is-selected/);
      await expect(preview).toHaveAttribute("src", new RegExp(`browserId=${createdBrowser.resource_id}`));
      await api(`/api/v1/resources/${additional.resource_id}/delete`, "POST", { expected_revision: additional.owner_revision });
      await expect(additionalRow).toHaveCount(0);
      result.concurrentBrowserCreatePreservedSelection = true;
    }
    const browserItem = await browserRow(workspaceBrowsers, createdBrowser.resource_id);
    const removeCount = [];
    page.on("request", request => {
      if (request.method() === "POST" && new URL(request.url()).pathname === `/api/v1/resources/${createdBrowser.resource_id}/delete`) {
        removeCount.push(request.postDataJSON());
      }
    });
    await browserItem.locator(".resource-tree-main").click({ button: "right" });
    await chooseNativeMenuItem(page, "删除");
    await page.locator(".monaco-dialog-box").getByRole("button", { name: "取消", exact: true }).click();
    assert.equal(removeCount.length, 0);
    const removedBrowser = await command(browserItem, "删除", "delete", createdBrowser.resource_id,
      { expectedRevision: createdBrowser.owner_revision });
    assert.deepEqual(removeCount, [{ expected_revision: createdBrowser.owner_revision }]);
    assert.equal(removedBrowser.status, "deleted");
    await expect(workspaceBrowsers.locator(".workspace-runtime-preview-frame")).toHaveCount(0);
    await expect(workspaceBrowsers.getByRole("alert")).toHaveCount(0);
    result.workspace_browser_created_and_deleted = true;
    await page.reload({ waitUntil: "domcontentloaded" });
    await page.getByTestId("workspace-navigation-root-drop-target").waitFor({ state: "visible" });
    if (phase === "workspace-browser") {
      await selectSession(other.session_id);
      await page.evaluate(() => globalThis.workbench.commands.executeCommand("workbench.action.closeActiveEditor"));
      await expect(activeThread).toHaveCount(0);
      await deleteSession(other.session_id);
    }
  }
  assert.deepEqual(result.page_errors, []);
  await auditHttpErrors();
  result.passed = true;
} catch (error) {
  result.passed = false;
  result.error = error.stack || String(error);
  result.pages = await Promise.all(context.pages().map(async (opened, index) => {
    const frames = await Promise.all(opened.frames().map(async (frame) => ({
      path: new URL(frame.url()).pathname,
      attachment: await frame.locator("#attach-toggle").evaluateAll((nodes) => nodes.map((node) => ({
        className: node.className, label: node.getAttribute("aria-label"),
        status: document.querySelector("#status-line")?.getAttribute("aria-label")
          || document.querySelector("#status-line")?.textContent,
      }))),
      notices: await frame.locator(".resource-panel .feedback-announcement, #status-line").allTextContents(),
    })));
    await opened.screenshot({ path: `${artifacts}/${phase}-failure-${index}.png`, fullPage: true });
    return { path: new URL(opened.url()).pathname, frames };
  }));
  process.exitCode = 1;
} finally {
  context.off("response", recordHttpError);
  await Promise.all([...pendingResponses]);
  result.finished_at = new Date().toISOString();
  await writeFile(`${artifacts}/${phase}.json`, JSON.stringify(result, null, 2) + "\n");
  await browser.close();
}
