import assert from "node:assert/strict";
import { expect } from "playwright/test";
import { planChatCalls } from "../../../support/e2e_control/browser_client.mjs";

// 同一页面原地续发。请求计划只控制模型输出，点击前不探测或预热执行状态。
export async function measureWarmTurns({ page, view, input, send, api, evidence, save, warm }) {
  const { session_id, thread_id } = evidence.target;
  const path = `/api/v1/sessions/${session_id}/threads/${thread_id}/messages`;
  const samples = evidence.samples = [];
  const planned = Array.from({ length: warm.count + Number(!evidence.cases.length) },
    (_, i) => ({ label: "warm-" + i, text: "收到序号" + i }));
  const calls = await planChatCalls(session_id, thread_id, planned,
    "browser-chat-tool-loop-stub", process.env.BACKYARD_BROWSER_MODEL_ENDPOINT);
  const matches = request => request.method() === "POST" && new URL(request.url()).pathname === path;
  evidence.sends = 0;
  page.on("request", request => { if (matches(request)) evidence.sends++; });
  // 在工作台实际解析回执的同一任务记时，驱动另读正式 HTTP 响应做身份与内容核对。
  await page.evaluate(() => {
    performance.setResourceTimingBufferSize(4000);
    globalThis.warmReceipts = new Map();
    const parse = JSON.parse;
    JSON.parse = function (...args) {
      const value = Reflect.apply(parse, this, args);
      if (value?.request_id && value.data?.operation_id && value.data.received_commit_id > 0) {
        globalThis.warmReceipts.set(value.request_id, {
          operation: value.data.operation_id, at: performance.timeOrigin + performance.now(),
        });
      }
      return value;
    };
  });
  let ready = Date.now();
  for (const [i, call] of calls.entries()) {
    const sample = { call, prompt: "本轮序号" + i, reply: planned[i].text };
    if (!evidence.cases.length && !i) evidence.first = sample;
    else samples.push(sample);
    if (sample !== evidence.first && warm.delay) await page.waitForTimeout(warm.delay);
    await input.fill(sample.prompt);
    await expect(send).toBeEnabled();
    await send.evaluate(button => button.addEventListener("click", event => {
      if (event.isTrusted) globalThis.warmClick = performance.timeOrigin + performance.now();
    }, { capture: true, once: true }));
    const response = page.waitForResponse(r => matches(r.request()), { timeout: 30000 }).then(async r => {
      const body = await r.json();
      sample.driverAck = Date.now();
      assert(r.ok() && body.code === 0 && body.request_id && body.request_id === r.headers()["x-request-id"]);
      const data = body.data;
      assert(data.session_id === session_id && data.thread_id === thread_id && data.received_commit_id > 0);
      assert(data.operation_id && data.operation_id === r.request().postDataJSON().operation_id);
      assert(data.turn_id && data.job_id && data.execution_id);
      Object.assign(sample, { requestId: body.request_id, operation: data.operation_id, turn: data.turn_id,
        job: data.job_id, execution: data.execution_id });
    });
    await Promise.all([response, send.click()]);
    await page.waitForFunction(id => globalThis.warmReceipts.has(id), sample.requestId);
    const receipt = await page.evaluate(({ id, path }) => {
      const click = globalThis.warmClick;
      const resource = performance.getEntriesByType("resource").findLast(entry =>
        entry.startTime + performance.timeOrigin >= click && new URL(entry.name).pathname === path);
      const http = resource && [resource.startTime, resource.requestStart, resource.responseStart, resource.responseEnd]
        .map(time => time + performance.timeOrigin - click);
      return { click, http, ...globalThis.warmReceipts.get(id) };
    }, { id: sample.requestId, path });
    assert.equal(receipt.operation, sample.operation);
    sample.click = receipt.click;
    sample.ack = receipt.at;
    sample.httpMs = receipt.http;
    sample.interval = sample.click - ready;
    await expect(view.locator(`.chat-turn[data-turn-id="${sample.turn}"] .chat-response-bubble`)
      .getByText(sample.reply, { exact: true })).toBeVisible({ timeout: 45000 });
    await expect.poll(async () => (await api("/api/v1/jobs/" + sample.job)).status,
      { timeout: 30000, intervals: [25, 50, 100] }).toBe("completed");
    sample.completed = Date.now();
    await expect(input).toBeEditable();
    await expect(view.locator("#interruptButton")).toHaveCount(0);
    ready = sample.ready = Date.now();
    if (sample === evidence.first) evidence.historyMs = ready - sample.click;
    await save();
  }
  assert.equal(evidence.sends, calls.length);
}
