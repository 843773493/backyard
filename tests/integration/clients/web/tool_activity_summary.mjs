import { expect } from "playwright/test";
import { captureRealtimeSocket, observeRealtime } from "../../../support/workbench/realtime.mjs";
import { planChatCalls, testControl } from "../../../support/e2e_control/browser_client.mjs";

export async function verifyActivity({ page, openSession, send, evidence, model, endpoint, artifact, checkThemes, command, owner, api, headers }) {
  const network = evidence.network = [];
  // 请求发起时归入当前阶段，完成时同步补齐耗时，关闭页面时不遗留异步监听任务。
  const pending = new WeakMap();
  page.on("request", request => {
    const path = new URL(request.url()).pathname;
    if (!path.startsWith("/api/") || !path.includes("/api/v1/")) return;
    const sample = { phase: evidence.phase, path };
    if (path.endsWith("/history")) {
      sample.query = request.postDataJSON();
      sample.snapshot = evidence.frames.findLast(frame => frame.event === "stream.snapshot")?.seq;
    }
    pending.set(request, sample);
    network.push(sample);
  });
  page.on("requestfinished", request => {
    const sample = pending.get(request);
    if (!sample) return;
    sample.elapsed_ms = request.timing().responseEnd;
    sample.request_id = request.existingResponse()?.headers()["x-request-id"];
  });
  const headings = async thread => {
    const activity = thread.locator(".chat-turn-activity").first();
    // 重开时状态栏先于过程内容就绪，等它真正可展开再操作。
    const toggle = activity.locator(":scope > .chat-process-header > .chat-thinking-toggle[aria-expanded]");
    await expect(toggle).toBeVisible({ timeout: 15000 });
    if (["settled", "refresh", "reopened"].includes(evidence.phase)) {
      await expect(toggle.locator(".codicon-check")).toBeVisible();
      await expect(toggle).toHaveAttribute("aria-busy", "false");
    }
    if (evidence.phase === "settled") await expect(toggle).toHaveAttribute("aria-expanded", "false");
    // 刷新和关闭重开都应恢复上一步的展开态，不在恢复过程中再次点击。
    if (!["refresh", "reopened"].includes(evidence.phase) && await toggle.getAttribute("aria-expanded") === "false") await toggle.click();
    await expect(toggle).toHaveAttribute("aria-expanded", "true", {timeout: 15000});
    return activity.locator(".chat-activity-group > button");
  };
  const find = id => ({ id, name: "search_tools", arguments: {tool_ids: ["read_settings"]} });
  const batch = (index, count) => ({
    label: "batch-" + index, reasoning: "第" + index + "次检查。",
    calls: Array.from({length: count}, (_, j) => find("search-" + index + "-" + j)),
  });
  evidence.phase = "first-group";
  const session = await openSession("分两组核对工具。");
  const { sessionId, threadId, thread } = session;
  const done = "分组检查结束。";
  const planned = await planChatCalls(sessionId, threadId, [
    { label: "first", calls: [find("first-1"), find("first-2")] },
    // 同一模型响应里说明帧比工具声明晚到，结算后须沿封存消息的正文和工具槽展示。
    { label: "separator", calls: [find("separator-call")], text: "接下来分批复查。" },
    ...[4,2,2,2,2].map((count, i) => batch(i + 1, count)),
    batch(6, 1), { label: "last", text: done },
  ], model, endpoint);
  evidence.planned.push(...planned);
  const observer = await page.context().browser().newContext({viewport: {width: 1120, height: 840}});
  const second = await observer.newPage();
  await second.addInitScript(captureRealtimeSocket);
  const observed = evidence.observed = [];
  const realtime = observeRealtime(second, {data(request, {event, data}) {
    if (!request.path.includes("/transcript/events")) return;
    const payload = data?.payload;
    const handoff = data?.history_handoff ?? payload?.history_handoff;
    if (handoff || event === "stream.snapshot") {
      observed.push({event, seq: data?.event_seq, phase: evidence.phase, handoff});
    }
  }});
  const subscription = () => [...realtime.active.keys()].filter(item => item.path.includes("/transcript/events"));
  const secondThread = second.locator(`.backyard-thread[data-thread-id="${threadId}"]`);
  evidence.secondary = [];
  second.on("request", request => {
    const path = new URL(request.url()).pathname;
    if (path.startsWith("/api/v1/")) evidence.secondary.push({phase: evidence.phase, path});
  });
  second.on("pageerror", error => evidence.errors.push(String(error)));
  const barriers = [1, 7, 8].map(i => ({operation_id: planned[i], phase: "model.response_ready"}));
  const held = { operation_id: planned[5] + ":tool-call:search-4-1", phase: "test.tool_result.before_handoff" };
  await testControl({action: "arm", ...held});
  for (const gate of barriers) await testControl({action: "arm", ...gate});
  await thread.getByTestId("composer-send").click();
  let released = false;
  try {
    for (const [i, gate] of barriers.entries()) {
      await testControl({action: "acknowledged", ...gate, timeout: 70});
      try {
        evidence.phase = ["first-group", "gap", "resumed"][i];
        const groups = await headings(thread);
        await expect(groups).toHaveCount(i ? 2 : 1);
        await expect(groups.first()).toContainText("工具 2");
        if (i) await expect(groups.last()).toContainText(i === 1 ? "思考 5 · 工具 13" : "思考 6 · 工具 14");
        await expect(groups.last()).toContainText("已查找工具");
        await expect(groups.locator(".chat-live-activity-duration")).toHaveCount(0);
        if (i === 1) {
          // A 的结果已写历史，B 与 C 已经派发，展示还没有收到 A 的交接。
          await testControl({action: "acknowledged", ...held, timeout: 20});
          evidence.lateHandoff = held;
          const started = performance.now();
          await second.goto(process.env.BACKYARD_BROWSER_BASE_URL, {waitUntil: "domcontentloaded"});
          await expect(second.locator(".native-session-navigation")).toBeVisible({timeout:30000});
          await second.evaluate(uri => globalThis.workbench.commands.executeCommand("_workbench.open", uri),
            `backyard://${owner.gateway_id}/workspace/${owner.workspace_id}/resources/session/${sessionId}/threads/${threadId}`);
          await expect(secondThread.getByTestId("composer-input")).toBeEditable({timeout:30000});
          const cold = await headings(secondThread);
          await second.screenshot({path:artifact("observer-cold.png")});
          await expect(cold).toHaveText(await groups.allTextContents(), {timeout:15000});
          evidence.cold = { elapsed_ms: performance.now() - started, headings: await cold.allTextContents() };
          const start = network.length;
          // 利用已有的模型等待窗口检查真实计时和紧随其后的指标位置。
          const clock = thread.locator(".chat-activity-duration").first();
          evidence.clock = await clock.evaluate(async node => {
            const samples = [];
            const sample = () => samples.push({ text: node.textContent, right: node.getBoundingClientRect().right });
            const observer = new MutationObserver(sample);
            observer.observe(node, { subtree: true, characterData: true, childList: true });
            sample();
            await new Promise(resolve => setTimeout(resolve, 4000));
            observer.disconnect();
            return samples;
          });
          const seconds = evidence.clock.filter(({ text }) => /^耗时 \d+\.\ds$/.test(text));
          if (seconds.length >= 3) expect(new Set(seconds.map(({ text }) => text.at(-2))).size).toBeGreaterThan(1);
          expect(new Set(evidence.clock.map(({ right }) => right)).size).toBe(1);
          expect(network.slice(start).filter(r => /evidence|details|tool-output|\/history$/.test(r.path))).toEqual([]);
          await expect(groups.last()).toContainText("已查找工具");
        }
        if (i === 2) {
          const warm = await headings(secondThread);
          await expect(warm).toHaveText(await groups.allTextContents());
          await testControl({action: "release", ...held});
          released = true;
          const [current] = subscription();
          expect(current).toBeDefined();
          await second.evaluate(() => window.observedRealtimeSocket.close());
          await expect.poll(() => !realtime.active.has(current) && subscription().length === 1, { timeout: 15000 }).toBe(true);
          await expect.poll(() => observed.findLast(entry => entry.handoff)?.handoff.tool_count,
            { timeout: 15000 }).toBe(16);
          evidence.reconnected = await warm.allTextContents();
          await expect(warm).toHaveText(await groups.allTextContents());
          evidence.warm = await warm.allTextContents();
          await second.screenshot({path: artifact("observer-warm.png")});
        }
        evidence[evidence.phase] = await groups.allTextContents();
        await page.screenshot({path: artifact(evidence.phase + ".png")});
      } finally {
        await testControl({action: "release", ...gate});
      }
    }
  } finally {
    if (!released) await testControl({action: "release", ...held});
  }
  await expect(thread.getByText(done, {exact:true})).toBeVisible({timeout:30000});
  await expect(secondThread.getByText(done, {exact:true})).toBeVisible({timeout:30000});
  await expect(secondThread.locator(".chat-turn-activity.is-complete > .chat-process-header"))
    .toContainText("请求完成", { timeout: 15000 });
  expect(subscription()).toHaveLength(1);
  expect(observed.slice(-4).map(entry => entry.handoff.tool_count)).toContain(15);
  expect(observed.at(-1).handoff).toMatchObject({tool_count:16, reasoning_count:6});
  // 第一端的超窗快照可能在屏障之后到达。每个新范围最多各读取一次历史窗口和它的活动尾部。
  const gapReads = network.filter(r => r.phase === "gap" && r.path.endsWith("/history"));
  const snapshots = evidence.frames.filter(frame => frame.event === "stream.snapshot" && frame.handoff);
  for (const read of gapReads) expect(snapshots.some(frame => frame.seq === read.snapshot)).toBe(true);
  for (const {seq} of snapshots) {
    const reads = gapReads.filter(read => read.snapshot === seq);
    expect(reads.length).toBeLessThanOrEqual(2);
    expect(new Set(reads.map(read => JSON.stringify(read.query))).size).toBe(reads.length);
  }
  // 只对第二端的选择订阅注入撤权，保持第一端和真实历史读取不变。
  const denied = [...realtime.active.keys()].find(item =>
    item.path.includes('/sessions/' + sessionId + '/control/events?thread_id=' + threadId));
  expect(denied).toBeDefined();
  const oldGroups = await headings(secondThread);
  await expect(oldGroups).toHaveCount(2);
  const selected = oldGroups.first();
  if (await selected.getAttribute("aria-expanded") !== "true") await selected.click();
  const deferred = Promise.withResolvers();
  let returned = false;
  await second.route("**/history", async route => {
    const query = route.request().postDataJSON();
    if (!query?.item_ids?.length) return route.continue();
    const response = await route.fetch();
    evidence.revokedRead = {status:response.status(), items:query.item_ids, revision:query.source_view_revision};
    if (!response.ok()) {
      evidence.revokedRead.error = await response.text();
      return route.fulfill({response});
    }
    await deferred.promise;
    await route.fulfill({response});
    returned = true;
  });
  try {
    await secondThread.locator(".chat-tool-summary").first().click();
    await expect.poll(() => evidence.revokedRead,
      {timeout:15000}).toMatchObject({status:200});
    await second.evaluate(id => {
      window.observedRealtimeSocket.dispatchEvent(new MessageEvent("message", {data:JSON.stringify({
        type:"error", subscription_id:id, status:403, request_id:"denied-thread", message:"测试端撤销会话读取",
      })}));
    }, denied.subscription_id);
    await expect(secondThread.getByText(done, {exact:true})).toHaveCount(0);
    await expect.poll(() => subscription().length).toBe(0);
  } finally {
    deferred.resolve();
  }
  await expect.poll(() => returned).toBe(true);
  await expect(oldGroups).toHaveCount(0);
  await expect(secondThread.getByText(done, {exact:true})).toHaveCount(0);
  await expect(thread.getByText(done, {exact:true})).toHaveCount(1);
  realtime.dispose();
  await observer.close();
  for (const phase of ["settled", "refresh", "reopened"]) {
    evidence.phase = phase;
    const started = performance.now();
    if (phase === "refresh") await page.reload({waitUntil: "domcontentloaded"});
    if (phase === "reopened") {
      await command("workbench.action.closeActiveEditor");
      await expect(thread).toHaveCount(0);
      await command("_workbench.open", "backyard://" + owner.gateway_id + "/workspace/" + owner.workspace_id +
        "/resources/session/" + sessionId + "/threads/" + threadId);
    }
    await expect(thread.getByText(done, {exact:true})).toBeVisible({timeout:30000});
    await expect(thread.getByTestId("composer-input")).toBeEditable();
    const groups = await headings(thread);
    await expect(groups).toHaveText(evidence.resumed);
    evidence[phase] = {elapsed_ms: performance.now() - started, headings: await groups.allTextContents()};
    await page.screenshot({path: artifact(phase + ".png")});
  }
  evidence.phase = "mixed-program";
  const code = ['import asyncio', 'results = await asyncio.gather(',
    ...Array(6).fill('    call("search_tools", {"tool_ids":["read_settings"]}),'),
    '    call("invoke_extension_tool", {"tool_name":"read_settings", "arguments":{"domain":"model_plan", "identity":"default"}}),',
    '    call("read_file", {"path":"secret-do-not-display.txt"})', ')',
    '[r["status"] for r in results]'].join("\n");
  const mixed = await send("核对普通调用和程序调用。", [
    {label: "mixed", calls: [find("plain-a"),find("plain-b"),find("plain-c"),{id:"eight",name:"run_code",arguments:{code}}]},
    {label:"after-program",text:"已复核子调用。"},
  ]);
  await expect(mixed.thread.getByText("已复核子调用。", {exact:true})).toBeVisible({timeout:60000});
  // 新轮的实时过程默认展开，结算后默认折叠。等折叠完成后再验证用户主动展开。
  await expect(mixed.thread.locator(".chat-turn-activity.is-complete > .chat-process-header"))
    .toContainText("请求完成", { timeout: 15000 });
  const groups = await headings(mixed.thread);
  await expect(groups).toHaveCount(1);
  await expect(groups).toContainText("工具 4（子调用 8）");
  await expect(groups).toContainText("1 项子调用失败");
  await expect(groups).toContainText("查找工具、管理设置");
  expect(network.filter(r => r.phase === "mixed-program" && r.path.includes("evidence"))).toEqual([]);
  if (await groups.getAttribute("aria-expanded") === "false") await groups.press("Enter");
  await expect(groups).toHaveAttribute("aria-expanded", "true");
  const parent = mixed.thread.locator(".chat-tool-row").filter({ hasText: "程序调用" }).first();
  await expect(parent).toContainText("子调用 8");
  await expect(parent).toContainText("程序调用 部分完成");
  await expect(groups).toContainText("1 项部分完成");
  await expect(groups).not.toContainText("1 项失败");
  await page.screenshot({path:artifact("mixed.png")});
  await parent.locator(".chat-tool-summary").first().click();
  const rows = parent.locator("[data-program-sequence]");
  await expect(rows).toHaveCount(8);
  await expect(rows.nth(6)).toContainText("管理设置");
  await expect(rows.last()).toContainText("执行失败");
  evidence.children = await rows.allTextContents();
  expect(JSON.stringify(evidence.children)).not.toContain("secret-do-not-display");
  await page.setViewportSize({width:840,height:900});
  await page.screenshot({path:artifact("children.png")});
  if (process.env.BACKYARD_PROGRAM_CONTRAST === "1") {
    await groups.evaluate(node => {node.getRootNode().host.dataset.activityScope = "";});
    await checkThemes(page, "activities", "[data-activity-scope] >> :is(.chat-activity-group, .chat-activity-duration)");
  }

  // 超过首屏默认五轮。分页读取只用原历史页，禁止通过展开详情来补工具类别。
  evidence.phase = "history";
  await command("_workbench.open", "backyard://" + owner.gateway_id + "/workspace/" + owner.workspace_id +
    "/resources/session/" + sessionId + "/threads/" + threadId);
  for (let index = 0; index < 5; index++) {
    const text = "长历史回看第 " + index + " 轮。";
    await send("补充上下文 " + index + "。" + "阶段记录。".repeat(800), [{label:"history-" + index, text}], session);
    await expect(thread.getByText(text, {exact:true})).toBeVisible({timeout:30000});
  }
  // 最后一帧正文先于结算事件到达，等第六轮结算后再从尾页取游标。
  const control = `/api/v1/jobs/control?session_id=${sessionId}&thread_id=${threadId}`;
  await expect.poll(async () => (await api(control, undefined, headers)).data.state, {timeout:15000}).toBe("idle");
  const history = selection => api("/api/v1/sessions/" + sessionId + "/threads/" + threadId + "/history", {...selection, include:["tool_summary"]}, headers);
  const latest = await history({direction:"tail", turns:5});
  expect(latest.data.items).toHaveLength(5);
  expect(latest.data.before_cursor).toBeTruthy();
  const samples = [];
  for (let i = 0; i < 20; i++) {
    const read = await history({direction:"before", cursor:latest.data.before_cursor, turns:1});
    expect(read.data.items).toHaveLength(1);
    const tools = read.data.items[0].tool_summary;
    // 原历史合同分别保留声明和结果，按完整调用身份核验 16 对。
    const pairs = Object.groupBy(tools, tool => tool.tool_call_id);
    expect(Object.keys(pairs)).toHaveLength(16);
    expect(Object.values(pairs).filter(pair => pair.length !== 2 || !pair[0].tool_call_id), read.requestId).toEqual([]);
    expect(tools.filter(t => t.ui?.activity?.category !== "discovery"), read.requestId).toEqual([]);
    samples.push({request_id:read.requestId, elapsed_ms:read.elapsed_ms, bytes:read.bytes});
  }
  const times = samples.map(sample => sample.elapsed_ms).sort((a,b) => a-b);
  evidence.history = {turns:6, samples, p95_ms:times[18], max_ms:times[19]};
  expect(network.filter(r => r.phase === "history" && r.path.includes("evidence"))).toEqual([]);
}
