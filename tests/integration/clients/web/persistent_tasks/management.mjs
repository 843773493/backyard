import assert from "node:assert/strict";
import { writeFile } from "node:fs/promises";
import path from "node:path";
import { chromium } from "playwright";
import { expect } from "playwright/test";
import { openWorkbench, selectThread, sessionTasks, persistentTasksPanel } from "./workbench.mjs";

const fixture = JSON.parse(process.env.BACKYARD_BROWSER_FIXTURE);
const artifacts = process.env.BACKYARD_BROWSER_ARTIFACTS;
assert(artifacts, "必须指定浏览器产物目录");
const browser = await chromium.launch({ executablePath: process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH, headless: true });
let context;
let page;
try {
  context = await browser.newContext({ viewport: { width: 1600, height: 1050 } });
  page = await context.newPage();
  const errors = [];
  page.on("pageerror", (error) => errors.push(String(error)));
  await openWorkbench(page, fixture.baseUrl);
  const thread = await selectThread(page, fixture.owner, 0);
  const initialization = await page.evaluate(async (expectedOwner) => {
    const credential = await fetch("/api/gateway/auth/local-credential");
    assertResponse(credential);
    const headers = { "X-Local-Token": (await credential.json()).data.token };
    let owner;
    const results = [];
    for (const url of ["/api/gateway/health", "/api/gateway/workspaces", "/api/v1/workspace"]) {
      const response = await fetch(url, { headers });
      assertResponse(response);
      const body = await response.json();
      if (url === "/api/gateway/health" && body.data.gateway_id !== expectedOwner.gatewayId) throw new Error("Gateway归属不一致");
      if (url === "/api/v1/workspace" && body.data.workspace_id !== expectedOwner.workspaceId) throw new Error("工作区UUID不一致");
      if (url === "/api/gateway/workspaces") {
        owner = body.data.items.find((item) => item.gateway_id === expectedOwner.gatewayId && item.workspace_id === expectedOwner.workspaceId);
        if (!owner) throw new Error("Gateway未登记测试目标");
        headers["X-Backyard-Workspace-Id"] = owner.workspace_id;
        headers["X-Backyard-Target-Gateway-Id"] = owner.gateway_id;
      }
      results.push({ url, requestId: response.headers.get("x-request-id"), bodyRequestId: body.request_id });
    }
    return results;
    function assertResponse(response) { if (!response.ok) throw new Error(`产品初始化失败：${response.status}`); }
  }, fixture.owner);
  initialization.forEach((item) => { assert(item.requestId); assert.equal(item.requestId, item.bodyRequestId); });
  let panel = await persistentTasksPanel(page);
  await panel.getByRole("button", { name: /同一owner的暂停目标/ }).waitFor();
  // 五类入口使用现有Goal视图或同一组件表单；切换模板不创建后台任务。
  await panel.getByRole("button", { name: "新建任务", exact: true }).click();
  const templates = panel.getByRole("region", { name: "选择任务类型", exact: true });
  for (const title of ["Goal", "定时执行", "脚本条件", "模型判断", "自定义"]) assert.equal(await templates.getByRole("button", { name: title, exact: true }).count(), 1);
  await templates.getByRole("button", { name: "Goal", exact: true }).click();
  await page.getByRole("region", { name: "当前会话目标", exact: true }).getByText("同一owner的暂停目标", { exact: true }).waitFor();
  const goalCard = page.getByRole("region", { name: "当前会话目标", exact: true });
  await goalCard.getByRole("button", { name: "编辑", exact: true }).click();
  const goalEditor = page.getByRole("dialog", { name: "编辑会话目标", exact: true });
  const objective = goalEditor.getByRole("textbox");
  await expect(objective).toHaveValue("同一owner的暂停目标");
  await objective.fill("同一owner的编辑目标");
  await goalEditor.getByRole("button", { name: "保存会话目标", exact: true }).click();
  await panel.getByRole("button", { name: /同一owner的编辑目标/ }).waitFor();
  const editorTabs = page.locator(".editor-group-container .tab[role=tab]");
  const initialTabCount = await editorTabs.count();
  const status = thread.getByTestId("thread-status");
  const tasksTrigger = status.locator("button[data-status-section=tasks]");
  await expect(tasksTrigger).toHaveAttribute("aria-expanded", "false");
  await tasksTrigger.hover();
  await expect(page.getByRole("tooltip").filter({ hasText: "打开会话任务" })).toBeVisible();
  await tasksTrigger.click();
  await status.locator(".composer-task-row").filter({ hasText: "同一owner的编辑目标" })
    .getByRole("button", { name: "同一owner的编辑目标", exact: true }).click();
  let linked = thread.getByRole("region", { name: "当前会话关联任务", exact: true });
  await expect(thread.getByRole("tab", { name: "任务", exact: true })).toHaveAttribute("aria-selected", "true");
  const goalHistory = linked.locator(".persistent-task-detail").getByRole("heading", { name: "运行记录", exact: true });
  await expect(goalHistory).toBeVisible();
  await expect(editorTabs).toHaveCount(initialTabCount);
  await page.screenshot({ path: path.join(artifacts, "composer-task-details.png") });
  await tasksTrigger.click({ button: "right" });
  await expect(tasksTrigger).toHaveAttribute("aria-expanded", "true");
  await page.getByRole("menuitem", { name: "打开会话任务", exact: true }).click({ delay: 120 });
  await expect(goalHistory).toHaveCount(0);
  await linked.getByRole("region", { name: "当前会话目标", exact: true }).getByText("同一owner的编辑目标", { exact: true }).waitFor();
  for (const [title, field] of [["脚本条件", "程序"], ["模型判断", "判断说明"], ["自定义", "触发方式"]]) {
    await panel.getByRole("button", { name: "新建任务", exact: true }).click();
    await panel.getByRole("region", { name: "选择任务类型", exact: true }).getByRole("button", { name: title, exact: true }).click();
    const form = panel.getByRole("form", { name: "创建任务" });
    await form.getByLabel(field, { exact: true }).waitFor();
    if (title === "自定义") {
      assert.equal(await form.getByLabel("触发方式", { exact: true }).inputValue(), "builtin.manual");
      assert.equal(await form.locator("details").getAttribute("open"), "");
    } else assert.equal(await form.getByLabel("启用附加条件", { exact: true }).isChecked(), true);
    await form.getByRole("button", { name: "取消编辑", exact: true }).click();
  }
  await panel.getByRole("button", { name: "新建任务", exact: true }).click();
  await panel.getByRole("region", { name: "选择任务类型", exact: true }).getByRole("button", { name: "定时执行", exact: true }).click();
  let form = panel.getByRole("form", { name: "创建任务" });
  assert.equal(await form.getByLabel("启用附加条件", { exact: true }).isChecked(), false);
  assert.equal(await form.getByLabel("判断方式", { exact: true }).count(), 0);
  await form.getByLabel("任务名称", { exact: true }).fill("浏览器创建的任务");
  await form.getByLabel("间隔（秒）", { exact: true }).fill("3600");
  await form.getByLabel("任务执行线程链接", { exact: true }).fill(fixture.targetUri);
  await form.getByLabel("提示内容", { exact: true }).fill("浏览器创建的提示正文");
  await form.getByLabel("动作", { exact: true }).selectOption("context_only");
  const created = page.waitForResponse((response) => new URL(response.url()).pathname === "/api/v1/persistent-tasks" && response.request().method() === "POST");
  await form.getByRole("button", { name: "保存任务", exact: true }).click();
  const createdResponse = await created;
  assert.equal(createdResponse.status(), 200);
  const createdBody = await createdResponse.json();
  assert.equal(createdBody.data.configuration.condition.type_id, "builtin.always");
  assert.equal(createdBody.data.configuration.condition.version, "1");
  assert.equal(createdResponse.headers()["x-request-id"], createdBody.request_id);
  const taskId = createdBody.data.task_id;
  await panel.getByRole("button", { name: "仅检查条件", exact: true }).click();
  await panel.getByText("仅检查条件 · 检查已结束", { exact: true }).waitFor();
  assert.equal(await panel.getByText("内容已保存，尚未确认进入模型请求", { exact: true }).count(), 0);
  await panel.getByRole("button", { name: "编辑任务", exact: true }).click();
  form = panel.getByRole("form", { name: "编辑任务" });
  await form.getByLabel("启用附加条件", { exact: true }).check();
  await form.getByLabel("判断方式", { exact: true }).selectOption("builtin.rule");
  await form.getByLabel("输入 JSON Pointer", { exact: true }).fill("/trigger/type");
  await form.getByLabel("比较值（JSON）", { exact: true }).fill('"manual"');
  await form.getByLabel("提示内容", { exact: true }).fill("浏览器编辑后的提示正文");
  const updated = page.waitForResponse((response) => new URL(response.url()).pathname === `/api/v1/persistent-tasks/${taskId}` && response.request().method() === "PUT");
  await form.getByRole("button", { name: "保存任务", exact: true }).click();
  const updatedResponse = await updated;
  assert.equal(updatedResponse.status(), 200);
  const updatedTask = (await updatedResponse.json()).data;
  assert.equal(updatedTask.task_id, taskId);
  assert.equal(updatedTask.next_run_at, createdBody.data.next_run_at);
  assert.deepEqual(updatedTask.configuration.trigger, createdBody.data.configuration.trigger);
  await panel.getByRole("button", { name: "立即检查并按条件执行", exact: true }).click();
  await panel.getByText("内容已保存，尚未确认进入模型请求", { exact: false }).waitFor();
  const deliveredRow = panel.locator(".persistent-task-runs > li").filter({ hasText: "内容已保存，尚未确认进入模型请求" });
  const inspected = page.waitForResponse((response) => new URL(response.url()).pathname.startsWith(`/api/v1/persistent-tasks/${taskId}/runs/`));
  await deliveredRow.getByRole("button", { name: "查看运行详情", exact: true }).click();
  const inspectedResponse = await inspected;
  assert.equal(inspectedResponse.status(), 200);
  const detail = (await inspectedResponse.json()).data;
  assert.equal(detail.run.definition_revision, 2);
  assert.equal(detail.configuration.context.content, "浏览器编辑后的提示正文");
  assert(detail.action_content.includes("浏览器编辑后的提示正文"));
  assert.equal(detail.consumption, null);
  await deliveredRow.getByText("尚无输入进入派发请求的证据。", { exact: true }).waitFor();
  const decisionResult = deliveredRow.locator("details").filter({ has: page.locator("summary", { hasText: "结构化判断结果" }) });
  await decisionResult.locator("summary").click();
  assert.deepEqual(JSON.parse(await decisionResult.locator("pre").innerText()), { pointer: "/trigger/type", found: true, actual: "manual", expected: "manual" });
  await page.screenshot({ path: path.join(artifacts, "run-detail.png"), fullPage: true });
  await deliveredRow.getByRole("button", { name: "打开任务执行线程", exact: true }).click();
  // 模拟另一真实客户端在本次请求发出后编辑；原请求继续到后端产生真实409。
  let conflict = false;
  await page.route(`**/persistent-tasks/${taskId}/control`, async (route) => {
    const headers = await route.request().allHeaders();
    delete headers["content-length"];
    delete headers.host;
    const current = await context.request.get(`${fixture.baseUrl}/api/v1/persistent-tasks/${taskId}`, { headers });
    assert.equal(current.status(), 200);
    const task = (await current.json()).data;
    const changed = await context.request.put(`${fixture.baseUrl}/api/v1/persistent-tasks/${taskId}`, { headers, data: { expected_revision: task.revision, configuration: { ...task.configuration, name: "另一客户端修改的任务" } } });
    assert.equal(changed.status(), 200);
    conflict = true;
    await route.continue();
  }, { times: 1 });
  const rejected = page.waitForResponse((response) => new URL(response.url()).pathname.endsWith(`/${taskId}/control`) && response.status() === 409);
  await panel.getByRole("button", { name: "暂停任务", exact: true }).click();
  await rejected;
  await panel.getByRole("alert").filter({ hasText: /revision/ }).waitFor();
  await panel.getByRole("heading", { name: "另一客户端修改的任务", exact: true }).waitFor();
  await panel.getByRole("button", { name: "暂停任务", exact: true }).click();
  await panel.getByRole("button", { name: "恢复任务", exact: true }).click();
  await panel.getByRole("button", { name: "暂停任务", exact: true }).waitFor();
  await panel.getByText("更多操作", { exact: true }).click();
  await panel.getByRole("button", { name: "终止任务", exact: true }).click();
  await page.getByRole("dialog").getByRole("button", { name: "终止任务", exact: true }).click();
  await expect(panel.getByRole("button", { name: "保留在当前列表", exact: true })).toBeVisible();
  await page.evaluate(() => globalThis.backyardWorkbenchLifecycle.prepareToClose());
  await page.reload({ waitUntil: "domcontentloaded" });
  // 不重新执行打开面板命令，验证原版存储恢复当前工作区的持久任务入口。
  panel = page.locator('.native-workspace-panel-content:not([hidden])').getByRole("region", { name: "工作区任务", exact: true });
  await expect(panel).toBeVisible();
  await panel.getByRole("button", { name: "历史", exact: true }).click();
  await panel.getByRole("button", { name: /另一客户端修改的任务/ }).click();
  assert.match(await panel.innerText(), /已终止/);
  await panel.getByRole("button", { name: "当前", exact: true }).click();
  await panel.getByRole("button", { name: /同一owner的编辑目标/ }).click();
  await panel.getByRole("region", { name: "当前会话目标", exact: true }).getByText("同一owner的编辑目标", { exact: true }).waitFor();
  linked = await sessionTasks(page, fixture.owner, 0);
  await linked.getByRole("button", { name: "历史", exact: true }).click();
  await linked.getByRole("button", { name: "另一客户端修改的任务", exact: true }).click();
  await linked.getByRole("heading", { name: "另一客户端修改的任务", exact: true }).waitFor();
  // 切换会话重建原owner镜像；读取失败不能显示成“没有任务”。
  linked = await sessionTasks(page, fixture.otherOwner, 0);
  await linked.getByText("没有符合条件的当前任务", { exact: true }).waitFor();
  assert.equal(await linked.getByRole("button", { name: "另一客户端修改的任务", exact: true }).count(), 0);
  linked = await sessionTasks(page, fixture.owner, 0);
  await linked.getByRole("button", { name: "返回任务列表", exact: true }).click();
  await linked.getByRole("button", { name: "历史", exact: true }).click();
  await linked.getByRole("button", { name: "另一客户端修改的任务", exact: true }).waitFor();
  await page.route(url => url.pathname === "/api/v1/persistent-tasks" && url.searchParams.get("session_id") === fixture.owner.sessionId,
    route => route.abort("failed"), { times: 1 });
  await linked.getByRole("button", { name: "刷新任务", exact: true }).click();
  await linked.getByRole("alert").waitFor();
  assert.equal(await linked.getByText("没有符合条件的已结束任务", { exact: true }).count(), 0);
  await linked.getByRole("button", { name: "刷新任务", exact: true }).click();
  await linked.getByRole("button", { name: "另一客户端修改的任务", exact: true }).waitFor();
  await linked.getByRole("button", { name: "另一客户端修改的任务", exact: true }).click();
  await linked.getByRole("heading", { name: "另一客户端修改的任务", exact: true }).waitFor();
  // 同一 Thread 在两个原版编辑器组中各持有资源视图，任务事实仍来自同一后端。
  await page.evaluate(() => globalThis.workbench.commands.executeCommand("workbench.action.splitEditorRight"));
  await expect(page.locator(".editor-group-container")).toHaveCount(2);
  let right = await sessionTasks(page, fixture.owner, 1);
  await right.getByRole("button", { name: "运行记录", exact: true }).click();
  await right.getByRole("region", { name: "当前会话目标", exact: true }).getByText("同一owner的编辑目标", { exact: true }).waitFor();
  await expect(linked.getByRole("heading", { name: "另一客户端修改的任务", exact: true })).toBeVisible();
  right = await sessionTasks(page, fixture.otherOwner, 1);
  await right.getByText("没有符合条件的当前任务", { exact: true }).waitFor();
  await expect(right.getByRole("button", { name: "另一客户端修改的任务", exact: true })).toHaveCount(0);
  await expect(linked.getByRole("heading", { name: "另一客户端修改的任务", exact: true })).toBeVisible();
  const splitOwners = { primary: fixture.owner, other: fixture.otherOwner };
  assert(conflict);
  assert.deepEqual(errors, []);
  await page.screenshot({ path: path.join(artifacts, "task-management.png"), fullPage: true });
  await writeFile(path.join(artifacts, "actual.json"), JSON.stringify({ taskId, initialization, conflict, splitOwners, noPageErrors: true }, null, 2));
} catch (error) {
  if (page) {
    await page.screenshot({ path: path.join(artifacts, "failure.png"), fullPage: true });
    await writeFile(path.join(artifacts, "failure.html"), await page.content());
  }
  throw error;
} finally {
  try { await context?.close(); } finally { await browser.close(); }
}
