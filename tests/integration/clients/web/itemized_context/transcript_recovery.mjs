import assert from "node:assert/strict";
import { execFile } from "node:child_process";
import { readFile, writeFile } from "node:fs/promises";
import { join } from "node:path";
import { promisify } from "node:util";
import { chromium } from "playwright";
import { expect } from "playwright/test";
import { planChatCalls, testControl } from "../../../../support/e2e_control/browser_client.mjs";
import { captureRealtimeSocket, observeRealtime } from "../../../../support/workbench/realtime.mjs";
import { openWorkbench, selectThread } from "../persistent_tasks/workbench.mjs";

const env = process.env;
const base = env.BACKYARD_BROWSER_BASE_URL;
const artifacts = env.BACKYARD_BROWSER_ARTIFACT_ROOT;
const facts = { phase: "setup", errors: [], events: [], history: [], samples: [],
  boundary: "真实工作台、Gateway、受管 Backend，仅模型回放手写 SSE。主动断开实时连接，延迟历史请求，注入两个订阅错误和一次工具详情 500，恢复读取真实响应。" };
const browser = await chromium.launch({ executablePath: env.PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH,
  args: ["--no-sandbox", "--disable-dev-shm-usage", "--remote-debugging-port=" + env.BACKYARD_RECOVERY_CDP_PORT] });
const context = await browser.newContext({ viewport: { width: 1440, height: 940 } });
await context.tracing.start({ screenshots: true, snapshots: false, sources: false });
const page = await context.newPage();
await page.addInitScript(captureRealtimeSocket);
page.on("pageerror", error => facts.errors.push(String(error)));
const headers = { "X-Local-Token": (await readFile(env.BACKYARD_TEST_TOKEN_FILE, "utf8")).trim() };
async function api(path, data, status = 200) {
  const response = await page.request.fetch(new URL(path, base).href, {
    method: data ? "POST" : "GET", data, headers, timeout: 60000,
  });
  const body = await response.json();
  const expected = Array.isArray(status) ? status : [status];
  assert(expected.includes(response.status()), response.status() + " " + JSON.stringify(body).slice(0, 500));
  assert(response.headers()["x-request-id"]);
  if (response.status() === 409) return body;
  return path === "/api/v1/health" ? body : body.data;
}

// 只在 WS 边界中断两个真实订阅，所有成功响应均由实际 Gateway 发出。
async function checkThemes(page, selector, prefix) {
  for (const [name, scheme] of [["Light Modern", "light"], ["Dark High Contrast", "contrast"], ["Dark Modern", "dark"]]) {
    const selection = page.evaluate(() => globalThis.workbench.commands.executeCommand("workbench.action.selectTheme"));
    const picker = page.locator(".quick-input-widget");
    await picker.locator("input").fill(name);
    await picker.locator(".quick-input-list .monaco-list-row").filter({ hasText: name }).first().click();
    await selection;
    await page.evaluate(() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve))));
    const { stdout, stderr } = await promisify(execFile)("bun", ["run", "check:theme-contrast", "--", page.url(),
      "--cdp", "http://127.0.0.1:" + env.BACKYARD_RECOVERY_CDP_PORT, "--selector", ".backyard-react-surface >> " + selector],
      { timeout: 25000 });
    await writeFile(join(artifacts, "contrast-" + prefix + scheme + ".log"), stdout + stderr);
    await page.screenshot({ path: join(artifacts, prefix + scheme + ".png") });
  }
}

