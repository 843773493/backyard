import { writeFile } from "node:fs/promises";
import process from "node:process";
import { chromium } from "playwright";
import { expect } from "playwright/test";
import { TestRunContext } from "../../../harness/js/run-context.mjs";
import { gatewayWorkspaceKey } from "../../../../src/clients/web/src/api/workspaceIdentity.ts";

function required(name) {
  const value = process.env[name];
  if (!value) throw new Error(`缺少环境变量 ${name}`);
  return value;
}
function check(value, message) {
  if (!value) throw new Error(message);
}
const baseUrl = required("BACKYARD_BROWSER_BASE_URL");
const fixture = JSON.parse(required("BACKYARD_BROWSER_FIXTURE"));
const resultPath = required("BACKYARD_BROWSER_RESULT_PATH");
const screenshotPath = required("BACKYARD_BROWSER_SCREENSHOT_PATH");
const scope = TestRunContext.fromTestFile("tests/integration/clients/web/test_managed_backend_runtime.py");
const result = { classification: "Integration", provider_boundary: "model_stream", route_stubs: [],
  requests: [], errors: [], warm_api_samples: [], cancel: null, joined: null, blocked: null, forced: null, stale: null, removed: null, deleted: null };
let phase = "initial";
let page;
let failure;
try {
  const browser = await chromium.launch({
    executablePath: required("PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH"), headless: true,
  });
  scope.addCleanup("Backend 运行时 Chromium", () => browser.close());
  const context = await browser.newContext({ viewport: { width: 1600, height: 1000 }, permissions: ["clipboard-read", "clipboard-write"] });
  scope.addCleanup("Backend 运行时 context", () => context.close());
  page = await context.newPage();
  page.on("pageerror", (error) => result.errors.push(error.message));
  page.on("response", (response) => {
    const request = response.request();
    if (request.method() === "POST" && /\/runtime\/(start|stop|restart-safe|restart-force)$/.test(new URL(response.url()).pathname)) {
      result.requests.push({ phase, path: new URL(response.url()).pathname, status: response.status(), body: request.postDataJSON(),
        request_id: response.headers()["x-request-id"], gateway_id: request.headers()["x-backyard-target-gateway-id"],
        workspace_id: request.headers()["x-backyard-workspace-id"] });
    }
  });
  async function api(path, { method = "GET", body, expected = 200 } = {}) {
    const output = await page.evaluate(async ({ path, method, body, gatewayId, primaryId }) => {
      const credential = await fetch("/api/gateway/auth/local-credential");
      const token = (await credential.json()).data.token;
      const response = await fetch(path, {
        method, credentials: "include",
        headers: { "X-Local-Token": token, "X-Backyard-Target-Gateway-Id": gatewayId,
          "X-Backyard-Workspace-Id": path.match(/\/workspaces\/([^/]+)/)?.[1] ?? primaryId,
          ...(body ? { "Content-Type": "application/json" } : {}) },
        ...(body ? { body: JSON.stringify(body) } : {}),
      });
      return { status: response.status, payload: await response.json(), requestId: response.headers.get("X-Request-ID") };
    }, { path, method, body, gatewayId: fixture.gatewayId, primaryId: fixture.primaryId });
    check(output.status === expected, `真实 Gateway HTTP ${output.status}: ${JSON.stringify(output.payload)}`);
    check(output.requestId === output.payload.request_id, "Gateway 请求 ID 不一致");
    return output.payload.data;
  }
  const panel = page.locator(".part.panel").getByRole("region", { name: "工作区后端", exact: true });
  const dialog = page.locator('.monaco-dialog-box[role="dialog"]');
  const notifications = page.locator(".notifications-toasts");
  const sidebar = page.locator(".part.sidebar");
  const command = id => page.evaluate(id => globalThis.workbench.commands.executeCommand(id), id);
  async function openRuntime(workspaceId) {
    await expect(page.locator("#workbench .monaco-workbench")).toBeVisible();
    const started = performance.now();
    await page.evaluate(({ gatewayId, workspaceId }) => globalThis.workbench.commands.executeCommand("backyard.gateway.runtime", gatewayId, workspaceId), { gatewayId: fixture.gatewayId, workspaceId });
    await expect(panel).toBeVisible();
    await expect(panel.getByRole("button", { name: /^(复制运行时诊断|已复制)$/ })).toBeVisible();
    result.first_available_ms ??= performance.now() - started;
  }
  const primaryArticle = () => panel.locator("article").filter({ has: page.getByText(fixture.primaryName, { exact: true }) }).first();
  async function expectRuntimeDiagnostic(generation, memberIds) {
    const article = primaryArticle();
    for (const id of [fixture.gatewayId, generation, ...memberIds]) await expect(article).not.toContainText(id);
    await article.getByRole("button", { name: /^(复制运行时诊断|已复制)$/ }).click();
    await expect.poll(() => page.evaluate(() => navigator.clipboard.readText())).toContain(generation);
    const diagnostic = await page.evaluate(() => navigator.clipboard.readText());
    for (const id of [fixture.gatewayId, ...memberIds]) check(diagnostic.includes(id), "复制的诊断缺少 " + id);
  }
  async function confirm(action) {
    await dialog.waitFor({ state: "visible" });
    const text = await dialog.innerText();
    if (action.startsWith("cancel")) await expect(sidebar).toBeHidden();
    check(text.includes(fixture.primaryId), "完整组确认缺少默认成员 ID");
    if (action !== "cancel-singleton") check(text.includes(fixture.secondaryId), "完整组确认缺少另一成员 ID");
    if (action === "force") check(text.includes("活动任务记为中断"), "强制确认缺少持久化中断说明");
    if (action.startsWith("cancel")) await dialog.getByRole("button", { name: "取消", exact: true }).click();
    else await dialog.getByRole("button", { name: action === "force" ? "强制重启后端" : "安全重启后端", exact: true }).click();
    await dialog.waitFor({ state: "hidden" });
    return text;
  }
  async function lifecycleResponse(action, trigger, expected = 200, workspaceId = fixture.primaryId) {
    const pending = page.waitForResponse((response) => response.request().method() === "POST"
      && new URL(response.url()).pathname === `/api/gateway/workspaces/${workspaceId}/runtime/${action}`,
    { timeout: 120_000 });
    const [response] = await Promise.all([pending, trigger()]);
    const payload = await response.json();
    check(response.status() === expected, `生命周期请求 ${response.status()}: ${JSON.stringify(payload)}`);
    check(response.headers()["x-request-id"] === payload.request_id, "生命周期响应请求 ID 不一致");
    check(response.request().headers()["x-backyard-target-gateway-id"] === fixture.gatewayId
      && response.request().headers()["x-backyard-workspace-id"] === workspaceId, "生命周期请求 owner 改变");
    return payload.data ?? payload;
  }
  function groupRequest(snapshot) {
    return { expected_backend_generation: snapshot.backend_generation, expected_workspace_ids: snapshot.affected_workspace_ids };
  }
  await page.goto(new URL("/", baseUrl).href, { waitUntil: "domcontentloaded", timeout: 30_000 });
  await page.waitForFunction(() => !!globalThis.workbench?.commands?.executeCommand);
  result.initialization = { health: await api("/api/gateway/health"),
    workspaces: await api("/api/gateway/workspaces"), workspace: await api("/api/v1/workspace") };
  check(result.initialization.health.gateway_id === fixture.gatewayId
    && result.initialization.workspaces.active_workspace.workspace_id === fixture.primaryId
    && result.initialization.workspace.workspace_id === fixture.primaryId, "初始化链路 owner 不一致");
  await openRuntime();
  await expect(primaryArticle().getByRole("heading", { name: "工作区后端", exact: true })).toBeVisible();
  await expect(primaryArticle().getByText("运行中", { exact: true })).toBeVisible();
  const workspaceCount = primaryArticle().getByText("已加载 1 个工作区", { exact: true });
  await workspaceCount.hover();
  const tooltip = text => page.getByRole("tooltip").filter({ hasText: text });
  await expect(tooltip("同一个后端进程可以同时处理多个工作区的请求")).toBeVisible();
  const primaryRow = primaryArticle().getByRole("listitem").filter({ hasText: fixture.primaryName });
  const primaryActions = primaryRow.getByRole("group", { name: "工作区操作", exact: true });
  await expect(primaryActions.getByRole("button", { name: "卸载工作区", exact: true })).toBeDisabled();
  await primaryRow.locator(".gateway-runtime-name").press("Tab");
  await expect(tooltip("默认工作区和受保护的工作区无法单独卸载")).toBeVisible();
  const backendActions = primaryArticle().locator("header").getByRole("group", { name: "后端操作", exact: true });
  await backendActions.getByRole("button", { name: "更多后端操作", exact: true }).press("Shift+Tab");
  const safeRestart = backendActions.getByRole("button", { name: "安全重启后端", exact: true });
  await expect(safeRestart).toBeFocused();
  await expect(tooltip("等待超时会取消重启")).toBeVisible();
  await page.keyboard.press("Escape");

  phase = "cancel";
  const sidebarWasVisible = await sidebar.isVisible();
  if (sidebarWasVisible) await command("workbench.action.toggleSidebarVisibility");
  await expect(sidebar).toBeHidden();
  const before = (await api("/api/gateway/workspaces")).items.find((item) => item.workspace_id === fixture.primaryId);
  await expectRuntimeDiagnostic(before.backend_generation, [fixture.primaryId]);
  await primaryArticle().getByRole("button", { name: "安全重启后端", exact: true }).click();
  const cancelText = await confirm("cancel-singleton");
  await expect(sidebar).toBeHidden();
  if (sidebarWasVisible) await command("workbench.action.toggleSidebarVisibility");
  const afterCancel = (await api("/api/gateway/workspaces")).items.find((item) => item.workspace_id === fixture.primaryId);
  check(before.backend_generation === afterCancel.backend_generation, "取消确认改变了 Backend generation");
  check(result.requests.length === 0, "取消确认发送了生命周期 POST");
  result.cancel = { text: cancelText, generation: afterCancel.backend_generation, lifecycle_posts: 0 };

  phase = "mount";
  await openRuntime(fixture.secondaryId);
  const secondaryArticle = () => panel.locator("article").filter({ has: page.getByText(fixture.secondaryName, { exact: true }) });
  const secondaryActions = () => secondaryArticle().getByRole("listitem").filter({ hasText: fixture.secondaryName })
    .getByRole("group", { name: "工作区操作", exact: true });
  result.joined = await lifecycleResponse("start", () =>
    secondaryActions().getByRole("button", { name: "加载工作区", exact: true }).click(), 200, fixture.secondaryId);
  check(result.joined.status === "started", "单个工作区挂载未成功");
  check(result.joined.backend_generation === before.backend_generation, "挂载重启了共享 Backend");
  check(result.joined.affected_workspace_ids.length === 1
    && result.joined.affected_workspace_ids[0] === fixture.secondaryId, "挂载回执范围不准确");
  await primaryArticle().getByText("已加载 2 个工作区", { exact: true }).waitFor({ state: "visible", timeout: 30_000 });
  await expect(panel.locator("article")).toHaveCount(1);
  const members = panel.getByLabel("后端工作区", { exact: true });
  await expect(members.getByRole("listitem")).toHaveCount(2);
  await expect(members).toContainText(fixture.primaryName);
  await expect(members).toContainText(fixture.secondaryName);
  const filter = panel.getByRole("searchbox", { name: "筛选工作区" });
  await filter.fill(fixture.secondaryName);
  await expect(members.getByRole("listitem")).toHaveCount(1);
  await expect(members).toContainText(fixture.secondaryName);
  await filter.fill("");
  await expect(members.getByRole("listitem")).toHaveCount(2);
  await expectRuntimeDiagnostic(result.joined.backend_generation, [fixture.primaryId, fixture.secondaryId]);
  await page.screenshot({ path: screenshotPath.replace(/\.png$/, "-group.png"), fullPage: true });

  // 本切片沿用原工作区摘要，不新增运行详情 API；只量化这一代表列表。
  result.warm_api_samples = await page.evaluate(async () => {
    const token = (await (await fetch("/api/gateway/auth/local-credential")).json()).data.token;
    const samples = [];
    for (let index = 0; index < 21; index++) {
      const started = performance.now();
      const response = await fetch("/api/gateway/workspaces", { headers: { "X-Local-Token": token } });
      const text = await response.text(), payload = JSON.parse(text);
      if (!response.ok || payload.request_id !== response.headers.get("X-Request-ID")) throw new Error(text);
      samples.push({ elapsed_ms: performance.now() - started, bytes: new TextEncoder().encode(text).length,
        request_id: payload.request_id, count: payload.data.items.length });
    }
    return samples;
  });
  const warm = result.warm_api_samples.slice(1).map(sample => sample.elapsed_ms).sort((a, b) => a - b);
  result.warm_api_budget = { p50: warm[Math.ceil(warm.length * .5) - 1], p95: warm[Math.ceil(warm.length * .95) - 1], max: warm.at(-1) };

  // 保持独立 Gateway 实时订阅；安全重启必须 blocked，force 才能撤销原租约。
  await page.evaluate(async ({ gatewayId, workspaceId }) => {
    const token = (await (await fetch("/api/gateway/auth/local-credential")).json()).data.token;
    const url = new URL("/api/gateway/realtime", location.href);
    url.protocol = location.protocol === "https:" ? "wss:" : "ws:";
    await new Promise((resolve, reject) => {
      const socket = new WebSocket(url);
      const state = { closed: false, chunks: [] };
      window.__managedBackendStream = state;
      socket.onopen = () => socket.send(JSON.stringify({ type: "auth", token }));
      socket.onerror = () => reject(new Error("独立实时订阅连接失败"));
      socket.onclose = () => { state.closed = true; };
      socket.onmessage = ({ data }) => {
        const value = JSON.parse(data);
        if (value.type === "ready") socket.send(JSON.stringify({ type: "subscribe", subscription_id: 1,
          path: "/api/v1/session-catalog/snapshot/events",
          headers: { "X-Backyard-Target-Gateway-Id": gatewayId, "X-Backyard-Workspace-Id": workspaceId } }));
        if (value.type === "event" || value.type === "heartbeat") {
          socket.send(JSON.stringify({ type: "ack", subscription_id: 1, consumed_bytes: new TextEncoder().encode(data).length }));
          if (value.event === "session_navigation") resolve();
        } else if (value.type === "end" || value.type === "error") {
          state.closed = true;
          state.chunks.push(data);
          socket.close();
          reject(new Error(data));
        }
      };
    });
  }, { gatewayId: fixture.gatewayId, workspaceId: fixture.secondaryId });
  // 暂扣导航的真实分页响应，不阻塞后端本身；只扣到管理 POST 发出，
  // 避免安全重启的 drain 等待耗尽导航请求自身超时。
  await openRuntime(fixture.primaryId);
  if (!await sidebar.isVisible()) await command("workbench.action.toggleSidebarVisibility");
  const navigationSessions = Promise.withResolvers(), releaseSessions = Promise.withResolvers();
  const sessionPage = /\/api\/v1\/sessions\?limit=100(?:&|$)/;
  await page.route(sessionPage, async route => {
    const response = await route.fetch();
    check(response.ok(), "真实导航分页读取失败");
    navigationSessions.resolve();
    await releaseSessions.promise;
    await route.fulfill({ response });
  }, { times: 1 });
  const activate = workspaceId => page.evaluate(({ gatewayId, workspaceId }) =>
    globalThis.workbench.commands.executeCommand("backyard.workspace.activate", { gatewayId, workspaceId }),
  { gatewayId: fixture.gatewayId, workspaceId });
  const activating = activate(fixture.secondaryId);
  void activating.catch(() => {});
  await Promise.race([navigationSessions.promise, activating.then(() => { throw new Error("未观察到被暂扣的导航会话分页"); })]);
  await expect(primaryArticle().getByRole("button", { name: "安全重启后端", exact: true })).toBeEnabled();
  const authoritative = await api("/api/gateway/workspaces");
  check(authoritative.active_workspace.workspace_id === fixture.secondaryId, "导航未送达真实 Gateway");
  phase = "blocked";
  const blockedGeneration = result.joined.backend_generation;
  const submittedWhileNavigationPending = page.waitForRequest(request => request.method() === "POST"
    && new URL(request.url()).pathname.endsWith("/runtime/restart-safe"), { timeout: 10_000 });
  const blocked = lifecycleResponse("restart-safe", async () => {
    await primaryArticle().getByRole("button", { name: "安全重启后端", exact: true }).click();
    await confirm("safe");
  });
  void blocked.catch(() => {});
  try {
    await submittedWhileNavigationPending;
    result.runtimeSubmittedBeforeNavigationSessions = true;
  } finally { releaseSessions.resolve(); }
  await activating;
  result.blocked = await blocked;
  await activate(fixture.primaryId);
  check(result.blocked.status === "blocked", "活动订阅 未阻止安全重启");
  check(result.blocked.backend_generation === blockedGeneration, "blocked 改变了 generation");
  check(result.blocked.blockers.some((item) => item.workspace_id === fixture.secondaryId && item.kind === "proxy_stream"),
    "blocker 丢失另一成员的工作区 ID");
  await expect(notifications.getByText(fixture.secondaryId, { exact: false })).toBeVisible();
  await expectRuntimeDiagnostic(blockedGeneration, [fixture.primaryId, fixture.secondaryId]);
  check(!result.requests.some(request => request.path.endsWith("/restart-force")), "blocked 自动触发了强制操作");

  phase = "force";
  await openRuntime(fixture.secondaryId);
  result.forced = await lifecycleResponse("restart-force", async () => {
    await primaryArticle().getByRole("button", { name: "更多后端操作", exact: true }).click();
    // 原生菜单在打开 100ms 后才绑定鼠标释放事件。
    await page.getByRole("menuitem", { name: "强制重启后端", exact: true }).click({ delay: 150 });
    result.force_confirmation = await confirm("force");
  }, 200, fixture.secondaryId);
  check(result.forced.status === "restarted" && result.forced.forced, "强制重启没有成功回执");
  check(result.forced.workspace_id === fixture.secondaryId, "完整组重启替换了用户选择的工作区");
  check(result.forced.backend_generation !== blockedGeneration, "强制重启未切换 generation");
  result.old_stream = await page.evaluate(() => ({
    closed: window.__managedBackendStream.closed,
    chunks: window.__managedBackendStream.chunks,
  }));
  check(result.old_stream.closed && result.old_stream.chunks.some(chunk => ["end", "error"].includes(JSON.parse(chunk).type)),
    "旧订阅 租约未通过真实代理失效");
  await primaryArticle().getByText("已加载 2 个工作区", { exact: true }).waitFor({ state: "visible" });

  // 用户确认期间另一调用方提交新 generation：真实 CAS 必须拒绝旧选择，并刷新镜像。
  phase = "stale-confirmation";
  await openRuntime(fixture.secondaryId);
  await primaryArticle().getByRole("button", { name: "安全重启后端", exact: true }).click();
  await dialog.waitFor({ state: "visible" });
  const oldRequest = groupRequest(result.forced);
  phase = "external-generation-change";
  const advanced = await api(`/api/gateway/workspaces/${fixture.primaryId}/runtime/restart-force`, { method: "POST", body: oldRequest });
  check(advanced.status === "restarted" && advanced.backend_generation !== result.forced.backend_generation,
    "另一调用方未真正推进 generation");
  phase = "stale-confirmation";
  // 暂扣真实 Gateway 的 409，先关闭面板使 React 卸载，再将原回执交给客户端。
  const staleUrl = `**/api/gateway/workspaces/${fixture.secondaryId}/runtime/restart-safe`;
  await page.route(staleUrl, async route => {
    const response = await route.fetch();
    await command("workbench.action.togglePanel");
    await expect(panel).toBeHidden();
    await route.fulfill({ response });
  }, { times: 1 });
  result.stale = await lifecycleResponse("restart-safe", () => confirm("safe"), 409, fixture.secondaryId);
  // 界面显示可读原因，请求 ID 仍由协议和 Gateway 原始诊断关联。
  check(result.stale.detail === "工作区安全重启失败: stage=workspace_restart_safe, error=ValueError, reason=managed Backend generation 已陈旧；重新获取完整组状态",
    "陈旧合同错误阶段或类别不一致");
  await expect(panel).toBeHidden();
  const staleNotice = notifications.locator(".notification-list-item").filter({
    has: page.locator(".notification-list-item-message").filter({ hasText: "managed Backend generation 已陈旧；重新获取完整组状态" }),
  });
  await expect(staleNotice).toHaveCount(1);
  await expect(staleNotice).toBeVisible();
  await staleNotice.hover();
  await staleNotice.getByRole("button", { name: /^展开通知/ }).click();
  const source = staleNotice.locator(".notification-list-item-source");
  await expect(source).toContainText(fixture.gatewayId);
  await expect(source).toContainText(fixture.secondaryName);
  await expect(source).toContainText(fixture.secondaryId);
  await expect(source).not.toContainText(fixture.primaryName);
  result.stale_visible_with_panel_closed = true;
  await openRuntime(fixture.secondaryId);
  await expectRuntimeDiagnostic(advanced.backend_generation, [fixture.primaryId, fixture.secondaryId]);
  const fresh = (await api("/api/gateway/workspaces")).items.find((item) => item.workspace_id === fixture.primaryId);
  check(fresh.backend_generation === advanced.backend_generation && fresh.affected_workspace_ids.length === 2,
    "陈旧提交改变了已公布完整组");

  phase = "unmount";
  await openRuntime(fixture.secondaryId);
  result.removed = await lifecycleResponse("stop", async () => {
    await secondaryActions().getByRole("button", { name: "卸载工作区", exact: true }).click();
    await dialog.waitFor({ state: "visible" });
    const text = await dialog.innerText();
    check(text.includes(fixture.secondaryId) && !text.includes(fixture.primaryId), "停止确认包含无关成员");
    await dialog.getByRole("button", { name: "卸载工作区", exact: true }).click();
  }, 200, fixture.secondaryId);
  check(result.removed.status === "stopped" && result.removed.backend_generation === advanced.backend_generation,
    "单工作区停止没有保留共享 generation");
  const primary = result.removed.workspaces.items.find((item) => item.workspace_id === fixture.primaryId);
  const secondary = result.removed.workspaces.items.find((item) => item.workspace_id === fixture.secondaryId);
  check(primary.status === "ready" && primary.affected_workspace_ids.length === 1, "默认工作区未保持就绪");
  check(secondary.status === "offline" && secondary.backend_generation === null, "退出目标仍保有路由或 owner");

  phase = "delete-member";
  await api(`/api/gateway/workspaces/${fixture.secondaryId}/runtime/start`, { method: "POST" });
  if (!await sidebar.isVisible()) await command("workbench.action.toggleSidebarVisibility");
  const row = page.getByTestId(`workspace-node-${gatewayWorkspaceKey({ gatewayId: fixture.gatewayId, workspaceId: fixture.secondaryId })}`);
  await row.waitFor({ state: "visible", timeout: 30_000 });
  await row.click({ button: "right" });
  await page.getByRole("menuitem", { name: "移除工作区登记", exact: true }).click();
  const deleteDialog = page.getByRole("dialog").filter({ has: page.locator(".workspace-dialog-actions") });
  await deleteDialog.waitFor({ state: "visible" });
  const deleteText = await deleteDialog.innerText();
  check(deleteText.includes(fixture.secondaryName) && !deleteText.includes(fixture.primaryName), "删除确认误含 sibling");
  const deletePending = page.waitForResponse((response) => response.request().method() === "DELETE"
    && new URL(response.url()).pathname === `/api/gateway/workspaces/${fixture.secondaryId}`, { timeout: 120_000 });
  await deleteDialog.getByRole("button", { name: "移除", exact: true }).click();
  const deleteResponse = await deletePending;
  check(deleteResponse.status() === 200, `删除成员 HTTP ${deleteResponse.status()}: ${await deleteResponse.text()}`);
  const deleteBody = deleteResponse.request().postDataJSON();
  check(deleteBody === null, "安全删除不应发送整组确认");
  result.deleted = { workspaces: (await deleteResponse.json()).data, request: deleteBody, confirmation: deleteText };
  check(!result.deleted.workspaces.items.some((item) => item.workspace_id === fixture.secondaryId), "删除成功仍保留目标登记");
  await row.waitFor({ state: "hidden", timeout: 30_000 });
  for (const action of ["mount", "blocked", "force", "stale-confirmation", "unmount"]) {
    check(result.requests.filter(request => request.phase === action).length === 1, `${action} 未按完整组只提交一次`);
  }
  check(result.errors.length === 0, `页面异常: ${result.errors.join("; ")}`);
  // 保留相同预算；先拿到完整功能证据，再报告独立的性能断言。
  phase = "warm-api-budget";
  check(result.warm_api_budget.p95 <= 500 && result.warm_api_budget.max <= 1500, JSON.stringify(result.warm_api_budget));
  await page.screenshot({ path: screenshotPath, fullPage: true });
} catch (error) {
  failure = error;
  result.failure = { phase, message: error.message };
} finally {
  const errors = failure ? [failure] : [];
  try {
    if (page) {
      result.page = await page.locator(".native-session-navigation").innerText();
      await page.screenshot({ path: screenshotPath, fullPage: true });
    }
    await writeFile(resultPath, JSON.stringify(result, null, 2) + "\n");
  } catch (error) { errors.push(error); }
  try { await scope.close(); } catch (error) { errors.push(error); }
  if (errors.length) throw new AggregateError(errors, "Backend 运行时 Web 验收失败");
}
