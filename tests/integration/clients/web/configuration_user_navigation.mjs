import assert from 'node:assert/strict';
import { writeFile } from 'node:fs/promises';
import { join } from 'node:path';
import { chromium } from 'playwright';
import { expect } from 'playwright/test';
import { userDataSelection } from './user_data_selection.mjs';

const { baseUrl, gatewayId, workspaceId, target, remote } = JSON.parse(process.env.BACKYARD_ENTITIES_FIXTURE);
const artifacts = process.env.BACKYARD_BROWSER_ARTIFACTS;
const result = { phase: 'opening', pageErrors: [], requests: [], receipts: [], forbidden: [] };
const browser = await chromium.launch({ executablePath: process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH });
let page;
try {
  page = await browser.newPage({ viewport: { width: 1480, height: 930 }, hasTouch: true });
  page.setDefaultTimeout(15000);
  page.on('pageerror', error => result.pageErrors.push(error.message));
  const secrets = '/api/gateway/secrets';
  const sources = '/api/v1/config/sources';
  const gatewaySource = '/api/gateway/config/sources/gateway_local_mutable_override';
  page.on('request', request => {
    const { pathname, searchParams } = new URL(request.url());
    const headers = request.headers();
    const row = { phase: result.phase, path: pathname, method: request.method(),
      gateway: headers['x-backyard-target-gateway-id'], workspace: headers['x-backyard-workspace-id'],
      connection: headers['x-backyard-gateway-connection-id'] ?? searchParams.get('gateway_connection_id') };
    if (pathname.startsWith(secrets) || pathname.startsWith(sources) || pathname === gatewaySource) result.requests.push(row);
    if (row.gateway === remote.gateway_id || /\/activate$|\/user-data\/(files|import)|\/definition-sync/.test(pathname)
        || ['PUT', 'PATCH', 'DELETE'].includes(row.method)
        || row.method === 'POST' && /\/secrets|\/config\/sources\//.test(pathname)) result.forbidden.push(row);
  });
  const read = async (path, action) => {
    const [response] = await Promise.all([
      page.waitForResponse(r => r.request().method() === 'GET' && new URL(r.url()).pathname === path),
      action(),
    ]);
    assert.equal(response.status(), 200, path);
    const { data, request_id } = await response.json();
    assert(request_id && request_id === response.headers()['x-request-id']);
    assert.equal(data.gateway_id, gatewayId);
    if (path.startsWith(sources)) assert.equal(data.workspace_id, workspaceId);
    result.receipts.push({ path, requestId: request_id });
  };

  await page.goto(baseUrl, { waitUntil: 'domcontentloaded' });
  await page.waitForFunction(() => !!globalThis.workbench?.commands);
  const settings = page.locator('.settings-editor:visible');
  const form = settings.locator('.settings-user-data');
  const destination = category => form.locator(`.settings-user-data-other [data-category="${category}"]`);
  const configured = settings.locator('.settings-category-context .management-target-control button');
  const scopes = settings.locator('.settings-workspace-prompt:visible');
  const memory = form.getByRole('checkbox', { name: '个人记忆' });
  const { selection, applied } = userDataSelection(page);
  await read(gatewaySource, () => page.evaluate(({ gateway_id, connection_id }) =>
    globalThis.workbench.commands.executeCommand('backyard.settings.openTarget',
      { gateway_id, gateway_connection_id: connection_id, name: '配置目标 A', connection_kind: 'remote_gateway' },
      { source_key: 'gateway_local_mutable_override' }, { settingsCategory: 'userData' }), target));
  await expect(configured).toHaveText('配置目标 A');
  await expect(selection).toHaveText('本机');
  await expect(form.getByRole('status')).toContainText('当前生效来源为 离线来源 B');
  await form.getByRole('button', { name: '来源详情' }).press('Enter');
  const details = form.locator('.settings-user-data-details');
  await expect(details).toContainText(gatewayId);
  await expect(details).toContainText(remote.gateway_id);
  await expect(details).toContainText(remote.connection_id);
  await page.screenshot({ path: join(artifacts, 'pending-source.png') });
  await form.getByRole('button', { name: '来源操作' }).tap();
  await page.getByRole('menuitem', { name: '让用户数据来源恢复继承' }).click({ delay: 150 });
  await applied('离线来源 B');
  await expect(form.locator('.settings-user-data-row').filter({ hasText: '不可用' })).toHaveCount(3, { timeout: 20000 });
  await expect(form.locator('.settings-user-data-actions')).toHaveCount(0);
  await form.getByRole('button', { name: '来源详情' }).press('Enter');
  await memory.press('Space');
  await expect(memory).not.toBeChecked();
  await page.screenshot({ path: join(artifacts, 'offline-source.png') });
  assert.deepEqual(result.requests.filter(row => row.path !== gatewaySource), []);

  const back = async changeScope => {
    await settings.locator('.settings-toc-container').getByText('用户数据', { exact: true }).click();
    if (changeScope) await scopes.getByRole('button', { name: '切换到 Gateway 设置' }).click();
    await expect(configured).toHaveText('配置目标 A');
    await applied('离线来源 B');
    await expect(memory).not.toBeChecked();
    await expect(page.locator('.tabs-container .tab.active')).toHaveClass(/\bdirty\b/);
  };
  result.phase = 'vault';
  await read(secrets, () => destination('vault').tap());
  await expect(settings.locator('.settings-vault')).toContainText(gatewayId);
  await expect(settings.locator('.settings-scope-button')).toHaveText('Gateway 设置');
  await back(false);

  for (const category of ['providers', 'modelPlans']) {
    result.phase = category + '-scope';
    const before = result.requests.length;
    await destination(category).press('Enter');
    await expect(configured).toHaveText('配置目标 A');
    await expect(scopes.locator('strong')).toHaveText(category === 'providers' ? '模型与 Provider' : '模型方案');
    await expect(scopes.getByRole('button')).toHaveText(['切换到 工作区共享默认设置', '选择工作区…']);
    assert.equal(result.requests.length, before);
    result.phase = category;
    if (category === 'providers') {
      await read(sources + '/workspace_local_mutable_override', () => scopes.getByRole('button', { name: /共享默认设置/ }).click());
      await expect(settings.locator('.settings-scope-button')).toHaveText('工作区共享默认设置');
    } else {
      await scopes.getByRole('button', { name: '选择工作区…' }).click();
      const workspace = page.locator('.backyard-search-dropdown:visible').getByRole('option');
      await expect(workspace).toHaveCount(1);
      const name = await workspace.innerText();
      await read(sources + '/workspace_root_mutable_override', () => workspace.tap());
      await expect(settings.locator('.settings-scope-button')).toHaveText(name);
    }
    await expect(settings.locator(`.configuration-entities[data-definition-kind="${category}"]`)).toBeVisible();
    await expect(configured).toHaveText('配置目标 A');
    await page.screenshot({ path: join(artifacts, category + '.png') });
    await back(true);
  }
  result.phase = 'import-destination';
  const quick = page.locator('.quick-input-widget');
  const pick = form.getByRole('button', { name: '选择目标范围并导入…' });
  const before = result.requests.length;
  await pick.press('Enter');
  await expect(quick.locator('.quick-input-title')).toHaveText('选择导入配置的目标范围');
  await page.keyboard.press('Escape');
  await expect(quick).toBeHidden();
  await expect(pick).toBeVisible();
  assert.equal(result.requests.length, before);
  await pick.press('Enter');
  await expect(quick.locator('.quick-input-title')).toHaveText('选择导入配置的目标范围');
  await expect(quick.locator('.monaco-list-row.focused')).toContainText('工作区共享默认设置');
  await read(sources + '/workspace_local_mutable_override', () => page.keyboard.press('Enter'));
  await expect(quick.locator('.quick-input-title')).toHaveText('选择配置来源服务器');
  await expect(configured).toHaveText('配置目标 A');
  await page.keyboard.press('Escape');
  await back(true);
  assert.deepEqual(result.forbidden, []);
  for (const row of result.requests) {
    assert.equal(row.gateway, gatewayId);
    assert.equal(row.connection, target.connection_id);
    assert.equal(row.workspace, row.path.startsWith(sources) ? workspaceId : undefined);
  }
  result.phase = 'completed';
} catch (error) {
  if (page) await page.screenshot({ path: join(artifacts, 'failure.png') });
  throw error;
} finally {
  await browser.close();
  await writeFile(join(artifacts, 'result.json'), JSON.stringify(result, null, 2));
}
