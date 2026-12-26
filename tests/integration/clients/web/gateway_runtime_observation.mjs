import assert from 'node:assert/strict';
import { writeFile } from 'node:fs/promises';
import { execFile } from 'node:child_process';
import { promisify } from 'node:util';
import { captureRealtimeSocket, observeRealtime } from '../../../support/workbench/realtime.mjs';
import path from 'node:path';
import { applyEdits, modify } from 'jsonc-parser';
import { chromium } from 'playwright';
import { expect } from 'playwright/test';

const fixture = JSON.parse(process.env.BACKYARD_GATEWAY_OBSERVATION_FIXTURE);
const artifacts = process.env.BACKYARD_BROWSER_ARTIFACTS;
assert(artifacts, '必须指定正式产物目录');
const result = { phase: 'initialization', pageErrors: [], unexpectedCalls: [], initialization: [], apiSamples: [], diagnosticsReads: 0 };
let browser, page;
try {
  browser = await chromium.launch({ executablePath: process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH, headless: true,
    args: ['--remote-debugging-port=' + fixture.cdpPort] });
  page = await browser.newPage({ viewport: { width: 1440, height: 1000 } });
  page.setDefaultTimeout(15000);
  await page.addInitScript(captureRealtimeSocket);
  const snapshots = [];
  observeRealtime(page, { data(request, frame, bytes) {
    if (request.path.startsWith('/api/gateway/diagnostics/history/stream?') && frame.type === 'event')
      snapshots.push({ path: request.path, bytes, gateway: frame.data.gateway_id });
  } });
  await page.context().grantPermissions(['clipboard-read', 'clipboard-write']);
  page.on('pageerror', error => result.pageErrors.push(error.message));
  page.on('request', request => {
    const pathname = new URL(request.url()).pathname;
    if (/tool-approvals|\/messages(?:$|\?)|\/chat\/completions|\/responses(?:$|\?)|\/restart-development$/.test(pathname)) result.unexpectedCalls.push(pathname);
    if (pathname === '/api/gateway/diagnostics') result.diagnosticsReads++;
  });
  const command = (id, ...args) => page.evaluate(async ({ id, args }) => {
    await globalThis.workbench.commands.executeCommand(id, ...args);
  }, { id, args });
  const api = url => page.evaluate(async url => {
    const token = (await (await fetch('/api/gateway/auth/local-credential')).json()).data.token;
    const started = performance.now();
    const response = await fetch(url, { headers: { 'X-Local-Token': token } });
    const text = await response.text();
    const elapsedMs = performance.now() - started, body = JSON.parse(text);
    if (!response.ok || !body.request_id || body.request_id !== response.headers.get('X-Request-ID')) throw new Error(text);
    return { data: body.data, elapsedMs, bytes: new TextEncoder().encode(text).length, requestId: body.request_id };
  }, url);
  const control = page.locator('.settings-editor:visible');
  const output = page.locator('.part.panel .output-view');
  const panel = page.locator('.part.panel').getByTestId('gateway-diagnostics-panel');
  const workspaceScope = page.locator('.part.panel [data-scope-command="backyard.panel.selectWorkspace"]:visible');
  const workspaceOnly = page.locator('.part.panel').getByRole('checkbox', { name: '仅查看所选工作区' });
  const close = () => command('workbench.action.closePanel');
  const openDiagnostics = async workspaceId => {
    await command('backyard.gateway.diagnostics', undefined, workspaceId);
    await expect(panel.getByRole('button', { name: '复制诊断摘要', exact: true })).toBeEnabled();
  };
  await page.goto(fixture.baseUrl, { waitUntil: 'domcontentloaded' });
  await expect(page.locator('.monaco-workbench')).toBeVisible({ timeout: 30000 });
  await page.waitForFunction(() => !!globalThis.workbench?.commands?.executeCommand);

  result.phase = 'open-log-from-diagnostics-on-startup';
  // 不先打开 Output 或 Settings：诊断可以在 Output 的常规延迟初始化之前使用。
  await command('backyard.gateway.diagnostics', undefined, fixture.workspaceId);
  const openLog = panel.getByRole('region', { name: '日志入口', exact: true })
    .getByText(/ · Workspace API$/).locator('..').getByRole('button', { name: '在输出中查看日志', exact: true });
  const discovery = '**/api/gateway/diagnostics/logs?**';
  const failDiscovery = route => new URL(route.request().url()).searchParams.has('log_id') ? route.fulfill({
    status: 503, json: { code: 'unavailable', message: '目标日志目录暂时不可用' },
  }) : route.continue();
  await page.route(discovery, failDiscovery);
  await expect(workspaceScope).toBeVisible();
  await openLog.click();
  await expect(output).toBeVisible();
  await expect(panel).toBeHidden();
  await expect(page.locator('.notifications-toasts').getByText(/无法在输出中打开日志：.*目标日志目录暂时不可用/)).toBeVisible();
  await page.unroute(discovery, failDiscovery);
  await close();

  result.phase = 'retry-log-after-discovery-failure';
  await openDiagnostics(fixture.workspaceId);
  const recovered = page.waitForResponse(response => new URL(response.url()).pathname === '/api/gateway/diagnostics/logs'
    && new URL(response.url()).searchParams.has('log_id') && response.ok());
  await openLog.click();
  await recovered;
  await expect(output).toBeVisible();
  await expect(panel).toBeHidden();
  await expect(control).toHaveCount(0);

  result.phase = 'navigation-failure-keeps-output-and-diagnostics';
  const channels = page.locator('.part.panel select[aria-label="切换输出"]').first();
  const selectedLog = channels.locator('option:checked');
  const originalChannel = '工作区后端';
  await channels.selectOption({ label: originalChannel });
  await expect(selectedLog).toHaveText(originalChannel);
  const waiting = Promise.withResolvers(), release = Promise.withResolvers();
  const sessionPage = /\/api\/v1\/sessions\?limit=100(?:&|$)/;
  await page.route(sessionPage, async route => {
    waiting.resolve();
    await release.promise;
    await route.abort('failed');
  }, { times: 1 });
  const activation = command('backyard.workspace.activate', { gatewayId: fixture.gatewayId, workspaceId: fixture.workspaceId })
    .then(() => false, () => true);
  try {
    await Promise.race([waiting.promise, activation.then(() => { throw new Error('未观察到导航会话请求'); })]);
    await expect(output).toBeVisible();
    await expect(selectedLog).toHaveText(originalChannel);
    await expect.poll(() => output.locator('.view-lines').innerText()).toMatch(/\S/);
  } finally { release.resolve(); }
  assert.equal(await activation, true, '会话读取失败未送达导航');
  await expect(selectedLog).toHaveText(originalChannel);
  await expect.poll(() => output.locator('.view-lines').innerText()).toMatch(/\S/);
  await openDiagnostics(fixture.workspaceId);
  await expect(workspaceOnly).toBeChecked();
  result.navigationFailureKeptManagement = true;
  await close();

  result.phase = 'initialization';
  for (const url of ['/api/gateway/health', '/api/gateway/workspaces', '/api/v1/workspace']) result.initialization.push(await api(url));
  assert.equal(result.initialization[0].data.gateway_id, fixture.gatewayId);
  assert.equal(result.initialization[2].data.workspace_id, fixture.workspaceId);
  await expect(page.getByTestId(`workspace-node-${JSON.stringify([fixture.gatewayId, fixture.workspaceId])}`)).toBeVisible();

  result.phase = 'shell-gateway-commands';
  const quick = page.locator('.quick-input-widget:visible');
  await page.getByRole('button', { name: '连接：本地', exact: true }).click();
  await quick.getByRole('option', { name: /工作区后端/ }).click();
  await expect(page.locator('.part.panel').getByTestId('backyard.gatewayServices.runtime')).toBeVisible();
  await expect(control).toHaveCount(0);
  await close();
  await page.keyboard.press('F1');
  const paletteInput = quick.locator('input').first();
  await expect(paletteInput).toBeFocused();
  await paletteInput.pressSequentially('重启本地开发环境');
  await quick.getByRole('option', { name: '重启本地开发环境', exact: true }).click();
  const confirmRestart = page.getByRole('dialog').filter({ hasText: '重启本机开发服务' });
  await expect(confirmRestart).toContainText('工作区运行时');
  await confirmRestart.getByRole('button', { name: '取消', exact: true }).click();
  await expect(confirmRestart).toBeHidden();

  result.phase = 'save-existing-gateway-settings';
  const sourceKey = 'gateway_mutable_override';
  const sourceUrl = '/api/gateway/config/sources/' + sourceKey;
  const target = { gateway_id: fixture.gatewayId, name: 'Gateway', connection_kind: 'local' };
  const settings = command('backyard.settings.openTarget', target, {});
  await expect(quick).toBeVisible();
  await quick.locator('.monaco-list-row').filter({ hasText: sourceKey }).click();
  await settings;
  const categories = page.locator('.editor-group-container.active .settings-toc-container');
  await categories.getByText('日志与遥测', { exact: true }).click();
  const editor = page.locator('.editor-group-container.active .settings-editor');
  for (const name of ['工作区后端', '日志与诊断', '重启本地开发环境', '在输出中查看日志']) {
    await expect(editor.getByRole('button', { name, exact: true })).toHaveCount(0);
  }
  for (const title of ['产品日志与保留', 'Gateway 遥测', 'Gateway 运行统计']) {
    await categories.getByText(title, { exact: true }).click();
    await expect(editor.locator('.settings-group-title-label').filter({ hasText: title })).toBeVisible();
  }
  const source = (await api(sourceUrl)).data;
  let jsonc = source.jsonc;
  for (const field of ['telemetry', 'statistics']) jsonc = applyEdits(jsonc, modify(jsonc, ['settings', 'gateway', field, 'runtime', 'enabled'], true,
    { formattingOptions: { insertSpaces: true, tabSize: 2 } }));
  await command('backyard.settings.openSource', { location: { version: 2, gateway_id: fixture.gatewayId, source_key: sourceKey, name: 'Gateway' } });
  const lines = page.locator('.editor-group-container.active .editor-instance:visible .monaco-editor .view-lines').last();
  await lines.click(); await page.keyboard.press('Control+A');
  await page.evaluate(text => navigator.clipboard.writeText(text), jsonc); await page.keyboard.press('Control+V');
  const received = page.waitForResponse(response => response.request().method() === 'PUT' && new URL(response.url()).pathname === sourceUrl);
  const saved = command('workbench.action.files.save');
  const response = await received, body = await response.json();
  assert.equal(response.status(), 200, JSON.stringify(body));
  assert.equal(body.request_id, response.headers()['x-request-id']);
  assert(body.data.edit.source_saved);
  assert.equal(body.data.gateway_id, fixture.gatewayId);
  await saved;
  result.appliedSettings = ['telemetry', 'statistics'].every(field => body.data.effective[field].runtime.enabled);
  assert(result.appliedSettings);

  result.phase = 'actual-runtime-and-safe-copy';
  const opened = performance.now();
  await command('backyard.gateway.diagnostics', target);
  await expect(panel.getByRole('button', { name: '复制诊断摘要', exact: true })).toBeEnabled();
  await expect(workspaceOnly).not.toBeChecked();
  await expect(workspaceScope).toHaveCount(0);
  const observation = panel.getByRole('region', { name: '遥测与运行统计' });
  await panel.getByRole('button', { name: '遥测与运行统计' }).click();
  await expect(observation).toContainText('遥测：已启用');
  await expect(observation).toContainText('运行统计：已启用');
  await expect(observation).toContainText('HTTP 请求：');
  result.firstAvailableMs = performance.now() - opened;
  assert(result.firstAvailableMs <= 3000, `诊断详情首次可用 ${result.firstAvailableMs}ms`);
  await panel.getByRole('button', { name: '复制诊断摘要', exact: true }).click();
  const copied = await page.evaluate(() => navigator.clipboard.readText());
  const summary = JSON.parse(copied);
  assert.equal(summary.gateway_id, fixture.gatewayId);
  assert(summary.processes.some(process => process.service === 'gateway' && process.state.runtime_instance_id));
  const forbidden = new Set(['tail', 'error', 'jsonc', 'api_key', 'token', 'samples', 'payload']);
  const inspect = value => {
    if (!value || typeof value !== 'object') return;
    for (const [key, child] of Object.entries(value)) { assert(!forbidden.has(key), `诊断复制包含正文/秘密字段 ${key}`); inspect(child); }
  };
  inspect(summary);
  assert(!('control_directory' in summary) && !('log_directory' in summary));
  result.summarySafe = true;
  result.summary = summary;
  result.phase = 'runtime-history';
  const history = panel.getByRole('region', { name: '运行历史', exact: true });
  const historyButton = panel.getByRole('button', { name: '运行历史', exact: true });
  await historyButton.focus();
  await historyButton.press('Enter');
  await expect(history).toContainText('采样峰值', { timeout: 15000 });
  const started = performance.now();
  await history.getByLabel('时间范围').selectOption('720');
  await expect(history).toContainText('采样峰值');
  await expect(history.getByRole('button', { name: '查询' })).toBeEnabled();
  result.historyFirstAvailableMs = performance.now() - started;
  assert(result.historyFirstAvailableMs <= 3000);
  const other = await browser.newPage();
  await other.goto(fixture.baseUrl, { waitUntil: 'domcontentloaded' });
  await other.waitForFunction(() => !!globalThis.workbench?.commands?.executeCommand);
  await other.evaluate(() => globalThis.workbench.commands.executeCommand('backyard.gateway.diagnostics'));
  await other.getByRole('button', { name: '运行历史', exact: true }).click();
  const otherHistory = other.getByRole('region', { name: '运行历史', exact: true });
  await otherHistory.getByLabel('时间范围').selectOption('720');
  await expect(otherHistory).toContainText('采样峰值');
  const beforeDisconnect = snapshots.length;
  const readsBeforeHistory = result.diagnosticsReads;
  await page.evaluate(() => window.observedRealtimeSocket.close());
  await expect.poll(() => snapshots.length, { timeout: 15000 }).toBeGreaterThan(beforeDisconnect);
  await expect(history).toContainText('采样峰值');
  await expect(otherHistory).toContainText('采样峰值');
  await other.context().close();
  await history.getByRole('button', { name: 'HTTP', exact: true }).click();
  await expect(history).toContainText('全部请求');
  await expect(history).toContainText('P95');
  await history.getByRole('button', { name: '异常记录' }).click();
  await expect(history).toContainText('此范围没有已确认的异常记录');
  assert.equal(result.diagnosticsReads, readsBeforeHistory);
  assert(snapshots.every(frame => frame.gateway === fixture.gatewayId && frame.bytes <= 524288));
  result.historySnapshots = snapshots;
  await history.getByRole('button', { name: '资源', exact: true }).click();
  await expect(history).toContainText('采样峰值');
  for (const [theme, scheme] of [['Light Modern', 'vs'], ['Dark Modern', 'vs-dark']]) {
    const selecting = command('workbench.action.selectTheme');
    await quick.locator('input').first().fill(theme);
    await quick.locator('.monaco-list-row').filter({ hasText: theme }).first().click();
    await selecting;
    await expect(page.locator('.monaco-workbench').first()).toHaveClass(new RegExp('(?:^| )' + scheme + '(?: |$)'));
    const { stdout, stderr } = await promisify(execFile)('bun', ['run', 'check:theme-contrast', '--', page.url(),
      '--cdp', 'http://127.0.0.1:' + fixture.cdpPort, '--selector', '.part.panel .backyard-react-surface >> .gateway-diagnostic-history'],
    { timeout: 30000 });
    await writeFile(path.join(artifacts, 'history-' + scheme + '.log'), stdout + stderr);
    await page.setViewportSize({ width: 560, height: 800 });
    await expect(history).toBeVisible();
    assert(await history.evaluate(el => el.scrollWidth <= el.clientWidth + 1));
    await page.screenshot({ path: path.join(artifacts, 'history-' + scheme + '.png') });
    await page.setViewportSize({ width: 1440, height: 1000 });
  }
  const storage = panel.getByRole('region', { name: '存储位置与保留' });
  await panel.getByRole('button', { name: '存储位置与保留' }).click();
  await expect(storage).toContainText(fixture.gatewayControl);
  await expect(storage).toContainText(fixture.gatewayLogs);
  await expect(storage).toContainText('目标机器');
  result.phase = 'warm-diagnostics-and-release';
  // 本切片只改变已有诊断详情展示，选该唯一详情 API；不重复采样其它列表。
  for (let index = 0; index < 21; index++) {
    const sample = await api('/api/gateway/diagnostics');
    assert.equal(sample.data.gateway_id, fixture.gatewayId);
    assert.equal(sample.data.control_directory, fixture.gatewayControl);
    assert.equal(sample.data.log_directory, fixture.gatewayLogs);
    assert(sample.data.observation.telemetry.enabled && sample.data.observation.statistics.enabled);
    const { data: _body, ...measurement } = sample;
    result.apiSamples.push(measurement);
  }
  const warm = result.apiSamples.slice(1).map(sample => sample.elapsedMs).sort((a, b) => a - b);
  result.warm = { p50: warm[9], p95: warm[18], max: warm[19] };
  assert(result.warm.p95 <= 500 && result.warm.max <= 1500);
  await page.screenshot({ path: path.join(artifacts, 'gateway-runtime-observation.png') });
  await close(); await expect(panel).toBeHidden();
  const reads = result.diagnosticsReads;
  await page.waitForTimeout(600);
  assert.equal(result.diagnosticsReads, reads, '关闭后不得继续读诊断');
  result.phase = 'original-owner-storage-and-retention';
  await command('backyard.workspace.details', { gatewayId: fixture.gatewayId, workspaceId: fixture.workspaceId });
  const details = page.getByRole('dialog', { name: '工作区详情', exact: true });
  await expect(details).toContainText(fixture.workspaceData);
  assert.equal(result.initialization[2].data.data_directory, fixture.workspaceData);
  await details.getByRole('button', { name: '关闭工作区详情', exact: true }).first().click();
  await openDiagnostics(fixture.workspaceId);
  await expect(workspaceOnly).toBeChecked();
  await expect(workspaceScope).toBeVisible();
  await workspaceOnly.uncheck();
  await expect(workspaceScope).toHaveCount(0);
  await workspaceOnly.check();
  await expect(workspaceScope).toBeVisible();
  await panel.getByRole('button', { name: '复制诊断摘要', exact: true }).click();
  assert.equal(JSON.parse(await page.evaluate(() => navigator.clipboard.readText())).selected_workspace_id, fixture.workspaceId);
  await panel.getByRole('button', { name: '存储位置与保留' }).click();
  await panel.getByRole('button', { name: '打开 Gateway 日志保留设置', exact: true }).click();
  await expect(control.locator('.settings-management-view')).toBeHidden();
  const header = page.locator('.settings-context-label:visible');
  await expect(header).toContainText(fixture.gatewayId);
  await expect(page.locator('.settings-category-context:visible .settings-scope-button')).toHaveText('Gateway 设置');
  const sources = (await api('/api/gateway/config/sources')).data;
  // 保留设置按 Gateway 范围进入优先级最高的正式来源，不绑定本测试刚写过的那一层。
  const selectedSource = sources.sources.filter(item => item.source_key && ['source', 'user', 'user_local'].includes(item.layer))
    .sort((a, b) => b.precedence - a.precedence)[0];
  assert(selectedSource?.uri && sources.schema_uri);
  await header.getByLabel('来源、保存与生效状态', { exact: true }).click();
  await header.getByRole('button', { name: '查看配置来源位置', exact: true }).click();
  await expect(quick).toContainText(selectedSource.uri);
  await expect(quick).toContainText(sources.schema_uri);
  await page.keyboard.press('Escape');
  result.storageLocations = { workspace: fixture.workspaceData, control: fixture.gatewayControl, logs: fixture.gatewayLogs,
    source: selectedSource.uri, schema: sources.schema_uri };
  result.retentionOwner = fixture.gatewayId;
  result.retentionFromWorkspace = true;
  result.phase = 'product-about';
  const menubar = page.locator('.part.titlebar').getByRole('menubar');
  const help = menubar.getByRole('menuitem', { name: '帮助', exact: true });
  if (!await help.isVisible()) await menubar.getByRole('menuitem', { name: '更多', exact: true }).click();
  await help.click({ delay: 150 });
  // 原生菜单延迟挂载 mouseup，避免打开子菜单的点击误触发动作。
  await page.getByRole('menuitem', { name: `关于 ${fixture.product.nameLong}`, exact: true }).click({ delay: 150 });
  const modal = page.getByRole('dialog').filter({ hasText: fixture.product.nameLong });
  await expect(modal).toContainText(`版本：${fixture.product.version}`);
  await expect(modal).toContainText(fixture.product.commit);
  await expect(modal).toContainText(fixture.product.date);
  await expect(modal).toContainText('客户端：Web 端');
  await modal.getByRole('button', { name: /^复制/ }).click();
  await expect(modal).toBeHidden();
  const aboutText = [
    fixture.product.nameLong, `版本：${fixture.product.version}`, `提交：${fixture.product.commit}`,
    `提交时间：${fixture.product.date}`, '客户端：Web 端', 'User Agent: ' + await page.evaluate(() => navigator.userAgent),
  ].join('\n');
  await expect.poll(() => page.evaluate(() => navigator.clipboard.readText())).toBe(aboutText);
  result.product = fixture.product;
  result.phase = 'gateway-diagnostics-without-workspace-directory';
  await close();
  await page.route(url => url.pathname === '/api/gateway/workspaces', route => route.fulfill({
    status: 503, json: { code: 'unavailable', message: '工作区目录暂时不可用' },
  }));
  await page.reload({ waitUntil: 'domcontentloaded' });
  await page.waitForFunction(() => !!globalThis.workbench?.commands?.executeCommand);
  await openDiagnostics();
  await expect(workspaceOnly).not.toBeChecked();
  await workspaceOnly.check();
  const diagnosticsView = page.getByTestId('backyard.gatewayServices.diagnostics');
  await expect(diagnosticsView.getByRole('alert')).toContainText('工作区目录暂时不可用');
  await close();
  await command('backyard.gateway.diagnostics');
  await expect(workspaceOnly).toBeChecked();
  await workspaceOnly.uncheck();
  await expect(panel.getByRole('button', { name: '复制诊断摘要', exact: true })).toBeEnabled();
  const globalLog = (await api('/api/gateway/diagnostics?include_tail=false')).data.logs
    .find(log => log.log_id === 'gateway:launcher' && log.source === 'gateway' && log.status === 'available');
  assert(globalLog, 'Gateway 必须有一条可打开的原始日志');
  const openGlobalLog = panel.getByText(globalLog.label, { exact: true }).locator('..')
    .getByRole('button', { name: '在输出中查看日志', exact: true });
  await openGlobalLog.click();
  await expect(output).toBeVisible();
  await expect(output.locator('.view-lines')).toContainText('scope-probe: gateway launcher log');
  result.gatewayDiagnosticsWithoutWorkspaceDirectory = true;
  assert.deepEqual(result.pageErrors, []); assert.deepEqual(result.unexpectedCalls, []);
  result.phase = 'completed';
} catch (error) {
  result.error = String(error.stack ?? error); process.exitCode = 1;
  if (page) try { await page.screenshot({ path: path.join(artifacts, 'failure.png') }); }
  catch (captureError) { result.captureError = String(captureError); }
} finally {
  try { await browser?.close(); } catch (error) { result.closeError = String(error); process.exitCode = 1; }
  await writeFile(path.join(artifacts, 'result.json'), JSON.stringify(result, null, 2));
}
