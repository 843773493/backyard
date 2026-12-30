import assert from 'node:assert/strict';
import { execFile } from 'node:child_process';
import { promisify } from 'node:util';
import { writeFile } from 'node:fs/promises';
import path from 'node:path';
import { chromium } from 'playwright';
import { expect } from 'playwright/test';
import { parse, modify, applyEdits } from 'jsonc-parser';
import { pluginScopeAction } from '../../../support/workbench/service_plugin_controls.mjs';

const fixture = JSON.parse(process.env.BACKYARD_BROWSER_FIXTURE);
const artifacts = process.env.BACKYARD_BROWSER_ARTIFACTS;
assert(artifacts, '必须指定浏览器产物目录');
const result = { phase: 'initialization', pageErrors: [], writes: [], initialization: [], mcpOperations: [], managementReads: [], sourceCatalogRequests: [], webviewFrames: [], externalRequests: [] };
let browser;
let page;
const mcpWrites = [];
const mcpCatalogReads = [];
const mcpCatalogResponses = [];
try {
  browser = await chromium.launch({ executablePath: process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH, headless: true,
    args: ['--remote-debugging-port=' + fixture.cdp] });
  page = await browser.newPage({ viewport: { width: 1500, height: 950 }, hasTouch: true });
  page.setDefaultTimeout(15000);
  page.on('pageerror', error => result.pageErrors.push(error.message));
  page.on('request', request => {
    const url = new URL(request.url());
    if (request.method() === 'POST' && url.pathname === '/api/v1/mcp/registrations') result.writes.push(request.postDataJSON());
    if (request.method() === 'PUT' && url.pathname.includes('/config/sources/')) result.writes.push(request.postDataJSON());
    if (request.method() === 'POST' && url.pathname.endsWith('/service-plugins/configuration-schemas')) result.managementReads.push({ kind: 'schemas', target: request.postDataJSON() });
    if (request.method() === 'GET' && /\/config\/sources\/[^/]+$/.test(url.pathname)) result.managementReads.push({ kind: 'source', path: url.pathname,
      gatewayId: request.headers()['x-backyard-target-gateway-id'], workspaceId: request.headers()['x-backyard-workspace-id'] });
    if (url.pathname.endsWith('/service-plugins/source-catalog')) result.sourceCatalogRequests.push(request.postDataJSON());
    if (['http:', 'https:'].includes(url.protocol) && url.origin !== new URL(fixture.baseUrl).origin) {
      // 详情页异步创建的隔离框架可能晚于管理动作；只区分宿主的两个框架文档，仍检查其它所有外部请求。
      const frame = request.isNavigationRequest() && request.method() === 'GET' && url.protocol === 'https:'
        && /^[a-z0-9]+\.vscode-cdn\.net$/.test(url.hostname)
        && /^\/stable\/[a-f0-9]{40}\/out\/vs\/workbench\/contrib\/webview\/browser\/pre\/(index|fake)\.html$/.test(url.pathname);
      (frame ? result.webviewFrames : result.externalRequests).push(request.url());
    }
  });
  await page.goto(fixture.baseUrl, { waitUntil: 'domcontentloaded' });
  // 首次加载正式静态包单列，不把上游 expect 的默认5秒当作普通业务交互预算。
  await expect(page.locator('.monaco-workbench')).toBeVisible({ timeout: 30000 });
  result.initialization = await page.evaluate(async owner => {
    const credential = await (await fetch('/api/gateway/auth/local-credential')).json();
    const results = [];
    for (const url of ['/api/gateway/health', '/api/gateway/workspaces', '/api/v1/workspace']) {
      const response = await fetch(url, { headers: { 'X-Local-Token': credential.data.token,
        'X-Backyard-Target-Gateway-Id': owner.gatewayId, 'X-Backyard-Workspace-Id': owner.workspaceId } });
      results.push({ url, status: response.status, requestId: response.headers.get('X-Request-ID'), body: await response.json() });
    }
    return results;
  }, fixture);
  for (const response of result.initialization) {
    assert.equal(response.status, 200, response.url);
    assert(response.requestId);
    assert.equal(response.requestId, response.body.request_id);
  }
  const registered = result.initialization[1].body.data;
  assert.equal(registered.active_workspace.workspace_id, fixture.workspaceId);
  const workspace = registered.items.find(item => item.gateway_id === fixture.gatewayId && item.workspace_id === fixture.workspaceId);
  assert(workspace);
  const quick = page.locator('.quick-input-widget');
  const pick = async label => {
    await expect(quick).toBeVisible();
    await quick.locator('.monaco-list-row').filter({ hasText: label }).first().click();
  };
  const form = page.locator('.mcp-registration:visible');
  const start = async id => {
    await page.locator('.part.panel .title-actions').getByRole('button', { name: '添加 MCP 服务', exact: true }).click();
    await expect(form).toBeVisible();
    await expect(quick).not.toBeVisible();
    await expect(form.getByLabel('保存到工作区')).toBeChecked();
    await form.locator('summary').click();
    await form.getByLabel('Server ID').fill(id);
  };
  const save = async (id, privateInput) => {
    await form.getByLabel('启用自动连接').check();
    const preview = page.waitForResponse(response => new URL(response.url()).pathname === '/api/v1/mcp/registrations/preview');
    await form.getByRole('button', { name: '预览变更' }).click();
    const response = await preview;
    assert.equal(response.status(), 200, await response.text());
    const candidate = (await response.json()).data;
    assert.equal(candidate.server_id, id);
    const submission = page.waitForResponse(response => new URL(response.url()).pathname === '/api/v1/mcp/registrations');
    const dialog = page.locator('.monaco-dialog-box');
    await expect(dialog).toContainText(id);
    if (privateInput) await expect(dialog).not.toContainText(privateInput);
    const finalPreview = privateInput && page.waitForResponse(r => new URL(r.url()).pathname === '/api/v1/mcp/registrations/preview');
    await dialog.getByRole('button', { name: '添加 MCP 服务' }).click();
    const receipt = await submission;
    assert.equal(receipt.status(), 200, await receipt.text());
    const body = await receipt.json();
    assert.equal(body.request_id, receipt.headers()['x-request-id']);
    assert.equal(body.data.preview_id, finalPreview ? (await (await finalPreview).json()).data.preview_id : candidate.preview_id);
    assert.equal(body.data.persistent, true);
    await expect(form).not.toBeVisible();
  };
  await page.evaluate(() => globalThis.workbench.commands.executeCommand('backyard.mcp.focus', { preserveFocus: true }));
  result.phase = 'cancel-add';
  await start('ui-cancelled');
  if (fixture.managementOnly && fixture.scope === 'workspace') {
    result.contrast = {};
    for (const [theme, scheme] of [['Dark Modern', 'vs-dark'], ['Light Modern', 'vs']]) {
      const selection = page.evaluate(() => globalThis.workbench.commands.executeCommand('workbench.action.selectTheme'));
      await quick.locator('input').first().fill(theme);
      await pick(theme);
      await selection;
      await expect(page.locator('.monaco-workbench').first()).toHaveClass(new RegExp('(?:^| )' + scheme + '(?: |$)'));
      for (const width of [620, 1500]) {
        await page.setViewportSize({ width, height: 950 });
        await expect(form).toBeVisible();
        await page.screenshot({ path: path.join(artifacts, scheme + '-' + width + '.png') });
        assert(await form.evaluate(el => el.scrollWidth <= el.clientWidth + 1));
      }
      const check = await promisify(execFile)('bun', ['run', 'check:theme-contrast', '--', page.url(),
        '--cdp', 'http://127.0.0.1:' + fixture.cdp, '--selector', '.backyard-react-surface >> .mcp-registration'], { timeout: 25000 });
      result.contrast[theme] = check.stdout + check.stderr;
    }
  }
  await form.getByLabel('保存到工作区').uncheck();
  await form.getByLabel('选择 MCP 服务来源').selectOption('stdio');
  await expect(form.locator('[name=command]')).toBeVisible();
  await form.getByRole('button', { name: '取消' }).tap();
  await expect(form).not.toBeVisible();
  assert.equal(result.writes.length, 0);
  result.phase = 'plugin-service-add';
  await start('ui-plugin');
  await form.getByLabel('选择 MCP 服务来源').selectOption('plugin');
  await form.locator('select[name=service]').selectOption({ label: `backyard.mcp-stdio@${fixture.packageVersion} · stdio/mcp` });
  await save('ui-plugin');
  let observer;
  let observerPanel;
  const observerPosts = [];
  const observerSockets = [];
  if (fixture.managementOnly) {
    observer = await browser.newPage({ viewport: { width: 1250, height: 900 } });
    await observer.routeWebSocket('**/api/gateway/realtime', socket => {
      observerSockets.push(socket);
      socket.connectToServer();
    });
    observer.on('request', request => {
      if (request.method() === 'POST' && new URL(request.url()).pathname.startsWith('/api/v1/mcp/')) observerPosts.push(request.url());
    });
    await observer.goto(fixture.baseUrl, { waitUntil: 'domcontentloaded' });
    await expect(observer.locator('.monaco-workbench')).toBeVisible({ timeout: 30000 });
    await observer.evaluate(() => globalThis.workbench.commands.executeCommand('backyard.mcp.focus'));
    observerPanel = observer.locator('.part.panel .mcp-servers-list:visible');
    await expect(observerPanel.getByRole('listitem', { name: 'ui-plugin', exact: true })).toBeVisible();
  }
  result.phase = 'external-http-add';
  await start('ui-http');
  await form.locator('[name=url]').fill(fixture.endpoint);
  const managed = fixture.managementOnly && fixture.scope === 'workspace';
  const privateInput = managed ? crypto.randomUUID() : undefined;
  if (managed) {
    await form.getByRole('button', { name: '添加私有 HTTP Header' }).click();
    await form.getByLabel('HTTP Header 名称').fill('X-Private-Token');
    await form.getByLabel('私有值').fill(privateInput);
  }
  await save('ui-http', privateInput);
  if (managed) {
    assert(!JSON.stringify(result.writes).includes(privateInput));
    assert.equal(result.writes.at(-1).definition.headers['X-Private-Token'].kind, 'mcp_private_header');
  }
  if (observerPanel) await expect(observerPanel.getByRole('listitem', { name: 'ui-http', exact: true })).toBeVisible();
  assert.equal(result.writes.length, 2);
  for (const write of result.writes) {
    assert.equal(write.target.gateway_id, fixture.gatewayId);
    assert.equal(write.target.workspace_id, fixture.workspaceId);
  }
  const saved = Object.fromEntries(result.writes.map(write => [write.server_id, write.definition]));
  assert.deepEqual(Object.keys(saved).sort(), ['ui-http', 'ui-plugin']);
  assert.equal(saved['ui-plugin'].transport, 'plugin');
  assert.equal(saved['ui-plugin'].service.workspace_id, fixture.scope === 'workspace' ? fixture.workspaceId : undefined);
  assert.equal(saved['ui-http'].url, fixture.endpoint);
  result.phase = 'original-directory';
  await page.evaluate(() => globalThis.workbench.commands.executeCommand('backyard.mcp.focus', { preserveFocus: true }));
  const panel = page.locator('.part.panel .mcp-servers-list').filter({ visible: true });
  await expect(panel).toBeVisible();
  await expect(panel.getByRole('listitem', { name: 'ui-plugin', exact: true })).toBeVisible();
  await expect(panel.getByRole('listitem', { name: 'ui-http', exact: true })).toBeVisible();
  result.phase = 'service-source-and-runtime';
  const pluginRow = panel.getByRole('listitem', { name: 'ui-plugin', exact: true });
  await expect(pluginRow).toContainText(fixture.scope === 'workspace' ? '工作区插件' : 'Gateway 共享插件');
  await expect(pluginRow).toContainText('就绪');
  await expect(panel.getByRole('listitem', { name: 'ui-http', exact: true })).toContainText('外部 MCP');
  await expect(pluginRow).toContainText('连接可用', { timeout: 30000 });
  await expect(panel.getByRole('listitem', { name: 'ui-http', exact: true })).toContainText('连接可用', { timeout: 30000 });
  const rowsBeforeFailure = await pluginRow.boundingBox();
  const unavailableMessage = 'MCP 目录暂不可用 · mcp-retained-catalog';
  const catalogRoute = url => url.pathname === '/api/v1/mcp/servers';
  await page.route(catalogRoute, route => route.fulfill({ status: 503, contentType: 'application/json',
    headers: { 'X-Request-ID': 'mcp-retained-catalog' }, body: JSON.stringify({ code: 503,
      message: unavailableMessage, request_id: 'mcp-retained-catalog' }) }));
  await page.locator('.part.panel').getByRole('button', { name: '刷新 MCP 状态', exact: true }).click();
  const feedback = page.locator('.backyard-mcp-services .message-container');
  await expect(feedback).toContainText(unavailableMessage);
  await expect(pluginRow).toBeVisible();
  const rowsDuringFailure = await pluginRow.boundingBox();
  assert.equal(rowsDuringFailure.y, rowsBeforeFailure.y, '读取失败不移动已有列表');
  await pluginRow.dblclick();
  const failedDetails = page.locator('.mcp-server-editor:visible');
  await failedDetails.getByRole('button', { name: '管理所属插件', exact: true }).click();
  const pluginEditor = page.locator('.service-plugin-editor:visible');
  await expect(pluginEditor).toHaveAttribute('data-package-id', 'backyard.mcp-stdio');
  await expect(pluginEditor).toHaveAttribute('data-scope', fixture.scope);
  await expect(pluginEditor).toHaveAttribute('data-workspace-id', fixture.scope === 'workspace' ? fixture.workspaceId : '');
  await expect(pluginEditor.locator('.subtitle-entry.last-non-empty')).toHaveAttribute('title', `${fixture.gatewayId} · ${fixture.scope === 'workspace' ? fixture.workspaceId : 'gateway'}`);
  const runtimeIdentity = pluginEditor.locator('.service-plugin-owner').filter({ hasText: ' / ' });
  const originalRuntimeIdentity = await runtimeIdentity.innerText();
  await page.screenshot({ path: path.join(artifacts, 'mcp-plugin-management.png') });
  await page.evaluate(() => globalThis.workbench.commands.executeCommand('workbench.action.closeActiveEditor'));
  await page.unroute(catalogRoute);
  await page.locator('.part.panel').getByRole('button', { name: '刷新 MCP 状态', exact: true }).click();
  await expect(feedback).not.toBeVisible();
  await expect(pluginRow).toContainText('连接可用');
  result.mcpServiceManagement = { source: fixture.scope, retainedOnError: true, stableLayout: true, pluginEntryWhileUnavailable: true };
  await page.screenshot({ path: path.join(artifacts, 'mcp-connections.png') });
  if (fixture.managementOnly) {
    if (managed) {
      result.phase = 'managed-stdio';
      await start('ui-command');
      await form.getByLabel('选择 MCP 服务来源').selectOption('stdio');
      await form.locator('select[name=service]').selectOption({ label: `backyard.mcp-stdio@${fixture.packageVersion} · stdio/mcp` });
      await form.locator('[name=command]').fill(fixture.stdio.command);
      await form.locator('[name=args]').fill(fixture.stdio.args.join('\n'));
      await form.locator('[name=cwd]').fill(fixture.stdio.cwd);
      await save('ui-command');
      const row = panel.getByRole('listitem', { name: 'ui-command', exact: true });
      const mirror = observerPanel.getByRole('listitem', { name: 'ui-command', exact: true });
      await expect(mirror).toContainText('连接可用', { timeout: 30000 });
      const socketCount = observerSockets.length;
      await observerSockets.at(-1).close({ code: 1012, reason: '验收 MCP 观察端断线恢复' });
      await expect.poll(() => observerSockets.length, { timeout: 15000 }).toBeGreaterThan(socketCount);
      result.observerReconnects = observerSockets.length - socketCount;
      for (const [label, action] of [['停止托管进程', 'stop'], ['禁用自动连接', 'disable'], ['移除服务', 'remove']]) {
        result.phase = action;
        await row.click({ button: 'right' });
        // 上游原生菜单在打开 100 ms 后才接收 mouseup，避免右键抬起误触。
        await page.getByRole('menuitem', { name: label, exact: true }).click({ delay: 150 });
        const dialog = page.locator('.monaco-dialog-box');
        await expect(dialog).toContainText('ui-command');
        const response = page.waitForResponse(r => new URL(r.url()).pathname === '/api/v1/mcp/registrations');
        await dialog.getByRole('button', { name: label, exact: true }).click();
        const submitted = await response;
        assert.equal(submitted.status(), 200, await submitted.text());
        assert.equal((await submitted.json()).data.action, action);
        if (action === 'stop') await expect(mirror).not.toContainText('连接可用');
        if (action === 'disable') await expect(mirror).toContainText('已禁用');
        if (action === 'remove') {
          await expect(mirror).toHaveCount(0);
          await expect(row).toHaveCount(0);
        }
      }
      await pluginRow.click();
      await page.keyboard.press('Enter');
    }
    // 此场景独立验收连接与实例边界；完整来源搜索／设置验收仍由下方原场景负责。
    const editor = page.locator('.mcp-server-editor:visible');
    for (const [label, action] of [['断开连接', 'disconnect'], ['连接', 'connect']]) {
      const operationResponse = page.waitForResponse(response => response.request().method() === 'POST'
        && new URL(response.url()).pathname === '/api/v1/mcp/connection-operations');
      await editor.getByRole('button', { name: label, exact: true }).click();
      const response = await operationResponse;
      assert.equal(response.status(), 200, await response.text());
      const envelope = await response.json();
      assert.equal(envelope.request_id, response.headers()['x-request-id']);
      assert.equal(envelope.target.gateway_id, fixture.gatewayId);
      assert.equal(envelope.target.workspace_id, fixture.workspaceId);
      assert.equal(envelope.data.action, action);
      result.mcpOperations.push(envelope.data);
      if (action === 'disconnect') {
        await expect(editor.getByRole('button', { name: '连接', exact: true })).toBeEnabled();
        await expect(pluginRow).toContainText('已就绪');
        await expect(observerPanel.getByRole('listitem', { name: 'ui-plugin', exact: true })).not.toContainText('连接可用');
        await observer.context().close();
        assert.deepEqual(observerPosts, []);
        await editor.getByRole('button', { name: '管理所属插件', exact: true }).click();
        await expect(runtimeIdentity).toHaveText(originalRuntimeIdentity);
        await page.evaluate(() => globalThis.workbench.commands.executeCommand('workbench.action.closeActiveEditor'));
      } else await expect(pluginRow).toContainText('连接可用');
    }
    result.mcpServiceManagement.runtimeSurvivesDisconnect = true;
    await editor.getByRole('button', { name: '配置来源', exact: true }).click();
    const connectionSettings = page.locator('.settings-editor:visible');
    await expect(connectionSettings.locator('.settings-context-label')).toContainText(fixture.gatewayId);
    await expect(connectionSettings.locator('.settings-context-label')).toContainText(fixture.workspaceId);
    assert(result.managementReads.some(item => item.kind === 'source' && item.gatewayId === fixture.gatewayId
      && item.workspaceId === fixture.workspaceId && item.path.endsWith('/workspace_root_mutable_override')));
    result.mcpServiceManagement.connectionSettingsOwner = { gatewayId: fixture.gatewayId, workspaceId: fixture.workspaceId };
    await page.screenshot({ path: path.join(artifacts, 'mcp-connection-settings.png') });
    await page.evaluate(() => globalThis.workbench.commands.executeCommand('workbench.action.closeActiveEditor'));
    await page.screenshot({ path: path.join(artifacts, 'mcp-connections-final.png') });
    if (managed) {
      result.phase = 'edit-preview';
      const httpRow = panel.getByRole('listitem', { name: 'ui-http', exact: true });
      await httpRow.click({ button: 'right' });
      await page.getByRole('menuitem', { name: '编辑 MCP 服务', exact: true }).click({ delay: 150 });
      await expect(form.locator('[name=id]')).toHaveAttribute('readonly', '');
      await expect(form.locator('[name="keep:X-Private-Token"]')).toBeChecked();
      await form.locator('[name=displayName]').fill('已编辑的 HTTP 服务');
      const samples = [];
      result.previewSamples = samples;
      const dialog = page.locator('.monaco-dialog-box');
      for (let index = 0; index <= 20; index++) {
        const received = page.waitForResponse(r => new URL(r.url()).pathname === '/api/v1/mcp/registrations/preview');
        const start = performance.now();
        await form.getByRole('button', { name: '预览变更' }).click();
        const response = await received;
        const body = await response.body();
        const finished = performance.now();
        const envelope = JSON.parse(body.toString('utf8'));
        assert.equal(response.status(), 200, envelope.message);
        assert.equal(envelope.request_id, response.headers()['x-request-id']);
        assert.equal(envelope.data.server_id, 'ui-http');
        await expect(dialog.getByRole('button', { name: '编辑 MCP 服务' })).toBeEnabled();
        samples.push({ requestId: envelope.request_id, bytes: body.byteLength, responseMs: finished - start,
          actionableMs: performance.now() - start });
        if (index < 20) {
          await page.keyboard.press('Escape');
          await expect(dialog).toBeHidden();
        }
      }
      const stats = (records, key) => {
        const values = records.slice(1).map(sample => sample[key]).sort((a, b) => a - b);
        return { p50: values[9], p95: values[18], max: values[19] };
      };
      result.previewStats = { cold: samples[0], count: samples.length - 1, servers: 2,
        responseMs: stats(samples, 'responseMs'), actionableMs: stats(samples, 'actionableMs'), bytes: stats(samples, 'bytes') };
      const submitted = page.waitForResponse(r => new URL(r.url()).pathname === '/api/v1/mcp/registrations');
      await dialog.getByRole('button', { name: '编辑 MCP 服务' }).click();
      assert.equal((await submitted).status(), 200);
      await expect(form).not.toBeVisible();
      await expect(panel).toContainText('已编辑的 HTTP 服务');
      result.phase = 'private-header-partial';
      await start('ui-aborted');
      await form.locator('[name=url]').fill(fixture.endpoint);
      await form.getByRole('button', { name: '添加私有 HTTP Header' }).click();
      await form.getByLabel('HTTP Header 名称').fill('X-Private-Token');
      await form.getByLabel('私有值').fill(crypto.randomUUID());
      const previewPath = url => url.pathname === '/api/v1/mcp/registrations/preview';
      let count = 0;
      await page.route(previewPath, route => ++count === 1 ? route.continue() : route.fulfill({
        status: 409, contentType: 'application/json', headers: { 'X-Request-ID': 'mcp-private-conflict' },
        body: JSON.stringify({ code: 409, message: '模拟确认后来源冲突', request_id: 'mcp-private-conflict' }),
      }));
      await form.getByRole('button', { name: '预览变更' }).click();
      await dialog.getByRole('button', { name: '添加 MCP 服务' }).click();
      await expect(form.getByRole('alert')).toContainText('已写入部分或全部私有请求头');
      await expect(form.getByRole('button', { name: '预览变更' })).toBeDisabled();
      await form.getByRole('button', { name: '取消' }).click();
      await page.unroute(previewPath);
      assert.equal(count, 2);
      result.phase = 'catalog-read';
      const reads = result.catalogSamples = await page.evaluate(async owner => {
        const credential = await (await fetch('/api/gateway/auth/local-credential')).json();
        const samples = [];
        for (let index = 0; index <= 20; index++) {
          const start = performance.now();
          const response = await fetch('/api/v1/mcp/servers?refresh=false', { cache: 'no-store', headers: {
            'X-Local-Token': credential.data.token, 'X-Backyard-Target-Gateway-Id': owner.gatewayId,
            'X-Backyard-Workspace-Id': owner.workspaceId,
          } });
          const bytes = await response.arrayBuffer();
          const body = JSON.parse(new TextDecoder().decode(bytes));
          if (!response.ok || body.request_id !== response.headers.get('x-request-id')
            || body.target.gateway_id !== owner.gatewayId || body.target.workspace_id !== owner.workspaceId
            || body.data.length !== 2) throw new Error('MCP 目录读取未返回预期目标的两个服务');
          samples.push({ requestId: body.request_id, bytes: bytes.byteLength, responseMs: performance.now() - start });
        }
        return samples;
      }, { gatewayId: fixture.gatewayId, workspaceId: fixture.workspaceId });
      result.catalogStats = { first: reads[0], count: reads.length - 1, servers: 2,
        responseMs: stats(reads, 'responseMs'), bytes: stats(reads, 'bytes') };
      assert(reads[0].responseMs <= 3000 && result.catalogStats.responseMs.p95 <= 500 && result.catalogStats.responseMs.max <= 1500);
      result.phase = 'idle';
      const idle = [];
      page.on('request', req => {
        const url = new URL(req.url());
        if (result.phase === 'idle' && url.pathname.startsWith('/api/')) idle.push(url.pathname);
      });
      await page.waitForTimeout(3000);
      result.idle = { ms: 3000, requests: idle };
      assert.deepEqual(idle, []);
    }
  } else {
  result.phase = 'resource-quick-access';
  const resourceOwnerReads = [];
  page.on('request', request => {
    const url = new URL(request.url());
    if (request.method() === 'POST' && url.pathname.includes('/api/v1/mcp/')) mcpWrites.push(request.url());
    if (request.method() === 'GET' && url.pathname === '/api/v1/mcp/servers'
      && url.searchParams.get('refresh') === 'false') {
      const headers = request.headers();
      mcpCatalogReads.push({ phase: result.phase, gatewayId: headers['x-backyard-target-gateway-id'],
        workspaceId: headers['x-backyard-workspace-id'], url: request.url() });
    }
    if (result.phase === 'resource-quick-access' && request.method() === 'GET'
      && url.pathname.startsWith('/api/v1/resources')) {
      const headers = request.headers();
      resourceOwnerReads.push({ path: url.pathname, gatewayId: headers['x-backyard-target-gateway-id'],
        workspaceId: headers['x-backyard-workspace-id'] });
    }
  });
  page.on('response', response => {
    const url = new URL(response.url());
    if (response.request().method() !== 'GET' || url.pathname !== '/api/v1/mcp/servers'
      || url.searchParams.get('refresh') !== 'false') return;
    mcpCatalogResponses.push((async () => {
      try {
        const body = await response.json();
        return { phase: result.phase, status: response.status(), requestId: response.headers()['x-request-id'],
          gatewayId: response.request().headers()['x-backyard-target-gateway-id'],
          workspaceId: response.request().headers()['x-backyard-workspace-id'],
          serverIds: body.data.map(server => server.server_id) };
      } catch (error) {
        return { phase: result.phase, status: response.status(), requestId: response.headers()['x-request-id'],
          bodyError: error instanceof Error ? error.message : String(error) };
      }
    })());
  });
  const searchMcp = async () => {
    await expect(quick).toBeVisible();
    const input = quick.locator('input').first();
    await expect(input).toBeFocused({ timeout: 30000 });
    await input.fill('resource ui-plugin');
    const row = quick.locator('.monaco-list-row').filter({ hasText: 'ui-plugin' });
    await expect(row).toContainText('MCP', { timeout: 30000 });
    await expect(input).toBeFocused();
    const settledRow = quick.locator('.monaco-list-row').filter({ hasText: 'ui-plugin' });
    await expect(settledRow).toHaveCount(1);
    await expect(settledRow).toBeVisible();
    return settledRow;
  };
  const openResourcePicker = async () => {
    await page.evaluate(() => globalThis.workbench.commands.executeCommand('backyard.quickAccess.resources'));
    await expect(quick.locator('input').first()).toHaveValue('resource ');
    await quick.getByRole('button', { name: '选择来源所属工作区', exact: true }).click();
    const owner = quick.locator('.monaco-list-row').filter({ hasText: workspace.name }).first();
    await expect(owner).toBeVisible();
    await owner.getByRole('checkbox').check();
    await expect(owner.locator('.monaco-checkbox')).toHaveAttribute('aria-checked', 'true');
    await quick.getByRole('button', { name: '确定', exact: true }).click();
    await expect(quick.locator('input').first()).toHaveValue('resource ');
  };
  const findMcp = async () => { await openResourcePicker(); return searchMcp(); };
  const selectedServer = await findMcp();
  expect(resourceOwnerReads.length).toBeGreaterThan(0);
  expect(resourceOwnerReads.every(request => request.gatewayId === fixture.gatewayId
    && request.workspaceId === fixture.workspaceId)).toBe(true);
  // 同批来源可有独立错误提示，接受明确命中的 MCP 行。
  await selectedServer.click();
  await expect(page.locator('.tab').filter({ hasText: 'MCP 服务器: ui-plugin' })).toBeVisible();
  const details = page.locator('.mcp-server-editor').filter({ visible: true });
  await expect(details).toContainText('ui-plugin'); await expect(details).toContainText(workspace.name);
  const readmeFrame = () => {
    const shell = page.frames().find(frame => frame.url().includes('/contrib/webview/browser/pre/index.html'));
    return shell && page.frames().find(frame => frame.parentFrame() === shell);
  };
  const readmeText = async () => {
    const frame = readmeFrame();
    if (!frame) return '';
    try {
      return await frame.locator('body').innerText();
    } catch (error) {
      if (error instanceof Error && error.message.includes('Frame was detached')) return '';
      throw error;
    }
  };
  await expect.poll(readmeText, { timeout: 30000 }).toContain('ui-plugin');
  assert.equal(result.writes.length, 2);
  result.mcpQuickAccess = true;
  result.phase = 'resource-quick-access-lifecycle';
  const manage = async () => {
    result.actionStage = 'manage-open-picker';
    const row = await findMcp();
    const moreActions = row.getByRole('button', { name: '更多 MCP 动作', exact: true });
    await row.hover();
    await expect(moreActions).toBeEnabled();
    await expect(moreActions).toBeVisible();
    // 目录到齐会替换原行；locator 会重新取得节点并核可见、稳定和真实鼠标命中。
    await moreActions.click();
    await expect(quick.getByText('显示详情', { exact: true })).toBeVisible();
  };
  const submit = async (action, label) => {
    await manage();
    result.actionStage = `${action}-choose-item`;
    const choice = quick.locator('.monaco-list-row').filter({ has: page.getByText(label, { exact: true }) });
    await expect(choice).toHaveCount(1);
    await expect(choice).toBeVisible();
    result.actionStage = `${action}-click-item`;
    const choiceLabel = choice.getByText(label, { exact: true });
    await choiceLabel.click({ trial: true });
    const choicePoint = await choiceLabel.evaluate(element => {
      const rect = element.getBoundingClientRect(), target = document.elementFromPoint(rect.x + rect.width / 2, rect.y + rect.height / 2);
      return { x: rect.x + rect.width / 2, y: rect.y + rect.height / 2,
        hitLabel: target === element || element.contains(target) };
    });
    assert.equal(choicePoint.hitLabel, true, '真实鼠标目标必须是所选 MCP 动作');
    const pending = page.waitForResponse(response => response.request().method() === 'POST'
      && new URL(response.url()).pathname === '/api/v1/mcp/connection-operations');
    await page.mouse.click(choicePoint.x, choicePoint.y);
    result.actionStage = `${action}-await-operation-response`;
    const response = await pending;
    assert.equal(response.status(), 200, await response.text());
    const body = await response.json();
    assert.equal(response.headers()['x-request-id'], body.request_id);
    assert(body.request_id);
    assert.equal(body.target.gateway_id, fixture.gatewayId);
    assert.equal(body.target.workspace_id, fixture.workspaceId);
    const headers = await response.request().allHeaders();
    assert.equal(headers['x-backyard-target-gateway-id'], fixture.gatewayId);
    assert.equal(headers['x-backyard-workspace-id'], fixture.workspaceId);
    assert.equal(body.data.server_id, 'ui-plugin');
    assert.equal(body.data.action, action);
    result.mcpOperations.push(body.data);
    const operation = async () => {
      const result = await page.evaluate(async ({ baseUrl, gatewayId, workspaceId, operationId }) => {
        const credential = await (await fetch('/api/gateway/auth/local-credential')).json();
        const response = await fetch(`${baseUrl}/api/v1/mcp/connection-operations/${operationId}`, {
          headers: { 'X-Local-Token': credential.data.token,
            'x-backyard-target-gateway-id': gatewayId, 'x-backyard-workspace-id': workspaceId },
        });
        return { status: response.status, requestId: response.headers.get('x-request-id'), envelope: await response.json() };
      }, { baseUrl: fixture.baseUrl, gatewayId: fixture.gatewayId, workspaceId: fixture.workspaceId, operationId: body.data.operation_id });
      assert.equal(result.status, 200, JSON.stringify(result.envelope));
      const envelope = result.envelope;
      assert.equal(envelope.request_id, result.requestId);
      assert.equal(envelope.target.gateway_id, fixture.gatewayId);
      assert.equal(envelope.target.workspace_id, fixture.workspaceId);
      return envelope.data;
    };
    await expect.poll(async () => (await operation()).status, { timeout: 30000 }).toBe('succeeded');
    result.mcpOperations[result.mcpOperations.length - 1] = await operation();
    await expect.poll(readmeText, { timeout: 30000 }).toContain(body.data.operation_id);
    await expect.poll(readmeText, { timeout: 30000 }).toContain('操作已完成');
    await expect(panel.getByRole('listitem', { name: 'ui-http', exact: true })).toContainText('连接可用');
  };
  await submit('disconnect', '断开连接');
  await expect.poll(readmeText, { timeout: 30000 }).not.toContain('连接可用');
  await manage();
  await expect(quick.getByText('连接', { exact: true })).toBeVisible();
  await expect(quick.getByText('断开连接', { exact: true })).toHaveCount(0);
  await quick.locator('input').first().press('Escape');
  await expect(quick).not.toBeVisible();
  assert.equal(mcpWrites.length, 1, '取消已停止服务的动作选择不能提交连接');
  await submit('connect', '连接');
  await expect.poll(readmeText, { timeout: 30000 }).toContain('连接可用');
  assert.equal(mcpWrites.length, 2, '每次接受只提交一次原连接操作，关闭浮层不重放');
  assert.equal(result.writes.length, 2, '连接操作不另写MCP配置');
  result.mcpQuickAccessLifecycle = true;

  result.phase = 'management-entry-wiring';
  await expect.poll(readmeText).toMatch(/MCP\s+resources\s+和\s+templates\s+浏览尚未提供/);
  await expect.poll(readmeText).toContain('不重启或停用插件实例');
  await expect(details.getByRole('button', { name: '配置来源', exact: true })).toBeVisible();
  const pluginParameters = details.getByRole('button', { name: '插件参数与私有输入', exact: true });
  await expect(pluginParameters).toBeVisible();
  const schemaStart = result.managementReads.length;
  await pluginParameters.click();
  await expect(quick).toContainText('查看参数 schema');
  await expect(quick).toContainText(`backyard.mcp-stdio/stdio@${fixture.packageVersion}`);
  await quick.locator('input').first().press('Escape');
  await expect(quick).not.toBeVisible();
  assert.deepEqual(result.managementReads.slice(schemaStart).filter(item => item.kind === 'schemas').map(item => item.target), [{
    gateway_id: fixture.gatewayId, ...(fixture.scope === 'workspace' ? { workspace_id: fixture.workspaceId } : {}),
  }]);
  const sourceStart = result.managementReads.length;
  await details.getByRole('button', { name: '配置来源', exact: true }).click();
  const settings = page.locator('.settings-editor:visible');
  await expect(settings.locator('.settings-context-label')).toContainText(fixture.gatewayId);
  await expect(settings.locator('.settings-context-label')).toContainText(fixture.workspaceId);
  await settings.getByLabel('来源、保存与生效状态', { exact: true }).click();
  const sourceTree = settings.locator('.settings-context-label .configuration-source-inheritance .source-tree');
  await sourceTree.locator('summary').first().click();
  await expect(sourceTree.locator('[aria-current=true]')).toHaveText(/工作区专属设置.*当前来源/);
  assert(result.managementReads.slice(sourceStart).some(item => item.kind === 'source' && item.gatewayId === fixture.gatewayId
    && item.workspaceId === fixture.workspaceId && item.path.endsWith('/workspace_root_mutable_override')));
  await page.evaluate(() => globalThis.workbench.commands.executeCommand('workbench.action.closeActiveEditor'));
  await manage();
  await expect(quick.getByText('配置来源', { exact: true })).toBeVisible();
  await expect(quick.getByText('插件参数与私有输入', { exact: true })).toBeVisible();
  await quick.locator('input').first().press('Escape');
  assert.equal(result.writes.length, 2, '查看及取消管理入口不能提交配置');
  result.mcpManagementEntries = { owner: { gatewayId: fixture.gatewayId, workspaceId: fixture.workspaceId },
    parameterScope: fixture.scope, exactVersion: fixture.packageVersion, cancelledWithoutWrite: true, resourcesTemplatesUnavailable: true };

  result.phase = 'download-source-management';
  await page.context().grantPermissions(['clipboard-read', 'clipboard-write']);
  await page.evaluate(() => globalThis.workbench.commands.executeCommand('workbench.view.extensions'));
  const catalogsBefore = result.sourceCatalogRequests.length, externalBefore = result.externalRequests.length;
  const install = await pluginScopeAction(page, '安装插件包');
  await install.click({ delay: 150 });
  const emptyInventory = page.waitForResponse(response => response.request().method() === 'POST'
    && new URL(response.url()).pathname.endsWith('/service-plugins/inventory'));
  await pick('自有来源');
  const emptyResponse = await emptyInventory;
  assert.equal(emptyResponse.status(), 200, await emptyResponse.text());
  assert.equal((await emptyResponse.json()).data.sources.configured, false);
  await expect(page.locator('.notifications-toasts')).toContainText('空源不会访问第三方市场');
  await expect(quick).not.toBeVisible();
  assert.equal(result.sourceCatalogRequests.length, catalogsBefore);
  assert.equal(result.externalRequests.length, externalBefore);
  const sourceAction = await pluginScopeAction(page, '管理插件下载源');
  await sourceAction.click({ delay: 150 });
  await quick.getByText('gateway_mutable_override', { exact: true }).click();
  await expect(settings).toBeVisible();
  await expect(settings.locator('.settings-context-label')).toContainText(fixture.gatewayId);
  await expect(settings.locator('.settings-category-context .settings-scope-button')).toHaveText('Gateway 设置');
  await expect(settings.locator('.search-container .view-lines')).toHaveText('plugins.sources.entries');
  await expect(settings.locator('[data-key="plugins.sources.entries"]')).toBeVisible();
  const api = (url, options = {}) => page.evaluate(async ({ url, options, gatewayId }) => {
    const auth = (await (await fetch('/api/gateway/auth/local-credential')).json()).data;
    const response = await fetch(url, { ...options, headers: { 'X-Local-Token': auth.token, 'X-Backyard-Target-Gateway-Id': gatewayId,
      'Content-Type': 'application/json' }, body: options.body && JSON.stringify(options.body) });
    const envelope = await response.json();
    if (!response.ok || envelope.code !== 0 || envelope.request_id !== response.headers.get('X-Request-ID')) throw new Error(JSON.stringify(envelope));
    return envelope.data;
  }, { url, options, gatewayId: fixture.gatewayId });
  const sourcePath = '/api/gateway/config/sources/gateway_mutable_override';
  const originalSource = await api(sourcePath);
  const entries = [{ source_id: 'management-disabled', protocol_version: 1, enabled: false }];
  const changedJsonc = applyEdits(originalSource.jsonc, modify(originalSource.jsonc, ['settings', 'gateway', 'plugins', 'sources', 'entries'], entries,
    { formattingOptions: { insertSpaces: true, tabSize: 2 } }));
  await page.evaluate(() => globalThis.workbench.commands.executeCommand('settings.switchToJSON'));
  const text = page.locator('.editor-instance:visible .monaco-editor .view-lines').last();
  await expect(text).toBeVisible();
  await text.click(); await page.keyboard.press('Control+Home'); await page.keyboard.press('Control+A');
  await page.evaluate(value => navigator.clipboard.writeText(value), changedJsonc);
  await page.keyboard.press('Control+V');
  await expect(page.locator('.tabs-container .tab.active:visible').last()).toHaveClass(/\bdirty\b/);
  await page.evaluate(() => globalThis.workbench.commands.executeCommand('workbench.action.files.save'));
  const savedSource = await api(sourcePath);
  assert.deepEqual(parse(savedSource.jsonc).settings.gateway.plugins.sources.entries, entries);
  assert.deepEqual(savedSource.source_effective.plugins.sources.entries, entries);
  const sourceWrite = result.writes.at(-1);
  assert.equal(result.writes.length, 3);
  assert.equal(sourceWrite.gateway_id, fixture.gatewayId);
  assert.equal(sourceWrite.workspace_id, undefined);
  assert.equal(sourceWrite.source_key, 'gateway_mutable_override');
  await page.evaluate(() => globalThis.workbench.commands.executeCommand('workbench.extensions.action.refreshExtension'));
  const reopenedDownload = await pluginScopeAction(page, '安装插件包');
  await reopenedDownload.click({ delay: 150 });
  const disabledInventory = page.waitForResponse(response => response.request().method() === 'POST'
    && new URL(response.url()).pathname.endsWith('/service-plugins/inventory'));
  await pick('自有来源');
  const disabledResponse = await disabledInventory;
  assert.equal(disabledResponse.status(), 200, await disabledResponse.text());
  assert.equal((await disabledResponse.json()).data.sources.configured, false);
  await expect(page.locator('.notifications-toasts')).toContainText('空源不会访问第三方市场');
  assert.equal(result.sourceCatalogRequests.length, catalogsBefore);
  assert.equal(result.externalRequests.length, externalBefore);
  result.downloadSourceManagement = { owner: { gatewayId: fixture.gatewayId }, sourceKey: sourceWrite.source_key,
    persistedEntries: entries, originalWriter: true, emptySourceCatalogRequests: 0, emptySourceExternalRequests: 0 };
  await page.screenshot({ path: path.join(artifacts, 'plugin-mcp-management.png'), fullPage: true });
  }
  assert.deepEqual(result.pageErrors, []);
  result.phase = 'completed';
} finally {
  try {
    result.mcpWrites = mcpWrites;
    result.mcpCatalogReads = mcpCatalogReads;
    result.mcpCatalogResponses = await Promise.all(mcpCatalogResponses);
    if (page && result.phase !== 'completed') {
      result.failureState = await page.evaluate(() => {
        const widget = document.querySelector('.quick-input-widget');
        return { quickVisible: Boolean(widget && getComputedStyle(widget).display !== 'none'),
          inputValue: widget?.querySelector('input')?.value ?? null,
          rows: [...(widget?.querySelectorAll('.monaco-list-row') ?? [])].map(row => row.textContent?.trim()),
          editorText: document.querySelector('.mcp-server-editor')?.textContent?.trim() ?? null,
          activeElement: document.activeElement?.outerHTML?.slice(0, 600) ?? null,
          quickClass: widget?.className, quickStyle: widget?.getAttribute('style') };
      });
      await page.screenshot({ path: path.join(artifacts, 'mcp-add.png'), fullPage: true });
    }
    await writeFile(path.join(artifacts, 'result.json'), JSON.stringify(result, null, 2));
  } finally {
    if (browser) await browser.close();
  }
}
