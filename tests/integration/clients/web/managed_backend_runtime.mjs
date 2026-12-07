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
const baseUrl = required("BOXTEAM_BROWSER_BASE_URL");
const fixture = JSON.parse(required("BOXTEAM_BROWSER_FIXTURE"));
const resultPath = required("BOXTEAM_BROWSER_RESULT_PATH");
const screenshotPath = required("BOXTEAM_BROWSER_SCREENSHOT_PATH");
const scope = TestRunContext.fromTestFile("tests/integration/clients/web/test_managed_backend_runtime.py");
const result = { classification: "Integration", provider_boundary: "OpenAI HTTP stub", route_stubs: [],
  requests: [], errors: [], warm_api_samples: [], cancel: null, joined: null, blocked: null, forced: null, stale: null, removed: null, empty_exit: null, deleted: null };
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
        request_id: response.headers()["x-request-id"], gateway_id: request.headers()["x-boxteam-target-gateway-id"],
        workspace_id: request.headers()["x-boxteam-workspace-id"] });
    }
  });
  async function api(path, { method = "GET", body, expected = 200 } = {}) {
    const output = await page.evaluate(async ({ path, method, body, gatewayId, primaryId }) => {
      const credential = await fetch("/api/gateway/auth/local-credential");
      const token = (await credential.json()).data.token;
      const response = await fetch(path, {
        method, credentials: "include",
        headers: { "X-Local-Token": token, "X-BoxTeam-Target-Gateway-Id": gatewayId,
          "X-BoxTeam-Workspace-Id": path.match(/\/workspaces\/([^/]+)/)?.[1] ?? primaryId,
          ...(body ? { "Content-Type": "application/json" } : {}) },
        ...(body ? { body: JSON.stringify(body) } : {}),
      });
      return { status: response.status, payload: await response.json(), requestId: response.headers.get("X-Request-ID") };
    }, { path, method, body, gatewayId: fixture.gatewayId, primaryId: fixture.primaryId });
    check(output.status === expected, `真实 Gateway HTTP ${output.status}: ${JSON.stringify(output.payload)}`);
    check(output.requestId === output.payload.request_id, "Gateway 请求 ID 不一致");
    return output.payload.data;
  }
  const panel = page.getByRole("region", { name: "托管 Backend 运行时", exact: true });
  const dialog = page.getByRole("dialog").filter({ has: page.locator(".workspace-dialog-actions") });
  async function openRuntime() {
    await expect(page.locator("#workbench .monaco-workbench")).toBeVisible();
    const started = performance.now();
    await page.evaluate(gatewayId => globalThis.workbench.commands.executeCommand("boxteam.gateway.runtime", gatewayId), fixture.gatewayId);
    await expect(panel).toBeVisible();
    await expect(primaryArticle().getByRole("button", { name: "复制运行时诊断" })).toBeVisible();
    result.first_available_ms ??= performance.now() - started;
  }
  const primaryArticle = () => panel.locator("article").filter({ has: page.locator("h2").filter({ hasText: fixture.primaryName }) }).first();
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
    check(text.includes(fixture.primaryId), "完整组确认缺少默认成员 ID");
    if (action !== "cancel-singleton") check(text.includes(fixture.secondaryId), "完整组确认缺少另一成员 ID");
    if (action === "force") check(text.includes("interrupted"), "强制确认缺少持久化中断说明");
    if (action.startsWith("cancel")) await dialog.getByRole("button", { name: "取消", exact: true }).click();
    else await dialog.getByRole("button", { name: action === "force" ? "强制重启" : "安全重启", exact: true }).click();
    await dialog.waitFor({ state: "hidden" });
    return text;
  }
  async function lifecycleResponse(action, trigger, expected = 200) {
    const pending = page.waitForResponse((response) => response.request().method() === "POST"
      && new URL(response.url()).pathname === `/api/gateway/workspaces/${fixture.primaryId}/runtime/${action}`,
    { timeout: 120_000 });
    await trigger();
    const response = await pending;
    const payload = await response.json();
    check(response.status() === expected, `生命周期请求 ${response.status()}: ${JSON.stringify(payload)}`);
    check(response.headers()["x-request-id"] === payload.request_id, "生命周期响应请求 ID 不一致");
    check(response.request().headers()["x-boxteam-target-gateway-id"] === fixture.gatewayId
      && response.request().headers()["x-boxteam-workspace-id"] === fixture.primaryId, "生命周期请求 owner 改变");
    return payload.data ?? payload;
  }
  function groupRequest(snapshot) {
    return { expected_backend_generation: snapshot.backend_generation, expected_workspace_ids: snapshot.affected_workspace_ids };
  }
  await page.goto(new URL("/", baseUrl).href, { waitUntil: "domcontentloaded", timeout: 30_000 });
  await page.reload({ waitUntil: "domcontentloaded" });
  result.initialization = { health: await api("/api/gateway/health"),
    workspaces: await api("/api/gateway/workspaces"), workspace: await api("/api/v1/workspace") };
  check(result.initialization.health.gateway_id === fixture.gatewayId
    && result.initialization.workspaces.active_workspace.workspace_id === fixture.primaryId
    && result.initialization.workspace.workspace_id === fixture.primaryId, "初始化链路 owner 不一致");
  await openRuntime();
  await primaryArticle().getByRole("button", { name: "安全重启", exact: true }).waitFor({ state: "visible" });

  phase = "cancel";
  const before = (await api("/api/gateway/workspaces")).items.find((item) => item.workspace_id === fixture.primaryId);
  await expectRuntimeDiagnostic(before.backend_generation, [fixture.primaryId]);
  await primaryArticle().getByRole("button", { name: "安全重启", exact: true }).click();
  const cancelText = await confirm("cancel-singleton");
  const afterCancel = (await api("/api/gateway/workspaces")).items.find((item) => item.workspace_id === fixture.primaryId);
  check(before.backend_generation === afterCancel.backend_generation, "取消确认改变了 Backend generation");
  check(result.requests.length === 0, "取消确认发送了生命周期 POST");
  result.cancel = { text: cancelText, generation: afterCancel.backend_generation, lifecycle_posts: 0 };

  phase = "desired-join";
  await primaryArticle().getByRole("button", { name: "调整成员", exact: true }).click();
  const defaultCheckbox = primaryArticle().getByRole("checkbox", { name: new RegExp(fixture.primaryName) });
  check(await defaultCheckbox.isDisabled(), "默认成员可被移出");
  await primaryArticle().getByRole("checkbox", { name: fixture.secondaryName, exact: true }).check();
  result.joined = await lifecycleResponse("restart-safe", async () => {
    await primaryArticle().getByRole("button", { name: "确认安全重启所选成员", exact: true }).click();
    await confirm("safe");
  });
  check(result.joined.status === "restarted", "成员合并未成功");
  check(result.joined.affected_workspace_ids.length === 2, "合并没有返回完整 affected 集合");
  await primaryArticle().getByText("运行中 · 共享 2 个工作区", { exact: true }).waitFor({ state: "visible", timeout: 30_000 });
  await expect(panel.locator("article")).toHaveCount(1);
  const members = primaryArticle().getByLabel("当前完整成员", { exact: true });
  await expect(members.getByRole("listitem")).toHaveCount(2);
  await expect(members).toContainText(fixture.primaryName);
  await expect(members).toContainText(fixture.secondaryName);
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
  check(result.warm_api_budget.p95 <= 500 && result.warm_api_budget.max <= 1500, JSON.stringify(result.warm_api_budget));

  // 保持真实 Gateway SSE 引用；安全重启必须 blocked，force 在 durable 中断后撤销旧租约。
  await page.evaluate(async ({ gatewayId, workspaceId }) => {
    const token = (await (await fetch("/api/gateway/auth/local-credential")).json()).data.token;
    const controller = new AbortController();
    const response = await fetch("/api/v1/session-catalog/events/stream", {
      headers: { "X-Local-Token": token, "X-BoxTeam-Target-Gateway-Id": gatewayId, "X-BoxTeam-Workspace-Id": workspaceId }, signal: controller.signal,
    });
    if (!response.ok || !response.body) throw new Error(`SSE 连接失败 ${response.status}`);
    const state = { controller, chunks: [], closed: false };
    window.__managedBackendStream = state;
    state.reader = response.body.getReader();
    state.consume = (async () => {
      try {
        while (true) {
          const { done, value } = await state.reader.read();
          if (done) break;
          state.chunks.push(new TextDecoder().decode(value));
        }
      } finally { state.closed = true; }
    })();
  }, { gatewayId: fixture.gatewayId, workspaceId: fixture.secondaryId });
  phase = "blocked";
  const blockedGeneration = result.joined.backend_generation;
  result.blocked = await lifecycleResponse("restart-safe", async () => {
    await primaryArticle().getByRole("button", { name: "安全重启", exact: true }).click();
    await confirm("safe");
  });
  check(result.blocked.status === "blocked", "活动 SSE 未阻止安全重启");
  check(result.blocked.backend_generation === blockedGeneration, "blocked 改变了 generation");
  check(result.blocked.blockers.some((item) => item.workspace_id === fixture.secondaryId && item.kind === "proxy_stream"),
    "blocker 丢失另一成员的工作区 ID");
  await panel.getByRole("alert").filter({ hasText: fixture.secondaryId }).waitFor({ state: "visible" });
  await expectRuntimeDiagnostic(blockedGeneration, [fixture.primaryId, fixture.secondaryId]);
  check(!result.requests.some(request => request.path.endsWith("/restart-force")), "blocked 自动触发了强制操作");

  phase = "force";
  result.forced = await lifecycleResponse("restart-force", async () => {
    await primaryArticle().getByRole("button", { name: "强制重启", exact: true }).click();
    result.force_confirmation = await confirm("force");
  });
  check(result.forced.status === "restarted" && result.forced.forced, "强制重启没有成功回执");
  check(result.forced.backend_generation !== blockedGeneration, "强制重启未切换 generation");
  result.old_stream = await page.evaluate(() => ({
    closed: window.__managedBackendStream.closed,
    chunks: window.__managedBackendStream.chunks,
  }));
  check(result.old_stream.closed && result.old_stream.chunks.join("").includes("gateway-route-invalidated"),
    "旧 SSE 租约未通过真实代理失效");
  await primaryArticle().getByText("运行中 · 共享 2 个工作区", { exact: true }).waitFor({ state: "visible" });

  // 用户确认期间另一调用方提交新 generation：真实 CAS 必须拒绝旧选择，并刷新镜像。
  phase = "stale-confirmation";
  await primaryArticle().getByRole("button", { name: "调整成员", exact: true }).click();
  await primaryArticle().getByRole("checkbox", { name: fixture.secondaryName, exact: true }).uncheck();
  await primaryArticle().getByRole("button", { name: "确认安全重启所选成员", exact: true }).click();
  await dialog.waitFor({ state: "visible" });
  const oldRequest = groupRequest(result.forced);
  phase = "external-generation-change";
  const advanced = await api(`/api/gateway/workspaces/${fixture.primaryId}/runtime/restart-force`, { method: "POST", body: oldRequest });
  check(advanced.status === "restarted" && advanced.backend_generation !== result.forced.backend_generation,
    "另一调用方未真正推进 generation");
  phase = "stale-confirmation";
  result.stale = await lifecycleResponse("restart-safe", () => confirm("safe"), 409);
  // 现行公开错误只携带阶段和异常类别；Python 通过同一 request_id 核验原始 generation 诊断。
  check(result.stale.detail === "工作区安全重启失败: stage=workspace_restart_safe, error=ValueError",
    "陈旧合同错误阶段或类别不一致");
  await panel.getByRole("alert").waitFor({ state: "visible" });
  await expect(panel.getByRole("alert")).toContainText(result.stale.request_id);
  await expect(panel.getByRole("alert")).toContainText(fixture.gatewayId);
  const fresh = (await api("/api/gateway/workspaces")).items.find((item) => item.workspace_id === fixture.primaryId);
  check(fresh.backend_generation === advanced.backend_generation && fresh.affected_workspace_ids.length === 2,
    "陈旧提交改变了已公布完整组");

  phase = "desired-remove";
  await primaryArticle().getByRole("button", { name: "调整成员", exact: true }).click();
  await primaryArticle().getByRole("checkbox", { name: fixture.secondaryName, exact: true }).uncheck();
  result.removed = await lifecycleResponse("restart-safe", async () => {
    await primaryArticle().getByRole("button", { name: "确认安全重启所选成员", exact: true }).click();
    await confirm("safe");
  });
  check(result.removed.status === "restarted", "完整 desired 成员移出失败");
  const primary = result.removed.workspaces.items.find((item) => item.workspace_id === fixture.primaryId);
  const secondary = result.removed.workspaces.items.find((item) => item.workspace_id === fixture.secondaryId);
  check(primary.status === "ready" && primary.affected_workspace_ids.length === 1, "默认成员未保持就绪 singleton");
  check(secondary.status === "offline", "移出成员的辅助服务没有关闭");
  check(result.removed.affected_workspace_ids.includes(fixture.secondaryId), "移出成员没有纳入 affected 回执");
  // 非默认 singleton 的发起成员可以全部退出；页面消费 stopped 并保持注册项离线。
  phase = "empty-exit";
  await api(`/api/gateway/workspaces/${fixture.secondaryId}/runtime/start`, { method: "POST" });
  await page.reload({ waitUntil: "domcontentloaded" });
  await openRuntime();
  const secondaryArticle = () => panel.locator("article").filter({ has: page.locator("h2").filter({ hasText: fixture.secondaryName }) }).first();
  await secondaryArticle().getByText("运行中 · 共享 1 个工作区", { exact: true }).waitFor({ state: "visible", timeout: 30_000 });
  await secondaryArticle().getByRole("button", { name: "调整成员", exact: true }).click();
  const initiatingCheckbox = secondaryArticle().getByRole("checkbox", { name: fixture.secondaryName, exact: true });
  check(!(await initiatingCheckbox.isDisabled()), "非默认发起成员仍被禁止退出");
  await initiatingCheckbox.uncheck();
  const emptyPending = page.waitForResponse((response) => response.request().method() === "POST"
    && new URL(response.url()).pathname === `/api/gateway/workspaces/${fixture.secondaryId}/runtime/restart-safe`, { timeout: 120_000 });
  await secondaryArticle().getByRole("button", { name: "排空并退出全部成员", exact: true }).click();
  await dialog.waitFor({ state: "visible" });
  check((await dialog.innerText()).includes(fixture.secondaryId), "空目标确认缺少发起成员");
  await dialog.getByRole("button", { name: "关闭并退出", exact: true }).click();
  const emptyResponse = await emptyPending;
  check(emptyResponse.status() === 200, `空目标退出 HTTP ${emptyResponse.status()}`);
  result.empty_exit = (await emptyResponse.json()).data;
  check(result.empty_exit.status === "stopped", "空目标退出没有 stopped 回执");
  check((await api("/api/gateway/workspaces")).items.find((item) => item.workspace_id === fixture.secondaryId).backend_generation === null,
    "空目标退出仍保有 owner");
  await dialog.waitFor({ state: "hidden" });

  // 真实主窗口删除入口提交最后成员的完整合同，成功后从权威列表收敛。
  phase = "delete-last-member";
  await api(`/api/gateway/workspaces/${fixture.secondaryId}/runtime/start`, { method: "POST" });
  await page.evaluate(() => globalThis.workbench.commands.executeCommand("workbench.action.closeActiveEditor"));
  const row = page.getByTestId(`workspace-node-${gatewayWorkspaceKey({ gatewayId: fixture.gatewayId, workspaceId: fixture.secondaryId })}`);
  await row.waitFor({ state: "visible", timeout: 30_000 });
  await row.click({ button: "right" });
  await page.getByRole("menuitem", { name: "移除工作区登记", exact: true }).click();
  await dialog.waitFor({ state: "visible" });
  const deleteText = await dialog.innerText();
  check(deleteText.includes(fixture.secondaryId) && deleteText.includes("最后成员退出"), "删除确认未展示最后成员完整影响");
  const deletePending = page.waitForResponse((response) => response.request().method() === "DELETE"
    && new URL(response.url()).pathname === `/api/gateway/workspaces/${fixture.secondaryId}`, { timeout: 120_000 });
  await dialog.getByRole("button", { name: "删除", exact: true }).click();
  const deleteResponse = await deletePending;
  check(deleteResponse.status() === 200, `删除最后成员 HTTP ${deleteResponse.status()}: ${await deleteResponse.text()}`);
  const deleteBody = deleteResponse.request().postDataJSON();
  check(deleteBody.expected_workspace_ids.length === 1 && deleteBody.expected_workspace_ids[0] === fixture.secondaryId
    && deleteBody.desired_workspace_ids.length === 0, "Web DELETE 丢失完整 singleton/显式空目标");
  result.deleted = { workspaces: (await deleteResponse.json()).data, request: deleteBody, confirmation: deleteText };
  check(!result.deleted.workspaces.items.some((item) => item.workspace_id === fixture.secondaryId), "删除成功仍保留目标登记");
  await row.waitFor({ state: "hidden", timeout: 30_000 });
  for (const action of ["desired-join", "blocked", "force", "stale-confirmation", "desired-remove"]) {
    check(result.requests.filter(request => request.phase === action).length === 1, `${action} 未按完整组只提交一次`);
  }
  check(result.errors.length === 0, `页面异常: ${result.errors.join("; ")}`);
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