async function checkSharedRecovery(browser, owner, facts, artifacts, base) {
  const client = await browser.newContext({ viewport: { width: 1600, height: 900 }, hasTouch: true });
  const target = await client.newPage();
  const proof = facts.sharedRecovery = { attempts: [], writes: [], events: [], errors: [] };
  target.on("pageerror", error => proof.errors.push(String(error)));
  const sources = new Map();
  const broken = new Set(["transcript", "execution"]);
  await target.routeWebSocket("**/api/gateway/realtime", ws => {
    const actual = ws.connectToServer();
    actual.onMessage(raw => {
      const frame = JSON.parse(raw);
      const source = sources.get(frame.subscription_id);
      if (source && frame.type === "event") proof.events.push({source, event:frame.event, id:frame.id});
      ws.send(raw);
    });
    ws.onMessage(raw => {
      const command = JSON.parse(raw);
      if (command.type === "subscribe" && command.path.includes(owner.threadId)) {
        const source = command.path.includes("/transcript/events") ? "transcript"
          : command.path.includes("/jobs/control/events") ? "execution" : undefined;
        if (source) {
          proof.attempts.push({ source, path:command.path, id:command.subscription_id, failed:broken.has(source) });
          if (broken.has(source)) {
            ws.send(JSON.stringify({ type:"error", subscription_id:command.subscription_id, status:500,
              request_id:"controlled-" + source, message:"受控订阅断开" }));
            return;
          }
          sources.set(command.subscription_id, source);
        }
      }
      actual.send(raw);
    });
  });
  target.on("request", r => {
    const path = new URL(r.url()).pathname;
    if (r.method() !== "GET" && /\/(messages|replay|recovery|jobs\/control)(\/|$)/.test(path))
      proof.writes.push([r.method(), path]);
  });
  const command = name => target.evaluate(name => globalThis.workbench.commands.executeCommand(name), name);
  try {
    await openWorkbench(target, base);
    const pane = await selectThread(target, owner, 0);
    const input = pane.getByTestId("composer-input");
    await expect(input).toBeEditable();
    await input.fill("保留正在编辑的草稿");
    const system = pane.locator('[data-status-section="system"]');
    await system.press("Enter");
    const notice = title => pane.locator(".thread-system-notice").filter({hasText:title});
    const refresh = title => notice(title).getByRole("button", {name:"重新同步", exact:true});
    await expect(refresh("会话正文")).toBeVisible();
    await expect(refresh("执行控制与队列")).toBeVisible();
    proof.before = await pane.locator(".thread-system-notices").ariaSnapshot();
    await target.screenshot({path:join(artifacts, "faults.png")});
    await checkThemes(target, ".thread-system-notices", "faults-");
    await command("workbench.action.splitEditorRight");
    const panes = target.locator('section.backyard-thread[data-thread-id="' + owner.threadId + '"]');
    await expect(panes).toHaveCount(2);
    await expect(panes.last().getByTestId("composer-input")).toBeEditable();
    assert.equal(proof.attempts.length, 2);
    await target.screenshot({path:join(artifacts, "split.png")});
    broken.clear();
    if (await system.getAttribute("aria-expanded") !== "true") await system.press("Enter");
    await refresh("会话正文").press("Enter");
    await expect.poll(() => proof.events.some(row => row.source === "transcript")).toBe(true);
    await expect(notice("会话正文")).toHaveCount(0);
    await expect(refresh("执行控制与队列")).toBeVisible();
    await refresh("执行控制与队列").tap();
    await expect.poll(() => [...new Set(proof.events.filter(row=>row.source==="execution").map(row=>row.event))].sort())
      .toEqual(["control","pending"]);
    await expect(notice("执行控制与队列")).toHaveCount(0);
    await command("workbench.action.focusSecondEditorGroup");
    await command("workbench.action.closeActiveEditor");
    await expect(panes).toHaveCount(1);
    await expect(input).toHaveValue("保留正在编辑的草稿");
    assert.deepEqual(proof.attempts.map(x => x.source).sort(), ["execution","execution","transcript","transcript"]);
    assert.deepEqual(proof.writes, []);
    assert.deepEqual(proof.errors, []);
  } finally {
    await target.screenshot({path:join(artifacts, "shared-recovery.png")});
    await client.close();
  }
}

