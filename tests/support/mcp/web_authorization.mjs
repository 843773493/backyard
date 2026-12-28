import assert from "node:assert/strict";
import { writeFile } from "node:fs/promises";
import path from "node:path";
import { chromium } from "playwright";
import { expect } from "playwright/test";

const fixture = JSON.parse(process.env.BACKYARD_BROWSER_FIXTURE);
const artifacts = process.env.BACKYARD_BROWSER_ARTIFACTS;
assert(artifacts, "需要显式浏览器产物目录");
const browser = await chromium.launch({ executablePath: process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH, headless: true });
let context;
let page;
let stage = "create-browser-context";
const errors = [];
const consoleMessages = [];
try {
  context = await browser.newContext({ viewport: { width: 1600, height: 1050 } });
  page = await context.newPage();
  const requests = [];
  const callbacks = [];
  const callbackPosts = [];
  const callbackResponses = [];
  context.on("response", (response) => {
    if (new URL(response.url()).pathname === "/mcp-oauth-callback.html") callbackResponses.push({ status: response.status(), headers: response.headers() });
  });
  context.on("page", (opened) => {
    opened.on("pageerror", (error) => errors.push(String(error)));
    opened.on("console", (message) => consoleMessages.push(message.text()));
  });
  page.on("pageerror", (error) => errors.push(String(error)));
  let initialCatalogFailures = 0;
  let initialCatalogUnavailable = true;
  const initialCatalogError = "MCP 首次目录读取暂不可用（测试替身）";
  if (fixture.mode === "authorize") {
    // 初次加载时保留显式失败，待原列表实际展示错误后恢复真实 Gateway。
    await context.route(url => url.pathname === "/api/v1/mcp/servers", async (route) => {
      const sender = new URL(route.request().frame().url());
      if (sender.searchParams.has("mcp_workspace") && initialCatalogUnavailable) {
        const headers = await route.request().allHeaders();
        assert.equal(headers["x-backyard-target-gateway-id"], initialization.owner.gateway_id);
        assert.equal(headers["x-backyard-workspace-id"], initialization.owner.workspace_id);
        ++initialCatalogFailures;
        await route.fulfill({ status: 503, contentType: "application/json", headers: { "X-Request-ID": "mcp-initial-catalog-unavailable" },
          body: JSON.stringify({ code: 503, message: initialCatalogError, request_id: "mcp-initial-catalog-unavailable" }) });
      } else await route.continue();
    });
  }
  context.on("request", (request) => {
    const url = new URL(request.url());
    if (url.pathname === "/mcp-oauth-callback.html") callbacks.push(url);
    if (url.pathname.endsWith("/callback") && request.method() === "POST") callbackPosts.push(request);
    requests.push({ url, headers: request.headers() });
  });
  const target = new URL(fixture.baseUrl);
  await page.goto(target.href, { waitUntil: "domcontentloaded" });
  await page.reload({ waitUntil: "domcontentloaded" });
  await expect(page.locator("#workbench .monaco-workbench")).toBeVisible({ timeout: 30000 });
  stage = "prepare-target-api-readiness";
  // 完整页面初始化之后，经实际同源 Gateway 再核对目标和 request_id。
  const initialization = await page.evaluate(async (workspaceId) => {
    const credential = await fetch("/api/gateway/auth/local-credential");
    if (!credential.ok) throw new Error("本地管理凭证读取失败");
    const token = (await credential.json()).data.token;
    const results = [];
    let owner;
    let relayGatewayId;
    // MCP 专项先经产品入口等待 SDK 配置检查就绪；冷启动 Thread 的性能另验。
    for (const url of ["/api/gateway/health", "/api/gateway/workspaces", "/api/v1/workspace", "/api/v1/agents"]) {
      const headers = { "X-Local-Token": token };
      if (url.startsWith("/api/v1/")) {
        if (!owner) throw new Error("Gateway 未登记完整目标工作区");
        headers["X-Backyard-Target-Gateway-Id"] = owner.gateway_id;
        headers["X-Backyard-Workspace-Id"] = owner.workspace_id;
      }
      const started = performance.now();
      const response = await fetch(url, { headers });
      const body = await response.json();
      if (url === "/api/gateway/health") relayGatewayId = body.data.gateway_id;
      if (url === "/api/gateway/workspaces") {
        const selected = body.data.active_workspace;
        if (!selected || selected.workspace_id !== workspaceId) throw new Error("活动工作区与本次验收目标不一致");
        const candidates = body.data.items.filter(item => item.gateway_id === selected.gateway_id && item.workspace_id === selected.workspace_id);
        if (candidates.length !== 1) throw new Error("Gateway／UUID 目标必须唯一登记");
        [owner] = candidates;
      }
      results.push({ url, status: response.status, requestId: response.headers.get("x-request-id"), elapsedMs: performance.now() - started, body });
    }
    return { results, owner, relayGatewayId };
  }, fixture.workspaceId);
  for (const result of initialization.results) {
    assert.equal(result.status, 200, result.url);
    assert(result.requestId);
    assert.equal(result.requestId, result.body.request_id);
  }
  await writeFile(path.join(artifacts, "target-readiness.json"), JSON.stringify(initialization.results.map(({ body, ...result }) => result), null, 2));
  stage = "initialize-target-thread";
  async function openThread(host) {
    await host.waitForFunction(() => !!globalThis.workbench?.commands);
    const workspace = await host.evaluate(() => globalThis.workbench.commands.executeCommand("backyard.waitForWorkbench"));
    assert.equal(workspace, fixture.workspaceId);
    const session = host.locator(`button[data-session-id="${fixture.sessionId}"]`);
    await expect(host.locator(".session-resource-row").filter({ has: session })).toContainText(fixture.sessionTitle);
    // 两个独立工作台均先结束初始编辑器恢复，避免欢迎页替换会话预览。
    await host.evaluate(() => globalThis.workbench.commands.executeCommand("workbench.action.closeAllEditors"));
    await session.click();
    const targetThread = host.locator(`section.backyard-thread[data-session-id="${fixture.sessionId}"][data-thread-id="${fixture.threadId}"]`);
    await expect(targetThread).toBeVisible();
    await expect(targetThread).toHaveAttribute("data-workspace-id", fixture.workspaceId);
    return targetThread;
  }
  const thread = await openThread(page);
  async function mcpPanel() {
    stage = "open-main-mcp-panel";
    // 先展开面板，由实际标题栏的选择器切换范围。
    const firstRequest = requests.length;
    await page.evaluate(() => globalThis.workbench.commands.executeCommand("backyard.mcp.focus", { preserveFocus: true }));
    const panel = page.locator(".part.panel .mcp-servers-list").filter({ visible: true });
    await expect(panel).toBeVisible();
    const scope = page.locator('.part.panel .backyard-panel-scope');
    const pick = async (name, label) => {
      const trigger = scope.and(page.getByRole('button', { name }));
      const menu = page.getByRole('listbox', { name });
      await expect(trigger).toHaveAttribute('aria-expanded', 'true');
      await menu.getByRole('option', { name: label, exact: true }).click();
      await expect(menu).toBeHidden();
    };
    if (initialization.owner.gateway_id !== initialization.relayGatewayId) {
      const target = scope.and(page.getByRole('button', { name: /^选择面板目标/ }));
      const [directory] = await Promise.all([
        page.waitForResponse(response => new URL(response.url()).pathname === '/api/gateway/management/gateways'),
        target.click(),
      ]);
      const { data } = await directory.json();
      const destination = data.items.find(item => item.gateway_id === initialization.owner.gateway_id);
      assert(destination);
      const label = data.items.filter(item => item.name === destination.name).length > 1
        ? `${destination.name} · ${destination.gateway_connection_id ?? destination.gateway_id}` : destination.name;
      await pick(/^选择面板目标/, label);
      await expect(target.locator('.scope-label')).toHaveText(destination.name);
    }
    await scope.and(page.getByRole('button', { name: /^选择面板工作区/ })).click();
    const items = initialization.results.find(item => item.url === '/api/gateway/workspaces').body.data.items;
    const name = initialization.owner.name;
    await pick(/^选择面板工作区/, items.filter(item => item.gateway_id === initialization.owner.gateway_id && item.name === name).length > 1
      ? `${name} · ${fixture.workspaceId}` : name);
    await expect(thread).toBeVisible();
    assert(!requests.slice(firstRequest).some(({ url }) => /^\/api\/gateway\/workspaces\/[^/]+\/activate$/.test(url.pathname)));
    return panel;
  }
  function serverRow(panel, name) {
    return panel.getByRole("listitem", { name, exact: true });
  }
  function detailsBody(host) {
    // 原版详情通过顶层 overlay 承载双层 Webview，不属于编辑器节点的正文。
    return host.frameLocator("iframe.webview:visible").frameLocator("iframe#active-frame").locator("body");
  }
  async function openDetails(host, panel, name) {
    stage = host === page ? "open-main-mcp-details" : "open-authorization-mcp-details";
    await serverRow(panel, name).dblclick();
    const editor = host.locator(".mcp-server-editor").filter({ has: host.getByRole("heading", { name, exact: true }) }).filter({ visible: true });
    await expect(editor).toBeVisible();
    await expect(detailsBody(host)).toContainText(initialization.owner.workspace_id, { timeout: 30000 });
    await expect(detailsBody(host)).toContainText(initialization.owner.gateway_id);
    return editor;
  }
  async function send(content) {
    stage = "send-target-thread-message";
    await thread.getByTestId("composer-input").fill(content);
    const accepted = page.waitForResponse((response) => new URL(response.url()).pathname.endsWith("/messages") && response.request().method() === "POST");
    await thread.getByTestId("composer-send").click();
    const response = await accepted;
    assert.equal(response.status(), 200);
    const request = response.request();
    assert.equal(new URL(request.url()).pathname, `/api/v1/sessions/${fixture.sessionId}/threads/${fixture.threadId}/messages`);
    const headers = await request.allHeaders();
    assert.equal(headers["x-backyard-target-gateway-id"], initialization.owner.gateway_id);
    assert.equal(headers["x-backyard-workspace-id"], initialization.owner.workspace_id);
    const body = await response.json();
    assert.equal(response.headers()["x-request-id"], body.request_id);
    return body.data.job_id;
  }
  if (fixture.mode === "registration" || fixture.mode === "expired") {
    stage = "registration-reference";
    // 历史轮廓不携带工具输入输出，沿真实披露控件读取已经结算的注册回执。
    async function revealReceipt(host) {
      const turn = host.locator('article[data-turn-id]').filter({ hasText: '管理 MCP 测试服务，步骤 1' });
      for (const selector of ['.chat-turn-activity > .chat-process-header > .chat-thinking-toggle',
        '.chat-activity-group > button', '.chat-tool-summary']) {
        // 预览、发现和注册在同一轮完成，最后一项才是提交回执。
        const button = turn.locator(selector).last();
        await expect(button).toBeVisible();
        if (await button.getAttribute('aria-expanded') !== 'true') await button.click();
      }
    }
    await revealReceipt(thread);
    if (fixture.mode === "expired") {
      await page.evaluate(() => globalThis.workbench.commands.executeCommand('backyard.mcp.focus'));
      const panel = page.locator('.part.panel .mcp-servers-list:visible');
      await expect(serverRow(panel, 'approved')).toContainText('已禁用');
      await expect(thread).toContainText('此服务已不在目标工作区目录中');
      await expect(thread.getByRole('button', { name: '查看服务' })).toHaveCount(0);
      await expect(thread.getByRole('button', { name: '保留到工作区' })).toHaveCount(0);
      await writeFile(path.join(artifacts, 'expired-result.json'), JSON.stringify({ unavailable: true }));
    } else {
      const reference = thread.locator('.chat-mcp-reference').filter({ hasText: 'approved' });
      await expect(reference).toContainText('临时', { timeout: 15000 });
      await expect(reference).toContainText('连接可用');
      // 固定正在查阅的会话。关闭服务详情后直接回原编辑器，避免再次选择触发预览切换。
      await page.evaluate(() => globalThis.workbench.commands.executeCommand('workbench.action.keepEditor'));
      await reference.getByRole('button', { name: '查看服务' }).click();
      const panel = page.locator('.part.panel .mcp-servers-list:visible');
      await expect(serverRow(panel, 'approved')).toHaveAttribute('aria-selected', 'true');
      await expect(page.locator('.mcp-server-editor:visible')).toContainText('approved');
      await page.evaluate(() => globalThis.workbench.commands.executeCommand('workbench.action.closeActiveEditor'));
      stage = "return-to-registration";
      await expect(thread).toBeVisible();
      await expect(reference).toContainText('临时');
      stage = "mirror-registration";
      const observer = await browser.newPage({ viewport: { width: 1500, height: 900 } });
      const observerWrites = [];
      observer.on('request', r => {
        if (r.method() === 'POST' && new URL(r.url()).pathname.startsWith('/api/v1/mcp/')) observerWrites.push(r.url());
      });
      await observer.goto(target.href, { waitUntil: 'domcontentloaded' });
      const mirroredThread = await openThread(observer);
      await revealReceipt(mirroredThread);
      const mirroredReference = mirroredThread.locator('.chat-mcp-reference');
      await expect(mirroredReference).toContainText('临时');
      stage = 'retain-registration';
      await reference.getByRole('button', { name: '保留到工作区' }).click();
      const dialog = page.locator('.monaco-dialog-box');
      await expect(dialog).toContainText('approved');
      const saved = page.waitForResponse(r => new URL(r.url()).pathname === '/api/v1/mcp/registrations');
      await dialog.getByRole('button', { name: '保留到工作区' }).click();
      const response = await saved;
      assert.equal(response.status(), 200, await response.text());
      const result = await response.json();
      assert.equal(response.headers()['x-request-id'], result.request_id);
      await expect(reference).toContainText('已保存到工作区');
      await expect(reference.getByRole('button', { name: '保留到工作区' })).toHaveCount(0);
      await expect(serverRow(panel, 'approved')).toContainText('已保存到工作区');
      await expect(mirroredReference).toContainText('已保存到工作区');
      await expect(mirroredReference.getByRole('button', { name: '保留到工作区' })).toHaveCount(0);
      assert.deepEqual(observerWrites, []);
      await observer.context().close();
      await page.screenshot({ path: path.join(artifacts, 'retained.png') });
      await writeFile(path.join(artifacts, 'registration-result.json'), JSON.stringify(result.data));
    }
  } else if (fixture.mode === "errors") {
    const panel = await mcpPanel();
    const sibling = serverRow(panel, "schema");
    await expect(sibling).toContainText("连接可用");
    const secure = await openDetails(page, panel, "secure");
    const details = detailsBody(page);
    const operations = [];
    async function submit(name) {
      const accepted = page.waitForResponse((response) => new URL(response.url()).pathname === "/api/v1/mcp/connection-operations" && response.request().method() === "POST");
      await secure.getByRole("button", { name, exact: true }).click();
      const response = await accepted;
      assert.equal(response.status(), 200);
      const body = await response.json();
      assert.equal(response.headers()["x-request-id"], body.request_id);
      assert.equal(body.protocol_version, 1);
      assert.deepEqual(body.target, { kind: "workspace", gateway_id: initialization.owner.gateway_id, workspace_id: initialization.owner.workspace_id });
      const headers = await response.request().allHeaders();
      assert.equal(headers["x-backyard-target-gateway-id"], initialization.owner.gateway_id);
      assert.equal(headers["x-backyard-workspace-id"], initialization.owner.workspace_id);
      operations.push(body.data);
      return body.data;
    }
    async function authorize() {
      const opened = page.waitForEvent("popup");
      await secure.getByRole("button", { name: "授权", exact: true }).click();
      const popup = await opened;
      if (!popup.isClosed()) await popup.waitForEvent("close", { timeout: 30000 });
    }
    stage = "deny-authorization";
    await submit("连接");
    await authorize();
    await expect(details).toContainText("授权已拒绝");
    assert.doesNotMatch(await details.innerText(), /连接可用/);
    assert.equal(callbackPosts.length, 0);
    assert.equal(callbacks.length, 1);
    assert.equal(callbacks[0].searchParams.get("error"), "access_denied");
    await secure.getByRole("button", { name: "取消连接操作", exact: true }).click();
    await expect(details).toContainText("已取消");

    stage = "observe-connection-deadline";
    // 使用真实产品300秒期限，不改时钟或持久记录；页面通过原 owner 取得过期事实。
    const expiring = await submit("连接");
    assert(Math.abs(expiring.deadline - expiring.created_at - 300) < 1);
    await expect(details).toContainText("deadline_exceeded", { timeout: 330000 });
    const expiryObservedAt = Date.now() / 1000;
    assert(expiryObservedAt >= expiring.deadline);
    await expect(details).toContainText("已过期");
    assert.doesNotMatch(await details.innerText(), /连接可用/);

    stage = "authorize-and-disconnect";
    await submit("连接");
    await authorize();
    await expect(details).toContainText("连接可用", { timeout: 30000 });
    await submit("断开连接");
    await expect(details).toContainText("操作已完成");
    assert.doesNotMatch(await details.innerText(), /连接可用/);
    await expect(secure.getByRole("button", { name: "断开连接", exact: true })).toHaveCount(0);
    await expect(secure.getByRole("button", { name: "连接", exact: true })).toBeEnabled();
    await expect(sibling).toContainText("连接可用");
    assert.equal(callbacks.length, 2);
    assert.equal(callbackPosts.length, 1);
    await writeFile(path.join(artifacts, "connection-errors-result.json"), JSON.stringify({
      operationIds: operations.map((operation) => operation.operation_id),
      deadline: expiring.deadline, expiryObservedAt, denialVisible: true, expiryVisible: true,
      disconnectVerified: true, siblingReady: true, noPageErrors: errors.length === 0,
    }, null, 2));
  } else if (fixture.mode === "authorize") {
    const authorization = thread.locator('.composer [data-status-section="mcp-authorization"]');
    await expect(authorization).toHaveCount(0);
    const jobId = await send("发现 secure 工具并发起工作区连接，等待用户授权。");
    await expect(authorization).toBeVisible({ timeout: 60000 });
    await expect(thread.locator('.chat-stream-shell a[href*="mcp_workspace"]')).toHaveCount(0);
    await authorization.click();
    const managementPromise = page.waitForEvent("popup");
    await thread.locator('.composer [data-status-panel="mcp-authorization"]').getByRole("link", { name: "打开此工作区的 MCP 授权" }).click();
    const management = await managementPromise;
    stage = "authorization-workbench-initialization";
    await expect(management.locator("#workbench .monaco-workbench")).toBeVisible({ timeout: 30000 });
    assert.deepEqual(JSON.parse(new URL(management.url()).searchParams.get("mcp_workspace")), [initialization.owner.gateway_id, initialization.owner.workspace_id]);
    stage = "initial-catalog-error-visible";
    // 跨 Gateway 页面初始化可能超过通知浮层停留时间；在原通知中心验证同一条错误。
    await expect.poll(() => initialCatalogFailures).toBeGreaterThan(0);
    await management.evaluate(() => globalThis.workbench.commands.executeCommand("notifications.showList"));
    await expect(management.locator('.notifications-center .notification-list-item-message')
      .filter({ hasText: initialCatalogError }).first()).toBeVisible();
    await management.evaluate(() => globalThis.workbench.commands.executeCommand("notifications.hideList"));
    initialCatalogUnavailable = false;
    stage = "initial-catalog-recovery";
    // 首次打开明确失败后，用户可以重新打开同一个深链。
    await management.reload({ waitUntil: "domcontentloaded" });
    // 深链按当前面板合同选中精确目标，但不改变导航工作区。
    const secure = management.locator('.mcp-server-editor').filter({ has: management.getByRole('heading', { name: 'secure', exact: true }) }).filter({ visible: true });
    await expect(secure).toBeVisible({ timeout: 30000 });
    await expect(detailsBody(management)).toContainText('等待用户授权');
    await expect(detailsBody(management)).toContainText(initialization.owner.workspace_id);
    await expect(detailsBody(management)).toContainText(initialization.owner.gateway_id);
    assert(initialCatalogFailures >= 1);
    if (initialization.owner.gateway_id !== initialization.relayGatewayId) {
      const panel = management.locator('.part.panel .mcp-servers-list').filter({ visible: true });
      await expect(serverRow(panel, 'secure')).toContainText('等待用户授权');
      await expect(management.getByRole('button', { name: /^选择面板工作区/ }))
        .toHaveAccessibleName(new RegExp(initialization.owner.workspace_id));
    }
    stage = "authorize-from-original-details";
    const details = detailsBody(management);
    await secure.getByRole("button", { name: "授权", exact: true }).waitFor({ timeout: 30000 });
    await expect(details).toContainText("等待用户授权");
    const popupPromise = management.waitForEvent("popup");
    await secure.getByRole("button", { name: "授权", exact: true }).click();
    const popup = await popupPromise;
    if (!popup.isClosed()) await popup.waitForEvent("close", { timeout: 30000 });
    await expect(details).toContainText("连接可用", { timeout: 30000 });
    await expect(authorization).toHaveCount(0, { timeout: 30000 });
    // 面板与独立入口读取同一后端事实，原版布局持久化在当前浏览器。
    const panel = await mcpPanel();
    stage = "main-panel-shares-ready-owner";
    await expect(serverRow(panel, "secure")).toContainText("连接可用");
    // 原列表命令和底部入口必须指向同一服务，选项沿原 Quick Input 呈现。
    await page.evaluate(() => { void globalThis.workbench.commands.executeCommand("workbench.mcp.listServer"); });
    const quick = page.locator(".quick-input-widget");
    await expect(quick).toBeVisible();
    await expect(quick).toContainText(initialization.owner.gateway_id);
    await quick.locator(".monaco-list-row").filter({ has: page.getByText("secure", { exact: true }) }).click();
    await expect(quick.getByText("断开连接", { exact: true })).toBeVisible();
    await expect(quick.getByText("显示详情", { exact: true })).toBeVisible();
    await quick.locator("input").press("Escape");
    await expect(quick).not.toBeVisible();
    stage = "reject-unwired-legacy-mcp-commands";
    const unavailableCommands = await page.evaluate(async () => {
      const results = [];
      // Add 已接入真实交互流程，不是旧配置接口，也不能无交互地等待其返回。
      for (const command of ["workbench.mcp.openUserMcpJson", "workbench.mcp.setOAuthClientSecret"]) {
        try {
          await globalThis.workbench.commands.executeCommand(command);
          results.push({ command, error: null });
        } catch (error) {
          results.push({ command, error: String(error) });
        }
      }
      return results;
    });
    for (const result of unavailableCommands) assert.match(result.error ?? "", /配置与凭据写入.*尚未接入/, result.command);
    stage = "restore-main-mcp-panel";
    await page.evaluate(() => globalThis.backyardWorkbenchLifecycle.prepareToClose());
    await page.reload({ waitUntil: "domcontentloaded" });
    await expect(page.getByRole("tab", { name: "MCP 服务", exact: true })).toHaveAttribute("aria-selected", "true");
    await expect(panel).toBeVisible();
    await expect(serverRow(panel, "secure")).toContainText("连接可用");
    await expect(thread).toBeVisible();
    await expect(authorization).toHaveCount(0);
    assert.equal(callbacks.length, 1);
    assert.equal(callbackPosts.length, 1);
    const callback = callbacks[0];
    const payload = callbackPosts[0].postDataJSON();
    assert.equal(payload.code, callback.searchParams.get("code"));
    assert.equal(payload.state, callback.searchParams.get("state"));
    const headers = await callbackPosts[0].allHeaders();
    assert.equal(headers["x-backyard-target-gateway-id"], initialization.owner.gateway_id);
    assert.equal(headers["x-backyard-workspace-id"], initialization.owner.workspace_id);
    if (initialization.owner.gateway_id !== initialization.relayGatewayId) {
      const original = requests.find(request => request.url.pathname === '/api/v1/mcp/servers'
        && request.headers['x-backyard-target-gateway-id'] === initialization.owner.gateway_id);
      assert(original?.headers['x-backyard-gateway-connection-id']);
      assert.equal(headers['x-backyard-gateway-connection-id'], original.headers['x-backyard-gateway-connection-id']);
    }
    const secrets = [payload.code, payload.state];
    for (const request of requests) {
      assert(secrets.every((secret) => !request.headers.referer?.includes(secret)), "Referer 含私有回调参数");
    }
    assert(secrets.every((secret) => !consoleMessages.some((message) => message.includes(secret))), "浏览器控制台含私有参数");
    for (const opened of [page, management]) {
      const persisted = await opened.evaluate(() => JSON.stringify({ local: { ...localStorage }, session: { ...sessionStorage }, html: document.body.innerText, url: location.href }));
      assert.equal(await opened.locator("#workbench .monaco-workbench").count(), 1, "必须检查真实 Workbench 而非空文档");
      const surfaces = opened.locator(".backyard-react-surface");
      const shadowText = await surfaces.evaluateAll(hosts => hosts.map(host => host.shadowRoot.textContent).join("\n"));
      const readmeText = opened === management ? await detailsBody(opened).innerText() : "";
      assert(secrets.every((secret) => !persisted.includes(secret) && !shadowText.includes(secret) && !readmeText.includes(secret)), "页面或浏览器存储含私有回调参数");
    }
    await writeFile(path.join(artifacts, "authorization-result.json"), JSON.stringify({ jobId, initialization: true, owner: { gateway_id: initialization.owner.gateway_id, workspace_id: initialization.owner.workspace_id }, relayGatewayId: initialization.relayGatewayId,
      originalWorkbenchManagement: true, originalListCommand: true, initialCatalogFailures, unavailableCommands, callbackPostCount: callbackPosts.length, requestId: true,
      privateReferrerAbsent: true, privateStorageAbsent: true, backendReady: true, bottomTabPersisted: true, noPageErrors: errors.length === 0 }, null, 2));
  } else {
    const message = "授权已完成，读取完整 secure 定义并执行 probe 验证。";
    const jobId = await send(message);
    // 历史加载和虚拟列表会改变回复数量，只等待本轮用户输入所在的真实 Turn。
    const turn = thread.locator("article[data-turn-id]").filter({ has: page.getByText(message, { exact: true }) });
    await turn.getByText("已核查目录与连接事实。", { exact: true }).waitFor({ timeout: 60000 });
    // 网络收据、canonical 与 hash 由 Python 在执行结束后核验。
    await writeFile(path.join(artifacts, "execution-result.json"), JSON.stringify({ jobId, initialization: true, noPageErrors: errors.length === 0 }, null, 2));
  }
  assert.equal(callbackResponses.length, callbacks.length);
  for (const response of callbackResponses) {
    assert.equal(response.status, 200);
    assert.equal(response.headers["cache-control"], "no-store");
    assert.equal(response.headers["referrer-policy"], "no-referrer");
  }
  assert.deepEqual(errors, []);
} catch (error) {
  // 失败可能发生在授权工作台；保留各个已打开页面，避免只看到主窗口而误判时序。
  const diagnostics = await Promise.allSettled(browser.contexts().flatMap(item => item.pages()).map(async (opened, index) => {
    const name = `${fixture.mode}-failure-${index}`;
    await writeFile(path.join(artifacts, `${name}.aria.txt`), await opened.locator("body").ariaSnapshot());
    await opened.screenshot({ path: path.join(artifacts, `${name}.png`), fullPage: true });
  }));
  await writeFile(path.join(artifacts, `${fixture.mode}-failure.json`), JSON.stringify({ stage, error: String(error), errors, consoleMessages,
    diagnosticErrors: diagnostics.filter(result => result.status === "rejected").map(result => String(result.reason)),
  }, null, 2));
  throw error;
} finally {
  try { await context?.close(); } finally { await browser.close(); }
}
