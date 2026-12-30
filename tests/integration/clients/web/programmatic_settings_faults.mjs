import { writeFile } from 'node:fs/promises';
import { join } from 'node:path';
import { chromium } from 'playwright';
import { expect } from 'playwright/test';
import { TestRunContext } from '../../../harness/js/run-context.mjs';
import { planChatCalls, testControl } from '../../../support/e2e_control/browser_client.mjs';

const artifact = name => join(process.env.BACKYARD_BROWSER_ARTIFACT_ROOT, name);
const run = TestRunContext.fromTestFile('tests/integration/clients/web/test_programmatic_settings_faults.py');
const cases = ['diff-abandoned', 'stale-revision', 'expired-preview', 'cross-execution', 'source-conflict', 'permission-revoked', 'response-lost-after-save', 'delayed-next-job'];
const evidence = { phase: 'launch', mode: 'handwritten-sse', sessions: [], planned: [], cases: [], model_calls: 0, errors: [] };
let page;
let failure;

try {
  const browser = await chromium.launch({
    executablePath: process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH,
    args: ['--no-sandbox', '--disable-dev-shm-usage', `--remote-debugging-port=${process.env.BACKYARD_BROWSER_CDP_PORT}`],
  });
  run.addCleanup('Chromium', () => browser.close());
  page = await browser.newPage({ viewport: { width: 1280, height: 860 } });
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
    return { data: envelope.data, requestId: response.headers.get('X-Request-ID') };
  }, { path, body, headers, method });
  const { data: { active_workspace: owner } } = await api('/api/gateway/workspaces');
  const headers = { 'X-Backyard-Target-Gateway-Id': owner.gateway_id, 'X-Backyard-Workspace-Id': owner.workspace_id };
  const source = async () => (await api('/api/v1/config/sources/workspace_root_mutable_override', undefined, headers)).data;
  const model = 'browser-chat-tool-loop-stub';
  const endpoint = process.env.BACKYARD_BROWSER_MODEL_ENDPOINT;
  const open = async question => {
    const { data: session } = await api('/api/v1/sessions', { agent_id: 'default' }, headers);
    evidence.sessions.push(session.session_id);
    await command('_workbench.open', `backyard://${owner.gateway_id}/workspace/${owner.workspace_id}/resources/session/${session.session_id}/threads/${session.thread_id}`);
    const thread = page.locator(`.backyard-thread[data-thread-id="${session.thread_id}"]`);
    const input = thread.getByTestId('composer-input');
    await expect(input).toBeEditable({ timeout: 30_000 });
    await input.fill(question);
    return { session, thread };
  };
  const send = async (question, responses, existing) => {
    const { session, thread } = existing ?? await open(question);
    if (existing) await thread.getByTestId('composer-input').fill(question);
    const planned = await planChatCalls(session.session_id, session.thread_id, responses, model, endpoint);
    evidence.planned.push(...planned);
    const accepted = page.waitForResponse(response => response.url().endsWith(`/threads/${session.thread_id}/messages`)
      && response.request().method() === 'POST');
    await thread.getByTestId('composer-send').click();
    expect((await accepted).ok()).toBe(true);
    return { session, thread, planned };
  };
  const setExecution = async (toolId, enabled) => {
    const result = await api('/api/v1/tools/selection', { agent_id: 'default', changes: [
      { tool_id: toolId, execution_enabled: enabled, model_visible: enabled },
    ] }, headers, 'PATCH');
    expect(result.requestId).toMatch(/^[0-9a-f-]{36}$/i);
  };
  const target = { gateway_id: owner.gateway_id, workspace_id: owner.workspace_id, scope: 'workspace',
    source_key: 'workspace_root_mutable_override' };

  for (const kind of cases) {
    evidence.phase = kind;
    const before = await source();
    const changeName = `故障分支 ${kind}`;
    const crossPreviewId = kind === 'cross-execution'
      ? await testControl({ action: 'next_uuid', namespace: 'settings_preview' }) : null;
    const code = kind === 'diff-abandoned' ? `
target = await call("invoke_extension_tool", {"tool_name": "read_settings", "arguments": {"domain": "model_plan", "identity": "default", "target": ${JSON.stringify(target)}}})
draft = await call("invoke_extension_tool", {"tool_name": "preview_settings", "arguments": {"draft_action": "stage", "draft_change": {"fields": {"/llm/model_plans/default/name": "${changeName}"}}}})
preview = await call("invoke_extension_tool", {"tool_name": "preview_settings", "arguments": {"draft_action": "finalize", "draft_id": draft["result"]["draft_id"], "draft_revision": draft["result"]["revision"]}})
if preview["result"]["source_changes"]["after"]["llm/model_plans/default/name"] != "故意不匹配":
    result = {"state": "abandoned", "reason": "diff-mismatch"}
else:
    result = await call("invoke_extension_tool", {"tool_name": "apply_settings", "arguments": {"preview_id": preview["result"]["preview_id"]}})
result
` : kind === 'stale-revision' ? `
target = await call("invoke_extension_tool", {"tool_name": "read_settings", "arguments": {"domain": "model_plan", "identity": "default", "target": ${JSON.stringify(target)}}})
draft = await call("invoke_extension_tool", {"tool_name": "preview_settings", "arguments": {"draft_action": "stage", "draft_change": {"fields": {"/llm/model_plans/default/name": "${changeName}"}}}})
stale = await call("invoke_extension_tool", {"tool_name": "preview_settings", "arguments": {"draft_action": "stage", "draft_id": draft["result"]["draft_id"], "draft_revision": draft["result"]["revision"] + 1, "draft_change": {"fields": {"/llm/model_plans/naming/name": "不应暂存"}}}})
stale
` : kind === 'expired-preview' ? `
target = await call("invoke_extension_tool", {"tool_name": "read_settings", "arguments": {"domain": "model_plan", "identity": "default", "target": ${JSON.stringify(target)}}})
draft = await call("invoke_extension_tool", {"tool_name": "preview_settings", "arguments": {"draft_action": "stage", "draft_change": {"fields": {"/llm/model_plans/default/name": "${changeName}"}}}})
preview = await call("invoke_extension_tool", {"tool_name": "preview_settings", "arguments": {"draft_action": "finalize", "draft_id": draft["result"]["draft_id"], "draft_revision": draft["result"]["revision"]}})
replacement = await call("invoke_extension_tool", {"tool_name": "preview_settings", "arguments": {"draft_action": "replace", "draft_id": draft["result"]["draft_id"], "draft_revision": draft["result"]["revision"], "draft_change": {"fields": {"/llm/model_plans/default/name": "已替换"}}}})
await call("invoke_extension_tool", {"tool_name": "apply_settings", "arguments": {"preview_id": preview["result"]["preview_id"]}})
` : kind === 'cross-execution' ? `
target = await call("invoke_extension_tool", {"tool_name": "read_settings", "arguments": {"domain": "model_plan", "identity": "default", "target": ${JSON.stringify(target)}}})
preview = await call("invoke_extension_tool", {"tool_name": "preview_settings", "arguments": {"fields": {"/llm/model_plans/default/name": "跨执行应拒绝"}}})
preview["result"]["preview_id"]
` : kind === 'delayed-next-job' ? `
model = await call("invoke_extension_tool", {"tool_name": "preview_settings", "arguments": {
    "fields": {"/llm/providers/primary/models/ptc-next-job": {"name": "下一 job 专用", "model": "browser-chat-next-job", "config_ref": "context:provider/primary"},
    "/llm/model_plans/default/primary/model_id": "ptc-next-job"}}})
committed = await call("invoke_extension_tool", {"tool_name": "apply_settings", "arguments": {"preview_id": model["result"]["preview_id"]}})
{"commit": committed["result"], "activation_conditions": model["result"]["activation_conditions"]}
` : `
target = await call("invoke_extension_tool", {"tool_name": "read_settings", "arguments": {"domain": "model_plan", "identity": "default", "target": ${JSON.stringify(target)}}})
draft = await call("invoke_extension_tool", {"tool_name": "preview_settings", "arguments": {"draft_action": "stage", "draft_change": {"fields": {"/llm/model_plans/default/name": "${changeName}"}}}})
preview = await call("invoke_extension_tool", {"tool_name": "preview_settings", "arguments": {"draft_action": "finalize", "draft_id": draft["result"]["draft_id"], "draft_revision": draft["result"]["revision"]}})
await call("invoke_extension_tool", {"tool_name": "apply_settings", "arguments": {"preview_id": preview["result"]["preview_id"]}})
`;
    const question = `运行设置故障场景 ${kind}。`;
    const prepared = await open(question);
    const blocked = ['source-conflict', 'permission-revoked'].includes(kind);
    const barrier = { barrier_id: `ptc-${kind}` };
    if (blocked) await testControl({ action: 'arm_match', ...barrier, phase: 'programmatic.before_dispatch',
      details: { session_id: prepared.session.session_id, thread_id: prepared.session.thread_id,
        sequence: 3, target: 'apply_settings' } });
    if (kind === 'response-lost-after-save') await testControl({ action: 'arm_match', ...barrier,
      phase: 'programmatic.settings.accepted', details: { session_id: prepared.session.session_id, thread_id: prepared.session.thread_id } });
    const first = await send(question, [
      { label: `fault-${kind}`, calls: [{ id: `parent-${kind}`, name: 'run_code', arguments: { code } }] },
      { label: `done-${kind}`, text: `故障分支 ${kind} 已核对。` },
    ], prepared);
    let baseline = before;
    if (blocked) {
      await testControl({ action: 'acknowledged_match', ...barrier });
      try {
        expect((await source()).layer_revision).toBe(before.layer_revision);
        if (kind === 'permission-revoked') {
          await setExecution('apply_settings', false);
        } else {
          baseline = (await api('/api/v1/config/sources/' + target.source_key, {
            gateway_id: owner.gateway_id, workspace_id: owner.workspace_id, source_key: target.source_key,
            jsonc: before.jsonc + '\n// 另一窗口已保存本次修订\n',
            base_file_digest: before.file_digest, base_layer_revision: before.layer_revision,
            base_layer_digest: before.layer_digest, expected_active_revision: before.active_revision,
            expected_active_digest: before.active_digest, idempotency_key: crypto.randomUUID(),
          }, headers, 'PUT')).data;
          expect(baseline.edit.source_saved).toBe(true);
        }
      } finally {
        await testControl({ action: 'release_match', ...barrier });
      }
    }
    let acceptedSource;
    if (kind === 'response-lost-after-save') {
      const accepted = await testControl({ action: 'acknowledged_match', ...barrier });
      try {
        acceptedSource = await source();
        expect(acceptedSource.layer_revision).toBe(before.layer_revision + 1);
        expect(acceptedSource.jsonc).toContain(changeName);
        evidence.response_lost_after_save = { operation_id: accepted.operation_id, revision: acceptedSource.layer_revision };
      } finally {
        await testControl({ action: 'release_match', ...barrier, disconnect: true });
      }
    }
    await expect(first.thread.getByText(`故障分支 ${kind} 已核对。`, { exact: true })).toBeVisible({ timeout: 90_000 });
    if (kind === 'cross-execution') {
      const running = await source();
      expect(running.jsonc).toBe(before.jsonc);
      const applyCode = `await call("invoke_extension_tool", {"tool_name": "apply_settings", "arguments": {"preview_id": "${crossPreviewId}"}})`;
      const reused = await send('在后续执行中提交先前执行的预览。', [
        { label: 'cross-execution-parent', calls: [{ id: 'parent-cross-execution', name: 'run_code', arguments: { code: applyCode } }] },
        { label: 'cross-execution-finish', text: '跨执行预览已拒绝。' },
      ], { session: first.session, thread: first.thread });
      await expect(reused.thread.getByText('跨执行预览已拒绝。', { exact: true })).toBeVisible({ timeout: 90_000 });
      expect((await source()).jsonc).toBe(before.jsonc);
    }
    if (kind === 'permission-revoked') await setExecution('apply_settings', true);
    const current = await source();
    if (kind === 'delayed-next-job') {
      expect(current.layer_revision).toBe(before.layer_revision + 1);
      expect(current.effective.llm.providers.primary.models['ptc-next-job'].model).toBe('browser-chat-next-job');
      expect(current.effective.llm.model_plans.default.primary.model_id).toBe('ptc-next-job');
      expect(first.planned.length).toBe(2);
      evidence.delayed_next_job = { turn_calls: first.planned, source_revision: current.layer_revision,
        configured_model: current.effective.llm.providers.primary.models['ptc-next-job'].model };
      const next = await send('核对刚提交的设置已用于下一 job。', [
        { label: 'delayed-next-job-confirmed', model: 'browser-chat-next-job', text: '下一 job 已读取新方案。' },
      ], { session: first.session, thread: first.thread });
      await expect(next.thread.getByText('下一 job 已读取新方案。', { exact: true })).toBeVisible({ timeout: 90_000 });
      evidence.delayed_next_job.next_job_calls = next.planned;
    } else if (kind === 'response-lost-after-save') {
      expect(current.layer_revision).toBe(acceptedSource.layer_revision);
      expect(current.jsonc).toBe(acceptedSource.jsonc);
    } else {
      expect(current.jsonc).toBe(baseline.jsonc);
      expect(current.layer_revision).toBe(baseline.layer_revision);
    }
    evidence.cases.push(kind);
  }
  evidence.model_calls = evidence.planned.length;
  expect(evidence.errors).toEqual([]);
} catch (error) {
  failure = error;
  if (page && !page.isClosed()) await page.screenshot({ path: artifact('failed.png') });
} finally {
  await writeFile(artifact('browser-result.json'), JSON.stringify(evidence, null, 2));
  await run.close();
}
if (failure) throw failure;
