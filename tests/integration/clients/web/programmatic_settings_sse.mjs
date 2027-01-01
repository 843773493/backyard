import { observeRealtime } from '../../../support/workbench/realtime.mjs';
import { writeFile } from 'node:fs/promises';
import { execFileSync } from 'node:child_process';
import { join } from 'node:path';
import { chromium } from 'playwright';
import { expect } from 'playwright/test';
import { TestRunContext } from '../../../harness/js/run-context.mjs';
import { planChatCalls, testControl } from '../../../support/e2e_control/browser_client.mjs';

const artifact = name => join(process.env.BACKYARD_BROWSER_ARTIFACT_ROOT, name);
const run = TestRunContext.fromTestFile('tests/integration/clients/web/test_programmatic_settings_sse.py');
const evidence = { phase: 'launch', mode: 'handwritten-sse', sessions: [], planned: [], ordinary: {}, programmatic: {}, reads: {}, resources: {}, errors: [] };
let page;
let browser;
let failure;

async function checkThemes(page, label, selector) {
  await page.waitForFunction(() => performance.getEntriesByName("code/didHandleExtensionPoint/themes", "mark").length > 0);
  for (const [name, scheme] of [["Light Modern", "light"], ["Dark Modern", "dark"]]) {
    const selection = page.evaluate(() => globalThis.workbench.commands.executeCommand("workbench.action.selectTheme"));
    const picker = page.locator(".quick-input-widget");
    await picker.locator("input").fill(name);
    await picker.locator(".quick-input-list .monaco-list-row").filter({ hasText: name }).first().click();
    await selection;
    await page.mouse.move(0, 0);
    await page.locator(selector).first().evaluate(node => node.scrollIntoView({ block: 'start' }));
    const contrast = Bun.spawn([
      "timeout", "35", "bash", "-c", 'ulimit -d 4194304; exec "$@"', "bash",
      "bun", "run", "check:theme-contrast", "--", page.url(),
      "--cdp", `http://127.0.0.1:${process.env.BACKYARD_BROWSER_CDP_PORT}`, "--selector", selector,
    ], { stdout: "pipe", stderr: "pipe" });
    const [stdout, stderr, exit] = await Promise.all([
      new Response(contrast.stdout).text(), new Response(contrast.stderr).text(), contrast.exited,
    ]);
    await writeFile(artifact(`${label}-contrast-${scheme}.log`), stdout + stderr);
    expect(exit, stderr).toBe(0);
    await page.locator(selector).first().scrollIntoViewIfNeeded();
    await page.screenshot({ path: artifact(`${label}-${scheme}.png`) });
  }
}

