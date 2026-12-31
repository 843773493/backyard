import { expect } from "playwright/test";
import { planChatCalls, testControl } from "../../../support/e2e_control/browser_client.mjs";

export async function verifyActivity({ page, openSession, send, evidence, model, endpoint, artifact, checkThemes, command, owner, api, headers }) {
  const network = evidence.network = [];
  // 请求发起时归入当前阶段，完成时同步补齐耗时，关闭页面时不遗留异步监听任务。
  const pending = new WeakMap();
  page.on("request", request => {
    const path = new URL(request.url()).pathname;
    if (!path.startsWith("/api/") || !path.includes("/api/v1/")) return;
    const sample = { phase: evidence.phase, path };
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
    // 关闭编辑器时保存了展开态。重开会在 bootstrap 后恢复，不能在恢复途中又点一次。
    if (evidence.phase !== "reopened" && await toggle.getAttribute("aria-expanded") === "false") await toggle.click();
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
    ...[3,2,2,2,2].map((count, i) => batch(i + 1, count)),
    batch(6, 1), { label: "last", text: done },
  ], model, endpoint);
  evidence.planned.push(...planned);
  const barriers = [1, 7, 8].map(i => ({operation_id: planned[i], phase: "model.response_ready"}));
  for (const gate of barriers) await testControl({action: "arm", ...gate});
  await thread.getByTestId("composer-send").click();
  for (const [i, gate] of barriers.entries()) {
    await testControl({action: "acknowledged", ...gate, timeout: 70});
    try {
      evidence.phase = ["first-group", "gap", "resumed"][i];
      const groups = await headings(thread);
      await expect(groups).toHaveCount(i ? 2 : 1);
      await expect(groups.first()).toContainText("工具 2");
      if (i) await expect(groups.last()).toContainText(i === 1 ? "思考 5 · 工具 12" : "思考 6 · 工具 13");
      await expect(groups.last()).toContainText("已查找工具");
      await expect(groups.locator(".chat-live-activity-duration")).toHaveCount(0);
      if (i === 1) {
        const start = network.length;
        await page.waitForTimeout(4000);
        expect(network.slice(start).filter(r => /evidence|details|tool-output/.test(r.path))).toEqual([]);
        await expect(groups.last()).toContainText("已查找工具");
      }
      evidence[evidence.phase] = await groups.allTextContents();
      await page.screenshot({path: artifact(evidence.phase + ".png")});
    } finally {
      await testControl({action: "release", ...gate});
    }
  }
  await expect(thread.getByText(done, {exact:true})).toBeVisible({timeout:30000});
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
    await checkThemes(page, "activities", "[data-activity-scope] >> .chat-activity-group");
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
    // 原历史合同分别保留声明和结果，按完整调用身份核验 15 对。
    const pairs = Object.groupBy(tools, tool => tool.tool_call_id);
    expect(Object.keys(pairs)).toHaveLength(15);
    expect(Object.values(pairs).filter(pair => pair.length !== 2 || !pair[0].tool_call_id), read.requestId).toEqual([]);
    expect(tools.filter(t => t.ui?.activity?.category !== "discovery"), read.requestId).toEqual([]);
    samples.push({request_id:read.requestId, elapsed_ms:read.elapsed_ms, bytes:read.bytes});
  }
  const times = samples.map(sample => sample.elapsed_ms).sort((a,b) => a-b);
  evidence.history = {turns:6, samples, p95_ms:times[18], max_ms:times[19]};
  expect(network.filter(r => r.phase === "history" && r.path.includes("evidence"))).toEqual([]);
}
