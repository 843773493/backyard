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

async function waitUntil(predicate, label, timeout = 30_000) {
  const deadline = Date.now() + timeout;
  while (Date.now() < deadline) {
    if (await predicate()) return;
    await new Promise((resolve) => setTimeout(resolve, 100));
  }
  throw new Error(`等待${label}超时`);
}

async function openWorkbenchPage(page) {
  await page.goto(new URL("/", baseUrl).href, { waitUntil: "domcontentloaded", timeout: 30_000 });
  await expect(page.locator("#workbench .monaco-workbench")).toBeVisible();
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
        include: ["user", "text", "assistant_text", "final_response"],
      }),
    },
  );
  const historyItem = history.data.items.find((item) => item.turn_id === turnId);
  const apiCancelled = historyItem?.status === "cancelled";
  const nonFinalResponsePart = historyItem?.response_items?.find(
    (part) => part.text === "我已经开始分析这个问题，但回答在这里被用户中断……",
  );
  const apiNonFinalText =
    nonFinalResponsePart?.kind === "text" &&
    nonFinalResponsePart?.final !== true &&
    historyItem?.final_response === "";
  if (!apiCancelled) {
    throw new Error(`历史 API 未返回 cancelled: ${JSON.stringify(historyItem)}`);
  }

  await page.getByTestId(`workspace-node-${JSON.stringify([gatewayId, workspaceId])}`)
    .locator("..").locator(`button[data-session-id="${sessionId}"]`).dblclick();
  const thread = page.locator(`section.backyard-thread[data-workspace-id="${workspaceId}"][data-session-id="${sessionId}"]`);
  await expect(thread).toBeVisible();
  const boundaryTurn = thread.locator(`.chat-turn[data-turn-id="${turnId}"]`);
  await boundaryTurn.waitFor({ state: "visible", timeout: 30_000 });
  await boundaryTurn
    .locator(".chat-turn-activity > .chat-thinking-toggle")
    .click();
  await waitUntil(
    async () => (await boundaryTurn.innerText()).includes(
      "我已经开始分析这个问题，但回答在这里被用户中断……",
    ),
    "partial text 边界正文",
  );
  const boundaryText = await boundaryTurn.innerText();
  const partialTextVisible = boundaryText.includes(
    "我已经开始分析这个问题，但回答在这里被用户中断……",
  );
  // completion_reason=user_interrupt 的 Turn 按产品契约渲染为
  // user-interrupted 状态（优先于通用 cancelled），见 ChatTurn.test.tsx。
  const cancelledStatusVisible = await boundaryTurn
    .locator('[data-status-kind="user-interrupted"]')
    .count()
    .then((count) => count > 0);
  const independentRetryVisible = (await boundaryTurn
    .getByRole("button", { name: "重新生成", exact: true })
    .count()) > 0;
  const failedRetryLabelVisible = boundaryText.includes("重试失败轮次");
  const legacyInterruptedStatusVisible = boundaryText.includes("生成已中断");
  const renderErrorVisible =
    (await boundaryTurn.locator(".chat-turn-error").count()) > 0;
  if (
    !partialTextVisible ||
    !apiNonFinalText ||
    !cancelledStatusVisible ||
    independentRetryVisible ||
    failedRetryLabelVisible ||
    legacyInterruptedStatusVisible ||
    renderErrorVisible
  ) {
    throw new Error(`partial text 边界展示错误: ${JSON.stringify({
      boundaryText,
      partialTextVisible,
      apiNonFinalText,
      cancelledStatusVisible,
      independentRetryVisible,
      failedRetryLabelVisible,
      legacyInterruptedStatusVisible,
      renderErrorVisible,
    })}`);
  }

  result = {
    apiCancelled,
    apiNonFinalText,
    partialTextVisible,
    cancelledStatusVisible,
    independentRetryVisible,
    failedRetryLabelVisible,
    renderErrorVisible,
    noPageErrors: pageErrors.length === 0,
    pageErrors,
  };
  await writeFile(resultPath, JSON.stringify(result, null, 2));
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
