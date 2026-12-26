import { readFile, writeFile } from 'node:fs/promises';
import { chromium } from 'playwright';
import { expect } from 'playwright/test';
import { captureRealtimeSocket, observeRealtime } from '../../../support/workbench/realtime.mjs';
import { TestRunContext } from '../../../harness/js/run-context.mjs';

const input = JSON.parse(process.env.BACKYARD_REMOTE_PLUGIN_COMMAND_INPUT);
const run = TestRunContext.fromTestFile('tests/integration/clients/web/test_plugin_command_remote_reconnect.py');
const receipt = { phase: 'initialize', pageErrors: [], streams: [], calls: [] };
const streamByRequest = new Map();
let page;
let failure;

async function api(path, options = {}) {
  return page.evaluate(async ({ path, options }) => {
    const credential = await (await fetch('/api/gateway/auth/local-credential')).json();
    const response = await fetch(path, {
      ...options,
      headers: { 'Content-Type': 'application/json', 'X-Local-Token': credential.data.token, ...options.headers },
      body: options.body === undefined ? undefined : JSON.stringify(options.body),
    });
    const body = await response.json();
    if (!response.ok || body.request_id !== response.headers.get('X-Request-ID')) {
      throw new Error(`${path}: ${response.status} ${JSON.stringify(body)}`);
    }
    return body.data;
  }, { path, options });
}

const command = (id, ...args) => page.evaluate(({ id, args }) => globalThis.workbench.commands.executeCommand(id, ...args), { id, args });
const countExecutions = async () => {
  try { return (await readFile(input.output, 'utf8')).trim().split('\n').filter(Boolean).length; }
  catch (error) { if (error.code === 'ENOENT') return 0; throw error; }
};

