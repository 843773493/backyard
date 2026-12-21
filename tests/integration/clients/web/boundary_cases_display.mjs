import { writeFile } from "node:fs/promises";
import process from "node:process";
import { fileURLToPath } from "node:url";
import { chromium } from "playwright";
import { expect } from "playwright/test";

import { TestRunContext } from "../../../harness/js/run-context.mjs";

const CASES = [
  {
    name: "text_tool",
    sessionId: "ses_019bf985d867717182fe710be0f6adae",
    turnId: "boundary-turn-0001",
    apiStatus: "completed",
    finalText: "README 已读取；普通文本、tool_call 和工具结果按顺序展示。",
    expandedTexts: ["read_file"],
  },
  {
    name: "partial_tool_call",
    sessionId: "ses_019bed0e9f8f7b27a213abe862c0b31a",
    turnId: "boundary-turn-0002",
    apiStatus: "cancelled",
    processText: "我准备读取配置文件。",
    statusText: "已由用户中断",
    forbiddenTexts: ["工具执行结果未知", "后端未返回结果，无法确认是否成功"],
    expandedTexts: ["read_file 调用未完成"],
  },
  {
    name: "unknown_tool_outcome",
    sessionId: "ses_019bc1148cec71b78b1aaa3b19b60363",
    turnId: "boundary-turn-0003",
    apiStatus: "failed",
    processText: "我已经启动大输出工具，正在等待结果。",
    statusText: "本轮执行失败",
    expandedTexts: ["large_test_output 结果未知", "未确认返回结果"],
  },
  {
    name: "partial_text",
    sessionId: "ses_019c5123cafb789e8fdf8704f6464f74",
    turnId: "boundary-turn-0004",
    apiStatus: "cancelled",
    processText: "我已经开始分析这个问题，但回答在这里被用户中断……",
    statusText: "已由用户中断",
    forbiddenTexts: ["生成已中断", "重试失败轮次"],
  },
  {
    name: "tool_markup_text",
    sessionId: "ses_019bdcfcb97f7dab8f30a959418a1658",
    turnId: "boundary-turn-0005",
    apiStatus: "completed",
    finalText: "这是普通消息文本，不是实际工具调用。",
    forbiddenSelectors: [".chat-tool-row", '[data-status-kind="tool-outcome-unknown"]'],
  },
  {
    name: "parallel_tool_calls",
    sessionId: "ses_019b7a50d46c7e7f86c9148c7069cf97",
    turnId: "boundary-turn-0006",
    apiStatus: "completed",
    finalText: "两个工具都已返回，结果已合并到最终答复。",
    expandedTexts: ["read_file", "search_files", "README ok", '"matches": 3'],
    expectedToolRows: 4,
  },
];

function requiredEnvironment(name) {
  const value = process.env[name];
  if (!value) throw new Error(`缺少环境变量 ${name}`);
  return value;
}

const baseUrl = requiredEnvironment("BACKYARD_BROWSER_BASE_URL");
const workspaceId = requiredEnvironment("BACKYARD_BROWSER_WORKSPACE_ID");
const gatewayId = requiredEnvironment("BACKYARD_BROWSER_GATEWAY_ID");
const resultPath = requiredEnvironment("BACKYARD_BROWSER_RESULT_PATH");
const screenshotPath = requiredEnvironment("BACKYARD_BROWSER_SCREENSHOT_PATH");
const executablePath = process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH || undefined;