const gates = new Map();
const control = (action, gate) => testControl({ action, ...gates.get(gate) });
async function release(gate) {
  await control("release", gate);
  gates.delete(gate);
}
let releaseHistory, releaseFrozen;
const peerContext = await browser.newContext({ viewport: { width: 1180, height: 860 } });
const peer = await peerContext.newPage();
await peer.addInitScript(captureRealtimeSocket);
peer.on("pageerror", error => facts.errors.push(String(error)));
facts.peer = { history: [], events: [], subscriptions: [] };
facts.subscriptions = [];
let pane;
try {
  const active = (await api("/api/gateway/workspaces")).active_workspace;
  headers["X-Backyard-Target-Gateway-Id"] = active.gateway_id;
  headers["X-Backyard-Workspace-Id"] = active.workspace_id;
  const session = await api("/api/v1/sessions", { title: "中断实时连接后恢复同一轮", agent_id: "default" });
  const sid = session.session_id, tid = session.initial_thread_selection.thread_id;
  const thread = "/api/v1/sessions/" + sid + "/threads/" + tid;
  const history = thread + "/history";
  const tail = () => api(history, { direction: "tail", turns: 1 });
  facts.owner = { sid, tid };
  const transcript = request => request.url.includes(thread + "/transcript/events");
  observeRealtime(peer, {
    subscribe(request) { if (transcript(request)) facts.peer.subscriptions.push(facts.phase); },
    data(request, frame) {
      if (transcript(request) && frame.event) facts.peer.events.push({ phase: facts.phase, event: frame.event,
        seq: frame.data?.event_seq, stream: frame.data?.turn_stream_id });
    },
  });
  observeRealtime(page, {
    subscribe(request) { if (transcript(request)) facts.subscriptions.push(facts.phase); },
    data(request, frame) {
      if (request.url.includes(thread + "/transcript/events") && frame.event) {
        facts.events.push({ phase: facts.phase, event: frame.event, seq: frame.data?.event_seq,
          stream: frame.data?.turn_stream_id, epoch: frame.data?.stream_epoch,
          handoff: frame.data?.payload?.history_handoff });
      }
    },
  });
  page.on("response", response => {
    if (new URL(response.url()).pathname === history) facts.history.push({ phase: facts.phase,
      status: response.status(), id: response.headers()["x-request-id"], selection: response.request().postDataJSON() });
  });
  const read = id => ({ id, name: "read_file", arguments: { path: "README.md" } });
  await checkSharedRecovery(browser, { gatewayId: active.gateway_id, workspaceId: active.workspace_id,
    sessionId: sid, threadId: tid }, facts, artifacts, base);
  const ids = await planChatCalls(sid, tid, [
    { label: "prefix", reasoning: "第一步已保存", calls: [read("prefix-read")] },
    { label: "offline", reasoning: "第二步离线期间完成",
      calls: Array.from({ length: 6 }, (_, index) => read("offline-read-" + index)) },
    { label: "volatile", reasoning: "第三步尚未提交", calls: [
      { id: "uncommitted-read", name: "read_file", argumentChunks: ['{"path":"uncommitted', '.md"}'] },
    ] },
  ], "browser-chat-tool-loop-stub", env.BACKYARD_BROWSER_MODEL_ENDPOINT);
  for (const [key, call, index] of [["reason", 0, 1], ["offline", 1, 0], ["gap", 1, 1],
    ["return", 2, 0], ["kill", 2, 2]]) {
    gates.set(key, { operation_id: ids[call], phase: "model.response_frame/" + index });
    await control("arm", key);
  }

  facts.calls = ids;
  await Promise.all([openWorkbench(page, base), openWorkbench(peer, base)]);
  pane = await selectThread(page, { gatewayId: active.gateway_id, workspaceId: active.workspace_id,
    sessionId: sid, threadId: tid }, 0);
  const groups = pane.locator(".chat-activity-group > button > .chat-activity-summary");
  const counts = async () => (await groups.allTextContents()).join(" ");
  // 两端从同一轮开始观察。只扣住它自身发出的首个冻结轮廓，WS 继续收后续工具。
  const held = new Promise(resolve => { releaseFrozen = resolve; });
  let frozen;
  await peer.route("**" + history, async route => {
    const body = route.request().postDataJSON();
    if (!frozen && body.include?.includes("activity_outline")) {
      frozen = body;
      await held;
    }
    await route.continue();
  });
  peer.on("response", async response => {
    if (new URL(response.url()).pathname !== history) return;
    const entry = { phase: facts.phase, status: response.status(), id: response.headers()["x-request-id"],
      selection: response.request().postDataJSON() };
    facts.peer.history.push(entry);
    if (response.status() === 409) entry.conflict = (await response.json()).detail;
  });
  const peerPane = await selectThread(peer, { gatewayId: active.gateway_id, workspaceId: active.workspace_id,
    sessionId: sid, threadId: tid }, 0);
  const peerCounts = async () => (await peerPane.locator(".chat-activity-group > button > .chat-activity-summary").allTextContents()).join(" ");
  const sendTo = async (target, panel, message) => {
    await panel.getByTestId("composer-input").fill(message);
    // 终态正文可以先于控制快照到达，同一主按钮此时仍可能是暂停或打断。
    const primary = panel.getByTestId("composer-send");
    const send = primary.and(panel.getByRole("button", {name:"发送消息", exact:true}));
    const attempt = {phase:facts.phase, action:await primary.getAttribute("aria-label"), posts:[]};
    (facts.sends ??= []).push(attempt);
    const record = r => {
      if (r.method() === "POST") attempt.posts.push(new URL(r.url()).pathname);
    };
    target.on("request", record);
    try {
      await expect(send).toBeEnabled({timeout:20000});
      const [response] = await Promise.all([
        target.waitForResponse(r => r.request().method() === "POST" && new URL(r.url()).pathname === thread + "/messages"),
        send.click(),
      ]);
      assert(response.ok(), await response.text());
      return (await response.json()).data;
    } catch (error) {
      await target.screenshot({path:join(artifacts, "send-failure.png")});
      throw error;
    } finally {
      target.off("request", record);
    }
  };
  const accepted = await sendTo(page, pane, "先读文件，再继续检查。");
  const turn = pane.locator('.chat-turn[data-turn-id="' + accepted.turn_id + '"]');
  facts.phase = "incremental";
  await control("acknowledged", "reason");
  await expect.poll(counts).toMatch(/思考\s*1/);
  assert.doesNotMatch(await counts(), /工具/);
  await release("reason");
  await control("acknowledged", "offline");
  await expect.poll(counts).toMatch(/工具\s*1/);
  const outline = view => ({ direction: "tail", include: ["activity_outline"], turn_ids: [accepted.turn_id],
    source_view_id: view.source_view_id, source_view_revision: view.source_view_revision });
  // 模型停在帧屏障时，上一请求的历史版本仍可能异步推进。只对测试观测请求重新取版本。
  async function currentOutline() {
    for (let attempt = 0; attempt < 5; attempt++) {
      const view = await tail();
      const result = await api(history, outline(view), [200, 409]);
      if (result.items) return result;
      assert.equal(result.detail.code, "stale_turn_cursor");
      assert.equal(result.detail.reason, "history_view_revision");
    }
    assert.fail("模型帧已停止但无法读取同一版本的历史");
  }
  const initial = await currentOutline();
  facts.initial = initial.items[0].activity_stats;
  assert.equal(facts.initial.counts.tool_count, 1);
  // 逐帧观察实际 DOM，包含空帧和短暂的计数倒退；不向产品状态写入任何数据。
  const trackTurn = target => target.evaluate(element => {
    const track = window.recoveryTrack = { phase: "incremental", frames: [], index: 0 };
    const tick = () => {
      const activity = element.querySelector(".chat-turn-activity");
      const groups = [...element.querySelectorAll(".chat-activity-group > button > .chat-activity-summary")];
      const total = label => groups.reduce((sum, item) => sum + Number(item.textContent.match(new RegExp(label + "\\s*(\\d+)"))?.[1] ?? 0), 0);
      const sample = { phase: track.phase, connected: element.isConnected, items: Number(activity?.dataset.itemCount),
        tools: total("工具"), thoughts: total("思考"), markers: element.querySelectorAll(".chat-context-marker").length,
        markerTop: Math.round(element.querySelector(".chat-context-marker")?.getBoundingClientRect().top),
        timing: activity?.querySelector(".chat-activity-duration-text")?.textContent,
        top: Math.round(element.getBoundingClientRect().top), open: activity?.classList.contains("is-open"),
        status: activity?.dataset.statusKind };
      track.index++;
      const key = JSON.stringify(sample);
      if (track.last !== key) track.frames.push({ ...sample, frame: track.index, ms: Math.round(performance.now()) });
      track.last = key;
      if (!track.stopped) requestAnimationFrame(tick);
    };
    tick();
  });
  await trackTurn(turn);
  const phase = async name => {
    facts.phase = name;
    await page.evaluate(value => { window.recoveryTrack.phase = value; }, name);
  };
  async function disconnect(client = context, target = page) {
    await client.setOffline(true);
    await target.evaluate(() => new Promise(resolve => {
      const socket = window.observedRealtimeSocket;
      if (socket.readyState === WebSocket.CLOSED) return resolve();
      socket.addEventListener("close", () => resolve(), { once: true });
      socket.close();
    }));
  }
  await phase("short-gap");
  await expect.poll(peerCounts).toMatch(/工具\s*1/);
  await Promise.all([disconnect(), disconnect(peerContext, peer)]);
  await release("offline");
  await control("acknowledged", "gap");
  await Promise.all([context.setOffline(false), peerContext.setOffline(false)]);
  await expect.poll(() => !!frozen, { timeout: 10000 }).toBe(true);
  await expect.poll(counts, { timeout: 15000 }).toMatch(/思考\s*2\b/);
  assert(facts.events.some(x => x.phase === "short-gap" && x.event === "block.delta"));
  assert(!facts.events.some(x => x.phase === "short-gap" && x.event.includes("snapshot")));
  await expect.poll(peerCounts).toMatch(/思考\s*2\b/);
  await trackTurn(peerPane.locator('.chat-turn[data-turn-id="' + accepted.turn_id + '"]'));
  await phase("offline");
  await disconnect();
  await release("gap");
  await control("acknowledged", "return");
  const latest = await currentOutline();
  facts.latest = latest.items[0].activity_stats;
  assert.deepEqual(facts.latest.counts, { tool_count: 7, reasoning_count: 2, subcall_count: 0 });
  assert(latest.source_view_revision > initial.source_view_revision);
  releaseFrozen();
  await expect.poll(() => facts.peer.history.some(row => row.conflict), { timeout: 10000 }).toBe(true);
  const conflict = facts.peer.history.find(row => row.conflict);
  assert(conflict.id);
  assert.deepEqual(conflict.selection, frozen);
  const detail = conflict.conflict;
  assert.equal(detail.cursor_epoch, detail.current_epoch);
  assert.equal(detail.code, "stale_turn_cursor");
  assert.equal(detail.reason, "history_view_revision");
  assert.equal(detail.cursor_history_view_revision, frozen.source_view_revision);
  assert(detail.current_history_view_revision >= latest.source_view_revision);
  await expect.poll(() => facts.peer.history.some(row => row.status === 200 &&
    row.selection.include?.includes("activity_outline") && row.selection.source_view_revision >= latest.source_view_revision),
    { timeout: 10000 }).toBe(true);
  await expect.poll(peerCounts).toMatch(/工具\s*7\b/);
  assert.equal(facts.peer.history.filter(row => row.selection.source_view_revision === frozen.source_view_revision
    && row.selection.include?.includes("activity_outline")).length, 1);

  // 真实重连与历史存在时差，等待至少两次浏览器绘制后才放行历史。
  const waitHistory = new Promise(resolve => { releaseHistory = resolve; });
  const paint = () => page.evaluate(() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve))));
  let waiting = false;
  let outlineDelayed = false;
  await page.route("**" + history, async route => {
    waiting = true;
    await waitHistory;
    // 历史窗口已到、分组详情未到也是一次可见交接。只延迟首个真实请求，不合成响应。
    if (!outlineDelayed && route.request().postDataJSON().include?.includes("activity_outline")) {
      outlineDelayed = true;
      await paint();
      await page.screenshot({ path: join(artifacts, "waiting-outline.png") });
    }
    await route.continue();
  });
  await phase("reconnect");
  await context.setOffline(false);
  await expect.poll(() => waiting && facts.events.some(x => x.phase === "reconnect" &&
    ["stream.snapshot", "transcript.snapshot_reference"].includes(x.event)), { timeout: 20000 }).toBe(true);
  await paint();
  await page.screenshot({ path: join(artifacts, "waiting-history.png") });
  await phase("catchup");
  releaseHistory();
  await expect.poll(counts, { timeout: 15000 }).toMatch(/工具\s*7\b/);
  await paint();
  assert(outlineDelayed);
  assert(facts.history.every(row => row.status === 200 && row.id));
  assert.equal(facts.peer.subscriptions.length, 2);
  assert.equal(facts.subscriptions.length, 3);
  facts.peer.samples = await peer.evaluate(() => {
    window.recoveryTrack.stopped = true;
    return window.recoveryTrack;
  });
  await phase("live");
  await release("return");
  await control("acknowledged", "kill");
  await expect.poll(counts).toMatch(/工具\s*8\b/);
  await expect.poll(counts).toMatch(/思考\s*3\b/);
  const live = facts.events.filter(x => x.phase === "live").map(x => x.event);
  assert(live.includes("block.delta") && live.includes("tool_call.delta"));
  assert(!live.includes("tool.started"), "最后一个工具还在生成参数，不能已经执行");
  await expect.poll(peerCounts).toMatch(/工具\s*8\b/);
  await page.screenshot({ path: join(artifacts, "before-crash.png") });
  const before = await api("/api/v1/health");
  const registered = (await api("/api/gateway/workspaces")).items.find(x => x.workspace_id === active.workspace_id);
  assert(registered?.managed && registered.backend_generation === before.backend_generation);
  await phase("crash");
  const killed = await promisify(execFile)(env.BACKYARD_TEST_PYTHON, ["-m",
    "tests.integration.clients.web.itemized_context.fork_backend_crash", String(before.process_id),
    ...JSON.parse(env.BACKYARD_TEST_GATEWAY).map(String)], { timeout: 10000 });
  facts.killed = JSON.parse(killed.stdout);
  assert.equal(facts.killed.alive, false);
  await release("kill");
  const started = await api("/api/gateway/workspaces/" + active.workspace_id + "/runtime/start", {
    expected_backend_generation: registered.backend_generation, expected_workspace_ids: registered.affected_workspace_ids,
  });
  assert.equal(started.status, "started");
  const after = await api("/api/v1/health");
  assert.notEqual(before.process_id, after.process_id);
  assert.notEqual(before.backend_generation, after.backend_generation);
  facts.restarted = { pid: after.process_id, generation: after.backend_generation };
  await phase("rollback");
  await expect.poll(async () => (await tail()).items[0]?.status, { timeout: 25000 }).toBe("failed");
  const saved = await currentOutline();
  assert.equal(saved.items[0].turn_id, accepted.turn_id);
  facts.saved = saved.items[0].activity_stats;
  assert.deepEqual(facts.saved.counts, facts.latest.counts);
  assert.equal(facts.saved.item_count, facts.latest.item_count);
  const members = page => page.items[0].response_items.map(part => [part.id, part.kind, part.tool_call_id]);
  assert.deepEqual(members(saved), members(latest), "只可撤销未提交尾部，已提交成员不能丢失、重排或重复");
  assert.doesNotMatch(JSON.stringify(saved), /uncommitted-read|第三步尚未提交/);
  const activity = turn.locator(".chat-turn-activity");
  await expect(activity).toHaveAttribute("data-status-kind", "turn-failed", { timeout: 25000 });
  await expect(activity).toHaveAttribute("data-item-count", String(facts.saved.item_count));
  await paint();
  // 终态允许自动折叠。先结束连续性采样，再由用户展开核实实际存留的分组。
  await page.evaluate(() => { window.recoveryTrack.stopped = true; });
  const toggle = activity.locator(".chat-process-header > .chat-thinking-toggle");
  if (await toggle.getAttribute("aria-expanded") === "false") await toggle.click();
  await expect(groups).toHaveText([/思考\s*2\s*·\s*工具\s*7\b/], { timeout: 15000 });
  await expect(peerPane.locator(".chat-turn-activity")).toHaveAttribute("data-status-kind", "turn-failed", { timeout: 15000 });
  await peerContext.close();
  await checkThemes(page, ".chat-turn-activity", "");
  facts.samples = await page.evaluate(() => window.recoveryTrack);
  await page.unroute("**" + history);
  await phase("detail-retry");
  const group = turn.locator(".chat-activity-group > button");
  if (await group.getAttribute("aria-expanded") === "false") await group.click();
  const tool = turn.locator(".chat-tool-row").first();
  const local = facts.local = { requests: [] };
  await page.route("**" + history, async route => {
    const selection = route.request().postDataJSON();
    if (!selection.item_ids?.length || !selection.include?.includes("tool_result")) return route.continue();
    local.requests.push(selection);
    if (local.requests.length === 1) return route.fulfill({status:500, json:{detail:"工具详情受控中断"}});
    await route.continue();
  });
  const summary = tool.locator(".chat-tool-summary[aria-expanded]");
  await summary.click();
  const retryDetail = tool.getByRole("button", {name:"重试", exact:true});
  await expect(retryDetail).toBeVisible();
  assert.equal(local.requests.length, 1);
  const detailRead = page.waitForResponse(response => new URL(response.url()).pathname === history &&
    response.ok() && response.request().postDataJSON().item_ids?.length);
  await retryDetail.press("Enter");
  local.id = (await detailRead).headers()["x-request-id"];
  await expect(retryDetail).toHaveCount(0);
  await expect(summary).toHaveAttribute("aria-busy", "false");
  assert(local.id && local.requests.length === 2);
  assert.deepEqual(local.requests[1], local.requests[0]);
  await page.unroute("**" + history);
  await group.click();
  await phase("explicit-retry");
  const nextIds = await planChatCalls(sid, tid, [
    { label: "retry-first", reasoning: "重试后重新确认文件", calls: [read("retry-read")] },
    { label: "retry-end", text: "断线时已完成，空闲后也能看到。" },
    { label: "next-first", reasoning: "上轮保留的思考", calls: [read("adopt-read")] },
    { label: "next-end", text: "这是上轮的已提交回答。" },
    { label: "successor", reasoning:"下一轮的思考", text: "下一轮独立完成。" },
  ], "browser-chat-tool-loop-stub", env.BACKYARD_BROWSER_MODEL_ENDPOINT);
  facts.calls.push(...nextIds);
  for (const [name, operation_id, step] of [
    ["retryTool", nextIds[0]+":tool-call:retry-read", "agent.tool.before_invoke"],
    ["idle", nextIds[1], "model.response_frame/1"],
    ["adopt", nextIds[3], "model.response_frame/1"],
    ["successor", nextIds[4], "model.response_frame/1"],
    ["final", nextIds[4], "model.response_frame/2"],
  ]) {
    gates.set(name, {operation_id, phase:step});
    await control("arm", name);
  }
  const notices = pane.locator('[data-status-section="system"]');
  if (await notices.getAttribute("aria-expanded") !== "true") await notices.click();
  await pane.getByRole("button", {name:"重试本轮", exact:true}).click();
  const replayPath = thread + "/turns/" + accepted.turn_id + "/replay";
  const retryResponse = page.waitForResponse(response => new URL(response.url()).pathname === replayPath);
  await page.getByRole("dialog", {name:"重试本轮"}).getByRole("button", {name:"确认重试"}).click();
  const response = await retryResponse;
  const retried = (await response.json()).data;
  assert.equal(retried.operation_id, response.request().postDataJSON().operation_id);
  assert.deepEqual([retried.action, retried.thread_id, retried.replaced_message_id], ["retry_failed", tid, accepted.message_id]);
  facts.retry = { id:response.headers()["x-request-id"], original:accepted.message_id, turn:retried.turn_id, job:retried.job_id };
  await control("acknowledged", "retryTool");
  await release("retryTool");
  await control("acknowledged", "idle");
  const row = id => pane.locator('.chat-turn[data-turn-id="' + id + '"]');
  await expect(row(retried.turn_id).locator(".chat-activity-group")).toContainText(/工具\s*1/);
  await phase("idle");
  // 让 Chromium 保持一段真实的组合输入，跨过断开、重订阅和迟到的终态交接。
  const composing = pane.getByTestId("composer-input");
  await composing.fill("草稿");
  await composing.press("End");
  const ime = await context.newCDPSession(page);
  await ime.send("Input.imeSetComposition", {text:"pin", selectionStart:3, selectionEnd:3});
  await expect(composing).toHaveValue("草稿pin");
  console.log("开始测试断线期间的组合输入");
  const stoppedAt = performance.now();
  await disconnect();
  await release("idle");
  await expect.poll(async () => (await tail()).items[0]?.status, {timeout:20000}).toBe("completed");
  const readyAt = performance.now();
  await context.setOffline(false);
  await expect(row(retried.turn_id)).toContainText("断线时已完成，空闲后也能看到。", {timeout:20000});
  facts.idle = { external:readyAt-stoppedAt, recovery:performance.now()-readyAt };
  console.log("已看到恢复终态，验证焦点与组合输入");
  await expect(composing).toBeFocused();
  await expect(composing).toHaveValue("草稿pin");
  console.log("提交拼音候选");
  await ime.send("Input.insertText", {text:"拼"});
  await expect(composing).toHaveValue("草稿拼");
  facts.ime = await composing.inputValue();
  await ime.detach();
  console.log("已提交拼音候选");
  await phase("handoff");
  const second = await browser.newContext({viewport:{width:1180,height:860}});
  const secondPage = await second.newPage();
  await openWorkbench(secondPage, base);
  const other = await selectThread(secondPage, { gatewayId: active.gateway_id, workspaceId: active.workspace_id,
    sessionId:sid, threadId:tid }, 0);
  const a = await sendTo(page, pane, "再读一次并保留过程");
  await control("acknowledged", "adopt");
  const aRow = row(a.turn_id);
  await expect(aRow.locator(".chat-activity-group")).toContainText(/工具\s*1/);
  await trackTurn(aRow);
  await disconnect();
  await release("adopt");
  await expect(other).toContainText("这是上轮的已提交回答。", {timeout:20000});
  const b = await sendTo(secondPage, other, "另起一轮");
  await control("acknowledged", "successor");
  const handoff = facts.handoff = {a:a.turn_id, b:b.turn_id, reads:[]};
  let unblock;
  const hold = new Promise(resolve => {unblock = resolve;});
  releaseHistory = unblock;
  await page.route("**"+history, async route => {
    handoff.reads.push(route.request().postDataJSON());
    await hold;
    await route.continue();
  });
  await phase("handoff-held");
  const reconnectAt = performance.now();
  await context.setOffline(false);
  await expect.poll(() => handoff.reads.length, {timeout:18000}).toBeGreaterThan(0);
  await expect(row(b.turn_id)).toBeVisible({timeout:10000});
  await release("successor");
  await control("acknowledged", "final");
  await expect(row(b.turn_id)).toContainText("下一轮独立完成。");
  handoff.live = performance.now()-reconnectAt;
  await paint();
  const heldFrame = await page.evaluate(() => window.recoveryTrack.index);
  await page.waitForFunction(start => window.recoveryTrack.index >= start + 12, heldFrame);
  await phase("handoff-release");
  const releasedAt = performance.now();
  unblock();
  await expect(aRow).toContainText("这是上轮的已提交回答。", {timeout:15000});
  await expect(row(b.turn_id)).toContainText("下一轮独立完成。");
  await paint();
  handoff.history = performance.now()-releasedAt;
  handoff.trace = await page.evaluate(() => {
    window.recoveryTrack.stopped = true;
    return window.recoveryTrack;
  });
  await release("final");
  await expect.poll(async () => (await tail()).items[0]?.status, {timeout:15000}).toBe("completed");
  await second.close();
  await page.unroute("**"+history);
  await phase("budget");
  const measured = facts.measured = { samples: [] };
  for (let i=0; i<=20; i++) {
    const start = performance.now();
    const response = await page.request.post(new URL(history,base).href, {headers,data:{direction:"tail",turns:5}});
    const bytes = await response.body();
    const value = JSON.parse(bytes);
    const elapsed = performance.now()-start;
    measured.samples.push({elapsed, bytes:bytes.length, id:value.request_id, count:value.data?.items.length});
    assert(response.ok() && value.request_id && value.request_id === response.headers()["x-request-id"]);
    assert.equal(value.data.thread_id, tid);
    assert(value.data.items.some(turn => turn.turn_id === b.turn_id && turn.status === "completed"));
  }
  const timings = measured.samples.slice(1).map(sample=>sample.elapsed).sort((a,b)=>a-b);
  Object.assign(measured, {first:measured.samples[0].elapsed,p50:timings[9],p95:timings[18],max:timings.at(-1),
    turns:await pane.locator(".chat-turn").count(), nodes:await pane.locator("[data-transcript-node]").count()});
  assert(measured.first <= 3000 && measured.p95 <= 500 && measured.max <= 1500);
  assert(handoff.trace.frames.every(frame => frame.connected && (!frame.open || frame.tools === 1 && frame.thoughts === 1 && Math.abs(frame.top - handoff.trace.frames[0].top) <= 1)),
    "历史接管过程中已有分组缺失或重复");
  await phase("complete");
} catch (error) {
  console.error(facts.phase, error);
  throw error;
} finally {
  releaseHistory?.();
  releaseFrozen?.();
  await context.setOffline(false);
  for (const gate of gates.values()) await testControl({ action: "release", ...gate });
  facts.samples ??= await page.evaluate(() => window.recoveryTrack);
  await writeFile(join(artifacts, "recovery.json"), JSON.stringify(facts, null, 2));
  await page.screenshot({ path: join(artifacts, "recovery.png") });
  await context.tracing.stop({ path: join(artifacts, "trace.zip") });
  await browser.close();
}
// 在两段故障都结束后统一报告。仅检查最终值会漏掉中途闪空或把旧项重复加到新统计上。
const peerFrames = facts.peer.samples.frames;
assert(peerFrames.length >= 2);
assert.deepEqual(peerFrames.filter(frame => !frame.connected || !frame.open || frame.thoughts !== 2
  || frame.tools < 1 || frame.tools > 7 || frame.items < facts.initial.item_count || frame.items > facts.latest.item_count
  || frame.markers !== peerFrames[0].markers || Math.abs(frame.top - peerFrames[0].top) > 1), [],
  "持续连接端出现空白、计数或锚点异常");
