import assert from "node:assert/strict";
import { mkdir, writeFile } from "node:fs/promises";
import path from "node:path";
import { chromium } from "playwright";
import { expect } from "playwright/test";

const fixture = JSON.parse(process.env.BACKYARD_BROWSER_FIXTURE);
const artifacts = process.env.BACKYARD_BROWSER_ARTIFACTS;
assert(artifacts, "需要显式浏览器产物目录");
await mkdir(artifacts, { recursive: true });
let browser;
let context;
let page;
try {
  browser = await chromium.launch({ executablePath: process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH, headless: true });
  context = await browser.newContext({ viewport: { width: 1600, height: 1050 } });
  page = await context.newPage();
  let holdSelection = false;
  const selectionFrames = [];
  await page.routeWebSocket("**/api/gateway/realtime*", socket => {
    const server = socket.connectToServer();
    socket.onMessage(message => server.send(message));
    server.onMessage(message => {
      if (holdSelection && JSON.parse(message.toString()).event === "thread_selection") {
        selectionFrames.push(() => socket.send(message));
      } else socket.send(message);
    });
  });
  const errors = [];
  const approvalReads = [];
  page.on("request", (request) => {
    if (new URL(request.url()).pathname === "/api/v1/jobs/tool-approvals") approvalReads.push(request.url());
  });
  page.on("pageerror", (error) => errors.push(String(error)));
  const target = new URL(fixture.baseUrl);
  await page.goto(target.href, { waitUntil: "domcontentloaded" });
  await expect(page.getByTestId("workspace-navigation-root-drop-target")).toBeVisible({ timeout: 30_000 });
  const session = page.locator(`button[data-session-id="${fixture.sessionId}"]`);
  await expect(session).toHaveAccessibleName(`查看会话 ${fixture.sessionTitle}`);
  await session.dblclick();
  const thread = page.locator(`section.backyard-thread[data-session-id="${fixture.sessionId}"][data-thread-id="${fixture.threadId}"]`);
  await expect(thread).toBeVisible();
  const initialization = await page.evaluate(async (workspaceId) => {
    const tokenResponse = await fetch("/api/gateway/auth/local-credential");
    if (!tokenResponse.ok) throw new Error("读取本机凭证失败");
    const token = (await tokenResponse.json()).data.token;
    const results = [];
    let owner;
    let gatewayId;
    for (const url of ["/api/gateway/health", "/api/gateway/workspaces", "/api/v1/workspace"]) {
      const headers = { "X-Local-Token": token };
      if (url === "/api/v1/workspace") {
        if (!owner) throw new Error("缺少已注册的目标工作区");
        headers["X-Backyard-Target-Gateway-Id"] = owner.gateway_id;
        headers["X-Backyard-Workspace-Id"] = owner.workspace_id;
      }
      const response = await fetch(url, { headers });
      const body = await response.json();
      if (url === "/api/gateway/health") gatewayId = body.data.gateway_id;
      if (url === "/api/gateway/workspaces") {
        const candidates = body.data.items.filter(item => item.gateway_id === gatewayId && item.workspace_id === workspaceId);
        if (candidates.length !== 1) throw new Error("Gateway／UUID 目标必须唯一登记");
        [owner] = candidates;
      }
      results.push({ url, status: response.status, requestId: response.headers.get("x-request-id"), body });
    }
    return { results, owner };
  }, fixture.workspaceId);
  for (const result of initialization.results) {
    assert.equal(result.status, 200, result.url);
    assert(result.requestId);
    assert.equal(result.requestId, result.body.request_id);
  }
  // 覆盖旧轮询周期：没有等待确认事件时，真实入口不能发出审批查询。
  await page.waitForTimeout(1700);
  assert.equal(approvalReads.length, 0, "普通会话不应轮询工具审批");
  await thread.getByTestId("composer-input").fill("发现并发出两个 probe，等待我逐一审批。");
  const accepted = page.waitForResponse((response) => new URL(response.url()).pathname.endsWith("/messages") && response.request().method() === "POST");
  await thread.getByTestId("composer-send").click();
  const acceptance = await accepted;
  assert.equal(acceptance.status(), 200);
  assert.equal(new URL(acceptance.url()).pathname, `/api/v1/sessions/${fixture.sessionId}/threads/${fixture.threadId}/messages`);
  const messageHeaders = await acceptance.request().allHeaders();
  const acceptedOwner = initialization.owner;
  assert.equal(messageHeaders["x-backyard-target-gateway-id"], acceptedOwner.gateway_id);
  assert.equal(messageHeaders["x-backyard-workspace-id"], acceptedOwner.workspace_id);
  await expect(thread).toHaveAttribute("data-workspace-id", fixture.workspaceId);
  const jobId = (await acceptance.json()).data.job_id;
  const trigger = thread.locator('.composer [data-status-section="approval"]');
  const panel = thread.locator('.composer [data-status-panel="approval"]').getByRole("complementary", { name: "待确认的工具操作" });
  // 首次模型调用冷启动后，状态栏才会收到真实的 approval.wait 事件。
  await expect(trigger).toHaveAttribute("aria-expanded", "false", { timeout: 60000 });
  await expect(trigger).toHaveText("工具操作审批");
  const status = thread.getByTestId("thread-status");
  const row = status.locator(".thread-status-row");
  const authorization = row.locator('[data-status-section="mcp-authorization"]');
  const live = status.getByRole("status").filter({ hasText: "等待审批" });
  await expect(live).toHaveText("等待审批");
  // 配置里的 OAuth 服务器只是可连接。由真实连接操作产生等待授权状态。
  const connection = await page.evaluate(async (owner) => {
    const credential = await fetch("/api/gateway/auth/local-credential");
    if (!credential.ok) throw new Error("读取本机凭证失败");
    const { token } = (await credential.json()).data;
    const response = await fetch("/api/v1/mcp/connection-operations", {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        "X-Local-Token": token,
        "X-Backyard-Target-Gateway-Id": owner.gateway_id,
        "X-Backyard-Workspace-Id": owner.workspace_id,
      },
      body: JSON.stringify({ operation_id: crypto.randomUUID(), server_id: "secure", action: "connect" }),
    });
    if (!response.ok) throw new Error(`发起测试 MCP 连接失败：${response.status}`);
    return { requestId: response.headers.get("x-request-id"), body: await response.json() };
  }, acceptedOwner);
  assert(connection.requestId);
  assert.equal(connection.requestId, connection.body.request_id);
  await expect(authorization).toBeVisible({ timeout: 30_000 });
  await expect(live).toContainText("当前工作区有 MCP 连接等待授权");
  await expect(live).toHaveAttribute("aria-atomic", "false");
  const announcement = await live.innerText();
  // 直接收窄状态行，触发生产布局观察，与工作台其它分区的最小尺寸无关。
  await row.evaluate(element => { element.style.maxWidth = "86px"; });
  const overflow = row.locator('[data-status-menu=""]');
  await expect(row.getByRole("button")).toHaveCount(1);
  await expect(overflow).toHaveAccessibleName(/工具操作审批.*MCP 授权/);
  await expect(live).toHaveText(announcement);
  await overflow.press("Enter");
  const approve = page.getByRole("menuitemcheckbox", { name: "工具操作审批", exact: true });
  const authorize = page.getByRole("menuitemcheckbox", { name: "MCP 授权", exact: true });
  await expect(approve).toBeVisible();
  await expect(authorize).toBeVisible();
  await expect(approve).toBeFocused();
  await page.keyboard.press("ArrowDown");
  await expect(authorize).toBeFocused();
  await page.keyboard.press("Enter");
  const authorizationPanel = status.locator('[data-status-panel="mcp-authorization"]');
  const authorizationLink = authorizationPanel.getByRole("link", { name: "打开此工作区的 MCP 授权" });
  await expect(authorizationLink).toBeVisible();
  await expect(row.getByRole("button").first()).toBeFocused();
  // 先从触发按钮进入详情，避免 Escape 优先关闭触发按钮的键盘提示。
  await page.keyboard.press("Shift+Tab");
  await expect(authorizationLink).toBeFocused();
  await page.keyboard.press("Escape");
  await expect(authorizationPanel).toBeHidden();
  await expect(overflow).toBeFocused();
  await expect(live).toHaveText(announcement);
  await row.evaluate(element => element.style.removeProperty("max-width"));
  await expect(trigger).toBeVisible();
  await expect(thread.locator('.chat-stream-shell').getByRole("heading", { name: "确认工具操作" })).toHaveCount(0);
  await expect(panel).not.toBeVisible();
  await trigger.click();
  await panel.getByRole("heading", { name: "确认工具操作" }).waitFor({ timeout: 60000 });
  // 刷新后从目标后端重新读取同一检查点，不依赖内存表单状态。
  await page.evaluate(() => globalThis.backyardWorkbenchLifecycle.prepareToClose());
  await page.reload({ waitUntil: "domcontentloaded" });
  await expect(thread).toBeVisible({ timeout: 30_000 });
  await expect(trigger).toHaveAttribute("aria-expanded", "false", { timeout: 30_000 });
  await trigger.click();
  await panel.getByRole("heading", { name: "确认工具操作" }).waitFor({ timeout: 30000 });
  const actions = panel.locator("fieldset");
  assert.equal(await actions.count(), 2);
  await actions.nth(0).getByLabel("操作决定").selectOption("edit");
  await actions.nth(0).getByLabel("参数 JSON").fill('{"proof":"approved-in-browser"}');
  await actions.nth(1).getByLabel("操作决定").selectOption("reject");
  await actions.nth(1).getByLabel("拒绝原因").fill("浏览器明确拒绝第二个调用");
  const submit = panel.getByRole("button", { name: "提交审批决定", exact: true });
  const setVisibility = visible => page.evaluate(visible => {
    Object.defineProperty(document, "visibilityState", { configurable: true, value: visible ? "visible" : "hidden" });
    document.dispatchEvent(new Event("visibilitychange"));
  }, visible);
  const composer = thread.locator("footer.composer");
  const height = await composer.evaluate(element => element.getBoundingClientRect().height);
  holdSelection = true;
  await setVisibility(false);
  await expect(submit).toBeDisabled();
  await setVisibility(true);
  await expect.poll(() => selectionFrames.length).toBeGreaterThan(0);
  await expect(trigger).toHaveAttribute("aria-expanded", "true");
  await expect(submit).toBeDisabled();
  await expect(authorization).toBeVisible();
  assert.equal(await composer.evaluate(element => element.getBoundingClientRect().height), height);
  await page.screenshot({ path: path.join(artifacts, "approval-reconnecting.png"), fullPage: true });
  holdSelection = false;
  for (const release of selectionFrames.splice(0)) release();
  await expect(submit).toBeEnabled();
  await expect(actions.nth(0).getByLabel("参数 JSON")).toHaveValue('{"proof":"approved-in-browser"}');
  await expect(actions.nth(1).getByLabel("拒绝原因")).toHaveValue("浏览器明确拒绝第二个调用");
  const submitted = page.waitForResponse((response) => new URL(response.url()).pathname === `/api/v1/jobs/${jobId}/approvals` && response.request().method() === "POST");
  await submit.click();
  const result = await submitted;
  const body = await result.json();
  assert.equal(result.status(), 200, JSON.stringify(body));
  assert.equal(result.headers()["x-request-id"], body.request_id);
  assert.equal(body.data.status, "accepted");
  const approvalHeaders = await result.request().allHeaders();
  assert.equal(approvalHeaders["x-backyard-target-gateway-id"], acceptedOwner.gateway_id);
  assert.equal(approvalHeaders["x-backyard-workspace-id"], acceptedOwner.workspace_id);
  const request = result.request().postDataJSON();
  assert.equal(request.responses[0].decisions[0].type, "edit");
  assert.equal(request.responses[0].decisions[1].type, "reject");
  await thread.getByText(fixture.approvalResult, { exact: true }).first().waitFor({ timeout: 60000 });
  await expect(trigger).toHaveCount(0);
  await expect(panel).toHaveCount(0);
  assert.deepEqual(errors, []);
  await page.screenshot({ path: path.join(artifacts, "approval-complete.png"), fullPage: true });
  await writeFile(path.join(artifacts, "approval-result.json"), JSON.stringify({
    jobId, request, body, initialization, errors, narrowStatus: { width: 86, announcement, focusRestored: true, connection },
  }, null, 2));
} catch (error) {
  if (page) {
    await page.screenshot({ path: path.join(artifacts, "approval-failure.png"), fullPage: true });
    await writeFile(path.join(artifacts, "approval-failure.html"), await page.content());
  }
  throw error;
} finally {
  try { await context?.close(); }
  finally { await browser?.close(); }
}
