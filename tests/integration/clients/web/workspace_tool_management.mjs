import { chooseConfigurationScope } from '../../../support/workbench/settings.mjs';
import assert from 'node:assert/strict';
import { writeFile } from 'node:fs/promises';
import path from 'node:path';
import { chromium } from 'playwright';
import { expect } from 'playwright/test';

const fixture = JSON.parse(process.env.BACKYARD_TOOLS_FIXTURE);
const artifacts = process.env.BACKYARD_BROWSER_ARTIFACTS;
assert(artifacts, '必须设置正式测试产物目录');
const result = { phase: 'initialization', pageErrors: [], requests: [], changes: [] };
const activationRequests = [];
let browser, page;
try {
  browser = await chromium.launch({ executablePath: process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH, headless: true });
  page = await browser.newPage({ viewport: { width: 1360, height: 900 } });
  page.setDefaultTimeout(15000);
  page.on('pageerror', error => result.pageErrors.push(error.message));
  page.on('request', request => {
    if (request.url().includes('/api/v1/tools')) result.requests.push({ method: request.method(), url: request.url(), body: request.postData() });
    if (request.method() === 'POST' && /\/api\/gateway\/workspaces\/[^/]+\/activate$/.test(new URL(request.url()).pathname)) activationRequests.push(request.url());
  });
  const api = (url, body) => page.evaluate(async ({ url, body, owner }) => {
    const credential = (await (await fetch('/api/gateway/auth/local-credential')).json()).data;
    const headers = { 'X-Local-Token': credential.token, 'X-Backyard-Target-Gateway-Id': owner.gatewayId, 'X-Backyard-Workspace-Id': owner.workspaceId };
    if (body) headers['Content-Type'] = 'application/json';
    const response = await fetch(url, { method: body ? 'PATCH' : 'GET', headers, body: body ? JSON.stringify(body) : undefined });
    const envelope = await response.json();
    if (!response.ok || envelope.request_id !== response.headers.get('X-Request-ID')) throw new Error(JSON.stringify(envelope));
    return { status: response.status, requestId: envelope.request_id, data: envelope.data };
  }, { url, body, owner: fixture });
  const command = (id, ...args) => page.evaluate(async ({ id, args }) => { await globalThis.workbench.commands.executeCommand(id, ...args); }, { id, args });
  await page.goto(fixture.baseUrl, { waitUntil: 'domcontentloaded' });
  await expect(page.locator('#workbench .monaco-workbench')).toBeVisible({ timeout: 30000 });
  await page.waitForFunction(() => !!globalThis.workbench?.commands?.executeCommand);
  for (const url of ['/api/gateway/health', '/api/gateway/workspaces', '/api/v1/workspace']) await api(url);
  result.phase = 'no-session-workspace-tools';
  const directory = await api('/api/gateway/workspaces');
  const workspaceName = id => directory.data.items.find(item => item.workspace_id === id).name;
  await command('workbench.action.openSettings');
  await page.locator('.settings-toc-entry').filter({ hasText: /^Agent 管理$/ }).click();
  const settings = page.locator('.settings-editor:visible');
  const scopeSelect = settings.getByRole('button', { name: '配置范围', exact: true });
  const form = settings.locator('.configuration-entities[data-definition-kind="agents"]');
  const panel = form.locator('.configuration-agent-tools');
  const summary = panel.locator(':scope > summary');
  const rows = panel.locator('.composer-tool-item');
  await chooseConfigurationScope(page, scopeSelect, workspaceName(fixture.activeWorkspaceId));
  await expect(settings.locator('.settings-context-label')).toContainText(fixture.activeWorkspaceId);
  await chooseConfigurationScope(page, scopeSelect, workspaceName(fixture.workspaceId));
  await expect(settings.locator('.settings-context-label')).toContainText(fixture.workspaceId);
  await expect(summary).toBeVisible();
  await expect(panel).not.toHaveAttribute('open', '');
  await expect(page.locator('.settings-toc-entry').filter({ hasText: /^工具与 Skill$/ })).toHaveCount(0);
  await expect(page.locator('[data-panel-kind="tools"]')).toHaveCount(0);
  const owner = { gatewayId: fixture.gatewayId, workspaceId: fixture.workspaceId };
  const toolOwner = await api('/api/v1/workspace');
  assert.equal(toolOwner.data.workspace_id, fixture.workspaceId);
  const agentId = await panel.getAttribute('data-agent-id');
  assert(agentId);
  const inherited = (await api('/api/v1/config/sources/workspace_root_mutable_override')).data.source_inherited.agents[agentId].name;
  const displayName = form.getByRole('textbox', { name: '显示名', exact: true });
  await displayName.fill('仅用于验证字段菜单的草稿');
  const fieldMenu = form.getByRole('button', { name: '显示名的更多操作', exact: true });
  await fieldMenu.press('Enter');
  const restoreName = page.getByRole('menuitem', { name: '恢复上层设置', exact: true });
  await expect(restoreName).toBeVisible();
  await page.screenshot({ path: path.join(artifacts, 'agent-field-actions.png') });
  await restoreName.click();
  await expect(displayName).toHaveValue(inherited);
  await expect(fieldMenu).toHaveCount(0);
  const catalogRequest = () => page.waitForResponse(response => response.request().method() === 'GET'
    && new URL(response.url()).pathname === '/api/v1/tools'
    && response.request().headers()['x-backyard-workspace-id'] === fixture.workspaceId);
  const firstOpenStarted = performance.now();
  const firstCatalog = catalogRequest();
  await summary.click();
  const firstCatalogResponse = await firstCatalog;
  assert.equal(firstCatalogResponse.status(), 200);
  const firstCatalogBody = await firstCatalogResponse.json();
  assert.equal(firstCatalogBody.request_id, firstCatalogResponse.headers()['x-request-id']);
  await expect(rows.first()).toContainText('参数 schema');
  const catalog = { data: firstCatalogBody.data, requestId: firstCatalogBody.request_id };
  result.owner = { ...owner, agentId, requestId: catalog.requestId };
  result.uiAvailability = { firstOpenMs: performance.now() - firstOpenStarted,
    gatewayId: fixture.gatewayId, workspaceId: fixture.workspaceId,
    firstRequestId: firstCatalogBody.request_id, toolCount: firstCatalogBody.data.length };

  const testButton = rows.getByRole('button', { name: '测试', exact: true }).first();
  if (await testButton.isEnabled()) {
    await testButton.click();
    const dialog = panel.getByRole('dialog');
    await expect(dialog).toContainText('可能产生真实费用');
    await expect(dialog.getByRole('button', { name: '开始测试', exact: true })).toBeDisabled();
    const providers = dialog.locator('input[type="checkbox"]');
    assert((await providers.count()) >= 2, '所选 Agent 必须提供至少一个可用 Provider');
    await providers.first().check();
    await expect(dialog.getByRole('button', { name: '开始测试', exact: true })).toBeDisabled();
    await dialog.getByLabel('我了解这次测试可能产生模型费用', { exact: true }).check();
    await expect(dialog.getByRole('button', { name: '开始测试', exact: true })).toBeDisabled();
    await dialog.getByLabel('运行次数', { exact: true }).fill('2');
    await expect(dialog.getByRole('button', { name: '开始测试', exact: true })).toBeEnabled();
    await page.keyboard.press('Escape');
    await expect(dialog).toBeHidden();
    await expect(settings).toBeVisible();
  }
  assert.equal(result.requests.some(request => request.method === 'POST' && /\/tests(?:$|\?)/.test(request.url)), false, '未确认的模型测试不能产生POST');

  const mutable = catalog.data.find(tool => !tool.execution_locked && !tool.model_visibility_locked);
  if (mutable) {
    const row = rows.filter({ hasText: mutable.name }).first();
    const toggle = async (capability, currentValue, value) => {
      const label = capability === 'execution'
        ? mutable.name + '：' + (currentValue ? '关闭工具能力' : '开启工具能力')
        : mutable.name + '：' + (currentValue ? '隐藏工具说明' : '显示工具说明');
      if (currentValue === value) return;
      const request = page.waitForResponse(response => response.request().method() === 'PATCH' && new URL(response.url()).pathname === '/api/v1/tools/selection');
      await row.getByRole('button', { name: label, exact: true }).click();
      const response = await request;
      assert.equal(response.status(), 200, await response.text());
      const envelope = await response.json();
      assert.equal(envelope.request_id, response.headers()['x-request-id']);
      const requestHeaders = response.request().headers();
      assert.equal(requestHeaders['x-backyard-target-gateway-id'], fixture.gatewayId);
      assert.equal(requestHeaders['x-backyard-workspace-id'], fixture.workspaceId);
      const body = response.request().postDataJSON();
      assert.equal(body.agent_id, agentId);
      assert.deepEqual(body.changes.map(change => change.tool_id), [mutable.tool_id]);
      assert.equal(envelope.data.length, 1);
      assert.equal(envelope.data[0].tool_id, mutable.tool_id);
      result.changes.push({ requestId: envelope.request_id, body, changed: envelope.data });
    };
    await toggle('execution', mutable.execution_enabled, !mutable.execution_enabled);
    const interim = await api('/api/v1/tools?agent_id=' + encodeURIComponent(agentId));
    const current = interim.data.find(tool => tool.tool_id === mutable.tool_id);
    await toggle('execution', current.execution_enabled, mutable.execution_enabled);
    const afterExec = await api('/api/v1/tools?agent_id=' + encodeURIComponent(agentId));
    const after = afterExec.data.find(tool => tool.tool_id === mutable.tool_id);
    await toggle('model', after.model_visible, mutable.model_visible);
    const restored = await api(`/api/v1/tools?agent_id=${encodeURIComponent(agentId)}`);
    const finalTool = restored.data.find(tool => tool.tool_id === mutable.tool_id);
    assert.equal(finalTool.execution_enabled, mutable.execution_enabled);
    assert.equal(finalTool.model_visible, mutable.model_visible);
  }
  assert.equal(result.pageErrors.length, 0, JSON.stringify(result.pageErrors));
  // 关闭再打开同一管理页，计时到正确 owner 的真实目录回读及控件可用。
  await summary.click();
  await expect(rows.first()).toBeHidden();
  const warmOpenStarted = performance.now();
  const warmCatalog = catalogRequest();
  await summary.click();
  const warmCatalogResponse = await warmCatalog;
  assert.equal(warmCatalogResponse.status(), 200);
  const warmCatalogBody = await warmCatalogResponse.json();
  assert.equal(warmCatalogBody.request_id, warmCatalogResponse.headers()['x-request-id']);
  await expect(panel).toBeVisible();
  await expect(panel).toHaveAttribute('data-agent-id', agentId);
  await expect(rows.first()).toContainText('参数 schema');
  result.uiAvailability = { ...result.uiAvailability, warmOpenMs: performance.now() - warmOpenStarted,
    agentId, warmRequestId: warmCatalogBody.request_id, warmToolCount: warmCatalogBody.data.length };
  assert.equal(warmCatalogBody.data.length, catalog.data.length);
  assert(result.uiAvailability.firstOpenMs <= 3000, `工具管理首开 ${result.uiAvailability.firstOpenMs}ms`);
  assert(result.uiAvailability.warmOpenMs <= 3000, `工具管理暖开 ${result.uiAvailability.warmOpenMs}ms`);
  const finalDirectory = await api('/api/gateway/workspaces');
  assert.equal(finalDirectory.data.active_workspace.workspace_id, fixture.activeWorkspaceId);
  assert.deepEqual(activationRequests, []);
  result.managementTarget = { firstWorkspaceId: fixture.workspaceId, activeWorkspaceId: fixture.activeWorkspaceId,
    selectedWorkspaceId: directory.data.items.find(item => item.name === workspaceName(fixture.workspaceId)).workspace_id, activationRequests };
  await expect(workspaceSelect.locator('option:checked')).toHaveText(workspaceName(fixture.workspaceId));
  await page.screenshot({ path: path.join(artifacts, 'workspace-tools.png') });
  result.phase = 'shared-settings-at-narrow-width';
  await page.setViewportSize({ width: 540, height: 880 });
  const shared = form.locator('.configuration-agent-shared');
  await shared.locator('summary').click();
  await shared.getByRole('button', { name: 'MCP 服务', exact: true }).click();
  await expect(settings.locator('[data-key="mcp"], [data-key^="mcp."]').first()).toBeVisible();
  await expect(form).toBeHidden();
  const category = settings.getByRole('combobox', { name: '设置分类', exact: true });
  await category.selectOption({ label: 'Agent 管理 › Agent 列表' });
  await expect(form).toBeVisible();
  await form.getByRole('navigation', { name: 'Agent 列表' }).getByRole('button').first().click();
  const back = form.getByRole('button', { name: '返回 Agent 列表' });
  await expect(back).toBeVisible();
  await expect(displayName).toBeVisible();
  await page.screenshot({ path: path.join(artifacts, 'agent-details-narrow.png') });
  await back.click();
  await expect(form.getByRole('navigation', { name: 'Agent 列表' })).toBeVisible();
  result.phase = 'completed';
} catch (error) {
  result.error = String(error?.stack ?? error); process.exitCode = 1;
  if (page) {
    await page.screenshot({ path: path.join(artifacts, 'failure.png') });
    result.body = await page.locator('body').ariaSnapshot();
  }
} finally {
  await writeFile(path.join(artifacts, 'result.json'), JSON.stringify(result, null, 2));
  await browser?.close();
}
