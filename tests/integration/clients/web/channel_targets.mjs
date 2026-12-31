import assert from 'node:assert/strict';
import { verifyChannelPluginJump } from './channel_plugin_jump.mjs';
import { writeFile } from 'node:fs/promises';
import { join } from 'node:path';
import { chromium, expect } from 'playwright/test';

const { url, peer, local, artifacts } = JSON.parse(process.env.BACKYARD_CHANNEL_TARGETS);
const browser = await chromium.launch({ executablePath: process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH });
const report = { errors: [], frames: [] };
let lagging;
async function open(monitor) {
  const page = await browser.newPage();
  page.on('pageerror', error => report.errors.push(String(error)));
  const active = new Map();
  await page.routeWebSocket('**/api/gateway/realtime', socket => {
    const server = socket.connectToServer();
    socket.onMessage(raw => {
      const frame = JSON.parse(raw);
      if (frame.type === 'subscribe' && ['/api/gateway/channels/events', '/api/gateway/service-plugins/inventory/events'].includes(frame.path)) {
        const target = JSON.parse(frame.body);
        const record = { monitor, path: frame.path, gateway: (target.target ?? target).gateway_id };
        active.set(frame.subscription_id, record);
        report.frames.push(record);
      }
      if (frame.type === 'unsubscribe') active.delete(frame.subscription_id);
      server.send(raw);
    });
    server.onMessage(raw => {
      const frame = JSON.parse(raw);
      const record = active.get(frame.subscription_id);
      if (record && frame.type === 'event') {
        assert.equal(frame.data.gateway_id, record.gateway);
        record.revision = frame.data.revision;
        if (monitor && record.path.includes('/inventory/') && record.gateway === peer.gateway_id && !lagging) {
          // 真实远端首帧留至切回本地再放行。只给这条订阅注入权限错误。
          lagging = () => socket.send(raw);
          record.injected = 403;
          socket.send(JSON.stringify({ type: 'error', status: 403, subscription_id: frame.subscription_id,
            request_id: 'denied-inventory', message: '测试端拒绝读取库存' }));
          return;
        }
      }
      socket.send(raw);
    });
  });
  const command = (id, target) => page.evaluate(([id, target]) => globalThis.workbench.commands.executeCommand(id, target), [id, target]);
  await page.goto(url, { waitUntil: 'domcontentloaded' });
  await page.waitForFunction(() => !!globalThis.workbench?.commands?.executeCommand);
  const panel = page.locator('.gateway-channels.is-panel');
  const settings = page.locator('.gateway-channels.is-settings');
  if (monitor) {
    await command('backyard.gateway.channels');
    await expect(panel).toBeVisible({ timeout: 15000 });
    assert.deepEqual([...active.values()].map(item => item.gateway), [local.gateway_id]);
  }
  await command('backyard.settings.channels', peer);
  await expect(settings).toBeVisible({ timeout: 15000 });
  return { page, panel, settings, command };
}

try {
  const [a, b] = await Promise.all([open(true), open(false)]);
  assert.notEqual(a.page.context(), b.page.context());
  await expect(a.settings).toContainText('测试端拒绝读取库存');
  await expect(b.settings).toContainText('连接你的聊天平台');
  await expect(a.panel).toBeVisible();
  await a.command('backyard.settings.channels', local);
  await expect(a.settings).toContainText('连接你的聊天平台');
  lagging();
  await expect(a.settings).not.toContainText('测试端拒绝读取库存');
  await expect(a.panel).toBeVisible();
  await expect(b.settings).toContainText('连接你的聊天平台');
  await a.page.close();
  await expect(b.settings.getByRole('button')).toBeEnabled();
  assert.deepEqual(report.errors, []);
  await b.page.close();
  const page = await browser.newPage({ viewport: { width: 1500, height: 950 } });
  await page.goto(url, { waitUntil: 'domcontentloaded' });
  await verifyChannelPluginJump(page, { peer, local, artifacts });
} finally {
  for (const [i, context] of browser.contexts().entries()) {
    for (const page of context.pages()) await page.screenshot({ path: join(artifacts, 'target-' + i + '.png') });
  }
  await writeFile(join(artifacts, 'targets.json'), JSON.stringify(report, null, 2));
  await browser.close();
}