try {
  browser = await chromium.launch({
    executablePath: process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH,
    args: ['--no-sandbox', '--disable-dev-shm-usage', `--remote-debugging-port=${process.env.BACKYARD_BROWSER_CDP_PORT}`],
  });
  run.addCleanup('Chromium', () => browser.close());
  const browserCdp = await browser.newBrowserCDPSession();
  const sampleProcessRss = processId => process.platform === 'win32'
    ? Number(execFileSync('powershell.exe', ['-NoProfile', '-NonInteractive', '-Command', `(Get-Process -Id ${processId}).WorkingSet64`], { encoding: 'utf8' }).trim())
    : Number(execFileSync('ps', ['-o', 'rss=', '-p', String(processId)], { encoding: 'utf8' }).trim()) * 1024;
  const sampleBrowserProcesses = async () => {
    const { processInfo } = await browserCdp.send('SystemInfo.getProcessInfo');
    return processInfo.map(({ type, id }) => ({ type, pid: id, rss_bytes: sampleProcessRss(id) }));
  };
  const processSamples = [await sampleBrowserProcesses()];
  page = await browser.newPage({ viewport: { width: 1280, height: 860 } });
  const pageCdp = await page.context().newCDPSession(page);
  await pageCdp.send('Performance.enable');
  const sampleHeap = async () => Object.fromEntries((await pageCdp.send('Performance.getMetrics')).metrics
    .map(({ name, value }) => [name, value])).JSHeapUsedSize;
  page.on('pageerror', error => evidence.errors.push(String(error)));
  if (process.env.BACKYARD_ACTIVITY_SCENARIO === 'summary') {
    evidence.frames = [];
    observeRealtime(page, { data(request, {event, data}) {
      if (!request.path.includes('/transcript/events') || !event) return;
      const payload = data?.payload;
      evidence.frames.push({event, phase:evidence.phase, seq:data?.event_seq, cursor:payload?.snapshot_seq, model:data?.model_call_id,
        tools:payload?.tool_calls?.length, handoff:data?.history_handoff ?? payload?.history_handoff});
    }});
  }
  await page.goto(process.env.BACKYARD_BROWSER_BASE_URL, { waitUntil: 'domcontentloaded' });
  await expect(page.locator('.native-session-navigation')).toBeVisible({ timeout: 30_000 });

  const command = (id, ...args) => page.evaluate(({ id, args }) => globalThis.workbench.commands.executeCommand(id, ...args), { id, args });
  const api = (path, body, headers = {}, method = body === undefined ? 'GET' : 'POST') => page.evaluate(async ({ path, body, headers, method }) => {
    const started = performance.now();
    const token = (await (await fetch('/api/gateway/auth/local-credential')).json()).data.token;
    const signed = performance.now();
    const response = await fetch(path, { method, headers: { 'Content-Type': 'application/json', 'X-Local-Token': token, ...headers },
      body: body === undefined ? undefined : JSON.stringify(body) });
    const headersAt = performance.now();
    const raw = await response.text();
    const envelope = JSON.parse(raw);
    if (!response.ok || envelope.code !== 0) throw new Error(JSON.stringify({ path, status: response.status, envelope }));
    return { data: envelope.data, token_ms: signed - started, headers_ms: headersAt - signed, body_ms: performance.now() - headersAt, bytes: new TextEncoder().encode(raw).length, requestId: response.headers.get('X-Request-ID'), elapsed_ms: performance.now() - started };
  }, { path, body, headers, method });
  const { data: { active_workspace: owner } } = await api('/api/gateway/workspaces');
  const headers = { 'X-Backyard-Target-Gateway-Id': owner.gateway_id, 'X-Backyard-Workspace-Id': owner.workspace_id };
  const sourceRead = async () => api('/api/v1/config/sources/workspace_root_mutable_override', undefined, headers);
  const firstRead = await sourceRead();
  const warmReads = [];
  for (let index = 0; index < 20; index += 1) warmReads.push(await sourceRead());
  processSamples.push(await sampleBrowserProcesses());
  const sortedLatency = warmReads.map(read => read.elapsed_ms).sort((left, right) => left - right);
  evidence.reads = {
    route: '/api/v1/config/sources/workspace_root_mutable_override',
    first: { request_id: firstRead.requestId, response_bytes: firstRead.bytes, elapsed_ms: firstRead.elapsed_ms },
    warm_count: warmReads.length,
    samples: [firstRead, ...warmReads].map(({ requestId, bytes, elapsed_ms, token_ms, headers_ms, body_ms }) =>
      ({ requestId, bytes, elapsed_ms, token_ms, headers_ms, body_ms })),
    warm_p50_ms: sortedLatency[Math.floor((sortedLatency.length - 1) * 0.5)],
    warm_p95_ms: sortedLatency[Math.ceil(sortedLatency.length * 0.95) - 1],
    warm_max_ms: Math.max(...sortedLatency),
    request_ids: [firstRead, ...warmReads].map(read => read.requestId),
    response_bytes: [firstRead, ...warmReads].map(read => read.bytes),
    source_layer_revision: firstRead.data.layer_revision,
  };
  const model = 'browser-chat-tool-loop-stub';
  const endpoint = process.env.BACKYARD_BROWSER_MODEL_ENDPOINT;
  const extension = (id, tool_name, args) => ({ label: id, calls: [{
    id, name: 'invoke_extension_tool', arguments: { tool_name, arguments: args },
  }] });

  const openSession = async (question, agent_id = "default") => {
    const { data: session } = await api('/api/v1/sessions', { agent_id }, headers);
    const { session_id: sessionId, thread_id: threadId } = session;
    evidence.sessions.push(sessionId);
    await command('_workbench.open', `backyard://${owner.gateway_id}/workspace/${owner.workspace_id}/resources/session/${sessionId}/threads/${threadId}`);
    const thread = page.locator(`.backyard-thread[data-thread-id="${threadId}"]`);
    const input = thread.getByTestId('composer-input');
    await expect(input).toBeEditable({ timeout: 30_000 });
    await input.fill(question);
    return { sessionId, threadId, thread };
  };
  const send = async (question, responses, existing) => {
    const { sessionId, threadId, thread } = existing ?? await openSession(question);
    if (existing) {
      await thread.getByTestId('composer-input').fill(question);
      await expect(thread.getByTestId('composer-send')).toHaveAccessibleName('发送消息', {timeout:15000});
    }
    const planned = await planChatCalls(sessionId, threadId, responses, model, endpoint);
    evidence.planned.push(...planned);
    const accepted = page.waitForResponse(response => response.url().endsWith(`/threads/${threadId}/messages`)
      && response.request().method() === 'POST');
    await thread.getByTestId('composer-send').click();
    const receipt = await accepted;
    expect(receipt.ok()).toBe(true);
    return { thread, planned };
  };

  const scenario = process.env.BACKYARD_ACTIVITY_SCENARIO;
  if (scenario === "network") {
    const { verifyToolNetwork } = await import('./tool_network.mjs');
    await verifyToolNetwork({ page, send, evidence, command, owner, sourceRead, extension, checkThemes, artifact });
  } else if (scenario === "defaults") {
    for (const [scope, identity, value] of [
      ["gateway", "/logging/runtime/pretty", false],
      ["workspace", "/logging/llm_requests/retention/max_records", 3],
    ]) {
      evidence.phase = scope;
      const target = {scope, gateway_id: owner.gateway_id, source_key: scope + "_mutable_override"};
      if (scope === "workspace") target.workspace_id = owner.workspace_id;
      const preview_id = await testControl({action: "next_uuid", namespace: "settings_preview"});
      evidence[scope] = preview_id;
      const text = scope + " 安装默认设置已处理。";
      const {thread} = await send("修改 " + scope + " 无后缀配置中的 " + identity, [
        extension(scope + "-read", "read_settings", {domain: "field", identity, target}),
        extension(scope + "-preview", "preview_settings", {fields: {[identity]: value}, target}),
        extension(scope + "-save", "apply_settings", {preview_id}),
        {label: scope + "-done", text},
      ]);
      await expect(thread.getByText(text, {exact:true})).toBeVisible({timeout:60000});
    }
  } else if (scenario === "naming") {
    evidence.phase = "allocated";
    const {sessionId, threadId, thread} = await openSession("检查默认工具目录。", "coder");
    evidence.thread_id = threadId;
    const title = "交错命名验收";
    const planned = await planChatCalls(sessionId, threadId, [
      {label:"title", origin:"internal", model:"browser-naming-test-stub", reasoning:"派生思考不占主历史", text:title},
      {label:"tool", origin:"turn", reasoning:"核对目录。", text:"正在查询。", calls:[
        {id:"naming-read", name:"search_tools", arguments:{tool_ids:["read_settings"]}},
        {id:"naming-preview", name:"search_tools", arguments:{tool_ids:["preview_settings"]}},
      ]},
      {label:"resume", origin:"turn", text:"目录已核对。"},
    ], model, endpoint);
    evidence.planned.push(...planned);
    const gate = {operation_id:planned[0], phase:"model.response_ready"};
    const held = {barrier_id:"preallocated-result"};
    await testControl({action:"arm", ...gate});
    await testControl({action:"arm_match", ...held, phase:"test.tool_result.allocated", details:{session_id:sessionId}});
    try {
      await thread.getByTestId("composer-send").click();
      await testControl({action:"acknowledged", ...gate});
      evidence.allocated = (await testControl({action:"acknowledged_match", ...held})).details;
    } finally {
      await testControl({action:"release", ...gate});
      try {
        if (evidence.allocated) await expect(page.locator(".native-session-navigation").getByText(title,{exact:true})).toBeVisible({timeout:20000});
      } finally {
        await testControl({action:"release_match", ...held});
      }
    }
    await expect(thread.getByText("目录已核对。", {exact:true})).toBeVisible({timeout:30000});
    await page.screenshot({path:artifact("naming-resumed.png")});
  } else if (scenario === "actions") {
    const target = `backyard://${owner.gateway_id}/workspace/${owner.workspace_id}/resources/files/root/action-proof.txt`;
    const session = await openSession("检查工作目录并提供文件下载。");
    const { thread, sessionId } = session;
    await send("检查工作目录并提供文件下载。", [
      { label: "command", calls: [{ id: "run-one", name: "exec_command", arguments: {cmd: "pwd"} }] },
      { label: "failure", calls: [{ id: "run-failed", name: "exec_command", arguments: {cmd: "exit 7"} }] },
      { label: "download", calls: [{ id: "download-one", name: "workspace_file_transfer", arguments: {action: "request_download", target} }] },
      { label: "done", text: "文件可以下载了。" },
    ], session);
    for (const phase of ["settled", "refresh"]) {
      evidence.phase = phase;
      if (phase === "refresh") await page.reload({waitUntil: "domcontentloaded"});
      await expect(thread.getByText("文件可以下载了。", { exact: true })).toBeVisible({timeout: 60000});
      const activity = thread.locator(".chat-turn-activity").first();
      const toggle = activity.locator(":scope > .chat-process-header > .chat-thinking-toggle[aria-expanded]");
      await expect(toggle.locator(".codicon-check")).toBeVisible();
      if (await toggle.getAttribute("aria-expanded") === "false") await toggle.press("Enter");
      const group = activity.locator(".chat-activity-group > button").first();
      await expect(group).toBeVisible({timeout: 15000});
      if (await group.getAttribute("aria-expanded") === "false") await group.press("Enter");
      const button = activity.getByRole("button", {name: "下载 action-proof.txt", exact: true});
      await expect(button).toBeVisible({timeout: 15000});
      const commandRow = activity.locator(".chat-tool-row").filter({hasText: "执行命令"});
      await expect(commandRow).toHaveCount(2);
      for (const row of await commandRow.all()) {
        await row.locator(".chat-tool-summary").click({button: "right"});
        await expect(page.getByText("保留执行和输出", {exact: true}).first()).toBeVisible();
        await page.keyboard.press("Escape");
      }
      const history = "/api/v1/sessions/" + sessionId + "/history";
      const {data: tail} = await api(history, {direction: "tail"}, headers);
      const {data: outline} = await api(history, {
        turn_ids: [tail.items[0].turn_id], include: ["activity_outline"],
        source_view_id: tail.source_view_id, source_view_revision: tail.source_view_revision,
      }, headers);
      const parts = outline.items[0].response_items.filter(part => part.kind === "tool_result");
      const terminals = parts.filter(part => part.ui?.terminal).map(part => part.ui);
      expect(terminals).toHaveLength(2);
      const download = parts.find(part => part.ui?.download);
      for (const ui of terminals) {
        expect(ui.presentation).toBe("terminal");
        expect(ui.terminal.single_command).toBe(true);
      }
      expect(download.ui.download.path).toBe(target);
      if (phase === "settled") {
        evidence.terminals = terminals.map(ui => ui.terminal);
        evidence.download = download.ui.download;
      } else {
        expect(terminals.map(ui => ui.terminal)).toEqual(evidence.terminals);
        expect(download.ui.download).toEqual(evidence.download);
        expect(download.result || download.text || "").toBe("");
        await page.screenshot({path: artifact("actions.png")});
        const saved = page.waitForEvent("download", {timeout: 15000});
        await button.click();
        await (await saved).saveAs(artifact("downloaded.txt"));
      }
    }
  } else if (scenario === "summary") {
    const { verifyActivity } = await import("./tool_activity_summary.mjs");
    await verifyActivity({ page, openSession, send, evidence, model, endpoint, artifact, checkThemes, command, owner, api, headers });
  } else {
  // 两条路径都改同两个字段，计时到浏览器显示最终回答，另记来源回读。
  evidence.phase = 'ordinary';
  const before = firstRead.data;
  const ordinaryChange = { fields: { '/llm/model_plans/default/name': '日常方案', '/llm/model_plans/naming/name': '普通命名验收' } };
  const ordinaryPreview = 'ordinary-preview';
  const ordinaryApply = 'ordinary-apply';
  const ordinaryPreviewId = await testControl({ action: 'next_uuid', namespace: 'settings_preview' });
  const ordinaryAt = performance.now();
  const ordinary = await send('将默认和命名方案改名为日常方案及普通命名验收，确认生效。', [
    extension(ordinaryPreview, 'preview_settings', ordinaryChange),
    extension(ordinaryApply, 'apply_settings', { preview_id: ordinaryPreviewId }),
    extension('ordinary-read', 'read_settings', { domain: 'model_plan', identity: 'default' }),
    { label: 'ordinary-done', text: '普通设置链路已完成。' },
  ]);
  await expect(ordinary.thread.getByText('普通设置链路已完成。', { exact: true })).toBeVisible({ timeout: 60_000 });
  const ordinaryElapsed = performance.now() - ordinaryAt;
  const ordinaryTurn = ordinary.thread.locator('.chat-user-text').filter({ hasText: '将默认和命名方案改名为日常方案及普通命名验收，确认生效。' })
    .last().locator('xpath=ancestor::article[contains(@class, "chat-turn")]');
  const ordinaryActivity = ordinaryTurn.locator('.chat-turn-activity');
  const ordinaryThinking = ordinaryActivity.locator(':scope > .chat-process-header > .chat-thinking-toggle');
  await expect(ordinaryThinking.locator('.codicon-check')).toBeVisible();
  if (await ordinaryThinking.getAttribute('aria-expanded') === 'false') await ordinaryThinking.click();
  await expect(ordinaryActivity.locator('.chat-activity-group').first()).toBeVisible();
  for (const group of await ordinaryActivity.locator('.chat-activity-group > button').all()) {
    if (await group.getAttribute('aria-expanded') === 'false') await group.click({ force: true });
  }
  await expect(ordinaryActivity.locator('.chat-tool-row.is-complete')).toHaveCount(3);
  evidence.ordinary_tool_rows = await ordinaryActivity.locator('.chat-tool-row').count();
  expect(evidence.ordinary_tool_rows).toBe(3);
  const changedRead = await sourceRead();
  const changed = changedRead.data;
  expect(changed.effective.llm.model_plans.default.name).toBe('日常方案');
  expect(changed.effective.llm.model_plans.naming.name).toBe('普通命名验收');
  expect(changed.layer_revision - before.layer_revision).toBe(1);
  evidence.ordinary = { elapsed_ms: ordinaryElapsed, before_revision: before.active_revision, preview_id: ordinaryPreviewId,
    source_edits: changed.layer_revision - before.layer_revision, after_revision: changed.active_revision,
    source_request_id: changedRead.requestId, source_bytes: changedRead.bytes };
  processSamples.push(await sampleBrowserProcesses());

  // PTC：只把模型上游换成手写 SSE；程序用每个子调用真实回执中的动态引用继续。
  evidence.phase = 'programmatic';
  const settingsTarget = { gateway_id: owner.gateway_id, workspace_id: owner.workspace_id,
    scope: 'workspace', source_key: 'workspace_root_mutable_override' };
  const program = `
settings_target = ${JSON.stringify(settingsTarget)}
target = await call("invoke_extension_tool", {"tool_name": "read_settings", "arguments": {"domain": "model_plan", "identity": "default", "target": settings_target}})
if target["result"]["items"][0]["id"] != "default":
    raise ValueError("unexpected target read")
first = await call("invoke_extension_tool", {"tool_name": "preview_settings", "arguments": {"draft_action": "stage", "draft_change": {"fields": {"/llm/model_plans/default/name": "编排方案"}}}})
draft_id = first["result"]["draft_id"]
revision = first["result"]["revision"]
second = await call("invoke_extension_tool", {"tool_name": "preview_settings", "arguments": {"draft_action": "stage", "draft_id": draft_id, "draft_revision": revision,
    "draft_change": {"fields": {"/llm/model_plans/naming/name": "SSE 编排验收"}}}})
revision = second["result"]["revision"]
page_one = await call("invoke_extension_tool", {"tool_name": "read_settings", "arguments": {"domain": "draft", "identity": draft_id, "draft_revision": revision, "offset": 0, "limit": 1}})
page_two = await call("invoke_extension_tool", {"tool_name": "read_settings", "arguments": {"domain": "draft", "identity": draft_id, "draft_revision": revision, "offset": page_one["result"]["next_offset"], "limit": 1}})
if page_two["result"]["next_offset"] != None or page_two["result"]["total"] != 2:
    raise ValueError("unexpected draft")
preview = await call("invoke_extension_tool", {"tool_name": "preview_settings", "arguments": {"draft_action": "finalize", "draft_id": draft_id, "draft_revision": revision}})
expected = {"llm/model_plans/default/name": "编排方案", "llm/model_plans/naming/name": "SSE 编排验收"}
details = preview["result"]
if (details["source_changes"]["after"] != expected or details["effective_changes"]["after"] != expected
    or details["effective_changes"]["before"] != {"llm/model_plans/default/name": "日常方案", "llm/model_plans/naming/name": "普通命名验收"}
    or details["source_changes"]["before"] != details["effective_changes"]["before"]
    or details["outbound_impacts"][0]["model_plan_id"] != "default"
    or details["outbound_impacts"][1]["model_plan_id"] != "naming"
    or details["activation_conditions"]["may_charge"] != True
    or details["revision"] != revision
    or details["target_info"] != {"gateway_id": settings_target["gateway_id"], "workspace_id": settings_target["workspace_id"]}
    or details["source_info"]["source_key"] != settings_target["source_key"]
    or details["source_info"]["writable"] != True
    or details["source_info"]["layer_revision"] == None
    or details["source_info"]["layer_digest"] == None
    or details["activation_conditions"]["when"] != "after_save_and_apply"
    or details["activation_conditions"]["current_execution_unchanged"] != True):
    raise ValueError("unexpected preview")
committed = await call("invoke_extension_tool", {"tool_name": "apply_settings", "arguments": {"preview_id": details["preview_id"]}})
{"target": target["status"], "draft_revision": revision, "committed": committed["result"]["state"],
    "target_info": details["target_info"], "source_info": details["source_info"],
    "activation_conditions": details["activation_conditions"]}
`;
  const parentArguments = JSON.stringify({ code: program });
  const programAt = performance.now();
  const prepared = await openSession('用程序按草稿分批修改默认方案并提交。');
  const barrier = { barrier_id: 'ptc-sse-before-commit' };
  await testControl({ action: 'arm_match', ...barrier, phase: 'programmatic.settings.before_commit',
    details: { session_id: prepared.sessionId, thread_id: prepared.threadId } });
  const { thread: programThread } = await send('用程序按草稿分批修改默认方案并提交。', [
    { label: 'programmatic-parent', calls: [{ id: 'parent-program-call', name: 'run_code',
      argumentChunks: [parentArguments.slice(0, Math.ceil(parentArguments.length / 2)), parentArguments.slice(Math.ceil(parentArguments.length / 2))] }] },
    { label: 'programmatic-finish', text: '程序设置链路已完成。' },
  ], { sessionId: prepared.sessionId, threadId: prepared.threadId, thread: prepared.thread });
  await testControl({ action: 'acknowledged_match', ...barrier });
  const expandProgram = async thread => {
    const activity = thread.locator('.chat-turn-activity').first();
    const toggle = activity.locator(':scope > .chat-process-header > .chat-thinking-toggle');
    await expect(toggle).toBeVisible({ timeout: 15000 });
    if (await toggle.getAttribute('aria-expanded') === 'false') await toggle.click();
    await expect(activity.locator('.chat-activity-group').first()).toBeVisible();
    for (const group of await activity.locator('.chat-activity-group > button').all()) {
      if (await group.getAttribute('aria-expanded') === 'false') await group.click({ force: true });
    }
    const parent = activity.locator('.chat-tool-row').first();
    await expect(parent).toBeVisible();
    return parent;
  };
  const liveRow = await expandProgram(programThread);
  const progress = /已登记 7 · 已完成 6 · 执行中 1|7 registered · 6 completed · 1 running/;
  await expect(liveRow.locator('.chat-tool-preview').first()).toHaveText(progress);
  const observer = await browser.newPage();
  await observer.goto(page.url(), { waitUntil: 'domcontentloaded' });
  await expect(observer.locator('.native-session-navigation')).toBeVisible({ timeout: 30000 });
  const resource = `backyard://${owner.gateway_id}/workspace/${owner.workspace_id}/resources/session/${prepared.sessionId}/threads/${prepared.threadId}`;
  await observer.evaluate(uri => globalThis.workbench.commands.executeCommand('_workbench.open', uri), resource);
  const secondThread = observer.locator(`.backyard-thread[data-thread-id="${prepared.threadId}"]`);
  const snapshot = await expandProgram(secondThread);
  await expect(snapshot.locator('.chat-tool-preview').first()).toHaveText(progress);
  evidence.progress = await snapshot.innerText();
  const observerNetwork = await observer.context().newCDPSession(observer);
  await observerNetwork.send('Network.enable');
  await observerNetwork.send('Network.emulateNetworkConditions', { offline: true, latency: 0, downloadThroughput: -1, uploadThroughput: -1 });
  await expect.poll(() => observer.evaluate(() => navigator.onLine)).toBe(false);
  const held = await sourceRead();
  expect(held.data.jsonc).toBe(changed.jsonc);
  expect(held.data.layer_revision).toBe(changed.layer_revision);
  evidence.programmatic.before_commit = { request_id: held.requestId, response_bytes: held.bytes,
    elapsed_ms: held.elapsed_ms, revision: held.data.layer_revision, source_writes: held.data.layer_revision - changed.layer_revision };
  await testControl({ action: 'release_match', ...barrier });
  await expect(programThread.getByText('程序设置链路已完成。', { exact: true })).toBeVisible({ timeout: 90_000 });
  const programElapsed = performance.now() - programAt;
  await observerNetwork.send('Network.emulateNetworkConditions', { offline: false, latency: 0, downloadThroughput: -1, uploadThroughput: -1 });
  await expect(secondThread.getByText('程序设置链路已完成。', { exact: true })).toBeVisible({ timeout: 30_000 });
  await observer.close();
  const afterRead = await sourceRead();
  const after = afterRead.data;
  expect(after.effective.llm.model_plans.default.name).toBe('编排方案');
  expect(after.effective.llm.model_plans.naming.name).toBe('SSE 编排验收');
  evidence.programmatic = {
    thread_id: prepared.threadId,
    elapsed_ms: programElapsed,
    before_commit: evidence.programmatic.before_commit,
    source_edits: after.layer_revision - changed.layer_revision,
    before_revision: changed.active_revision,
    before_layer_revision: changed.layer_revision,
    after_revision: after.active_revision,
    source_request_id: afterRead.requestId, source_bytes: afterRead.bytes,
  };
  const evidencePath = `/api/v1/sessions/${prepared.sessionId}/threads/${prepared.threadId}/history/evidence`;
  const requests = [];
  page.on('response', async response => {
    if (new URL(response.url()).pathname !== evidencePath) return;
    const record = { request: response.request().postDataJSON(), status: response.status() };
    requests.push(record);
    // 只采集首次列表和选读正文。撤权后的 401 会由凭据入口主动取消响应体。
    if (requests.length > 2) return;
    record.bytes = (await response.body()).length;
    if (!response.ok()) record.error = await response.text();
    else record.identities = (await response.json()).data.program_calls?.map(call => call.operation_id);
  });
  evidence.phase = 'program-details';
  const parent = await expandProgram(programThread);
  evidence.detail_reads = requests;
  expect(requests).toHaveLength(0);
  const summary = parent.locator(':scope > .chat-tool-actions > .chat-tool-summary').first();
  await summary.click();
  const childRows = parent.locator('[data-program-sequence]');
  await expect(childRows).toHaveCount(7);
  const child = childRows.last();
  await expect(child.locator('button').first()).toBeEnabled({ timeout: 10000 });
  expect(requests).toHaveLength(1);
  expect(await childRows.evaluateAll(nodes => nodes.map(node => node.dataset.programSequence))).toEqual(['0','1','2','3','4','5','6']);
  await child.locator('button').first().click();
  await expect(child.locator('pre')).toContainText('active');
  expect(requests).toHaveLength(2);
  await child.locator('button').first().click();
  await expect(child.locator('pre')).toHaveCount(0);
  await summary.click();
  await expect(childRows).toHaveCount(0);
  expect(requests).toHaveLength(2);
  evidence.detail_reads = requests.slice();

  await page.setViewportSize({ width: 850, height: 820 });
  await summary.evaluate(node => node.scrollIntoView({ block: 'center' }));
  // 仅切断选读请求的网络，不伪造 Gateway 响应。核对临时故障不触发整份明细重读。
  await summary.click();
  await expect(childRows).toHaveCount(7);
  const transient = childRows.first();
  const unretained = childRows.nth(1).locator('.chat-tool-detail-state');
  await expect(unretained).toContainText('未保留');
  await expect(unretained.locator('button')).toHaveCount(0);
  await unretained.locator('[tabindex]').focus();
  await expect(unretained.locator('[tabindex]')).toBeFocused();
  const networkCut = route => route.abort('connectionreset');
  await page.route('**' + evidencePath, networkCut);
  await transient.locator('button').first().click();
  const failedRead = transient.locator('.chat-tool-detail-state');
  await expect(failedRead).toContainText('加载失败');
  await page.unroute('**' + evidencePath, networkCut);
  const retries = requests.length;
  await failedRead.evaluate(node => node.scrollIntoView({ block: 'center' }));
  const rowMetrics = await failedRead.evaluate(node => {
    const actions = node.parentElement;
    return { width: actions.clientWidth, scroll: actions.scrollWidth, height: actions.clientHeight,
      line: node.getBoundingClientRect().height };
  });
  expect(rowMetrics.scroll).toBeLessThanOrEqual(rowMetrics.width + 1);
  await page.screenshot({ path: artifact('program-narrow-retry.png') });
  await failedRead.getByRole('button', { name: '重试' }).click();
  await expect(transient.locator('pre')).toContainText('read_settings');
  await expect(failedRead).toHaveCount(0);
  expect(requests.slice(retries).map(row => row.request.sequence)).toEqual([0]);
  await expect(child).toBeAttached();

  // 让真实 Gateway 拒绝已失效凭据，包含公共入口的一次凭据刷新。
  const deny = route => route.continue({ headers: { ...route.request().headers(), 'x-local-token': 'expired-test-token' } });
  await page.route('**' + evidencePath, deny);
  await child.locator('button').first().click();
  await expect(childRows).toHaveCount(0);
  await expect(parent.locator('.chat-tool-detail-state')).toContainText('详情不可用');
  expect([401, 403]).toContain(requests.at(-1).status);
  await page.unroute('**' + evidencePath, deny);
  evidence.detail_faults = { rowMetrics, statuses: requests.slice(retries).map(row => row.status) };
  await summary.click();
  await summary.click();
  await expect(childRows).toHaveCount(7);
  expect(requests.at(-1).request.sequence).toBeUndefined();
  await summary.click();
  await page.setViewportSize({ width: 1280, height: 860 });
  const discovery = await api(evidencePath, { mode: 'recent', include_tool_results: true }, headers);
  const original = discovery.data.items.filter(item => item.role === 'tool');
  expect(original).toHaveLength(1);
  const itemUri = original[0].item_uri;
  // 实时行与按时间检索可分别采用图消息和真实执行结果，二者必须落在同一个 Thread。
  const seenUri = evidence.detail_reads[0].request.item_uri;
  expect(seenUri.slice(0, seenUri.lastIndexOf('/'))).toBe(itemUri.slice(0, itemUri.lastIndexOf('/')));
  expect(seenUri.split('/').at(-1)).not.toContain(':');
  expect(itemUri).toContain(`backyard://${owner.gateway_id}/workspace/${owner.workspace_id}/`);
  const lookup = { mode: 'program_calls', item_uri: itemUri };
  const firstCalls = await api(evidencePath, { ...lookup, limit: 4 }, headers);
  expect(firstCalls.data.detail_state).toBe('available');
  const nextCalls = await api(evidencePath, { ...lookup, cursor: firstCalls.data.next_cursor, limit: 4 }, headers);
  const rows = [...firstCalls.data.program_calls, ...nextCalls.data.program_calls];
  expect(rows.map(row => row.sequence)).toEqual([0, 1, 2, 3, 4, 5, 6]);
  expect(rows.every(row => !('arguments' in row || 'result' in row))).toBe(true);
  const selected = await api(evidencePath, { ...lookup, sequence: 6, expected_version: firstCalls.data.version }, headers);
  expect(evidence.detail_reads[0].identities).toEqual(rows.map(call => call.operation_id));
  expect(evidence.detail_reads[1].identities).toEqual([selected.data.program_calls[0].operation_id]);
  expect(selected.data.program_calls[0].receipt.state).toBe('active');
  evidence.historyReads = [discovery, firstCalls, nextCalls, selected].map(({ requestId, bytes }) => ({ requestId, bytes }));
  evidence.phase = 'terminal';
  const terminal = await openSession('检查当前 Thread 的终端列表。');
  const assignment = 'item = await call("invoke_extension_tool", {"tool_name": "list_terminal_sessions", "arguments": {}})';
  const codeCall = (id, code) => ({ label: id, calls: [{ id, name: 'run_code', arguments: { code } }] });
  await send('检查当前 Thread 的终端列表。', [
    extension('terminal-list', 'list_terminal_sessions', {}),
    codeCall('terminal-assign', assignment),
    codeCall('terminal-summary', assignment + '\nsessions = item["result"]["sessions"]\n{"count": len(sessions), "sessions": sessions}'),
    { label: 'terminal-end', text: '终端列表核对完成。' },
  ], terminal);
  await expect(terminal.thread.getByText('终端列表核对完成。', { exact: true })).toBeVisible({ timeout: 60000 });
  await page.reload({ waitUntil: 'domcontentloaded' });
  await expect(terminal.thread.getByText('终端列表核对完成。', { exact: true })).toBeVisible({ timeout: 30000 });
  evidence.phase = 'reopened';
  await send('沿用刚才的结果。', [{ label: 'reopened', text: '已沿用原结果。' }], terminal);
  await expect(terminal.thread.getByText('已沿用原结果。', { exact: true })).toBeVisible({ timeout: 30000 });
  const activity = terminal.thread.locator('.chat-turn-activity').first();
  const toggle = activity.locator(':scope > .chat-process-header > .chat-thinking-toggle');
  if (await toggle.getAttribute('aria-expanded') === 'false') await toggle.click();
  await expect(activity.locator('.chat-activity-group').first()).toBeVisible();
  for (const group of await activity.locator('.chat-activity-group > button').all()) {
    if (await group.getAttribute('aria-expanded') === 'false') await group.click({ force: true });
  }
  const row = activity.locator('.chat-tool-row[data-response-sources*="terminal-summary"]');
  await expect(row).toBeVisible();
  const anchor = JSON.parse(await row.getAttribute('data-response-sources')).find(part => part.kind === 'tool_result');
  if (!anchor) throw new Error('重开未找到已完成工具的来源');
  const prefix = '/api/v1/sessions/' + terminal.sessionId;
  const query = new URLSearchParams({ thread_id: terminal.threadId, item_id: anchor.source.item_id, quick: 'true' });
  const { data: point } = await api(prefix + '/fork-source-point?' + query, undefined, headers);
  const { data: fork } = await api(prefix + '/fork-context', {
    idempotency_key: crypto.randomUUID(), mode: 'view_prefix_fork', title: '终端结果分支',
    source_uri: point.source_uri, target_container_uri: point.child_container_uri,
    source_view_id: point.source_view_id, anchor_item_id: point.anchor_item_id,
  }, headers);
  evidence.phase = 'fork';
  await command('_workbench.open', `backyard://${owner.gateway_id}/workspace/${owner.workspace_id}/resources/session/${terminal.sessionId}/threads/${fork.thread_id}`);
  const forkThread = page.locator(`.backyard-thread[data-thread-id="${fork.thread_id}"]`);
  await send('核实原结果。', [{ label: 'forked', text: '分支已保留原结果。' }],
    { sessionId: terminal.sessionId, threadId: fork.thread_id, thread: forkThread });
  await expect(forkThread.getByText('分支已保留原结果。', { exact: true })).toBeVisible({ timeout: 30000 });
  expect((await sourceRead()).data.layer_revision).toBe(after.layer_revision);
  evidence.phase = 'reverse-and-interrupt';
  const parallel = await openSession('并发查找工具，复核登记顺序。');
  const hold = { barrier_id: 'ptc-reverse' };
  await testControl({ action: 'arm_match', ...hold, phase: 'programmatic.before_dispatch',
    details: { session_id: parallel.sessionId, thread_id: parallel.threadId, sequence: 0, tool_name: 'search_tools' } });
  const code = `import asyncio
await asyncio.gather(
    call("search_tools", {"tool_ids":["read_settings"]}),
    call("search_tools", {"tool_ids":["preview_settings"]}),
    call("read_file", {"path":"absent-ptc-file.txt"})
)`;
  await send('并发查找工具，复核登记顺序。', [codeCall('reverse', code)], parallel);
  await testControl({ action: 'acknowledged_match', ...hold });
  const control = '/api/v1/jobs/control?session_id=' + parallel.sessionId + '&thread_id=' + parallel.threadId;
  const running = (await api(control, undefined, headers)).data;
  let stop;
  try {
    const parent = await expandProgram(parallel.thread);
    await expect(parent.locator('.chat-tool-preview').first()).toHaveText(/已登记 3 · 已完成 2 · 执行中 1 · 异常 1/);
    await parent.locator(':scope > .chat-tool-actions > .chat-tool-summary').first().click();
    const children = parent.locator('[data-program-sequence]');
    await expect(children).toHaveCount(3);
    expect(await children.evaluateAll(nodes => nodes.map(node => node.dataset.programSequence))).toEqual(['0','1','2']);
    await expect(children.nth(0).locator('.codicon-loading')).toHaveCount(1);
    await expect(children.nth(1).locator('.codicon-check')).toHaveCount(1);
    await expect(children.nth(2).locator('.codicon-warning')).toHaveCount(1);
    evidence.reversed = await children.allInnerTexts();
    stop = api(control, { action: 'interrupt', operation_id: crypto.randomUUID().replaceAll('-', '') }, headers);
    await expect.poll(async () => (await api('/api/v1/jobs/' + running.job_id, undefined, headers)).data.status)
      .toMatch(/cancelling|cancelled/);
  } finally {
    await testControl({ action: 'release_match', ...hold });
    await stop;
  }
  await expect.poll(async () => (await api('/api/v1/jobs/' + running.job_id, undefined, headers)).data.status).toBe('cancelled');
  await expect(parallel.thread.locator('[data-program-sequence] .codicon-loading')).toHaveCount(0);
  const heapBeforeClose = await sampleHeap();
  processSamples.push(await sampleBrowserProcesses());
  evidence.resources = { sampled_js_heap_before_close_bytes: heapBeforeClose,
    chromium_processes: processSamples,
    sampled_chromium_peak_rss_bytes: Math.max(...processSamples.map(sample =>
      sample.reduce((sum, info) => sum + info.rss_bytes, 0))),
    node_max_rss_kb: process.resourceUsage().maxRSS, chromium_closed: false };
  expect(evidence.programmatic.source_edits).toBe(1);
  }
  expect(evidence.errors).toEqual([]);
} catch (error) {
  failure = error;
  if (page && !page.isClosed()) await page.screenshot({ path: artifact('failed.png') });
} finally {
  await run.close();
  evidence.resources.chromium_closed = browser?.isConnected() === false;
  await writeFile(artifact('browser-result.json'), JSON.stringify(evidence, null, 2));
}
if (failure) throw failure;