async function localToken(page) {
  return page.evaluate(async () => {
    const response = await fetch("/api/gateway/auth/local-credential");
    if (!response.ok) throw new Error(`获取本地凭据失败: HTTP ${response.status}`);
    const payload = await response.json();
    if (typeof payload?.data?.token !== "string") throw new Error("本地凭据缺少 token");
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
  await expect(page.locator("#workbench .monaco-workbench")).toBeVisible();
}

async function waitUntil(predicate, label, timeout = 30_000) {
  const deadline = Date.now() + timeout;
  while (Date.now() < deadline) {
    if (await predicate()) return;
    await new Promise((resolve) => setTimeout(resolve, 100));
  }
  throw new Error(`等待${label}超时`);
}

async function loadBoundaryCase(page, item) {
  const history = await api(
    page,
    `/api/v1/sessions/${item.sessionId}/history`,
    {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
      },
      body: JSON.stringify({
        turn_ids: [item.turnId],
        include: ["user", "text", "reasoning_detail", "tool_summary", "final_response"],
      }),
    },
  );
  const historyItem = history.data.items.find((candidate) => candidate.turn_id === item.turnId);
  if (historyItem?.status !== item.apiStatus) {
    throw new Error(`${item.name} 历史状态错误: ${JSON.stringify(historyItem)}`);
  }

  const sessionList = await api(page, "/api/v1/sessions?limit=100");
  if (!sessionList.data.items.some((candidate) => candidate.session_id === item.sessionId)) {
    throw new Error(`${item.name} 会话未进入列表: ${item.sessionId}`);
  }

  // 会话目录同步完成后再刷新，避免把初始目录竞态误判为展示问题。
  await page.reload({ waitUntil: "domcontentloaded" });
  await page.getByTestId(`workspace-node-${JSON.stringify([gatewayId, workspaceId])}`)
    .locator("..").locator(`button[data-session-id="${item.sessionId}"]`).dblclick();
  const thread = page.locator(`section.backyard-thread[data-workspace-id="${workspaceId}"][data-session-id="${item.sessionId}"]`);
  await expect(thread).toBeVisible();
  const turn = thread.locator(`.chat-turn[data-turn-id="${item.turnId}"]`);
  await turn.waitFor({ state: "visible", timeout: 30_000 });
  await waitUntil(
    async () => item.finalText ? (await turn.innerText()).includes(item.finalText) : turn.locator(".chat-turn-activity > .chat-thinking-toggle").isVisible(),
    `${item.name} 正文`,
  );
  if (item.turnId === "boundary-turn-0001") {
    const historyRequests = [];
    const record = request => {
      if (new URL(request.url()).pathname.endsWith("/history")) historyRequests.push(request.url());
    };
    page.on("request", record);
    try {
      for (const [bubble, label] of [
        [turn.locator(".chat-user-bubble"), "发送时间"],
        [turn.locator(".chat-response-bubble").filter({ hasText: item.finalText }), "回复时间"],
      ]) {
        await bubble.hover();
        const row = page.locator(".monaco-hover:visible tr").filter({ has: page.getByRole("rowheader", { name: label, exact: true }) });
        await expect(row.locator("td")).toHaveText(/\d{2}:\d{2}:\d{2}/);
      }
      expect(historyRequests).toEqual([]);
    } finally { page.off("request", record); }
  }
  const collapsedText = await turn.innerText();
  if (item.statusText && !collapsedText.includes(item.statusText)) {
    throw new Error(`${item.name} 缺少状态 ${item.statusText}: ${collapsedText}`);
  }
  for (const forbiddenText of item.forbiddenTexts ?? []) {
    if (collapsedText.includes(forbiddenText)) {
      throw new Error(`${item.name} 出现不应显示的文案 ${forbiddenText}: ${collapsedText}`);
    }
  }
  for (const selector of item.forbiddenSelectors ?? []) {
    if (await turn.locator(selector).count() > 0) {
      throw new Error(`${item.name} 出现不应显示的元素 ${selector}`);
    }
  }

  if (item.processText && collapsedText.includes(item.processText)) throw new Error(`${item.name} 折叠时泄漏过程正文`);
  let expandedText = collapsedText;
  if (item.expandedTexts?.length || item.processText) {
    await turn.locator(".chat-turn-activity > .chat-thinking-toggle").click();
    if (item.expandedTexts?.length) await expect(turn.locator(".chat-activity-group").first()).toBeVisible();
    for (const group of await turn.locator('.chat-activity-group > button').all()) {
      if (await group.getAttribute('aria-expanded') === 'false') await group.click();
    }
    for (const tool of await turn.locator('.chat-tool-summary').all()) {
      if (await tool.getAttribute('aria-expanded') === 'false') await tool.click();
    }
    await waitUntil(
      async () => {
        const text = await turn.innerText();
        return [...item.expandedTexts ?? [], ...item.processText ? [item.processText] : []].every(expected => text.includes(expected));
      },
      `${item.name} 中间消息`,
    );
    await expect(turn.locator('.chat-tool-summary[aria-busy="true"]')).toHaveCount(0);
    if (item.apiStatus === 'completed') {
      await expect(turn.locator('.chat-tool-row.is-failed, .chat-tool-row.is-unknown')).toHaveCount(0);
    }
    if (item.expectedToolRows) await expect(turn.locator('.chat-tool-row')).toHaveCount(item.expectedToolRows);
    expandedText = await turn.innerText();
  }
  return {
    name: item.name,
    apiStatus: historyItem.status,
    finalTextVisible: item.finalText ? collapsedText.includes(item.finalText) : true,
    processTextInsideDisclosure: item.processText ? !collapsedText.includes(item.processText) && expandedText.includes(item.processText) : true,
    statusVisible: item.statusText ? collapsedText.includes(item.statusText) : true,
    forbiddenTextsAbsent: (item.forbiddenTexts ?? []).every((text) => !collapsedText.includes(text)),
    expandedTextsVisible: (item.expandedTexts ?? []).every((text) => expandedText.includes(text)),
    collapsedText,
    expandedText,
  };
}

const runContext = TestRunContext.fromTestFile(fileURLToPath(import.meta.url));
let page;
let executionError;
const pageErrors = [];
let result;

try {
  const browser = await chromium.launch({ executablePath, headless: true });
  runContext.addCleanup("边界展示 Chromium", () => browser.close());
  const context = await browser.newContext({ viewport: { width: 1920, height: 1100 } });
  runContext.addCleanup("边界展示 context", () => context.close());
  page = await context.newPage();
  page.on("pageerror", (error) => pageErrors.push(String(error)));
  await openWorkbenchPage(page);
  const cases = [];
  for (const item of CASES) {
    cases.push(await loadBoundaryCase(page, item));
  }
  result = {
    cases,
    noPageErrors: pageErrors.length === 0,
    pageErrors,
  };
  await writeFile(resultPath, JSON.stringify(result, null, 2));
  await page.screenshot({ path: screenshotPath, fullPage: true });
  if (!result.noPageErrors || cases.some((item) =>
    !item.finalTextVisible
    || !item.statusVisible
    || !item.forbiddenTextsAbsent
    || !item.expandedTextsVisible
  )) {
    throw new Error(`边界展示错误: ${JSON.stringify(result)}`);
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
