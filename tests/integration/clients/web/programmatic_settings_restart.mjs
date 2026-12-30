import { access, writeFile } from 'node:fs/promises';
import { join } from 'node:path';
import { chromium } from 'playwright';
import { expect } from 'playwright/test';
import { planChatCalls, testControl } from '../../../support/e2e_control/browser_client.mjs';

const artifact = name => join(process.env.BACKYARD_BROWSER_ARTIFACT_ROOT, name);
const exists = async path => access(path).then(() => true, () => false);
const evidence = { phase: 'launch', crash_window: process.env.BACKYARD_PTC_CRASH_WINDOW,
  sessions: [], planned: [], reopened: false, settings_write_count: null,
  active_revision_delta: null, errors: [] };
let browser;
let page;
let failure;

try {
  browser = await chromium.launch({
    executablePath: process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH,
    args: ['--no-sandbox', '--disable-dev-shm-usage', `--remote-debugging-port=${process.env.BACKYARD_BROWSER_CDP_PORT}`],
  });
  const context = await browser.newContext({ viewport: { width: 1280, height: 860 } });
  page = await context.newPage();
  page.on('pageerror', error => evidence.errors.push(String(error)));
  await page.goto(process.env.BACKYARD_BROWSER_BASE_URL, { waitUntil: 'domcontentloaded' });
  await expect(page.locator('.native-session-navigation')).toBeVisible({ timeout: 30_000 });

  const command = (id, ...args) => page.evaluate(({ id, args }) => globalThis.workbench.commands.executeCommand(id, ...args), { id, args });
  const api = (path, body, headers = {}, method = body === undefined ? 'GET' : 'POST') => page.evaluate(async ({ path, body, headers, method }) => {
    const token = (await (await fetch('/api/gateway/auth/local-credential')).json()).data.token;
    const response = await fetch(path, { method, headers: { 'Content-Type': 'application/json', 'X-Local-Token': token, ...headers },
      body: body === undefined ? undefined : JSON.stringify(body) });
    const raw = await response.text();
    const envelope = JSON.parse(raw);
    if (!response.ok || envelope.code !== 0) throw new Error(JSON.stringify({ path, status: response.status, envelope }));
    return { data: envelope.data, requestId: response.headers.get('X-Request-ID'), status: response.status };
  }, { path, body, headers, method });
  const { data: { active_workspace: owner } } = await api('/api/gateway/workspaces');
  const headers = { 'X-Backyard-Target-Gateway-Id': owner.gateway_id, 'X-Backyard-Workspace-Id': owner.workspace_id };
  const source = async () => (await api('/api/v1/config/sources/workspace_root_mutable_override', undefined, headers)).data;
  const before = await source();
  const { data: session } = await api('/api/v1/sessions', { agent_id: 'default' }, headers);
  const { session_id: sessionId, thread_id: threadId } = session;
  evidence.sessions.push(sessionId);
  const uri = `backyard://${owner.gateway_id}/workspace/${owner.workspace_id}/resources/session/${sessionId}/threads/${threadId}`;
  await command('_workbench.open', uri);
  let thread = page.locator(`.backyard-thread[data-thread-id="${threadId}"]`);
  const input = thread.getByTestId('composer-input');
  await expect(input).toBeEditable({ timeout: 30_000 });
  const readyPath = process.env.BACKYARD_PTC_READY_FILE;
  const goPath = process.env.BACKYARD_PTC_GO_FILE;
  await writeFile(readyPath, JSON.stringify({ session_id: sessionId, thread_id: threadId }));
  const goDeadline = Date.now() + 60_000;
  while (!await exists(goPath)) {
    if (Date.now() > goDeadline) throw new Error('未收到设置强退场景启动信号');
    await new Promise(resolve => setTimeout(resolve, 30));
  }

  const target = { gateway_id: owner.gateway_id, workspace_id: owner.workspace_id,
    scope: 'workspace', source_key: 'workspace_root_mutable_override' };
  const finalName = `崩溃恢复方案-${evidence.crash_window}`;
  const secondName = `崩溃窗口验收-${evidence.crash_window}`;
  const program = `
settings_target = ${JSON.stringify(target)}
target_result = await call("invoke_extension_tool", {"tool_name": "read_settings", "arguments": {"domain": "model_plan", "identity": "default", "target": settings_target}})
if target_result["result"]["items"][0]["id"] != "default":
    raise ValueError("unexpected target read")
first = await call("invoke_extension_tool", {"tool_name": "preview_settings", "arguments": {"draft_action": "stage", "draft_change": {"fields": {"/llm/model_plans/default/name": ${JSON.stringify(finalName)}}}}})
draft_id = first["result"]["draft_id"]
revision = first["result"]["revision"]
second = await call("invoke_extension_tool", {"tool_name": "preview_settings", "arguments": {"draft_action": "stage", "draft_id": draft_id, "draft_revision": revision,
    "draft_change": {"fields": {"/llm/model_plans/naming/name": ${JSON.stringify(secondName)}}}}})
revision = second["result"]["revision"]
page_one = await call("invoke_extension_tool", {"tool_name": "read_settings", "arguments": {"domain": "draft", "identity": draft_id, "draft_revision": revision, "offset": 0, "limit": 1}})
page_two = await call("invoke_extension_tool", {"tool_name": "read_settings", "arguments": {"domain": "draft", "identity": draft_id, "draft_revision": revision, "offset": page_one["result"]["next_offset"], "limit": 1}})
if page_two["result"]["next_offset"] != None or page_two["result"]["total"] != 2:
    raise ValueError("unexpected draft")
preview = await call("invoke_extension_tool", {"tool_name": "preview_settings", "arguments": {"draft_action": "finalize", "draft_id": draft_id, "draft_revision": revision}})
expected = {"llm/model_plans/default/name": ${JSON.stringify(finalName)}, "llm/model_plans/naming/name": ${JSON.stringify(secondName)}}
details = preview["result"]
if (details["source_changes"]["after"] != expected or details["effective_changes"]["after"] != expected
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
{"target": target_result["status"], "draft_revision": revision, "committed": committed["result"]["state"]}
`;
  const parentArguments = JSON.stringify({ code: program });
  const workerLoss = process.env.BACKYARD_PTC_VICTIM === 'worker';
  const direct = process.env.BACKYARD_PTC_VICTIM === 'direct';
  const planned = await planChatCalls(sessionId, threadId, direct ? [
    { label: 'direct-preview', calls: [{ id: 'direct-preview-call', name: 'invoke_extension_tool',
      arguments: { tool_name: 'preview_settings', arguments: { fields: {
        '/llm/model_plans/default/name': finalName, '/llm/model_plans/naming/name': secondName,
      } } } }] },
    { label: 'direct-apply', calls: [{ id: 'crash-parent-call', name: 'invoke_extension_tool',
      arguments: { tool_name: 'apply_settings', arguments: {
        preview_id: await testControl({ action: 'next_uuid', namespace: 'settings_preview' }),
      } } }] },
  ] : [
    { label: 'crash-parent', calls: [{ id: 'crash-parent-call', name: 'run_code',
      argumentChunks: [parentArguments.slice(0, Math.ceil(parentArguments.length / 2)),
        parentArguments.slice(Math.ceil(parentArguments.length / 2))] }] },
    ...(workerLoss ? [{ label: 'worker-finish', text: '编排已结清。' }] : []),
  ], 'browser-chat-tool-loop-stub', process.env.BACKYARD_BROWSER_MODEL_ENDPOINT);
  evidence.planned = planned;
  evidence.phase = 'submit';
  await input.fill('按程序修改默认方案名称为崩溃恢复方案并提交。');
  const accepted = page.waitForResponse(response => response.url().endsWith(`/threads/${threadId}/messages`)
    && response.request().method() === 'POST');
  await thread.getByTestId('composer-send').click();
  await accepted;
  const restartPath = process.env.BACKYARD_PTC_RESTART_FILE;
  const restartDeadline = Date.now() + 120_000;
  while (!await exists(restartPath)) {
    if (Date.now() > restartDeadline) throw new Error('未观察到真实 Backend 重启');
    await new Promise(resolve => setTimeout(resolve, 50));
  }
  if (workerLoss) await expect(thread.getByText('编排已结清。', { exact: true })).toBeVisible({ timeout: 60000 });
  evidence.phase = 'reopen';
  await page.reload({ waitUntil: 'domcontentloaded' });
  await expect(page.locator('.native-session-navigation')).toBeVisible({ timeout: 30_000 });
  const sessionRead = await api(`/api/v1/sessions/${sessionId}`, undefined, headers);
  const afterRead = await api('/api/v1/config/sources/workspace_root_mutable_override', undefined, headers);
  const after = afterRead.data;
  evidence.reopened = true;
  evidence.settings_write_count = after.layer_revision - before.layer_revision;
  evidence.active_revision_delta = after.active_revision - before.active_revision;
  evidence.value = after.effective.llm.model_plans.default.name;
  evidence.source_request_id = afterRead.requestId;
  evidence.session_request_id = sessionRead.requestId;
  const expectedName = process.env.BACKYARD_PTC_CRASH_WINDOW === 'before_commit'
    ? before.effective.llm.model_plans.default.name : finalName;
  if (evidence.value !== expectedName) throw new Error(`重开配置值不符: expected=${expectedName}, actual=${evidence.value}`);
  if (evidence.settings_write_count !== (process.env.BACKYARD_PTC_CRASH_WINDOW === 'before_commit' ? 0 : 1)) {
    throw new Error(`重开配置层写入次数不符: ${evidence.settings_write_count}`);
  }
  evidence.phase = 'complete';
} catch (error) {
  failure = error;
  evidence.errors.push(String(error));
  if (page && !page.isClosed()) await page.screenshot({ path: artifact('failed.png') });
} finally {
  await writeFile(artifact('browser-result.json'), JSON.stringify(evidence, null, 2));
  if (browser) await browser.close();
}
if (failure) throw failure;
