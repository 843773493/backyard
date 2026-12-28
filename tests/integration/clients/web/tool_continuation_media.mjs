import assert from "node:assert/strict";
import { writeFile } from "node:fs/promises";
import { join } from "node:path";
import { chromium } from "playwright";
import { expect } from "playwright/test";
import { TestRunContext } from "../../../harness/js/run-context.mjs";
import { planChatCalls, testControl } from "../../../support/e2e_control/browser_client.mjs";
import { openWorkbench } from "./persistent_tasks/workbench.mjs";

const { testFile, kind, count, prompt, reply, file, model } = JSON.parse(process.env.BACKYARD_MEDIA_PLAN);
const run = TestRunContext.fromTestFile(testFile);
const base = process.env.BACKYARD_BROWSER_BASE_URL;
const consumer = process.env.BACKYARD_BLOCKED_CONSUMER;
const blockClose = consumer === "block_close";
const marker = "先检查首个文件。";
const artifact = name => join(run.artifactsDir, name);
const evidence = { kind, pageErrors: [], calls: [], tools: [] };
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
  await openWorkbench(page, base);
  await expect(page.locator(".native-session-navigation")).toBeVisible({ timeout: 30_000 });
  const headers = {};
  const api = (path, data, method = data ? "POST" : "GET") => page.evaluate(async ({ path, headers, data, method }) => {
    const response = await fetch(path, {
      method, headers: { ...headers, "Content-Type": "application/json" }, body: JSON.stringify(data),
    });
    const body = await response.json();
    if (!response.ok || body.code !== 0 || !body.request_id || body.request_id !== response.headers.get("x-request-id")) {
      throw new Error(path + " " + response.status + " " + body.request_id);
    }
    return body.data;
  }, { path, headers, data, method });
  headers["X-Local-Token"] = (await api("/api/gateway/auth/local-credential")).token;
  const owner = evidence.owner = (await api("/api/gateway/workspaces")).active_workspace;
  headers["X-Backyard-Workspace-Id"] = owner.workspace_id;
  headers["X-Backyard-Target-Gateway-Id"] = owner.gateway_id;
  const { session_id, thread_id } = await api("/api/v1/sessions", { agent_id: "default" });
  evidence.target = { session_id, thread_id };
  if (kind === "text") {
    const path = `/api/v1/sessions/${session_id}/threads/${thread_id}/selection`;
    const { revision } = await api(path);
    const selection = await api(path, { expected_revision: revision, model_plan_id: "text" }, "PATCH");
    assert.equal(selection.model_plan_id, "text");
  }
  const plan = async (tools, final) => {
    evidence.tools.push(...tools);
    const responses = tools.map(tool => ({ label: tool.id, calls: [tool] }));
    if (blockClose) responses[0].text = marker;
    if (final) responses.push({ label: "done", text: reply });
    evidence.calls.push(...await planChatCalls(session_id, thread_id, responses,
      model, process.env.BACKYARD_BROWSER_MODEL_ENDPOINT));
  };
  const read = (path, i) => ({ id: "read_" + i, name: "read_file", arguments: { path } });
  const capture = i => ({
    id: "shot_" + i, name: "invoke_extension_tool",
    arguments: { tool_name: "screenshotPage", arguments: { pageId: evidence.pageId, selector: "#target" } },
  });
  const paired = kind === "vision" || kind === "text";
  const arm = async () => {
    const operation_id = evidence.calls.at(-1) + ":tool-call:" + evidence.tools.at(-1).id;
    await testControl({ action: "arm", operation_id, phase: "test.tool.business" });
    return operation_id;
  };
  let barrier;
  if (kind !== "file") {
    const url = "data:text/html," + encodeURIComponent(
      "<title>Capture</title><div id='target' style='width:320px;height:180px;background:linear-gradient(90deg,red 50%,blue 50%)'></div>");
    const { resource_id: pageId } = await api("/api/v1/resources/browsers", { session_id, thread_id, url });
    evidence.pageId = pageId;
    await plan(Array.from({ length: paired ? 1 : count }, (_, i) => capture(i)), !paired);
    if (paired) barrier = await arm();
  } else {
    await plan(Array.from({ length: count }, (_, i) => read(file, i)), true);
  }
  const openThread = async client => {
    await expect(client.getByTestId(`workspace-node-${JSON.stringify([owner.gateway_id, owner.workspace_id])}`))
      .toBeVisible({ timeout: 30_000 });
    await client.evaluate(uri => globalThis.workbench.commands.executeCommand("_workbench.open", uri),
      `backyard://${owner.gateway_id}/workspace/${owner.workspace_id}/resources/session/${session_id}/threads/${thread_id}`);
    const target = client.locator(`.backyard-thread[data-workspace-id="${owner.workspace_id}"][data-session-id="${session_id}"][data-thread-id="${thread_id}"]`);
    await expect(target.getByTestId("composer-input")).toBeEditable({ timeout: 30_000 });
    return target;
  };
  const view = await openThread(page);
  let peer;
  if (consumer) {
    const other = await browser.newPage();
    assert.notEqual(other.context(), page.context());
    other.on("pageerror", error => evidence.pageErrors.push(error.message));
    await openWorkbench(other, base);
    await expect(other.locator(".native-session-navigation")).toBeVisible({ timeout: 30_000 });
    peer = await openThread(other);
  }
  await view.getByTestId("composer-input").fill(prompt);
  const sent = performance.now();
  const [response] = await Promise.all([
    page.waitForResponse(r => r.request().method() === "POST" &&
      new URL(r.url()).pathname === `/api/v1/sessions/${session_id}/threads/${thread_id}/messages`),
    view.getByTestId("composer-send").click(),
  ]);
  const receipt = await response.json();
  assert(response.ok() && receipt.request_id && receipt.data?.job_id && receipt.data.turn_id, JSON.stringify(receipt));
  assert.equal(receipt.request_id, response.headers()["x-request-id"]);
  assert.equal(receipt.data.thread_id, thread_id);
  Object.assign(evidence, { request_id: receipt.request_id, turn: receipt.data.turn_id, job: receipt.data.job_id });
  await save();
  // Browser 在发布原件时分配随机 URI。只在配对组等真实工具交还 URI 后规划下一次读取。
  evidence.planReadsMs = [];
  for (let i = 0; paired && i < count; i++) {
    const operation = barrier;
    try {
      const uri = await testControl({ action: "process", name: "screenshot_uri", operation });
      const started = performance.now();
      const last = i === count - 1;
      await plan(last ? [read(uri, i)] : [read(uri, i), capture(i + 1)], last);
      if (!last) barrier = await arm();
      evidence.planReadsMs.push(performance.now() - started);
    } finally {
      await testControl({ action: "release", operation_id: operation, phase: "test.tool.business" });
    }
  }
  const activeTurn = view.locator(`.chat-turn[data-turn-id="${evidence.turn}"]`);
  const finalReply = activeTurn.getByText(reply, { exact: true });
  const failed = activeTurn.locator('.chat-turn-activity:is([data-status-kind="turn-failed"], [data-status-kind="turn-timed-out"])');
  await expect(finalReply.or(failed).first()).toBeVisible({ timeout: blockClose ? 120_000 : 1_800_000 });
  evidence.replyMs = performance.now() - sent;
  if (await failed.isVisible()) throw new Error(`工具续跑失败 ${evidence.request_id} ${await failed.innerText()}`);
  await expect.poll(async () => (await api("/api/v1/jobs/" + evidence.job)).status,
    { timeout: 60_000 }).toBe("completed");
  evidence.completed = await testControl({ action: "process", name: "media_completed", operation: evidence.job });
  evidence.completedMs = performance.now() - sent;
  if (peer) {
    evidence.clients = [];
    for (const target of [view, peer]) {
      // 工具组超过 16 项会按视口虚拟化。计时结束后让整组同时可见，再逐项核对顺序。
      await target.page().setViewportSize({ width: 1280, height: 1440 });
      const turn = target.locator(`.chat-turn[data-turn-id="${evidence.turn}"]`);
      await expect(turn.getByText(reply, { exact: true })).toBeVisible({ timeout: 30_000 });
      // 运行中就可能看到全部条目。等本端显示成功终态，再展开，避免结算折叠打断详情读取。
      const toggle = turn.locator(".chat-turn-activity > .chat-process-header > .chat-thinking-toggle");
      await expect(toggle.locator(".codicon-check")).toBeVisible({ timeout: 30_000 });
      await expect(turn.locator(".chat-turn-activity")).toHaveAttribute("data-item-count", String(count * 2 + (blockClose ? 1 : 0)));
      await expect(toggle).toHaveAttribute("aria-expanded", "false");
      await toggle.click();
      await expect(turn.locator(".chat-activity-group").first()).toBeVisible();
      for (const group of await turn.locator(".chat-activity-group > button").all()) {
        if (await group.getAttribute("aria-expanded") === "false") await group.click();
      }
      if (blockClose) await expect(turn.getByText(marker, { exact: true })).toHaveCount(1);
      const rows = turn.locator(".chat-tool-row.is-complete");
      await expect(rows).toHaveCount(count);
      const sources = await rows.evaluateAll(nodes => nodes.map(row => {
        const parts = JSON.parse(row.dataset.responseSources);
        return { call: parts.find(item => item.kind === "tool_call").source.model_call_id,
          result: parts.find(item => item.kind === "tool_result").source.item_id };
      }));
      assert.deepEqual(sources.map(item => item.call), evidence.calls.slice(0, -1));
      const results = sources.map(item => item.result);
      assert(results.every(Boolean));
      assert.equal(new Set(results).size, count);
      await rows.nth(1).locator(".chat-tool-summary").click();
      await expect(rows.nth(1).locator(".chat-tool-details")).toContainText("continuation-0:" + "x".repeat(497));
      evidence.clients.push(results);
    }
    assert.deepEqual(...evidence.clients);
  }
  assert.deepEqual(evidence.pageErrors, []);
} catch (error) {
  evidence.error = error.stack;
  if (page && !page.isClosed()) await page.screenshot({ path: artifact("failed.png") });
  throw error;
} finally {
  try { await save(); } finally { await run.close(); }
}
