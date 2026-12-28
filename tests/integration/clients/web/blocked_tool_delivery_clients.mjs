import { writeFile } from "node:fs/promises";
import { join } from "node:path";
import { chromium } from "playwright";
import { expect } from "playwright/test";
import { TestRunContext } from "../../../harness/js/run-context.mjs";
import { testControl } from "../../../support/e2e_control/browser_client.mjs";
import { openWorkbench, selectThread } from "./persistent_tasks/workbench.mjs";

const run = TestRunContext.fromTestFile("tests/integration/clients/web/test_blocked_tool_delivery_clients.py");
const plan = JSON.parse(process.env.BACKYARD_BROWSER_PLAN);
const { scenario, barriers, calls, sessionId, threadId, reply } = plan;
const [display, final, boundary] = barriers;
const barrier = (action, [operation_id, phase]) => testControl({ action, operation_id, phase });
const command = operation => testControl({ action: "process", name: "blocked-approval", operation });
const data = { plan, clients: [], errors: [], receipts: [] };
const pages = [];
const artifact = name => join(run.artifactsDir, name);
const post = async (view, path, submit) => {
  const [response] = await Promise.all([
    view.page().waitForResponse(r => r.request().method() === "POST" && new URL(r.url()).pathname === path),
    submit(),
  ]);
  const body = await response.json();
  expect(response.ok(), JSON.stringify(body)).toBe(true);
  expect(body.request_id).toBeTruthy();
  expect(body.request_id).toBe(response.headers()["x-request-id"]);
  data.receipts.push({ path, requestId: body.request_id, data: body.data });
  return body.data;
};
const send = async (view, text, key) => {
  const editor = view.getByTestId("composer-input");
  await editor.fill(text);
  return post(view, `/api/v1/sessions/${sessionId}/threads/${threadId}/messages`, () => editor.press(key));
};
try {
  const browser = await chromium.launch({ executablePath: process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH,
    args: ["--no-sandbox", "--disable-dev-shm-usage"] });
  run.addCleanup("Chromium", () => browser.close());
  const views = [];
  for (const index of [0, 1]) {
    const page = await browser.newPage({ viewport: { width: 1480, height: 1100 } });
    pages.push(page);
    page.on("pageerror", error => data.errors.push({ index, error: error.message }));
    await openWorkbench(page, process.env.BACKYARD_BROWSER_BASE_URL);
    await page.waitForFunction(() => performance.getEntriesByName("code/didRestoreEditors", "mark").length > 0);
    const view = await selectThread(page, plan, 0);
    await expect(view.getByTestId("composer-input")).toBeEditable({ timeout: 30_000 });
    views.push(view);
  }
  expect(pages[0].context() === pages[1].context()).toBe(false);
  const [primary, peer] = views;
  const accepted = await send(primary, boundary ? "请连续读取文件" : "批准后复核写入资格", "Enter");
  expect(accepted.thread_id).toBe(threadId);
  await barrier("acknowledged", display);
  if (boundary) {
    await barrier("acknowledged", boundary);
    const steering = await send(peer, "请直接答复", "Control+Enter");
    expect(steering.disposition).toBe("pending_steering");
    await barrier("release", boundary);
  } else {
    // approval.wait 与首条展示消息同序。在两端记录此时入口状态，另由第二端经 Gateway 提交真实决定。
    const { pause, checkpoint_id, approval_id } = await command(accepted.job_id);
    data.approvalVisible = await Promise.all(views.map(view => view.locator('.composer [data-status-section="approval"]').isVisible()));
    expect(pause.execution_id).toBe(accepted.execution_id);
    const path = `/api/v1/jobs/${accepted.job_id}/approvals`;
    const approval = await post(peer, path, () => peer.page().evaluate(async ({ path, plan, checkpoint_id, approval_id }) => {
      const credential = await fetch("/api/gateway/auth/local-credential");
      const { token } = (await credential.json()).data;
      await fetch(path, {
        method: "POST",
        headers: { "Content-Type": "application/json", "X-Local-Token": token,
          "X-Backyard-Target-Gateway-Id": plan.gatewayId, "X-Backyard-Workspace-Id": plan.workspaceId },
        body: JSON.stringify({ command_id: crypto.randomUUID(), checkpoint_id,
          responses: [{ approval_id, decisions: [{ tool_call_id: "pending-write", type: "approve" }] }] }),
      });
    }, { path, plan, checkpoint_id, approval_id }));
    expect(["accepted", "consumed"]).toContain(approval.status);
    await command(JSON.stringify(pause));
  }
  await barrier("acknowledged", final);
  const held = await testControl({ action: "events" });
  expect(held.filter(e => e.phase === "test.display.committed")).toHaveLength(0);
  expect(held.filter(e => e.phase === "model.request_received").map(e => e.operation_id)).toEqual(calls);
  await barrier("release", display);
  await barrier("release", final);
  for (const view of views) {
    const turn = view.locator(`.chat-turn[data-turn-id="${accepted.turn_id}"]`);
    await expect(turn.getByText(reply, { exact: true })).toBeVisible({ timeout: 45_000 });
    await expect(view.locator('[data-status-section="approval"]')).toHaveCount(0);
    const toggle = turn.locator(".chat-turn-activity > .chat-process-header > .chat-thinking-toggle");
    await expect(toggle.locator(".codicon-check")).toBeVisible({ timeout: 30_000 });
    if (await toggle.getAttribute("aria-expanded") === "false") await toggle.click();
    await expect(turn.locator(".chat-activity-group").first()).toBeVisible();
    for (const group of await turn.locator(".chat-activity-group > button").all()) {
      if (await group.getAttribute("aria-expanded") === "false") await group.click();
    }
    if (boundary) await expect(turn.locator(".chat-user-bubble").filter({ hasText: "请直接答复" })).toHaveCount(1);
    const rows = turn.locator(".chat-tool-row");
    await expect(rows).toHaveCount(scenario === "finish-batch" ? 2 : 1);
    const tools = await rows.evaluateAll(nodes => nodes.map(row => ({
      state: row.className, sources: JSON.parse(row.dataset.responseSources),
    })));
    data.clients.push(tools);
    expect(tools.map(tool => tool.sources.find(item => item.kind === "tool_call").source.model_call_id))
      .toEqual(calls.slice(0, tools.length));
    for (const tool of tools) {
      if (scenario === "missing-result") {
        // 仅在后继模型请求中补未知回执。审批暂停时还没有执行，原历史仍只能呈现声明。
        expect(tool.state).toContain("is-declared");
        expect(tool.sources.map(item => [item.kind, item.tool_call_id])).toEqual([["tool_call", "pending-write"]]);
      } else {
        expect(tool.state).toContain(boundary ? "is-complete" : "is-failed");
        expect(tool.sources.map(item => item.kind)).toEqual(["tool_call", "tool_result"]);
      }
    }
  }
  expect(data.clients[1]).toEqual(data.clients[0]);
  expect(data.errors).toEqual([]);
} catch (error) {
  data.failure = error.stack;
  data.transcripts = await Promise.all(pages.map(page => page.locator(".backyard-thread").allInnerTexts()));
  for (const [i, page] of pages.entries()) await page.screenshot({ path: artifact(`failed-${i}.png`) });
  throw error;
} finally {
  try { await writeFile(artifact("browser-result.json"), JSON.stringify(data, null, 2)); } finally { await run.close(); }
}
