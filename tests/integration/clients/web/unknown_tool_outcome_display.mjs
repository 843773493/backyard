import { writeFile } from "node:fs/promises";
import process from "node:process";
import { fileURLToPath } from "node:url";
import { chromium } from "playwright";
import { expect } from "playwright/test";

import { TestRunContext } from "../../../harness/js/run-context.mjs";

function requiredEnvironment(name) {
  const value = process.env[name];
  if (!value) throw new Error(`缺少环境变量 ${name}`);
  return value;
}

const baseUrl = requiredEnvironment("BACKYARD_BROWSER_BASE_URL");
const workspaceId = requiredEnvironment("BACKYARD_BROWSER_WORKSPACE_ID");
const gatewayId = requiredEnvironment("BACKYARD_BROWSER_GATEWAY_ID");
const sessionId = requiredEnvironment("BACKYARD_BROWSER_SESSION_ID");
const turnId = requiredEnvironment("BACKYARD_BROWSER_TURN_ID");
const resultPath = requiredEnvironment("BACKYARD_BROWSER_RESULT_PATH");
const screenshotPath = requiredEnvironment("BACKYARD_BROWSER_SCREENSHOT_PATH");
const executablePath =
  process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH || undefined;

async function localToken(page) {
  return page.evaluate(async () => {
    const response = await fetch("/api/gateway/auth/local-credential");
    if (!response.ok)
      throw new Error(`获取本地凭据失败: HTTP ${response.status}`);
    const payload = await response.json();
    if (typeof payload?.data?.token !== "string")
      throw new Error("本地凭据缺少 token");
    return payload.data.token;
  });
}

async function api(page, pathname, init = {}) {
  const token = await localToken(page);
  return page.evaluate(
    async ({ pathname: path, init: requestInit, token: localTokenValue, gatewayId, workspaceId }) => {
      const headers = new Headers(requestInit.headers ?? {});
      headers.set("X-Local-Token", localTokenValue);
      headers.set("X-Backyard-Target-Gateway-Id", gatewayId);
      headers.set("X-Backyard-Workspace-Id", workspaceId);
      const response = await fetch(path, {
        ...requestInit,
        headers,
        credentials: "include",
      });
      const body = await response.text();
      if (!response.ok) throw new Error(`API ${response.status}: ${body}`);
      return body ? JSON.parse(body) : null;
    },
    { pathname, init, token, gatewayId, workspaceId },
  );
}

async function openWorkbenchPage(page) {
  await page.goto(new URL("/", baseUrl).href, { waitUntil: "domcontentloaded", timeout: 30_000 });
  await page.waitForFunction(() => performance.getEntriesByName("code/didRestoreEditors", "mark").length > 0);
}

async function waitUntil(predicate, label, timeout = 30_000) {
  const deadline = Date.now() + timeout;
  while (Date.now() < deadline) {
    if (await predicate()) return;
    await new Promise((resolve) => setTimeout(resolve, 100));
  }
  throw new Error(`等待${label}超时`);
}

const runContext = TestRunContext.fromTestFile(fileURLToPath(import.meta.url));
let page;
let executionError;
const pageErrors = [];
let result;

