import assert from 'node:assert/strict';
import { parse as parseJsonc } from 'jsonc-parser';
import { readFile, writeFile } from 'node:fs/promises';
import { join } from 'node:path';
import { chromium } from 'playwright';
import { expect } from 'playwright/test';
import { pasteEditorText } from '../../../support/workbench/file-preview.mjs';
import { observeRealtime } from '../../../support/workbench/realtime.mjs';
import { newOperationId } from '../../../support/operation_ids.mjs';

const input = JSON.parse(process.env.BACKYARD_COMMAND_UI_INPUT);
const commandEventsPath = '/api/gateway/service-plugins/commands/events';
const receipt = { phase: 'initialization', pageErrors: [], requests: [], commandSubscriptions: [], exitedPids: [], uninstalledVersions: [] };
const warmSampleCount = 20;
const extraExecutions = warmSampleCount - 1;
let browser, page;
try {
  browser = await chromium.launch({ executablePath: process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH, headless: true });
  const openWindow = async () => {
    page = await browser.newPage({ viewport: { width: 1500, height: 1000 }, userAgent: input.userAgent });
    page.setDefaultTimeout(15_000);
    const session = await page.context().newCDPSession(page);
    await session.send('Network.setUserAgentOverride', { userAgent: input.userAgent, platform: 'Win32' });
    await page.context().grantPermissions(['clipboard-read', 'clipboard-write']);
    page.on('pageerror', error => receipt.pageErrors.push(error.message));
    page.on('request', request => {
      if (request.url().includes('/service-plugins/')) receipt.requests.push({ url: request.url(), method: request.method(), body: request.postData() });
    });
    observeRealtime(page, { subscribe(request) {
      if (new URL(request.url).pathname === commandEventsPath) {
        receipt.commandSubscriptions.push(JSON.parse(request.body));
      }
    } });
    await page.goto(input.baseUrl, { waitUntil: 'domcontentloaded' });
    await page.locator('.monaco-workbench').waitFor({ state: 'visible' });
  };
  await openWindow();
  receipt.clientPlatform = 'Windows 浏览器 User-Agent 模拟；Gateway 仍运行在 Linux';
  receipt.userAgent = await page.evaluate(() => navigator.userAgent);
  assert.match(receipt.userAgent, /Windows NT/);
  assert.equal(await page.evaluate(() => navigator.platform), 'Win32');
  const command = (id, ...args) => page.evaluate(({ id, args }) => globalThis.workbench.commands.executeCommand(id, ...args), { id, args });
  const api = (path, options = {}) => page.evaluate(async ({ path, options }) => {
    const auth = await (await fetch('/api/gateway/auth/local-credential')).json();
    const response = await fetch(path, { ...options, headers: { 'Content-Type': 'application/json', 'X-Local-Token': auth.data.token },
      body: options.body && JSON.stringify(options.body) });
    const body = await response.json();
    if (!response.ok || body.code !== 0 || body.request_id !== response.headers.get('X-Request-ID')) throw new Error(`${path}: ${response.status} ${JSON.stringify(body)}`);
    return body.data;
  }, { path, options });
  receipt.initialization = [];
  for (const path of ['/api/gateway/health', '/api/gateway/workspaces', '/api/v1/workspace']) receipt.initialization.push(await api(path));
  const gatewayId = receipt.initialization[0].gateway_id;
  const install = async version => {
    const installing = command('backyard.plugins.installPackage');
    const installPicker = page.locator('.quick-input-widget').filter({ visible: true });
    await expect(installPicker).toBeVisible();
    await installPicker.getByRole('option').filter({ hasText: 'ZIP 文件' }).click();
    await expect(installPicker.locator('input')).toBeVisible();
    await installPicker.locator('input').fill(input.packagePaths[version]);
    await page.keyboard.press('Enter');
    await installing;
  };
  receipt.phase = 'install-package';
  await install('1.0.0');
  const installed = await api('/api/gateway/service-plugins/inventory', { method: 'POST', body: { gateway_id: gatewayId } });
  assert(installed.packages.some(pkg => pkg.manifest.package_id === 'proof.command-ui'));
  let revision = 0;
  const bind = async (enabled, version = '1.0.0') => {
    const path = '/api/gateway/config/sources/gateway_mutable_override', document = await api(path);
    const config = parseJsonc(document.jsonc);
    config.settings.gateway.plugins = { ...config.settings.gateway.plugins, runtime: { entries: enabled === null ? [] : [{ package_id: 'proof.command-ui', plugin_id: 'commands', package_version: version, enabled }] },
      configuration: { values: { 'proof.command-ui': { commands: { output: input.output } } } } };
    const saved = await api(path, { method: 'PUT', body: { gateway_id: gatewayId, source_key: 'gateway_mutable_override', jsonc: JSON.stringify(config),
      base_file_digest: document.file_digest, base_layer_revision: document.layer_revision, base_layer_digest: document.layer_digest,
      expected_active_revision: document.active_revision, expected_active_digest: document.active_digest, idempotency_key: `command-ui-${++revision}` } });
    assert.equal(saved.edit.state, 'active', JSON.stringify(saved.edit));
    return saved;
  };
  const runtime = async () => (await api('/api/gateway/service-plugins/status', {
    method: 'POST', body: { gateway_id: gatewayId },
  })).plugins.find(item => item.binding.package_id === 'proof.command-ui');
  const publications = async () => (await api('/api/gateway/service-plugins/commands/publications', {
    method: 'POST', body: { gateway_id: gatewayId },
  })).publications;
  const enabledAt = performance.now();
  await bind(true);
  receipt.phase = 'palette';
  let palette = page.locator('.quick-input-widget').filter({ visible: true });
  const openPalette = async (title = '命令验收：执行') => {
    // 每次观察都重新打开；启动未就绪时捕获的空 owner 不应被同一次浮层转接改写。
    if (await palette.isVisible()) await page.keyboard.press('Escape');
    await command('workbench.action.showCommands');
    await palette.locator('input').fill('>' + title);
  };
  await expect.poll(async () => {
    await openPalette();
    return palette.getByRole('option').filter({ hasText: '命令验收：执行' }).count();
  }).toBe(1);
  receipt.enabledToPaletteMs = performance.now() - enabledAt;
  // 命令面板只交冻结来源，不合成业务参数；空对象由声明允许。
  await palette.getByRole('option').filter({ hasText: '命令验收：执行' }).click();
  const countExecutions = async () => { try { return (await readFile(input.output, 'utf8')).trim().split('\n').length; } catch (error) { if (error.code === 'ENOENT') return 0; throw error; } };
  await expect.poll(countExecutions).toBe(1);
  receipt.enabledToFirstResultMs = performance.now() - enabledAt;
  const id = 'backyard.plugin:proof.command-ui/commands/execute';
  receipt.warmCommands = [];
  const beforeWarm = receipt.requests.length;
  for (let index = 0; index < warmSampleCount; index++) {
    const response = page.waitForResponse(response => new URL(response.url()).pathname.endsWith('/commands/call'));
    const started = performance.now();
    const result = await command(id, { value: `programmatic-${index}` });
    const completed = await response;
    const bytes = (await completed.body()).length;
    const milliseconds = performance.now() - started;
    assert.equal(result.value, `programmatic-${index}`); assert.equal(result.version, '1.0.0');
    assert.equal(completed.status(), 200);
    const requestId = completed.headers()['x-request-id'], call = completed.request().postDataJSON();
    assert(requestId);
    receipt.warmCommands.push({ requestId, callId: call.call_id, milliseconds, bytes });
    receipt.result = result;
  }
  assert.equal(receipt.requests.length - beforeWarm, warmSampleCount);
  assert(receipt.requests.slice(beforeWarm).every(request => new URL(request.url).pathname.endsWith('/commands/call')),
    '连续暖调用只能发送原业务请求，不逐调用发现、状态探活或库存审计');
  const result = receipt.result;
  const original = await runtime();
  assert.equal(original.instance.process_id, result.pid);
  await expect.poll(countExecutions).toBe(2 + extraExecutions);
  const sampledReads = await page.evaluate(async ({ gatewayId, count }) => {
    const auth = await (await fetch('/api/gateway/auth/local-credential')).json();
    const first = {}, samples = [];
    for (const [operation, path, options] of [
      ['status', '/api/gateway/service-plugins/status', { method: 'POST', body: JSON.stringify({ gateway_id: gatewayId }) }],
      ['settings', '/api/gateway/config/sources/gateway_mutable_override', {}],
    ]) {
      // 鉴权准备和首次读取不计入暖样本；每次都消费完整真实响应。
      for (let index = -1; index < count; index++) {
        const started = performance.now();
        const response = await fetch(path, { ...options,
          headers: { 'Content-Type': 'application/json', 'X-Local-Token': auth.data.token } });
        const text = await response.text(), body = JSON.parse(text);
        if (!response.ok || body.code !== 0 || body.request_id !== response.headers.get('X-Request-ID')) {
          throw new Error(`暖读取失败: ${path}: ${response.status} ${text}`);
        }
        const sample = { operation, requestId: body.request_id, milliseconds: performance.now() - started,
          bytes: new TextEncoder().encode(text).length };
        if (index < 0) first[operation] = sample;
        else samples.push(sample);
      }
    }
    return { first, samples };
  }, { gatewayId, count: warmSampleCount });
  receipt.firstReads = sampledReads.first;
  receipt.warmReads = sampledReads.samples;
  receipt.workload = { installedPackages: installed.packages.length, activeBindings: 1, commandSamples: warmSampleCount,
    readSamplesPerOperation: warmSampleCount, logging: 'debug', enabledToFirstResultMs: receipt.enabledToFirstResultMs };
  receipt.phase = 'keybinding';
  const roots = await api('/api/v1/workspace/files/roots');
  await command('workbench.action.quickOpen', roots.workspace_uri + '/command-ui.txt');
  const filePick = page.locator('.quick-input-widget').filter({ visible: true });
  await filePick.getByText('打开链接', { exact: true }).click();
  const editor = page.locator('.editor-instance .monaco-editor').filter({ visible: true }).first();
  await expect(editor).toBeVisible(); await editor.click();
  await page.keyboard.press('Control+Alt+Shift+W');
  await expect.poll(countExecutions).toBe(3 + extraExecutions);
  receipt.phase = 'menu';
  await editor.click({ button: 'right' });
  const menu = page.getByRole('menuitem').filter({ hasText: '命令验收：执行' });
  await expect(menu).toBeVisible();
  await menu.press('Enter');
  await page.keyboard.press('Control+Alt+Shift+W');
  await expect.poll(countExecutions).toBe(4 + extraExecutions);
  assert.equal(receipt.commandSubscriptions.length, 1);

  receipt.phase = 'update-installed-only';
  await install('2.0.0');
  assert.equal((await runtime()).instance.instance_id, original.instance.instance_id);
  assert.equal((await publications())[0].binding.package_version, '1.0.0');
  await openPalette();
  await expect(palette.getByRole('option').filter({ hasText: '命令验收：执行' })).toHaveCount(1);
  await page.keyboard.press('Escape');
  receipt.installedVersionKeptBinding = true;

  receipt.phase = 'window-reopen';
  const originalWindow = page;
  await openWindow();
  palette = page.locator('.quick-input-widget').filter({ visible: true });
  await api('/api/v1/workspace');
  assert.equal((await runtime()).instance.instance_id, original.instance.instance_id);
  await expect.poll(async () => {
    await openPalette();
    return palette.getByRole('option').filter({ hasText: '命令验收：执行' }).count();
  }).toBe(1);
  await originalWindow.close();
  assert.equal((await runtime()).instance.instance_id, original.instance.instance_id);
  await palette.getByRole('option').filter({ hasText: '命令验收：执行' }).click();
  await expect.poll(countExecutions).toBe(5 + extraExecutions);
  receipt.windowReopenedSameInstance = true;

  receipt.phase = 'switch-bound-version';
  await bind(true, '2.0.0');
  const updated = await runtime();
  assert.equal(updated.state, 'ready');
  assert.equal(updated.binding.package_version, '2.0.0');
  assert.notEqual(updated.instance.instance_id, original.instance.instance_id);
  receipt.exitedPids.push(original.instance.process_id);
  await expect.poll(async () => {
    await openPalette('命令验收：新版执行');
    return palette.getByRole('option').filter({ hasText: '命令验收：新版执行' }).count();
  }).toBe(1);
  await palette.getByRole('option').filter({ hasText: '命令验收：新版执行' }).click();
  await expect.poll(countExecutions).toBe(6 + extraExecutions);
  await openPalette();
  await expect(palette.getByRole('option').filter({ hasText: '命令验收：执行' })).toHaveCount(0);
  await page.keyboard.press('Escape');
  await command('workbench.action.quickOpen', roots.workspace_uri + '/command-ui.txt');
  await palette.getByText('打开链接', { exact: true }).click();
  const updatedEditor = page.locator('.editor-instance .monaco-editor').filter({ visible: true }).first();
  await expect(updatedEditor).toBeVisible(); await updatedEditor.click();
  await page.keyboard.press('Control+Alt+Shift+W');
  const current = await command(id, { value: 'after-old-key' });
  assert.equal(current.version, '2.0.0');
  assert.equal(current.pid, updated.instance.process_id);
  // 后续命令响应是旧键盘事件的顺序屏障；旧键位不得留下额外一次调用。
  assert.equal(await countExecutions(), 7 + extraExecutions);
  await updatedEditor.click();
  await page.keyboard.press('Control+Alt+Shift+E');
  await expect.poll(countExecutions).toBe(8 + extraExecutions);

  receipt.phase = 'user-keybinding-override';
  await command('workbench.action.openGlobalKeybindingsFile');
  const keybindingsEditor = page.locator('.editor-group-container.active .monaco-editor').filter({ visible: true }).last();
  const userKeybindings = [
    { key: 'ctrl+alt+shift+e', command: 'workbench.action.quickOpen' },
    { key: 'ctrl+alt+shift+u', command: id },
  ];
  await pasteEditorText(page, keybindingsEditor, JSON.stringify(userKeybindings, null, 2));
  await command('workbench.action.files.save');
  receipt.userKeybindings = userKeybindings;
  await command('workbench.action.quickOpen', roots.workspace_uri + '/command-ui.txt');
  const reopenedFile = page.locator('.quick-input-widget').filter({ visible: true });
  await reopenedFile.getByText('打开链接', { exact: true }).click();
  await expect(updatedEditor).toBeVisible();
  // 保存完成后原生键位服务还需异步重读。用命令面板确认映射生效，等待期间不触发插件。
  await expect.poll(async () => {
    await openPalette('命令验收：新版执行');
    return palette.getByRole('option').filter({ hasText: '命令验收：新版执行' })
      .locator('.monaco-keybinding-key').allTextContents();
  }).toContain('U');
  await page.keyboard.press('Escape');
  await updatedEditor.click();
  await page.keyboard.press('Control+Alt+Shift+E');
  const quickInput = page.locator('.quick-input-widget').filter({ visible: true });
  await expect(quickInput).toBeVisible();
  assert.equal(await countExecutions(), 8 + extraExecutions, '用户快捷键应覆盖插件提供的 Windows 默认键位');
  await page.keyboard.press('Escape');
  await page.keyboard.press('Control+Alt+Shift+U');
  await expect.poll(countExecutions).toBe(9 + extraExecutions);
  receipt.userOverrideTookPrecedence = true;

  receipt.phase = 'disabled';
  await openPalette('命令验收：新版执行');
  await expect(palette.getByRole('option').filter({ hasText: '命令验收：新版执行' })).toHaveCount(1);
  await bind(false, '2.0.0');
  await expect.poll(async () => (await publications()).length).toBe(0);
  // 已打开的 pick 仍带原资格；接受也不能启动、改投或增加一次执行。
  await page.keyboard.press('Enter');
  await expect(palette).not.toBeVisible();
  assert.equal(await countExecutions(), 9 + extraExecutions);
  await expect.poll(async () => {
    await openPalette('命令验收：新版执行');
    return palette.getByRole('option').filter({ hasText: '命令验收：新版执行' }).count();
  }).toBe(0);
  await page.keyboard.press('Escape');
  await assert.rejects(command(id, {}));
  assert.equal((await runtime()).state, 'stopped');
  receipt.exitedPids.push(updated.instance.process_id);
  receipt.phase = 'unbind-uninstall';
  const blockedInstallation = (await api('/api/gateway/service-plugins/inventory', { method: 'POST', body: { gateway_id: gatewayId } }))
    .packages.find(pkg => pkg.manifest.package_id === 'proof.command-ui' && pkg.manifest.version === '2.0.0');
  assert(blockedInstallation, '缺少仍受绑定引用的待卸载制品');
  await assert.rejects(api('/api/gateway/service-plugins/uninstall', { method: 'POST', body: {
    gateway_id: gatewayId, package_id: 'proof.command-ui', package_version: '2.0.0',
    installation_id: blockedInstallation.installation_id, operation_id: newOperationId(),
  } }), /409/);
  await bind(null);
  for (const version of ['1.0.0', '2.0.0']) {
    const installation = (await api('/api/gateway/service-plugins/inventory', { method: 'POST', body: { gateway_id: gatewayId } }))
      .packages.find(pkg => pkg.manifest.package_id === 'proof.command-ui' && pkg.manifest.version === version);
    assert(installation, `缺少待卸载制品 ${version}`);
    const removed = await api('/api/gateway/service-plugins/uninstall', { method: 'POST', body: {
      gateway_id: gatewayId, package_id: 'proof.command-ui', package_version: version,
      installation_id: installation.installation_id, operation_id: newOperationId(),
    } });
    assert.equal(removed.uninstalled, true);
    assert.equal(removed.package_version, version);
    receipt.uninstalledVersions.push(version);
  }
  const source = await api('/api/gateway/config/sources/gateway_mutable_override');
  assert.equal(parseJsonc(source.jsonc).settings.gateway.plugins.configuration.values['proof.command-ui'].commands.output, input.output);
  assert.equal((await publications()).length, 0);
  // 每个窗口用一个工作区完整快照投影 Gateway 和 workspace 命令；普通命令没有额外发现。
  const activeWorkspaceTarget = { gateway_id: gatewayId, workspace_id: receipt.initialization[2].workspace_id };
  assert(activeWorkspaceTarget.workspace_id);
  assert.deepEqual(receipt.commandSubscriptions, [activeWorkspaceTarget, activeWorkspaceTarget]);
  assert.equal(receipt.requests.filter(request => new URL(request.url).pathname === commandEventsPath).length, 0);
  assert.equal(receipt.requests.filter(request => request.url.endsWith('/commands/registrations')).length, 0);
  assert.equal(receipt.requests.filter(request => request.url.endsWith('/commands/call')).length, 9 + extraExecutions);
  receipt.phase = 'complete';
} catch (error) {
  receipt.error = String(error.stack ?? error); process.exitCode = 1;
} finally {
  const failures = [];
  if (page && receipt.phase !== 'complete') try { await page.screenshot({ path: join(input.artifacts, 'command-ui-failure.png') }); } catch (error) { failures.push(error); }
  try { await writeFile(join(input.artifacts, 'command-ui.json'), JSON.stringify(receipt, null, 2)); } catch (error) { failures.push(error); }
  try { await browser?.close(); } catch (error) { failures.push(error); }
  if (receipt.error) console.error(receipt.error);
  if (failures.length) throw new AggregateError(failures, '命令验收诊断或关闭失败');
}
