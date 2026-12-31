import assert from 'node:assert/strict';
import { join } from 'node:path';
import { writeFile } from 'node:fs/promises';
import { expect } from 'playwright/test';
import { observeRealtime } from '../../../support/workbench/realtime.mjs';
import { pluginTargetSelector, pluginScopeSelector } from '../../../support/workbench/service_plugin_controls.mjs';

// 两种宿主共用真实设置历史、管理目录、插件库存和 WS；只有迟到场景延迟真实响应。
export async function verifyChannelPluginJump(page, { peer, local, artifacts }) {
  const result = { phase: 'open', reads: [], subscriptions: [], errors: [], writes: [] };
  const inventory = '/api/gateway/service-plugins/inventory';
  const status = '/api/gateway/service-plugins/status/events';
  const directory = '/api/gateway/management/gateways';
  const remotePath = '/api/gateway/remote-gateways';
  const routeOf = target => [target.gateway_id, target.gateway_connection_id ?? null];
  const command = (id, target) => page.evaluate(([id, target]) =>
    globalThis.workbench.commands.executeCommand(id, target), [id, target]);
  // 经宿主命令等待 Code OSS 保存工作台历史；直接刷新渲染进程可能中止 IndexedDB 事务。
  const restoreHistory = async () => {
    const loaded = page.waitForEvent('domcontentloaded');
    await command('workbench.action.reloadWindow');
    await loaded;
    await page.waitForFunction(() => performance.getEntriesByName('code/didRestoreEditors', 'mark').length > 0);
    await expect(settings).toContainText('连接你的聊天平台', { timeout: 30000 });
  };
  const settings = page.locator('.gateway-channels.is-settings');
  const jump = settings.getByRole('button', { name: '管理插件包', exact: true });
  const quick = page.locator('.quick-input-widget');
  const selector = pluginTargetSelector(page);
  const observe = observeRealtime(page, {
    subscribe(request) {
      if (![inventory + '/events', status, '/api/gateway/channels/events'].includes(request.path)) return;
      const body = JSON.parse(request.body);
      result.subscriptions.push({ phase: result.phase, path: request.path, route: routeOf(body.target ?? body) });
    },
  });
  page.on('pageerror', error => result.errors.push(String(error)));
  page.on('request', request => {
    const path = new URL(request.url()).pathname;
    if (path === inventory) result.reads.push({ phase: result.phase, route: routeOf(request.postDataJSON()) });
    if (/^\/api\/gateway\/(service-plugins\/(install|uninstall|start|stop|update)|config\/sources)/.test(path)
      && request.method() !== 'GET') result.writes.push(path);
  });
  const api = (path, method = 'GET', body) => page.evaluate(async ({ path, method, body }) => {
    const token = (await (await fetch('/api/gateway/auth/local-credential')).json()).data.token;
    const response = await fetch(path, { method, headers: { 'X-Local-Token': token, 'Content-Type': 'application/json' },
      body: JSON.stringify(body) });
    const envelope = await response.json();
    if (!response.ok) throw new Error(path + ' ' + response.status + ' ' + envelope.detail);
    return envelope.data;
  }, { path, method, body });
  const open = async target => {
    await command('backyard.settings.channels', target);
    await expect(jump).toBeVisible({ timeout: 20000 });
    await expect(page.locator('.settings-editor:visible').getByRole('button', { name: /^运行目标 · / })).toHaveText(target.name);
  };
  const verify = async target => {
    const phase = result.phase;
    const response = page.waitForResponse(r => new URL(r.url()).pathname === inventory);
    await jump.click();
    const received = await response;
    const receipt = await received.json();
    assert.equal(received.status(), 200, JSON.stringify(receipt).slice(0, 320));
    assert.equal(receipt.data.gateway_id, target.gateway_id);
    assert.equal(received.headers()['x-request-id'], receipt.request_id);
    await expect(selector).toHaveText(target.name);
    await expect(pluginScopeSelector(page)).toHaveText('Gateway 配置');
    await expect(page.locator('.service-plugin-packages-content')).toHaveJSProperty('inert', false);
    await expect(quick).toBeHidden();
    assert.deepEqual(result.reads.filter(r => r.phase === phase).map(r => r.route), [routeOf(target)]);
    for (const path of [inventory + '/events', status]) {
      await expect.poll(() => [...observe.active.keys()].filter(r => r.path === path)
        .map(r => routeOf(JSON.parse(r.body)))).toContainEqual(routeOf(target));
    }
    result[phase] = { requestId: receipt.request_id, packages: receipt.data.packages.length };
    await page.screenshot({ path: join(artifacts, phase + '.png') });
  };
  try {
    await page.waitForFunction(() => performance.getEntriesByName('code/didRestoreEditors', 'mark').length > 0);
    await open(peer);
    await expect(settings).toContainText('连接你的聊天平台');
    result.phase = 'restoring';
    await restoreHistory();
    await expect(jump).toBeVisible({ timeout: 30000 });
    await expect.poll(() => result.subscriptions.filter(r => r.phase === 'restoring' && r.path.includes('/channels/'))
      .map(r => r.route)).toContainEqual([peer.gateway_id, null]);
    result.phase = 'unique';
    await verify(peer);
    result.phase = 'late-directory';
    const arrived = Promise.withResolvers(), release = Promise.withResolvers(), delivered = Promise.withResolvers();
    await page.route('**' + directory, async route => {
      const response = await route.fetch();
      arrived.resolve();
      await release.promise;
      await route.fulfill({ response });
      delivered.resolve();
    }, { times: 1 });
    await jump.click();
    await arrived.promise;
    try { await open(local); } finally { release.resolve(); }
    await delivered.promise;
    await expect(selector).toHaveText(peer.name);
    assert.equal(result.reads.filter(r => r.phase === result.phase).length, 0);
    result.phase = 'local';
    await verify(local);
    await open(peer);
    result.phase = 'second-restore';
    await restoreHistory();
    await expect(jump).toBeVisible({ timeout: 30000 });
    await expect(settings).toContainText('连接你的聊天平台');
    await api(remotePath, 'POST', { name: '通道备用连接', host: peer.host, port: peer.port, username: 'channel-second',
      private_key_path: peer.private_key_path, remote_gateway_port: peer.remote_gateway_port });
    const peers = (await api(directory)).items.filter(item => item.gateway_id === peer.gateway_id);
    assert.equal(peers.length, 2);
    const original = peers.find(item => item.gateway_connection_id === peer.gateway_connection_id);
    const alternate = peers.find(item => item.gateway_connection_id !== peer.gateway_connection_id);
    const disabled = await api(remotePath + '/' + original.gateway_connection_id, 'PATCH',
      { name: original.name, expected_revision: original.configuration_revision, enabled: false });
    assert.equal(disabled.items.find(item => item.gateway_connection_id === original.gateway_connection_id).enabled, false);
    result.phase = 'cancel';
    const count = result.reads.length;
    await jump.click();
    await expect(quick).toBeVisible();
    await expect(quick.locator('.monaco-list-row')).toHaveCount(2);
    await expect(quick).toContainText(original.name);
    await expect(quick).toContainText(alternate.name);
    await page.screenshot({ path: join(artifacts, 'ambiguity.png') });
    await page.keyboard.press('Escape');
    await expect(quick).toBeHidden();
    assert.equal(result.reads.length, count);
    await expect(selector).toHaveText(local.name);
    result.phase = 'explicit-second';
    await open(alternate);
    await verify(alternate);
    // 打开过程中切回本地，迟到的库存不得重新填入视图或将错误归给新目标。
    result.phase = 'late-inventory';
    const pending = Promise.withResolvers(), allow = Promise.withResolvers(), settled = Promise.withResolvers();
    await page.route('**' + inventory, async route => {
      const response = await route.fetch();
      pending.resolve();
      await allow.promise;
      await route.fulfill({ response });
      settled.resolve();
    }, { times: 1 });
    await jump.click();
    await pending.promise;
    try { await open(local); } finally { allow.resolve(); }
    await settled.promise;
    await expect(page.locator('.service-plugin-packages-content')).toBeEmpty();
    await expect(page.locator('.service-plugin-feedback')).toBeHidden();
    assert.deepEqual(result.reads.filter(r => r.phase === result.phase).map(r => r.route), [routeOf(alternate)]);
    assert.deepEqual(result.writes, []);
    assert.deepEqual(result.errors, []);
    result.phase = 'complete';
  } finally {
    observe.dispose();
    await page.screenshot({ path: join(artifacts, 'jump-final.png') });
    await writeFile(join(artifacts, 'jump.json'), JSON.stringify(result, null, 2));
  }
}