try {
  const browser = await chromium.launch({ executablePath, headless: true });
  runContext.addCleanup("边界展示 Chromium", () => browser.close());
  const context = await browser.newContext({
    viewport: { width: 1920, height: 1100 },
  });
  runContext.addCleanup("边界展示 context", () => context.close());
  page = await context.newPage();
  page.on("pageerror", (error) => pageErrors.push(String(error)));
  await openWorkbenchPage(page);
  const history = await api(
    page,
    `/api/v1/sessions/${sessionId}/history`,
    {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
      },
      body: JSON.stringify({
        turn_ids: [turnId],
        include: ["user", "text", "reasoning_detail", "tool_summary", "final_response"],
      }),
    },
  );
  const historyItem = history.data.items.find((item) => item.turn_id === turnId);
  const unknownToolPart = historyItem?.response_items?.find(
    (part) => part.kind === "tool_call" && part.outcome_unknown === true,
  );
  if (historyItem?.status !== "failed" || !unknownToolPart) {
    throw new Error(`历史 API 未返回未知工具失败事实: ${JSON.stringify(historyItem)}`);
  }

  const sessionList = await api(page, "/api/v1/sessions?limit=100");
  const sessionListed = sessionList.data.items.some(
    (item) => item.session_id === sessionId,
  );
  if (!sessionListed) {
    throw new Error(`会话列表未返回目标会话: ${sessionId}`);
  }

  // 认证和 Gateway 会话目录同步可能晚于首次页面挂载；确认 API 已就绪后重新加载，
  // 让前端从同一份权威会话列表启动，而不是把启动竞态误判为 UI 缺陷。
  await page.reload({ waitUntil: "domcontentloaded" });
  await page.waitForFunction(() => performance.getEntriesByName("code/didRestoreEditors", "mark").length > 0);
  await page.getByTestId(`workspace-node-${JSON.stringify([gatewayId, workspaceId])}`)
    .locator("..").locator(`button[data-session-id="${sessionId}"]`).dblclick();
  const thread = page.locator(`section.backyard-thread[data-workspace-id="${workspaceId}"][data-session-id="${sessionId}"]`);
  await expect(thread).toBeVisible();
  const boundaryTurn = thread.locator(`.chat-turn[data-turn-id="${turnId}"]`);
  await boundaryTurn.waitFor({ state: "visible", timeout: 30_000 });
  const processText = "我已经启动大输出工具，正在等待结果。";
  await expect(boundaryTurn.locator('.chat-turn-activity[data-status-kind="turn-failed"]')).toBeVisible();
  const collapsedText = await boundaryTurn.innerText();
  const turnFailureVisible = collapsedText.includes("本轮执行失败");
  const processHiddenWhenCollapsed = !collapsedText.includes(processText);
  const notice = thread.locator('[data-status-panel="system"]');
  const trigger = thread.locator('[data-status-section="system"]');
  const historyLink = boundaryTurn.getByRole("button", { name: "在系统提示中查看原因" });
  await expect(trigger).toHaveText("提示 1");
  await trigger.click();
  const acknowledged = page.waitForResponse(response => response.request().method() === "PUT"
    && response.url().endsWith("/status-notices/acknowledged"));
  await notice.getByRole("button", { name: "关闭提示" }).click();
  const acknowledgement = await acknowledged;
  const acknowledgementBody = await acknowledgement.json();
  expect(acknowledgement.ok(), JSON.stringify(acknowledgementBody)).toBe(true);
  expect(acknowledgementBody.data.acknowledged_ids).toHaveLength(1);
  await expect(trigger).toHaveCount(0);
  await historyLink.click();
  await expect(notice.getByText("本轮执行失败", { exact: true })).toBeVisible();
  await expect(notice.getByRole("button", { name: "关闭提示" })).toHaveCount(0);
  await expect(trigger).toBeFocused();
  await trigger.press("Escape");
  await expect(trigger).toHaveCount(0);
  await historyLink.click();
  await expect(notice).toBeVisible();
  await trigger.click();
  await expect(trigger).toHaveCount(0);
  await boundaryTurn.locator(".chat-turn-activity > .chat-process-header > .chat-thinking-toggle").click();
  await expect(boundaryTurn.locator(".chat-activity-group").first()).toBeVisible();
  for (const group of await boundaryTurn.locator('.chat-activity-group > button').all()) {
    if (await group.getAttribute('aria-expanded') === 'false') await group.click();
  }
  const tool = boundaryTurn.locator('.chat-tool-row.is-unknown');
  await expect(tool).toContainText("large_test_output 结果未知");
  await tool.locator('.chat-tool-summary').click();
  const toolDetails = tool.locator(".chat-tool-details");
  const unknownReason = "工具已启动，未确认返回结果。";
  await expect(toolDetails).toContainText(unknownReason);
  const expandedText = await boundaryTurn.innerText();
  const expandedToolStatusVisible = expandedText.includes("large_test_output 结果未知");
  const expandedUnknownDetailVisible = (await toolDetails.innerText()).includes(unknownReason);
  const processVisibleWhenExpanded = expandedText.includes(processText);

  result = {
    apiFailed: historyItem.status === "failed",
    apiUnknownTool: unknownToolPart.tool_name === "large_test_output",
    turnFailureVisible,
    processHiddenWhenCollapsed,
    processVisibleWhenExpanded,
    expandedToolStatusVisible,
    expandedUnknownDetailVisible,
    noPageErrors: pageErrors.length === 0,
    pageErrors,
    collapsedText,
    expandedText,
  };
  await writeFile(resultPath, JSON.stringify(result, null, 2));
  await page.screenshot({ path: screenshotPath, fullPage: true });
  if (
    !result.apiFailed
    || !result.apiUnknownTool
    || !result.turnFailureVisible
    || !result.processHiddenWhenCollapsed
    || !result.processVisibleWhenExpanded
    || !result.expandedToolStatusVisible
    || !result.expandedUnknownDetailVisible
    || !result.noPageErrors
  ) {
    throw new Error(`未知工具结果展示错误: ${JSON.stringify(result)}`);
  }
} catch (error) {
  executionError = error;
  if (page) await page.screenshot({ path: screenshotPath, fullPage: true }).catch(() => undefined);
  throw error;
} finally {
  try {
    await runContext.close();
  } catch (cleanupError) {
    if (executionError) {
      throw new AggregateError([executionError, cleanupError], "边界展示执行与清理均失败");
    }
    throw cleanupError;
  }
}