const frames = facts.samples.frames;
for (const samples of [frames, peerFrames]) {
  const durations = samples.filter(frame => frame.open).map(frame => Number(frame.timing?.match(/[\d.]+/)?.[0]));
  assert(durations.every((value, index) => Number.isFinite(value) && (!index || value >= durations[index - 1])),
    "活动回合计时消失或倒退");
}
const faults = frames.filter(frame => {
  const beforeLive = ["incremental", "short-gap", "offline", "reconnect", "catchup"].includes(frame.phase);
  const waiting = ["offline", "reconnect", "catchup"].includes(frame.phase);
  if (!frame.connected || Math.abs(frame.top - frames[0].top) > 1 || frame.markers !== frames[0].markers
      || Math.abs(frame.markerTop - frames[0].markerTop) > 1 || (frames[0].timing && !frame.timing && frame.open)) return true;
  if (!(frame.items >= (beforeLive ? facts.initial.item_count : facts.latest.item_count)
    && frame.items <= facts.latest.item_count + (beforeLive ? 0 : 2))) return true;
  if (!frame.open) return frame.status !== "turn-failed" || frame.items !== facts.saved.item_count;
  return frame.tools < (beforeLive ? 1 : 7) || frame.tools > (beforeLive ? 7 : 8)
    || frame.thoughts < (waiting || !beforeLive ? 2 : 1) || frame.thoughts > (beforeLive ? 2 : 3);
});
assert.deepEqual(faults, [], "重连或回退期间出现已显示内容消失、重复计数或气泡跳动");
