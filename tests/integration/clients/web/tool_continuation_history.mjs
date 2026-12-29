import assert from "node:assert/strict";
import { writeFile } from "node:fs/promises";
import { join } from "node:path";
import { chromium } from "playwright";
import { expect } from "playwright/test";
import { TestRunContext } from "../../../harness/js/run-context.mjs";
import { planChatCalls, testControl } from "../../../support/e2e_control/browser_client.mjs";
import { openWorkbench } from "./persistent_tasks/workbench.mjs";

const artifact = name => join(process.env.BACKYARD_BROWSER_ARTIFACT_ROOT, name);
const base = process.env.BACKYARD_BROWSER_BASE_URL;
const { testFile, phase, turns, files, previous, prompt, reply, warm } = JSON.parse(process.env.BACKYARD_HISTORY_PLAN);
const run = TestRunContext.fromTestFile(testFile);
const evidence = { phase, cases: [], pageErrors: [] };
const save = () => writeFile(artifact("browser-result.json"), JSON.stringify(evidence, null, 2));
let page;
try {
  const browser = await chromium.launch({
    executablePath: process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH,
    args: ["--no-sandbox", "--disable-dev-shm-usage"],
  });
  run.addCleanup("Chromium", () => browser.close());
  page = await browser.newPage();
  page.on("pageerror", error => evidence.pageErrors.push(error.message));
  const start = performance.now();
  await openWorkbench(page, base);
  await expect(page.locator(".native-session-navigation")).toBeVisible({ timeout: 30_000 });
  const headers = {};
  const api = (path, data) => page.evaluate(async ({ path, headers, data }) => {
    const response = await fetch(path, {
      headers: { ...headers, "Content-Type": "application/json" },
      method: data ? "POST" : "GET", body: JSON.stringify(data),
    });
    const body = await response.json();
    if (!response.ok || body.code !== 0 || !body.request_id || body.request_id !== response.headers.get("x-request-id")) {
      throw new Error(path + " " + response.status + " " + body.request_id);
    }
    return body.data;
  }, { path, headers, data });
  headers["X-Local-Token"] = (await api("/api/gateway/auth/local-credential")).token;
  const owner = evidence.owner = (await api("/api/gateway/workspaces")).active_workspace;
  headers["X-Backyard-Workspace-Id"] = owner.workspace_id;
  headers["X-Backyard-Target-Gateway-Id"] = owner.gateway_id;
  if (previous) assert.deepEqual(owner, previous.owner);
  const { session_id, thread_id } = evidence.target = previous?.target ??
    await api("/api/v1/sessions", { agent_id: "default" });
  await page.evaluate(uri => globalThis.workbench.commands.executeCommand("_workbench.open", uri),
    `backyard://${owner.gateway_id}/workspace/${owner.workspace_id}/resources/session/${session_id}/threads/${thread_id}`);
  const view = page.locator(`.backyard-thread[data-workspace-id="${owner.workspace_id}"][data-session-id="${session_id}"][data-thread-id="${thread_id}"]`);
  const checkReply = turn => expect(view.locator(`.chat-turn[data-turn-id="${turn}"]`).getByText(reply, { exact: true }))
    .toBeVisible({ timeout: 60_000 });
  const input = view.getByTestId("composer-input");
  // Job 完成回执可先于工作台投影到达，主按钮此时仍可能执行暂停。
  const send = view.getByTestId("composer-send").and(view.getByRole("button", { name: /^(发送消息|Send message)$/ }));
  await expect(input).toBeEditable({ timeout: 30_000 });
  if (previous) await checkReply(previous.lastTurn);
  evidence.openMs = performance.now() - start;
  const started = performance.now();
  for (let n = 0; n < turns; n++) {
    const reads = files.map((path, i) => ({
      id: `read_${String(n + (warm?.priorTurns ?? 0)).padStart(3, "0")}_${phase}_${i}`, name: "read_file", arguments: { path },
    }));
    const calls = await planChatCalls(session_id, thread_id,
      [{ label: "read", calls: reads }, { label: "done", text: reply }],
      "browser-chat-tool-loop-stub", process.env.BACKYARD_BROWSER_MODEL_ENDPOINT);
    const entry = { calls, toolIds: reads.map(read => read.id) };
    evidence.cases.push(entry);
    await input.fill(prompt);
    await expect(send).toBeEnabled();
    const sent = performance.now();
    const [response] = await Promise.all([
      page.waitForResponse(r => r.request().method() === "POST" &&
        new URL(r.url()).pathname === `/api/v1/sessions/${session_id}/threads/${thread_id}/messages`),
      send.click(),
    ]);
    const receipt = await response.json();
    assert(response.ok() && receipt.request_id && receipt.data?.job_id && receipt.data.turn_id, JSON.stringify(receipt));
    assert.equal(receipt.request_id, response.headers()["x-request-id"]);
    assert.equal(receipt.data.thread_id, thread_id);
    Object.assign(entry, { request_id: receipt.request_id, turn: receipt.data.turn_id, job: receipt.data.job_id });
    await checkReply(entry.turn);
    entry.replyMs = performance.now() - sent;
    await expect.poll(async () => (await api("/api/v1/jobs/" + entry.job)).status,
      { timeout: 60_000 }).toBe("completed");
    entry.jobCompletedMs = performance.now() - sent;
    entry.measurement = await testControl({ action: "process", name: "verify_turn",
      operation: JSON.stringify({ entry, session_id, thread_id }) });
    await save();
  }
  if (warm) {
    evidence.historyMs = performance.now() - started;
    const { measureWarmTurns } = await import("./warm_thread_turn.mjs");
    await measureWarmTurns({ page, view, input, send, api, evidence, save, warm });
  }
  evidence.totalMs = performance.now() - started;
  assert.deepEqual(evidence.pageErrors, []);
} catch (error) {
  evidence.error = error.stack;
  if (page && !page.isClosed()) await page.screenshot({ path: artifact("failed.png") });
  throw error;
} finally {
  await save();
  await run.close();
}
