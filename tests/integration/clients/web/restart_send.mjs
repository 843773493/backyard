import assert from "node:assert/strict";
import { writeFile } from "node:fs/promises";
import { join } from "node:path";
import { chromium } from "playwright";
import { expect } from "playwright/test";
import { TestRunContext } from "../../../harness/js/run-context.mjs";
import { testControl } from "../../../support/e2e_control/browser_client.mjs";
import { openWorkbench } from "./persistent_tasks/workbench.mjs";

const run = TestRunContext.fromTestFile("tests/integration/clients/web/test_restart_send.py");
const { owner, session_id, thread_id, prompt, reply, call, sample, phases } =
  JSON.parse(process.env.BACKYARD_RESTART_PLAN);
const artifact = name => join(process.env.BACKYARD_BROWSER_ARTIFACT_ROOT, name);
const result = { sample, pageErrors: [], sendCount: 0 };
let page;
try {
  const browser = await chromium.launch({
    executablePath: process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH,
    args: ["--no-sandbox", "--disable-dev-shm-usage"],
  });
  run.addCleanup("Chromium", () => browser.close());
  page = await browser.newPage();
  page.on("pageerror", error => result.pageErrors.push(error.message));
  const path = `/api/v1/sessions/${session_id}/threads/${thread_id}/messages`;
  const sends = r => r.method() === "POST" && new URL(r.url()).pathname === path;
  page.on("request", r => { if (sends(r)) result.sendCount++; });
  const start = performance.now();
  await openWorkbench(page, process.env.BACKYARD_BROWSER_BASE_URL);
  const session = page.getByTestId(`workspace-node-${JSON.stringify([owner.gateway_id, owner.workspace_id])}`)
    .locator("..").locator(`button[data-session-id="${session_id}"]`);
  await expect(session).toBeVisible({ timeout: 30_000 });
  result.workbenchLoadMs = performance.now() - start;
  const opened = performance.now();
  await session.dblclick();
  const view = page.locator(`.backyard-thread[data-workspace-id="${owner.workspace_id}"][data-session-id="${session_id}"][data-thread-id="${thread_id}"]`);
  const input = view.getByTestId("composer-input");
  const send = view.getByTestId("composer-send").and(view.getByRole("button", { name: /^(发送消息|Send message)$/ }));
  await expect(input).toBeEditable({ timeout: 30_000 });
  await input.fill(prompt);
  await expect(send).toBeEnabled({ timeout: 30_000 });
  result.openToSendableMs = performance.now() - opened;
  await send.evaluate(button => button.addEventListener("click", event => {
    if (event.isTrusted) globalThis.restartClickMs = performance.timeOrigin + performance.now();
  }, { once: true, capture: true }));
  const [response] = await Promise.all([page.waitForResponse(r => sends(r.request())), send.click()]);
  result.clickEpochMs = await page.evaluate(() => globalThis.restartClickMs);
  assert(Number.isFinite(result.clickEpochMs));
  const receipt = await response.json();
  assert(response.ok() && receipt.request_id && receipt.data?.job_id && receipt.data.turn_id, JSON.stringify(receipt));
  assert.equal(receipt.request_id, response.headers()["x-request-id"]);
  assert.equal(receipt.data.thread_id, thread_id);
  Object.assign(result, { requestId: receipt.request_id, turn: receipt.data.turn_id, job: receipt.data.job_id });
  await testControl({ action: "acknowledged", operation_id: call, phase: "model.request_received" });
  await testControl({ action: "release", operation_id: call, phase: "model.request_received" });
  // 模型接收与首条展示可任意先到。确认展示队列确实被挡住后才放行。
  await testControl({ action: "acknowledged", operation_id: sample, phase: "restart.display" });
  await testControl({ action: "phase", operation_id: sample, phase: "restart.release" });
  for (const phase of phases) await testControl({ action: "release", operation_id: sample, phase });
  await expect(view.locator(`.chat-turn[data-turn-id="${result.turn}"]`).getByText(reply, { exact: true }))
    .toBeVisible({ timeout: 60_000 });
  assert.equal(result.sendCount, 1);
  assert.deepEqual(result.pageErrors, []);
} catch (error) {
  result.error = error.stack;
  if (page && !page.isClosed()) await page.screenshot({ path: artifact("failed.png") });
  throw error;
} finally {
  await writeFile(artifact("browser-result.json"), JSON.stringify(result, null, 2));
  await run.close();
}
