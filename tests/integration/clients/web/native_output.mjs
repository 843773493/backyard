// Integration：原生输出通道通过真实 Gateway 读取；不伪造日志或预写浏览器存储。
import { expect } from 'playwright/test';

export function observeNativeOutput(page) {
  const logs = new Map();
  page.on('websocket', socket => {
    if (new URL(socket.url()).pathname !== '/api/gateway/realtime') return;
    const subscriptions = new Map();
    socket.on('framesent', ({ payload }) => {
      const frame = JSON.parse(String(payload));
      if (frame.type === 'subscribe') {
        const url = new URL(frame.path, socket.url());
        if (url.pathname !== '/api/gateway/diagnostics/logs/stream') return;
        subscriptions.set(frame.subscription_id, { logId: url.searchParams.get('log_id'), active: true });
      }
      if (frame.type === 'unsubscribe') {
        const subscription = subscriptions.get(frame.subscription_id);
        if (subscription) subscription.active = false;
      }
    });
    socket.on('framereceived', ({ payload }) => {
      const frame = JSON.parse(String(payload));
      const subscription = subscriptions.get(frame.subscription_id);
      if (!subscription) return;
      if (frame.type === 'headers') {
        subscription.status = frame.status;
        subscription.requestId = frame.headers['x-request-id'];
      }
      if (frame.type === 'event' && frame.event === 'snapshot') {
        subscription.log = frame.data;
        logs.set(subscription.logId, subscription);
      }
    });
  });
  return logs;
}

export async function verifyNativeOutput(page, owner, result, logs) {
  const panel = page.locator('.part.panel');
  const execute = command => page.evaluate(id => globalThis.workbench.commands.executeCommand(id), command);
  const pickChannel = async label => {
    // 原版 Quick Pick 的命令在选择结束时才返回，不能在点击候选前等待它结束。
    await page.evaluate(() => { void globalThis.workbench.commands.executeCommand('workbench.action.showOutputChannels'); });
    await page.locator('.quick-input-widget').getByText(label, { exact: true }).click();
    await expect(page.locator('.quick-input-widget')).toBeHidden();
  };
  await execute('backyard.output.focus');
  await expect(panel.locator('.output-view .monaco-editor')).toBeVisible();
  const targetPicker = panel.getByRole('button', { name: /^选择面板目标/ });
  const workspacePicker = panel.getByRole('button', { name: /^选择面板工作区/ });
  const menu = page.getByRole('listbox', { name: /^选择面板(目标|工作区)/ });
  await targetPicker.press('Enter');
  await expect(targetPicker).toHaveAttribute('aria-expanded', 'true');
  await expect(menu.getByRole('option', { name: '本地', exact: true })).toBeVisible();
  await page.keyboard.press('Escape');
  await expect(menu).toBeHidden();
  await expect(targetPicker).toBeFocused();
  await workspacePicker.click();
  await expect(workspacePicker).toHaveAttribute('aria-expanded', 'true');
  const scoped = page.waitForResponse(response => {
    const url = new URL(response.url());
    return url.pathname === '/api/gateway/diagnostics/logs' && url.searchParams.get('workspace_id') === owner.workspaceId
      && !url.searchParams.has('log_id');
  });
  await menu.getByRole('option').filter({ hasText: owner.workspaceName }).click({ delay: 150 });
  await expect(menu).toBeHidden();
  const response = await scoped;
  const body = await response.json();
  expect(response.status()).toBe(200);
  expect(response.headers()['x-request-id']).toBe(body.request_id);
  expect(response.request().headers()['x-backyard-target-gateway-id']).toBe(owner.gatewayId);
  const channels = panel.locator('select[aria-label="切换输出"]').first();
  await expect(channels.locator('option').filter({ hasText: '工作区后端' })).toHaveCount(1);
  await expect(channels.locator('option').filter({ hasText: 'Launcher 日志' })).toHaveCount(1);
  await expect(channels.locator('option').filter({ hasText: /^窗口$/ })).toHaveCount(1);
  await pickChannel('工作区后端');
  await expect(panel.locator(':scope > .title .backyard-panel-scope:visible')).toHaveCount(2);
  const logId = `workspace:${owner.workspaceId}:workspace_api`;
  await execute('backyard.output.refresh');
  await expect.poll(() => logs.get(logId)?.active).toBe(true);
  const { status, requestId, log } = logs.get(logId);
  expect(status).toBe(200);
  expect(requestId).toBeTruthy();
  expect(log.log_id).toBe(logId);
  expect(log.workspace_id).toBe(owner.workspaceId);
  expect(log.status).toBe('available');
  expect(log.tail.length).toBeGreaterThan(0);
  await expect.poll(() => panel.locator('.output-view .view-lines').innerText()).toMatch(/\S/);
  const editor = panel.locator('.output-view .monaco-editor');
  await editor.locator('textarea').focus();
  await page.keyboard.press('ControlOrMeta+End');
  const sample = log.tail.trimEnd().split('\n').at(-1).slice(0, 100).replace(/\s/g, '');
  await expect.poll(async () => (await editor.locator('.view-lines').innerText()).replace(/\s/g, '')).toContain(sample);
  result.native_output = {
    request_id: requestId, catalog_request_id: body.request_id, workspace_id: owner.workspaceId,
    channels: await channels.locator('option').allTextContents(),
    selected_log_id: log.log_id, tail_bytes: new TextEncoder().encode(log.tail).length,
  };
  // 原生窗口日志仍可打开；不是只恢复一个带原版外壳的工作区日志页面。
  await pickChannel('窗口');
  await expect(panel.locator(':scope > .title .backyard-panel-scope:visible')).toHaveCount(0);
  await expect.poll(() => panel.locator('.output-view .view-lines').innerText()).toMatch(/\S/);
  await pickChannel('工作区后端');
  await expect(panel.locator(':scope > .title .backyard-panel-scope:visible')).toHaveCount(2);
  const filter = panel.locator('.viewpane-filter input:visible');
  await filter.fill('native-output-no-match-7b2197');
  await expect.poll(() => panel.locator('.output-view .view-lines').innerText()).not.toMatch(/\S/);
  await filter.fill('');
  await expect.poll(() => panel.locator('.output-view .view-lines').innerText()).toMatch(/\S/);
  let hiddenReads = 0;
  const countHidden = request => { if (new URL(request.url()).pathname.startsWith('/api/gateway/diagnostics')) hiddenReads += 1; };
  await expect.poll(() => logs.get(logId)?.active).toBe(true);
  await execute('workbench.action.closePanel');
  await expect.poll(() => logs.get(logId)?.active).toBe(false);
  page.on('request', countHidden);
  try {
    // 跨过旧轮询周期，确认关闭订阅后没有回到 HTTP 轮询。
    await page.waitForTimeout(3400);
    expect(hiddenReads).toBe(0);
  } finally { page.off('request', countHidden); }
  await execute('backyard.output.focus');
  await expect.poll(() => logs.get(logId)?.active).toBe(true);
  await expect(panel.locator('.output-view .view-lines')).toBeVisible();
  await expect.poll(() => panel.locator('.output-view .view-lines').innerText()).toMatch(/\S/);
  expect(await panel.locator('.output-view').count()).toBe(1);
  result.native_output.hidden_reads = hiddenReads;
  result.native_output.filter_and_reopen = true;
}
