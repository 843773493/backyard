import assert from 'node:assert/strict';
import { writeFile } from 'node:fs/promises';
import path from 'node:path';
import { chromium } from 'playwright';
import { expect } from 'playwright/test';

const fixture = JSON.parse(process.env.BOXTEAM_TOOL_TEST_FIXTURE);
const modelRef = { provider_id: fixture.providerId, model_id: fixture.modelId };
const result = { phase: 'initialization', pageErrors: [], starts: [], observations: [], detailRequests: [] };
let browser;
try {
  browser = await chromium.launch({ executablePath: process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH, headless: true });
  const page = await browser.newPage({ viewport: { width: 1360, height: 900 } });
  page.setDefaultTimeout(15000);
  page.on('pageerror', error => result.pageErrors.push(error.message));
  page.on('request', request => {
    const pathname = new URL(request.url()).pathname;
    if (request.method() === 'POST' && /\/api\/v1\/tools\/[^/]+\/tests$/.test(pathname)) {
      const headers = request.headers();
      result.starts.push({ body: request.postDataJSON(), gatewayId: headers['x-boxteam-target-gateway-id'],
        workspaceId: headers['x-boxteam-workspace-id'] });
    }
    if (/^\/api\/v1\/tools\/tests\/[^/]+\/events$/.test(pathname)) result.observations.push(pathname);
    if (/^\/api\/v1\/tools\/tests\/[^/]+$/.test(pathname)) result.detailRequests.push(pathname);
  });
  const command = (id, ...args) => page.evaluate(async ({ id, args }) => { await globalThis.workbench.commands.executeCommand(id, ...args); }, { id, args });
  const api = (target, body) => page.evaluate(async ({ target, body, fixture }) => {
    const credential = (await (await fetch('/api/gateway/auth/local-credential')).json()).data;
    const response = await fetch(target, { ...(body && { method: 'POST', body: JSON.stringify(body) }),
      headers: { 'Content-Type': 'application/json', 'X-Local-Token': credential.token,
        'X-BoxTeam-Target-Gateway-Id': fixture.gatewayId, 'X-BoxTeam-Workspace-Id': fixture.workspaceId } });
    const envelope = await response.json();
    if (!response.ok || envelope.code !== 0 || !envelope.request_id
      || envelope.request_id !== response.headers.get('X-Request-ID')) throw new Error(`${target}: ${response.status}`);
    return envelope.data;
  }, { target, body, fixture });
  const ready = async () => {
    await expect(page.locator('#workbench .monaco-workbench')).toBeVisible({ timeout: 30000 });
    await page.waitForFunction(() => !!globalThis.workbench?.commands?.executeCommand);
    await api('/api/gateway/health');
    const workspaces = await api('/api/gateway/workspaces');
    await api('/api/v1/workspace');
    const workspaceName = workspaces.items.find(item => item.workspace_id === fixture.workspaceId && item.gateway_id === fixture.gatewayId).name;
    await command('workbench.action.openSettings');
    await page.locator('.settings-toc-entry').filter({ hasText: /^Agent 管理$/ }).click();
    const settings = page.locator('.settings-editor:visible');
    const scope = settings.getByRole('combobox', { name: '配置范围', exact: true });
    await scope.selectOption({ label: workspaceName });
    const summary = settings.locator('.configuration-agent-tools > summary');
    await expect(summary).toBeVisible();
    if (!await summary.evaluate(element => element.parentElement.open)) await summary.click();
  };
  await page.goto(fixture.baseUrl, { waitUntil: 'domcontentloaded' });
  await ready();
  const panel = page.locator('.settings-editor:visible .configuration-agent-tools');
  const row = panel.locator('.composer-tool-item').filter({ has: page.locator('strong', { hasText: /^edit_file$/ }) });
  await expect(row).toBeVisible();
  const agentId = await panel.getAttribute('data-agent-id');
  assert(agentId);
  result.phase = 'explicit-model-and-repetitions';
  await row.getByRole('button', { name: '测试', exact: true }).click();
  const dialog = page.getByRole('dialog', { name: '测试', exact: true });
  await expect(dialog).toContainText('可能产生真实费用');
  const confirm = dialog.getByRole('button', { name: '开始测试', exact: true });
  await expect(confirm).toBeDisabled();
  const catalogModel = dialog.getByRole('checkbox', { name: `${fixture.providerId} / catalog-only · tool-test-replay-model`, exact: true });
  await expect(catalogModel).toBeVisible();
  await expect(catalogModel).not.toBeChecked();
  await dialog.getByText(`${fixture.providerId} / ${fixture.modelId} · tool-test-replay-model`, { exact: true }).locator('input').check();
  await dialog.getByLabel('我了解这次测试可能产生模型费用', { exact: true }).check();
  await expect(confirm).toBeDisabled();
  await dialog.getByLabel('运行次数', { exact: true }).fill('2');
  assert.deepEqual(result.starts, []);
  const started = page.waitForResponse(response => response.request().method() === 'POST'
    && new URL(response.url()).pathname === '/api/v1/tools/edit_file/tests');
  const observing = page.waitForResponse(response => /\/tools\/tests\/[^/]+\/events$/.test(new URL(response.url()).pathname));
  await confirm.click();
  const response = await started;
  assert.equal(response.status(), 200, await response.text());
  const receipt = await response.json();
  assert.equal(receipt.request_id, response.headers()['x-request-id']);
  assert(['queued', 'running'].includes(receipt.data.status));
  const runId = receipt.data.run_id;
  assert(runId);
  assert.deepEqual(result.starts, [{ gatewayId: fixture.gatewayId, workspaceId: fixture.workspaceId,
    body: { agent_id: agentId, model_refs: [modelRef], repetitions: 2 } }]);
  assert.match((await observing).headers()['content-type'], /^text\/event-stream/);
  result.phase = 'reload-original-run';
  await page.reload({ waitUntil: 'domcontentloaded' });
  await ready();
  await expect(row.locator('.tool-test-metric.completed')).toHaveText('成功率 10% · 2/20 通过', { timeout: 45000 });
  assert.deepEqual(result.detailRequests, [], '设置页等待期间不应周期查询测试详情');
  assert(result.observations.every(pathname => pathname === `/api/v1/tools/tests/${runId}/events`));
  const run = await api(`/api/v1/tools/tests/${encodeURIComponent(runId)}`);
  assert.equal(run.run_id, runId);
  assert.equal(run.tool_name, 'edit_file');
  assert.equal(run.status, 'completed');
  assert.equal(run.repetitions, 2);
  assert.equal(run.progress, 100);
  assert.equal(run.attempts.length, 20);
  assert.equal(new Set(run.attempts.map(item => item.attempt_id)).size, 20);
  assert.deepEqual(run.models.map(item => [item.model_ref, item.status, item.completed, item.total, item.passed, item.failed]),
    [[modelRef, 'completed', 20, 20, 2, 18]]);
  for (const attempt of run.attempts) {
    assert.deepEqual(attempt.model_ref, modelRef);
    assert.equal(attempt.model_calls, 1);
    assert.equal(attempt.transient_retries, 0);
    assert.equal(attempt.tool_called, true);
    assert.equal(attempt.passed, attempt.case_id === 'edit_file_exact_multiline');
  }
  const runs = await api('/api/v1/tools/tests?tool_name=edit_file');
  assert.deepEqual(runs.items.map(item => item.run_id), [runId]);
  assert.equal(result.starts.length, 1, '重开观察只能恢复原 run，不能重新提交');
  assert.deepEqual(result.pageErrors, []);
  result.run = run;
  await page.screenshot({ path: path.join(fixture.artifacts, 'tool-test-completed.png') });
  result.phase = 'composer-tool-shortcut';
  await page.getByRole('button', { name: /关闭模式编辑器/ }).click();
  const session = await api('/api/v1/sessions', { title: 'Agent 工具入口验收', agent_id: agentId });
  await page.locator(`button[data-session-id="${session.session_id}"]`).dblclick();
  await page.locator('section.boxteam-thread:visible .composer-agent-button').click();
  await page.getByRole('button', { name: '管理此 Agent 的工具', exact: true }).click();
  await expect(panel).toHaveAttribute('data-agent-id', agentId);
  await expect(panel).toHaveAttribute('open', '');
  await expect(panel.locator(':scope > summary')).toBeFocused();
  await expect(row).toBeVisible();
  const trigger = row.getByRole('button', { name: '测试', exact: true });
  await trigger.click();
  await expect(dialog).toBeVisible();
  await page.keyboard.press('Escape');
  await expect(dialog).toBeHidden();
  await expect(trigger).toBeFocused();
  assert.deepEqual(result.pageErrors, []);
  assert.equal(result.starts.length, 1);
  result.phase = 'completed';
} catch (error) {
  result.error = error.stack ?? String(error);
  throw error;
} finally {
  try { await writeFile(path.join(fixture.artifacts, 'result.json'), JSON.stringify(result, null, 2) + '\n'); }
  finally { await browser?.close(); }
}