try {
  const browser = await chromium.launch({ executablePath: process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH || undefined,
    headless: true, args: ['--no-sandbox', '--disable-dev-shm-usage'] });
  run.addCleanup('Chromium', () => browser.close());
  const context = await browser.newContext();
  run.addCleanup('BrowserContext', () => context.close());
  await context.addInitScript(captureRealtimeSocket);
  page = await context.newPage();
  page.setDefaultTimeout(20_000);
  page.on('pageerror', error => receipt.pageErrors.push(error.message));
  observeRealtime(page, {
    subscribe(request) {
      if (request.path !== '/api/gateway/service-plugins/commands/events') return;
      const target = JSON.parse(request.body);
      if (target.gateway_id !== input.gatewayB || target.gateway_connection_id !== input.connectionId) return;
      const record = { target, phase: receipt.phase, state: 'open' };
      receipt.streams.push(record);
      streamByRequest.set(request, record);
    },
    end(request) {
      const record = streamByRequest.get(request);
      if (record) record.state = 'finished';
      streamByRequest.delete(request);
    },
  });
  page.on('request', request => {
    if (new URL(request.url()).pathname === '/api/gateway/service-plugins/commands/call') {
      receipt.calls.push(JSON.parse(request.postData()));
    }
  });

  await page.goto(input.baseUrl, { waitUntil: 'domcontentloaded' });
  await expect(page.locator('#workbench .monaco-workbench')).toBeVisible({ timeout: 30_000 });
  await page.waitForFunction(() => !!globalThis.workbench?.commands?.executeCommand);
  await expect(page.getByTestId("workspace-navigation-root-drop-target")).toBeVisible();
  const health = await api('/api/gateway/health');
  expect(health.gateway_id).toBe(input.gatewayA);
  const workspaces = await api('/api/gateway/workspaces');
  const remote = workspaces.items.find(item => item.gateway_id === input.gatewayB && item.workspace_id === input.workspaceId);
  expect(remote?.connection_kind).toBe('remote_gateway');
  expect(remote.remote_gateways[0].gateway_connection_id).toBe(input.connectionId);

  const row = page.getByTestId(`workspace-node-${JSON.stringify([input.gatewayB, input.workspaceId])}`);
  await expect(row).toBeVisible();
  await command('backyard.workspace.activate', { gatewayId: input.gatewayB, workspaceId: input.workspaceId });
  await expect(row).toHaveAttribute('aria-current', 'location');
  const targetHeaders = {
    'X-Backyard-Target-Gateway-Id': input.gatewayB,
    'X-Backyard-Workspace-Id': input.workspaceId,
    'X-Backyard-Gateway-Connection-Id': input.connectionId,
  };
  const roots = await api('/api/v1/workspace/files/roots', { headers: targetHeaders });
  const fileUri = await page.evaluate(({ gatewayId, workspaceId, rootUri }) => globalThis.workbench.URI.from({
    scheme: 'backyard-file', authority: gatewayId,
    path: `/${workspaceId}/${encodeURIComponent(rootUri)}/remote-command-owner.txt`,
  }).toString(), { gatewayId: input.gatewayB, workspaceId: input.workspaceId, rootUri: roots.workspace_uri });
  await command('_workbench.open', fileUri, [undefined, { pinned: true }]);
  const editor = page.locator('.editor-instance .monaco-editor').filter({ visible: true }).last();
  await expect(editor.locator('.view-lines')).toContainText('远程命令归属');

  const target = { gateway_id: input.gatewayB, gateway_connection_id: input.connectionId, workspace_id: input.workspaceId };
  await expect.poll(() => receipt.streams.length).toBe(1);
  expect(receipt.streams[0].target).toEqual(target);
  const commandId = 'backyard.plugin:proof.remote-command-ui/commands/execute';
  const palette = page.locator('.quick-input-widget').filter({ visible: true });
  const openCommand = async () => {
    if (await palette.isVisible()) await page.keyboard.press('Escape');
    await command('workbench.action.showCommands');
    await palette.locator('input').fill('>远程命令验收：执行');
    await expect(palette.getByRole('option').filter({ hasText: '远程命令验收：执行' })).toHaveCount(1);
  };
  receipt.phase = 'initial-command';
  await openCommand();
  await palette.getByRole('option').filter({ hasText: '远程命令验收：执行' }).click();
  await expect.poll(countExecutions).toBe(1);
  await expect.poll(() => receipt.calls.length).toBe(1);
  receipt.initialInstanceId = input.initialInstanceId;

  receipt.phase = 'open-connection-manager';
  await command('backyard.gateway.connections');
  const settings = page.locator('.settings-editor:visible [data-management-page="connections"]');
  await settings.locator('.gateway-connections-list').getByText('命令重连远端 B', { exact: true }).click();
  const reconnectButton = settings.locator('.gateway-connection-detail').getByRole('button', { name: '重新连接', exact: true });
  await expect(reconnectButton).toBeEnabled();
  // 健康隧道上的手动验证可以沿用原订阅。先制造真实掉线，再让自动恢复与显式重连相遇。
  receipt.phase = 'interrupt-entry';
  await page.evaluate(() => window.observedRealtimeSocket.close());
  await expect.poll(() => receipt.streams[0].state).toBe('finished');
  const reconnectResponse = page.waitForResponse(response =>
    new URL(response.url()).pathname === `/api/gateway/remote-gateways/${encodeURIComponent(input.connectionId)}/reconnect`
      && response.request().method() === 'POST');
  await reconnectButton.click();
  const reconnect = await reconnectResponse;
  expect(reconnect.status()).toBe(200);
  await expect(reconnectButton).toBeEnabled();
  await command('workbench.action.closeActiveEditor');

  receipt.phase = 'reconnected';
  await expect.poll(() => receipt.streams.length).toBe(2);
  await expect.poll(() => receipt.streams[0].state !== 'open').toBe(true);
  await expect.poll(() => receipt.streams[1].state === 'open').toBe(true);
  expect(receipt.streams.map(stream => stream.target)).toEqual([target, target]);
  const snapshot = await api('/api/gateway/service-plugins/commands/publications', {
    method: 'POST', body: { gateway_id: input.gatewayB, gateway_connection_id: input.connectionId },
  });
  const publication = snapshot.publications.find(item => item.binding.package_id === 'proof.remote-command-ui');
  expect(publication?.state).toBe('ready');
  receipt.reconnectedInstanceId = publication.instance_id;
  expect(receipt.reconnectedInstanceId).toBe(input.initialInstanceId);
  receipt.executionsBeforeSecondCall = await countExecutions();
  expect(receipt.executionsBeforeSecondCall).toBe(1);

  receipt.phase = 'command-after-reconnect';
  await openCommand();
  await page.keyboard.press('Escape');
  const result = await command(commandId, { value: 'after-reconnect' });
  expect(result).toEqual({ value: 'after-reconnect', pid: input.initialProcessId, count: 2 });
  await expect.poll(countExecutions).toBe(2);
  await expect.poll(() => receipt.calls.length).toBe(2);
  receipt.subscriptionScopes = [...new Set(receipt.streams.map(stream => stream.target.workspace_id ?? null))];
  receipt.subscriptionReceipts = [{ scope: input.workspaceId, request_count: receipt.streams.length,
    old_stream_closed: receipt.streams[0].state !== 'open', current_stream_open: receipt.streams.at(-1).state === 'open' }];
  expect(receipt.calls.map(call => call.call_id).length).toBe(new Set(receipt.calls.map(call => call.call_id)).size);
  expect(receipt.calls.every(call => call.gateway_id === input.gatewayB
    && call.gateway_connection_id === input.connectionId && !Object.hasOwn(call, 'workspace_id'))).toBe(true);
  expect(receipt.pageErrors).toEqual([]);
  receipt.phase = 'complete';
} catch (error) {
  failure = error;
  receipt.failure = String(error.stack ?? error);
} finally {
  const errors = failure ? [failure] : [];
  if (failure && page) {
    try { await page.screenshot({ path: input.screenshot, fullPage: true }); } catch (error) { errors.push(error); }
  }
  try { await writeFile(input.result, JSON.stringify(receipt, null, 2) + '\n'); } catch (error) { errors.push(error); }
  try { await run.close(); } catch (error) { errors.push(error); }
  if (errors.length) throw new AggregateError(errors, '远程命令订阅重连页面验收失败');
}
