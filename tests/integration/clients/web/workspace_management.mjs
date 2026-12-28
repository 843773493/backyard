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
    if (request.url().includes('/client-actions/reply')
      || request.url().includes('/definition-sync')
      || (request.url().includes('/config/sources/') && ['PUT', 'POST'].includes(request.method())))
      evidence.writes.push({ index, method: request.method(), path: new URL(request.url()).pathname });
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
  const composer = owner.getByTestId('composer-input');
  evidence.planned = [];
  for (const action of ['sync_providers', 'sync_model_plans', 'sync_agents', 'create_workspace',
    'gateway_connections', 'gateway_settings']) {
    evidence.phase = action;
    const id = 'action-' + action;
    const text = '跨端回执已收到 ' + id;
    const calls = await planChatCalls(session, thread, [
      { label: id, calls: [{ id, name: 'invoke_extension_tool', arguments: {
        tool_name: 'workspace_management', arguments: { action } } }] },
      { label: 'done-' + id, text },
    ], 'browser-chat-tool-loop-stub', scene.endpoint);
    evidence.planned.push({ action, id, calls });
    await composer.fill('工作区管理 ' + action);
    await expect(owner.getByTestId('composer-send')).toHaveAttribute('aria-disabled', 'false', { timeout: 30000 });
    await composer.press('Enter');
    for (const page of [owner, observer]) {
      await expect(page.getByText(text, { exact: true })).toBeVisible({ timeout: 30000 });
      await expect(page.locator('.quick-input-widget:visible, .monaco-dialog-box:visible')).toHaveCount(0);
    }
    expect(evidence.actions).toEqual([0, 0]);
    expect(evidence.writes).toEqual([]);
  }
  expect(evidence.errors).toEqual([]);
  evidence.phase = 'done';
} finally {
  if (evidence.phase !== 'done' && owner) await owner.screenshot({ path: join(scene.artifacts, 'failure.png') });
  await writeFile(join(scene.artifacts, 'browser-result.json'), JSON.stringify(evidence, null, 2));
  await browser.close();
}
