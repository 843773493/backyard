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

  const openSession = async question => {
    const { data: session } = await api('/api/v1/sessions', { agent_id: 'default' }, headers);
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
    if (existing) await thread.getByTestId('composer-input').fill(question);
    const planned = await planChatCalls(sessionId, threadId, responses, model, endpoint);
    evidence.planned.push(...planned);
    const accepted = page.waitForResponse(response => response.url().endsWith(`/threads/${threadId}/messages`)
      && response.request().method() === 'POST');
    await thread.getByTestId('composer-send').click();
    const receipt = await accepted;
    expect(receipt.ok()).toBe(true);
    return { thread, planned };
  };

  // 两条路径都改同两个字段，计时到浏览器显示最终回答，另记来源回读。
  evidence.phase = 'ordinary';
  const before = firstRead.data;
  const ordinaryChange = { model_plans: { default: { name: '日常方案' }, naming: { name: '普通命名验收' } } };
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
first = await call("invoke_extension_tool", {"tool_name": "preview_settings", "arguments": {"draft_action": "stage", "draft_change": {"model_plans": {"default": {"name": "编排方案"}}}}})
draft_id = first["result"]["draft_id"]
revision = first["result"]["revision"]
second = await call("invoke_extension_tool", {"tool_name": "preview_settings", "arguments": {"draft_action": "stage", "draft_id": draft_id, "draft_revision": revision,
    "draft_change": {"model_plans": {"naming": {"name": "SSE 编排验收"}}}}})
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
  const held = await sourceRead();
  expect(held.data.jsonc).toBe(changed.jsonc);
  expect(held.data.layer_revision).toBe(changed.layer_revision);
  evidence.programmatic.before_commit = { request_id: held.requestId, response_bytes: held.bytes,
    elapsed_ms: held.elapsed_ms, revision: held.data.layer_revision, source_writes: held.data.layer_revision - changed.layer_revision };
  await testControl({ action: 'release_match', ...barrier });
  await expect(programThread.getByText('程序设置链路已完成。', { exact: true })).toBeVisible({ timeout: 90_000 });
  const programElapsed = performance.now() - programAt;
  const afterRead = await sourceRead();
  const after = afterRead.data;
  expect(after.effective.llm.model_plans.default.name).toBe('编排方案');
  expect(after.effective.llm.model_plans.naming.name).toBe('SSE 编排验收');
  evidence.programmatic = {
    elapsed_ms: programElapsed,
    before_commit: evidence.programmatic.before_commit,
    source_edits: after.layer_revision - changed.layer_revision,
    before_revision: changed.active_revision,
    before_layer_revision: changed.layer_revision,
    after_revision: after.active_revision,
    source_request_id: afterRead.requestId, source_bytes: afterRead.bytes,
  };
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
  const heapBeforeClose = await sampleHeap();
  processSamples.push(await sampleBrowserProcesses());
  evidence.resources = { sampled_js_heap_before_close_bytes: heapBeforeClose,
    chromium_processes: processSamples,
    sampled_chromium_peak_rss_bytes: Math.max(...processSamples.map(sample =>
      sample.reduce((sum, info) => sum + info.rss_bytes, 0))),
    node_max_rss_kb: process.resourceUsage().maxRSS, chromium_closed: false };
  expect(evidence.programmatic.source_edits).toBe(1);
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
