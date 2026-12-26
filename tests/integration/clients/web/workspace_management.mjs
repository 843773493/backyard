import { writeFile } from 'node:fs/promises';
import { join } from 'node:path';
import { chromium } from 'playwright';
import { expect } from 'playwright/test';
import { planChatCalls } from '../../../support/e2e_control/browser_client.mjs';

const scene = JSON.parse(process.env.BACKYARD_MANAGEMENT_SCENE);
const browser = await chromium.launch({ executablePath: process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH,
  args: ['--no-sandbox', '--disable-dev-shm-usage'] });
const evidence = { phase: 'start', actions: [0, 0], writes: [], errors: [] };
const launch = async index => {
  const page = await browser.newPage({ viewport: { width: index ? 820 : 1280, height: 860 } });
  page.setDefaultTimeout(30000);
  page.on('pageerror', error => evidence.errors.push(error.message));
  page.on('websocket', socket => socket.on('framereceived', ({ payload }) => {
    if (typeof payload === 'string' && payload.includes('"event":"action"') && payload.includes('"action_id"'))
      evidence.actions[index]++;
  }));
  page.on('request', request => {
    if (!request.url().includes('/config/sources/') || !['PUT', 'POST'].includes(request.method())) return;
    const headers = request.headers();
    evidence.writes.push({ method: request.method(), gateway: headers['x-backyard-target-gateway-id'],
      connection: headers['x-backyard-gateway-connection-id'], workspace: headers['x-backyard-workspace-id'],
      secret: /private-sync-test|BACKYARD_TEST_MODEL_API_KEY/.test(request.postData()) });
  });
  await page.goto(scene.url, { waitUntil: 'domcontentloaded' });
  await expect(page.locator('.native-session-navigation')).toBeVisible({ timeout: 30000 });
  return page;
};
let owner;
try {
  owner = await launch(0);
  const observer = await launch(1);
  const { gateway, session, thread } = await owner.evaluate(async () => {
    const headers = { 'Content-Type': 'application/json',
      'X-Local-Token': (await (await fetch('/api/gateway/auth/local-credential')).json()).data.token };
    const target = (await (await fetch('/api/gateway/workspaces', { headers })).json()).data.active_workspace;
    const response = await fetch('/api/v1/sessions', { method: 'POST', headers: { ...headers,
      'X-Backyard-Target-Gateway-Id': target.gateway_id, 'X-Backyard-Workspace-Id': target.workspace_id },
      body: JSON.stringify({ agent_id: 'default' }) });
    const data = (await response.json()).data;
    return { gateway: target.gateway_id, session: data.session_id, thread: data.thread_id };
  });
  const open = async page => {
    await expect(page.getByTestId('workspace-node-' + JSON.stringify([gateway, scene.workspace]))).toBeVisible({ timeout: 30000 });
    await page.evaluate(uri => globalThis.workbench.commands.executeCommand('_workbench.open', uri),
      'backyard://' + gateway + '/workspace/' + scene.workspace + '/resources/session/' + session + '/threads/' + thread);
    await expect(page.getByTestId('composer-input')).toBeEditable({ timeout: 30000 });
  };
  await open(owner);
  await open(observer);
  await owner.bringToFront();
  const quick = owner.locator('.quick-input-widget');
  const row = value => quick.locator('.monaco-list-row').filter({ hasText: value });
  const dialog = owner.locator('.monaco-dialog-box');
  const composer = owner.getByTestId('composer-input');
  evidence.results = [];
  evidence.planned = [];
  const submit = async (action, interact) => {
    evidence.phase = action;
    const id = 'action-' + evidence.planned.length;
    const text = '跨端回执已收到 ' + id;
    evidence.planned.push(...await planChatCalls(session, thread, [
      { label: id, calls: [{ id, name: 'invoke_extension_tool', arguments: {
        tool_name: 'workspace_management', arguments: { action } } }] },
      { label: 'done-' + id, text },
    ], 'browser-chat-tool-loop-stub', scene.endpoint));
    await owner.bringToFront();
    await composer.fill('工作区管理 ' + action);
    await expect(owner.getByTestId('composer-send')).toHaveAttribute('aria-disabled', 'false', { timeout: 30000 });
    const finish = owner.waitForRequest(request => request.url().endsWith('/client-actions/reply')
      && request.postDataJSON().phase === 'finish', { timeout: 90000 });
    await composer.press('Enter');
    await interact();
    const result = (await finish).postDataJSON().result;
    await expect(owner.getByTestId('composer-send')).toHaveAttribute('id', 'sendButton', { timeout: 30000 });
    await expect(owner.getByText(text, { exact: true })).toHaveCount(1, { timeout: 30000 });
    await expect(owner.getByText(text, { exact: true })).toBeVisible({ timeout: 30000 });
    return result;
  };
  const shared = 'workspace_mutable_override', root = 'workspace_root_mutable_override';
  const choose = async (layer, label) => {
    const before = evidence.writes.length;
    await row(scene.connection).click();
    await row(scene.workspace).click();
    await row(layer).click();
    await expect(quick.locator('.quick-input-title')).toHaveText('选择要同步的配置', { timeout: 30000 });
    await quick.locator('input').first().fill(label);
    await row(label).first().locator('label').click();
    await quick.locator('.quick-input-action:visible .monaco-button').click();
    await expect(dialog).toContainText(scene.connection, { timeout: 30000 });
    expect(evidence.writes).toHaveLength(before);
    await owner.keyboard.press('Enter');
  };
  const sync = async (action, layer, label, added) => {
    const before = evidence.writes.length;
    const receipt = await submit(action, async () => {
      await choose(layer, label);
      await expect(dialog).toContainText('新增 ' + added, { timeout: 30000 });
      if (action === 'sync_agents') {
        // 预检后切走焦点，再关闭观察端，不改变发起窗口选定的路由。
        await observer.bringToFront();
        await expect(observer.locator('.monaco-dialog-box')).toHaveCount(0);
        await observer.close();
        await owner.bringToFront();
      }
      await dialog.getByRole('button', { name: '保存来源' }).press('Enter');
    });
    evidence.results.push(receipt);
    expect(receipt).toMatchObject({ saved: true, imported: true, scope: layer === root ? 'workspace' : 'backend' });
    expect(evidence.writes.slice(before)).toEqual(['POST', 'PUT'].map(method => ({
      method, connection: scene.connection, gateway: scene.gateway, workspace: scene.workspace, secret: false,
    })));
  };
  await sync('sync_providers', shared, '同名连接', 'sync-origin');
  expect(evidence.results[0].credentials_missing).toBe(2);
  await sync('sync_model_plans', shared, '跨端新方案', 'sync-plan');
  await sync('sync_agents', root, '双端验收', 'sync-proof');
  evidence.phase = 'reopen';
  const reopened = await launch(1);
  await open(reopened);
  await expect(reopened.getByText('跨端回执已收到 action-4', { exact: true })).toBeVisible({ timeout: 30000 });
  expect(evidence.actions).toEqual([3, 0]);
  const created = await submit('create_workspace', async () => {
    await expect(dialog).toContainText('添加工作区', { timeout: 30000 });
    await owner.keyboard.press('Enter');
    await owner.locator('.workspace-add-panel .workspace-add-close').click();
  });
  expect(created).toEqual({ state: 'opened' });
  for (const action of ['gateway_connections', 'gateway_settings']) {
    const opening = await submit(action, async () => {
      if (action === 'gateway_settings') await row(scene.connection).click();
      else {
        await expect(dialog).toContainText('连接管理', { timeout: 30000 });
        await owner.keyboard.press('Enter');
      }
      const settings = owner.locator('.settings-editor:visible');
      await expect(settings.locator('.settings-context-label')).toContainText(
        action === 'gateway_settings' ? scene.gateway : gateway, { timeout: 30000 });
      await owner.evaluate(() => globalThis.workbench.commands.executeCommand('workbench.action.closeActiveEditor'));
    });
    expect(opening).toEqual({ state: 'opened' });
  }
  const revocation = await submit('sync_agents', async () => {
    await choose(root, '双端验收');
    await expect(dialog).toContainText('更新同 ID 的配置 sync-proof', { timeout: 30000 });
    const removed = await reopened.evaluate(async connection => {
      const token = (await (await fetch('/api/gateway/auth/local-credential')).json()).data.token;
      return (await fetch('/api/gateway/remote-gateways/' + connection, {
        method: 'DELETE', headers: { 'X-Local-Token': token },
      })).status;
    }, scene.connection);
    expect(removed).toBe(200);
    await expect(dialog).toBeHidden({ timeout: 15000 });
  });
  evidence.revocation = revocation;
  expect(['cancelled', 'failed']).toContain(revocation.state);
  expect(evidence.writes.map(item => item.method)).toEqual(['POST', 'PUT', 'POST', 'PUT', 'POST', 'PUT', 'POST']);
  expect(evidence.actions).toEqual([7, 0]);
  expect(evidence.errors).toEqual([]);
  evidence.phase = 'done';
} finally {
  if (evidence.phase !== 'done' && owner) await owner.screenshot({ path: join(scene.artifacts, 'failure.png') });
  await writeFile(join(scene.artifacts, 'browser-result.json'), JSON.stringify(evidence, null, 2));
  await browser.close();
}
