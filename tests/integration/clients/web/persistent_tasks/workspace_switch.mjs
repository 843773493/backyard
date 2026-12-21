import assert from "node:assert/strict";
import { writeFile } from "node:fs/promises";
import path from "node:path";
import { chromium } from "playwright";
import { expect } from "playwright/test";
import { openWorkbench, sessionTasks, persistentTasksPanel } from "./workbench.mjs";

const fixture = JSON.parse(process.env.BACKYARD_BROWSER_FIXTURE);
const secondary = JSON.parse(process.env.BACKYARD_SECONDARY_WORKSPACE);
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
  const initialization = await page.evaluate(async (owner) => {
    const response = await fetch("/api/gateway/auth/local-credential");
    if (!response.ok) throw new Error(`凭据读取失败：${response.status}`);
    const headers = { "X-Local-Token": (await response.json()).data.token,
      "X-Backyard-Target-Gateway-Id": owner.gatewayId, "X-Backyard-Workspace-Id": owner.workspaceId };
    const receipts = [];
    for (const url of ["/api/gateway/health", "/api/gateway/workspaces", "/api/v1/workspace"]) {
      const result = await fetch(url, { headers });
      if (!result.ok) throw new Error(`初始化失败：${url}/${result.status}`);
      const body = await result.json();
      receipts.push({ url, requestId: result.headers.get("x-request-id"), bodyRequestId: body.request_id, data: body.data });
    }
    return receipts;
  }, fixture.owner);
  for (const receipt of initialization) {
    assert(receipt.requestId); assert.equal(receipt.requestId, receipt.bodyRequestId);
  }
  const primary = initialization.find((row) => row.url === "/api/gateway/workspaces").data.items.find((row) => row.gateway_id === fixture.owner.gatewayId && row.workspace_id === fixture.owner.workspaceId);
  assert(primary);
  let summary;
  const activate = async (owner, workspaceName) => {
    const row = page.getByTestId(`workspace-node-${JSON.stringify([owner.gatewayId, owner.workspaceId])}`);
    if (await row.getAttribute("aria-current") !== "location") {
      const response = page.waitForResponse((entry) => entry.request().method() === "POST"
        && new URL(entry.url()).pathname === `/api/gateway/workspaces/${owner.workspaceId}/activate`
        && entry.request().headers()["x-backyard-target-gateway-id"] === owner.gatewayId);
      await page.evaluate(target => globalThis.workbench.commands.executeCommand("backyard.workspace.activate", target),
        { gatewayId: owner.gatewayId, workspaceId: owner.workspaceId });
      assert.equal((await response).status(), 200);
    }
    await expect(row).toHaveAttribute("aria-current", "location");
    if (await row.locator("..").getAttribute("aria-expanded") === "false") await row.locator(".session-resource-expand-toggle").click();
    summary = await sessionTasks(page, owner, 0);
    const panel = await persistentTasksPanel(page);
    const surface = page.locator('.native-workspace-panel[data-panel-kind="persistentTasks"]');
    if (await surface.getAttribute("data-workspace-id") !== owner.workspaceId) {
      await page.locator('[data-scope-command="backyard.panel.selectWorkspace"]').click();
      await page.locator(".backyard-search-dropdown").getByRole("option", { name: workspaceName, exact: true }).click();
    }
    await expect(surface).toHaveAttribute("data-workspace-id", owner.workspaceId);
    return panel;
  };
  let panel = await activate(fixture.owner, "home");
  await panel.getByRole("button", { name: /工作区 A 原任务/ }).click();
  await panel.getByText("暂无运行记录。", { exact: true }).waitFor();
  await summary.getByRole("button", { name: "工作区 A 原任务", exact: true }).waitFor();
  await expect(summary.getByRole("region", { name: "当前会话目标", exact: true })).toHaveCount(1);
  await expect(summary.getByRole("region", { name: "当前会话目标", exact: true })).toContainText("工作区 A 暂停目标");

  panel = await activate(fixture.otherOwner, "持久任务第二工作区");
  await panel.getByRole("button", { name: /工作区 B 原任务/ }).click();
  await panel.getByRole("heading", { name: "工作区 B 原任务", exact: true }).waitFor();
  await summary.getByRole("button", { name: "工作区 B 原任务", exact: true }).waitFor();
  await expect(summary.getByRole("region", { name: "当前会话目标", exact: true })).toHaveCount(1);
  assert.equal(await panel.getByRole("button", { name: /工作区 A 原任务/ }).count(), 0);
  assert.equal(await summary.getByRole("button", { name: "工作区 A 原任务", exact: true }).count(), 0);
  await expect(summary.getByRole("region", { name: "当前会话目标", exact: true })).toContainText("工作区 B 暂停目标");
  await panel.getByRole("button", { name: "编辑任务", exact: true }).click();
  const form = panel.getByRole("form", { name: "编辑任务" });
  assert.equal(await form.getByLabel("任务执行线程链接", { exact: true }).inputValue(), secondary.targetUri);
  await form.getByLabel("任务名称", { exact: true }).fill("工作区 B 编辑任务");
  await form.getByRole("button", { name: "保存任务", exact: true }).click();
  await panel.getByRole("heading", { name: "工作区 B 编辑任务", exact: true }).waitFor();
  await panel.getByRole("button", { name: "仅检查条件", exact: true }).click();
  await panel.getByText("仅检查条件 · 检查已结束", { exact: true }).waitFor();
  await panel.getByRole("button", { name: "立即检查并按条件执行", exact: true }).click();
  await panel.getByText("内容已保存，尚未确认进入模型请求", { exact: false }).waitFor();
  await panel.getByRole("button", { name: "暂停任务", exact: true }).click();
  await panel.getByRole("button", { name: "恢复任务", exact: true }).waitFor();
  await page.screenshot({ path: path.join(artifacts, "workspace-b.png"), fullPage: true });

  panel = await activate(fixture.owner, "home");
  await panel.getByRole("button", { name: /工作区 A 原任务/ }).click();
  await panel.getByText("暂无运行记录。", { exact: true }).waitFor();
  await summary.getByRole("button", { name: "工作区 A 原任务", exact: true }).waitFor();
  await expect(summary.getByRole("region", { name: "当前会话目标", exact: true })).toHaveCount(1);
  assert.equal(await panel.getByRole("button", { name: /工作区 B 编辑任务/ }).count(), 0);
  assert.equal(await summary.getByRole("button", { name: "工作区 B 编辑任务", exact: true }).count(), 0);
  await expect(summary.getByRole("region", { name: "当前会话目标", exact: true })).toContainText("工作区 A 暂停目标");
  await panel.getByRole("button", { name: "暂停任务", exact: true }).click();
  await panel.getByRole("button", { name: "恢复任务", exact: true }).waitFor();
  await page.screenshot({ path: path.join(artifacts, "workspace-a.png"), fullPage: true });
  assert.deepEqual(errors, []);
  await writeFile(path.join(artifacts, "actual.json"), JSON.stringify({ initialization, secondTaskId: secondary.task.task_id, noPageErrors: true }, null, 2));
} catch (error) {
  if (page) {
    await page.screenshot({ path: path.join(artifacts, "failure.png"), fullPage: true });
    await writeFile(path.join(artifacts, "failure.html"), await page.content());
  }
  throw error;
} finally {
  try { await context?.close(); } finally { await browser.close(); }
}
