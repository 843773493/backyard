import { writeFile } from 'node:fs/promises';
import { join } from 'node:path';
import { failureMessage } from '@backyard/plugin-sdk/failures';
import { chromium } from 'playwright';
import { expect } from 'playwright/test';
import { TestRunContext } from '../../../harness/js/run-context.mjs';
import { planChatCalls, testControl } from '../../../support/e2e_control/browser_client.mjs';

const artifact = name => join(process.env.BACKYARD_BROWSER_ARTIFACT_ROOT, name);
const run = TestRunContext.fromTestFile('tests/integration/clients/web/test_assisted_settings_performance.py');
const evidence = { cases: [], phase: 'launch' };
let page;
let readCurrentJob;
const safeError = error => failureMessage(error, { maxBytes: 1536 });
async function checkedReceipt(response) {
  const receipt = await response.json();
  const id = response.headers()['x-request-id'];
  if (!response.ok() || receipt.code !== 0 || !id || receipt.request_id !== id) {
    throw new Error(`HTTP ${response.status()} request_id=${id} code=${receipt.code} ${safeError(receipt.message ?? receipt.detail?.message ?? receipt.detail)}`);
  }
  return receipt;
}
try {
  const browser = await chromium.launch({ executablePath: process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH,
    args: ['--no-sandbox', '--disable-dev-shm-usage'] });
  run.addCleanup('Chromium', () => browser.close());
  page = await browser.newPage();
  await page.goto(process.env.BACKYARD_BROWSER_BASE_URL, { waitUntil: 'domcontentloaded' });
  await expect(page.locator('.native-session-navigation')).toBeVisible({ timeout: 30_000 });
  const api = (path, headers = {}, body) => page.evaluate(async ({ path, headers, body }) => {
    const started = performance.now();
    const token = (await (await fetch('/api/gateway/auth/local-credential')).json()).data.token;
    const response = await fetch(path, { headers: { ...headers, 'X-Local-Token': token, 'Content-Type': 'application/json' },
      method: body ? 'POST' : 'GET', body: JSON.stringify(body) });
    const raw = await response.arrayBuffer();
    const receipt = JSON.parse(new TextDecoder().decode(raw));
    const ms = performance.now() - started;
    if (!response.ok || receipt.code !== 0 || !receipt.request_id || receipt.request_id !== response.headers.get('x-request-id')) {
      throw new Error(path + ' HTTP ' + response.status + ' request_id=' + receipt.request_id + ' ' + receipt.message);
    }
    if (path.startsWith('/api/v1/config/sources/')) {
      const source = receipt.data;
      if (!source.jsonc || !source.effective.llm.model_plans.naming ||
          source.gateway_id !== headers['X-Backyard-Target-Gateway-Id'] ||
          source.workspace_id !== headers['X-Backyard-Workspace-Id'] || !path.endsWith('/' + source.source_key)) {
        throw new Error('来源或生效内容不符 ' + receipt.request_id);
      }
      return { ms, bytes: raw.byteLength, request_id: receipt.request_id, nodes: source.nodes.length,
        activeRevision: source.active_revision };
    }
    return receipt.data;
  }, { path, headers, body });
  const owner = evidence.owner = (await api('/api/gateway/workspaces')).active_workspace;
  const headers = { 'X-Backyard-Target-Gateway-Id': owner.gateway_id, 'X-Backyard-Workspace-Id': owner.workspace_id };
  const pending = new Set();
  page.on('request', request => {
    if (new URL(request.url()).pathname.startsWith('/api/')) pending.add(request);
  });
  page.on('requestfinished', request => pending.delete(request));
  page.on('requestfailed', request => pending.delete(request));
  const tool = (id, args) => ({ label: id, calls: [{ id, name: 'invoke_extension_tool',
    arguments: { tool_name: id + '_settings', arguments: args } }] });
  const send = async (kind, prompt, steps) => {
    evidence.phase = kind + '-' + evidence.cases.length;
    const { session_id: session, thread_id: thread } = await api('/api/v1/sessions', headers, { agent_id: 'default' });
    const calls = await planChatCalls(session, thread, [...steps, { label: 'done', text: '已完成。' }],
      'browser-chat-tool-loop-stub', process.env.BACKYARD_BROWSER_MODEL_ENDPOINT);
    const entry = { kind, session, thread, calls };
    evidence.cases.push(entry);
    await page.evaluate(uri => globalThis.workbench.commands.executeCommand('_workbench.open', uri),
      'backyard://' + owner.gateway_id + '/workspace/' + owner.workspace_id + '/resources/session/' + session + '/threads/' + thread);
    const view = page.locator('.backyard-thread[data-thread-id="' + thread + '"]');
    await view.getByTestId('composer-input').fill(prompt);
    const measureIdle = ['ordinary', 'apply', 'approval'].includes(kind);
    const activities = [];
    const trackActivities = request => {
      if (request.method() === 'GET' && new URL(request.url()).pathname ===
          `/api/v1/sessions/${session}/threads/${thread}/status-notices/activities`) activities.push(request);
    };
    if (measureIdle) page.on('request', trackActivities);
    const accepted = page.waitForResponse(r => r.url().endsWith('/threads/' + thread + '/messages') && r.request().method() === 'POST');
    const start = performance.now();
    await view.getByTestId('composer-send').click();
    const response = await accepted;
    const receipt = await checkedReceipt(response);
    entry.request_id = receipt.request_id;
    expect(receipt.data?.job_id).toBeTruthy();
    entry.job_id = receipt.data.job_id;
    readCurrentJob = () => api('/api/v1/jobs/' + entry.job_id, headers);
    if (kind === 'approval') {
      // 从发送到确认卡操作可达，包含两次回放及展开，用户决策等待单列。
      const trigger = view.locator('.composer [data-status-section="approval"]');
      await trigger.press('Enter');
      const form = view.locator('.composer-tool-approvals');
      const decision = form.getByLabel('操作决定');
      await decision.click({ trial: true });
      entry.actionableMs = performance.now() - start;
      const ready = performance.now();
      await expect(form.locator('.settings-approval dd').first()).toContainText(owner.workspace_id);
      await decision.selectOption('reject');
      const [submitted, pressedAt] = await Promise.all([
        page.waitForResponse(r => r.url().endsWith('/jobs/' + entry.job_id + '/approvals') && r.request().method() === 'POST'),
        form.getByRole('button', { name: '提交审批决定', exact: true }).press('Enter').then(() => performance.now()),
      ]);
      entry.approvalRequestId = (await checkedReceipt(submitted)).request_id;
      expect(submitted.request().postDataJSON().responses[0].decisions[0].type).toBe('reject');
      entry.decisionMs = pressedAt - ready;
    }
    await expect(view.getByText('已完成。', { exact: true })).toBeVisible({ timeout: 30_000 });
    entry.domNodes = await view.locator('*').count();
    if (measureIdle) {
      // 历史响应与终态通知首读之间可能短暂没有在途请求，等该 Thread 的首读完成再计空闲。
      await expect.poll(async () => (await readCurrentJob()).status,
        { timeout: 30_000 }).toBe('completed');
      await expect.poll(() => activities.length > 0 && pending.size === 0).toBe(true);
      page.off('request', trackActivities);
      expect(activities.length).toBe(1);
      entry.idleRequests = [];
      const observe = request => {
        const path = new URL(request.url()).pathname;
        if (path.startsWith('/api/')) entry.idleRequests.push(path);
      };
      page.on('request', observe);
      entry.idleMs = 3000;
      await page.waitForTimeout(entry.idleMs);
      page.off('request', observe);
      expect((await activities[0].response())?.ok()).toBe(true);
    }
    readCurrentJob = undefined;
    await writeFile(artifact('browser-result.json'), JSON.stringify(evidence, null, 2));
  };
  const probe = process.argv[2];
  if (probe && !['--file', '--approval'].includes(probe)) throw new Error('未知探针参数');
  if (!probe) {
    await send('ordinary', '请简短回复。', []);
    for (let i = 0; i < 21; ++i) {
      await send('query', '请搜索并读取当前工作区后台自动命名设置。', [
        tool('search', { query: '自动命名' }), tool('read', { domain: 'task', identity: 'automatic' }),
      ]);
    }
  }
  if (!probe) {
    // 另列原设置来源 HTTP，从取令牌到解析完整正文，不能用对话循环中的局部方法替代。
    evidence.phase = 'source';
    evidence.source = [];
    for (let i = 0; i < 21; ++i) {
      evidence.source.push(await api('/api/v1/config/sources/workspace_root_mutable_override', headers));
    }
  }
  const fileCount = !probe ? 21 : probe === '--file' ? 1 : 0;
  for (let i = 0; i < fileCount; ++i) {
    await send('file', '请读取指定文件。', [
      { label: 'file', calls: [{ id: 'file', name: 'read_file', arguments: { path: 'continuation-0.txt' } }] },
    ]);
  }
  // 最后启用自动命名，避免派生请求混入文件样本。
  if (probe !== '--file') {
    const preview = await testControl({ action: 'next_uuid', namespace: 'settings_preview' });
    await send(probe === '--approval' ? 'approval' : 'apply', '只为当前工作区开启自动命名，使用 naming。', [
      tool('preview', { fields: { '/agents/default/derived_tasks/session_naming/automatic/enabled': true,
        '/agents/default/derived_tasks/session_naming/automatic/model_plan_id': 'naming' } }),
      tool('apply', { preview_id: preview }),
    ]);
  }
  evidence.phase = 'done';
} catch (error) {
  evidence.error = safeError(error);
  if (readCurrentJob) {
    try {
      const { status, error_message } = await readCurrentJob();
      evidence.failedJob = { status, message: error_message && safeError(error_message) };
    } catch (diagnosticError) {
      evidence.jobLookupError = safeError(diagnosticError);
    }
  }
  if (page && !page.isClosed()) await page.screenshot({ path: artifact('failed.png') });
  throw new Error([evidence.phase, evidence.error, evidence.failedJob?.status,
    evidence.failedJob?.message, evidence.jobLookupError].filter(Boolean).join(' · '));
} finally {
  await writeFile(artifact('browser-result.json'), JSON.stringify(evidence, null, 2));
  await run.close();
}
