import { waitForPluginWorkbench, pluginDetailAction,
  confirmPackageUninstall, openInstalledPlugin, pluginPackageAction, pluginPackageGroup, pluginScopeAction, pluginScopeSelector,
  pluginTargetSelector, selectPluginScope, selectPluginSource, selectPluginTarget,
} from '../../../../support/workbench/service_plugin_controls.mjs';
import assert from 'node:assert/strict';
import { writeFile } from 'node:fs/promises';
import { chromium } from 'playwright';
import { expect } from 'playwright/test';
import { parse as parseJsonc } from 'jsonc-parser';

const input = JSON.parse(process.env.BACKYARD_TARGET_PLUGIN_UI_FIXTURE);
const result = {
  phase: 'initialization', pageErrors: [], externalRequests: [], inventoryA: [], inventoryB: [],
  detailOwners: [], runtimeStages: [], businessCall: null,
};
let browser;
let page;
let releaseDelayedWrite;
let delayedWriteResponse;
let delayedWriteCommitted;
let holdNextBWrite = false;
let holdNextBInventory = false;
let holdNextBInstall = false;
let releaseInventory, inventorySeen, releaseInstall, installSeen;
const inventoryReleased = new Promise(resolve => { releaseInventory = resolve; });
const inventoryRead = new Promise(resolve => { inventorySeen = resolve; });
const installReleased = new Promise(resolve => { releaseInstall = resolve; });
const installAccepted = new Promise(resolve => { installSeen = resolve; });

const delayedWriteReleased = new Promise(resolve => { releaseDelayedWrite = resolve; });
const delayedWriteSeen = new Promise(resolve => { delayedWriteCommitted = resolve; });

try {
  browser = await chromium.launch({ executablePath: process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH, headless: true });
  page = await browser.newPage({ viewport: { width: 1500, height: 950 } });
  page.setDefaultTimeout(15_000);
  page.on('pageerror', error => result.pageErrors.push(error.message));
  page.on('request', request => {
    const url = new URL(request.url());
    if (['http:', 'https:'].includes(url.protocol) && url.origin !== new URL(input.baseUrl).origin) {
      result.externalRequests.push(request.url());
    }
  });
  await page.route(/\/api\/gateway\/config\/sources\/gateway_mutable_override(?:\?.*)?$/, async route => {
    const request = route.request();
    if (!holdNextBWrite || request.method() !== 'PUT') return route.continue();
    const body = JSON.parse(request.postData() ?? '{}');
    const headers = await request.allHeaders();
    if (body.gateway_id !== input.gatewayB || headers['x-backyard-target-gateway-id'] !== input.gatewayB) {
      return route.continue();
    }
    holdNextBWrite = false;
    // route.fetch 让真实 Gateway 先完成配置 CAS；只延迟 Workbench 收到的原始响应。
    const response = await route.fetch();
    delayedWriteResponse = { status: response.status(), body, headers };
    delayedWriteCommitted();
    await delayedWriteReleased;
    await route.fulfill({ response });
  });
  await page.route(/\/api\/gateway\/service-plugins\/(inventory|install)$/, async route => {
    const request = route.request(), body = request.postDataJSON();
    if (body.gateway_id !== input.gatewayB) return route.continue();
    const installing = new URL(request.url()).pathname.endsWith('/install');
    if (installing ? !holdNextBInstall : !holdNextBInventory) return route.continue();
    if (installing) holdNextBInstall = false; else holdNextBInventory = false;
    // 只持有真实目标响应；安装仍由 B 受理，库存也由原安装 owner 读取。
    const response = await route.fetch();
    const envelope = await response.json();
    if (installing) {
      result.installation = { ...envelope.data, gateway_connection_id: body.gateway_connection_id,
        response_status: response.status(), request_id: envelope.request_id, response_request_id: response.headers()['x-request-id'] };
      installSeen();
      await installReleased;
    } else { inventorySeen(); await inventoryReleased; }
    await route.fulfill({ response });
  });

  await page.goto(input.baseUrl, { waitUntil: 'domcontentloaded' });
  await waitForPluginWorkbench(page);
  const api = (path, options = {}, targetGatewayId, expectedStatus = 200, raw = false) => page.evaluate(async ({ path, options, targetGatewayId, expectedStatus, raw }) => {
    const credential = await (await fetch('/api/gateway/auth/local-credential')).json();
    const response = await fetch(path, { ...options, headers: {
      'X-Local-Token': credential.data.token,
      'Content-Type': 'application/json',
      ...(targetGatewayId ? { 'X-Backyard-Target-Gateway-Id': targetGatewayId } : {}),
      ...(options.headers ?? {}),
    }, body: options.body && JSON.stringify(options.body) });
    const envelope = await response.json();
    if (response.status !== expectedStatus || response.headers.get('X-Request-ID') !== envelope.request_id) {
      throw new Error(`${path}: ${response.status} ${JSON.stringify(envelope)}`);
    }
    return raw ? envelope : envelope.data;
  }, { path, options, targetGatewayId, expectedStatus, raw });

  const health = await api('/api/gateway/health');
  const workspaces = await api('/api/gateway/workspaces');
  const workspace = await api('/api/v1/workspace');
  assert.equal(health.gateway_id, input.gatewayA);
  assert.equal(workspaces.active_workspace.gateway_id, input.gatewayA);
  assert.equal(workspaces.active_workspace.workspace_id, workspace.workspace_id);
  result.initialization = { gateway_id: health.gateway_id, active_workspace: workspaces.active_workspace };
  await page.evaluate(() => globalThis.workbench.commands.executeCommand('workbench.view.extensions'));

  const view = page.locator('.service-plugin-packages-view');
  const details = page.locator('.service-plugin-editor:visible');
  await expect(view).toBeVisible();
  const quick = page.locator('.quick-input-widget');
  const pick = async label => {
    await expect(quick).toBeVisible();
    await quick.locator('.monaco-list-row').filter({ hasText: label }).first().click();
  };
  const inputQuick = async value => {
    await expect(quick).toBeVisible();
    const field = quick.locator('input').first();
    await field.fill(value);
    await field.press('Enter');
  };
  const targetSelector = pluginTargetSelector(page);
  const scopeSelector = pluginScopeSelector(page);
  const firstLocalWorkspace = workspaces.items.find(item => item.gateway_id === input.gatewayA);
  await expect(targetSelector).toHaveText('本地');
  await expect(scopeSelector).toHaveText(firstLocalWorkspace.name);
  await expect(targetSelector).toHaveCSS('background-color', 'rgba(0, 0, 0, 0)');
  // 等待工作台首次布局完成，避免把启动阶段的侧栏位移计入弹层误差。
  await targetSelector.evaluate(button => new Promise(resolve => {
    let y, stable = 0;
    const next = () => {
      const current = button.getBoundingClientRect().y;
      stable = current === y ? stable + 1 : 0;
      y = current;
      if (stable >= 4) resolve();
      else requestAnimationFrame(next);
    };
    next();
  }));
  await targetSelector.press('Enter');
  const targetOptions = page.locator('.backyard-search-dropdown').getByRole('listbox');
  await expect(targetOptions.getByRole('option', { name: '本地', exact: true })).toBeVisible();
  await expect(quick).toBeHidden();
  await expect(targetSelector).toHaveAttribute('aria-expanded', 'true');
  await expect.poll(async () => {
    const [anchor, menu] = await Promise.all([targetSelector.boundingBox(), page.locator('.backyard-search-dropdown').boundingBox()]);
    return Math.max(Math.abs(anchor.x - menu.x), Math.abs(anchor.y + anchor.height - menu.y));
  }, { message: '菜单应贴在运行目标按钮下方' }).toBeLessThan(12);
  await page.keyboard.press('Escape');
  await expect(targetOptions).toBeHidden();
  await expect(targetSelector).toBeFocused();
  const chooseTarget = async label => {
    await selectPluginTarget(page, label);
    await expect(targetSelector).toHaveText(label);
  };
  await chooseTarget(input.remoteName);
  await expect(view).toContainText('请选择目标工作区后查看插件。');
  await expect(targetSelector.locator('span').first()).toHaveCSS('text-overflow', 'ellipsis');
  await page.screenshot({ path: input.resultPath.replace(/\.json$/, '-long-target.png') });
  await chooseTarget('本地');
  await expect(scopeSelector).toHaveText(firstLocalWorkspace.name);
  await selectPluginScope(page, 'gateway');
  const packageGroup = pluginPackageGroup(page, '目标归属 UI 验收包');
  const openDetails = async version => {
    await openInstalledPlugin(page, packageGroup, '目标归属 Echo', version);
    const editor = page.locator('.service-plugin-editor:visible');
    await expect(editor).toBeVisible();
    await expect(editor.locator('.title .version')).toHaveText(version);
    return editor;
  };
  const waitForTargetInventory = async versions => {
    await expect(packageGroup).toBeVisible();
    await expect(view.locator('.service-plugin-package')).toHaveCount(1);
    const installedVersions = await pluginPackageAction(page, packageGroup, '已安装版本…');
    if (versions.length === 1) {
      await expect(installedVersions).toHaveCount(0);
      await page.keyboard.press('Escape');
      const shown = packageGroup.locator('[data-plugin-runtime-row]');
      await expect(shown).toHaveAttribute('data-package-version', versions[0]);
      return [await shown.getAttribute('data-package-version')];
    }
    await installedVersions.click({ delay: 150 });
    const options = quick.getByRole('option');
    await expect(options).toHaveCount(versions.length);
    const actual = (await options.evaluateAll(rows => rows.map(row => row.querySelector('.label-name').textContent))).sort();
    assert.deepEqual(actual, [...versions].sort());
    await page.keyboard.press('Escape');
    await expect(quick).not.toBeVisible();
    return actual;
  };
  const command = (id, ...args) => page.evaluate(({ id, args }) => globalThis.workbench.commands.executeCommand(id, ...args), { id, args });

  result.phase = 'title-target-b';
  await chooseTarget(input.remoteName);
  await expect(scopeSelector).toHaveText('Gateway 配置');
  result.inventoryB = await waitForTargetInventory([input.versionB1, input.versionB2]);
  const bDetails = await openDetails(input.versionB1);
  await expect(bDetails.locator('.subtitle-entry.last-non-empty')).toHaveAttribute('title', `${input.gatewayB} · gateway`);
  result.detailOwners.push(input.gatewayB);

  result.phase = 'remote-restart';
  const writes = [];
  const endpoint = request => new URL(request.url()).pathname === '/api/gateway/service-plugins/restart';
  page.on('request', request => { if (endpoint(request)) writes.push(request.postDataJSON()); });
  const started = performance.now();
  const restarted = page.waitForResponse(endpoint, { timeout: 60_000 });
  await (await pluginDetailAction(page, bDetails, '重启实例')).click({ delay: 150 });
  await expect(bDetails.getByLabel('插件配置与运行版本')).toHaveAttribute('title', /实际：正在停止/);
  const responseB = await restarted;
  const receiptB = await responseB.json();
  assert.equal(responseB.status(), 200, JSON.stringify(receiptB));
  assert.equal(receiptB.request_id, responseB.headers()['x-request-id']);
  assert.equal(receiptB.data.gateway_id, input.gatewayB);
  assert.equal(receiptB.data.state, 'ready');
  assert.notEqual(receiptB.data.instance.instance_id, input.initialBInstanceId);
  assert.equal(writes.length, 1);
  assert.equal(writes[0].gateway_connection_id, input.connectionId);
  result.remoteRestart = { elapsedMs: performance.now() - started, requestId: receiptB.request_id, writes };
  assert.ok(result.remoteRestart.elapsedMs >= 20_000 && result.remoteRestart.elapsedMs < 60_000);
  await expect(bDetails.getByLabel('插件配置与运行版本')).toHaveAttribute('title', /实际：已就绪/);
  await expect(page.locator('.notification-list-item-message').filter({ hasText: '插件操作结果未知' })).toHaveCount(0);

  result.phase = 'title-target-a';
  await chooseTarget('本地');
  result.inventoryA = await waitForTargetInventory([input.versionA]);
  const aDetails = await openDetails(input.versionA);
  await expect(aDetails.locator('.subtitle-entry.last-non-empty')).toHaveAttribute('title', `${input.gatewayA} · gateway`);
  result.detailOwners.push(input.gatewayA);

  result.phase = 'independent-settings-target';
  const selectingSettings = command('backyard.settings.selectTarget');
  await pick(input.remoteName);
  assert.equal((await selectingSettings).gateway_id, input.gatewayB);
  await waitForTargetInventory([input.versionA]);
  const openingSettings = command('backyard.settings.openTarget');
  await expect(quick).toContainText(`Gateway ${input.gatewayB}`);
  await page.keyboard.press('Escape');
  await openingSettings;
  result.independentTargets = { extensions: input.gatewayA, settings: input.gatewayB };

  result.phase = 'late-b-inventory';
  holdNextBInventory = true;
  await chooseTarget(input.remoteName);
  await inventoryRead;
  await chooseTarget('本地');
  await waitForTargetInventory([input.versionA]);
  const delayedInventoryResponse = page.waitForResponse(response =>
    new URL(response.url()).pathname.endsWith('/service-plugins/inventory')
    && response.request().postDataJSON().gateway_id === input.gatewayB);
  releaseInventory();
  await delayedInventoryResponse;
  await waitForTargetInventory([input.versionA]);
  result.lateInventory = { gateway_id: input.gatewayB, visible_gateway_id: input.gatewayA };

  result.phase = 'install-b-while-showing-a';
  await chooseTarget(input.remoteName);
  await waitForTargetInventory([input.versionB1, input.versionB2]);
  holdNextBInstall = true;
  await (await pluginScopeAction(page, '安装插件包')).click({ delay: 150 });
  await expect(quick.getByRole('option').filter({ hasText: 'ZIP 文件' })).toHaveCount(0);
  await expect(quick.getByRole('option').filter({ hasText: '开发目录' })).toHaveCount(0);
  await pick('自有来源');
  await pick('target-ui');
  await inputQuick(input.packageId);
  await pick(`${input.packageId}@3.0.0`); await pick('确认安装此制品');
  await installAccepted;
  assert.equal(result.installation.response_status, 200, JSON.stringify(result.installation));
  assert.equal(result.installation.request_id, result.installation.response_request_id);
  assert.equal(result.installation.gateway_id, input.gatewayB);
  await chooseTarget('本地');
  await waitForTargetInventory([input.versionA]);
  const installedResponse = page.waitForResponse(response =>
    new URL(response.url()).pathname.endsWith('/service-plugins/install')
    && response.request().postDataJSON().gateway_id === input.gatewayB);
  releaseInstall();
  await installedResponse;
  await expect(page.locator('.notifications-toasts')).toContainText(
    `已在 原生 Gateway ${input.gatewayB}（连接 ${input.connectionId}） 安装 ${input.packageId}@3.0.0`);
  const operation = await api('/api/gateway/service-plugins/install-operation', { method: 'POST', body: {
    gateway_id: input.gatewayB, gateway_connection_id: input.connectionId, operation_id: result.installation.operation_id,
  } });
  result.installation = { ...operation, gateway_connection_id: input.connectionId };
  await waitForTargetInventory([input.versionA]);
  await chooseTarget(input.remoteName);
  await waitForTargetInventory([input.versionB1, input.versionB2, '3.0.0']);
  const uninstallResponse = page.waitForResponse(response =>
    new URL(response.url()).pathname.endsWith('/service-plugins/uninstall'));
  await confirmPackageUninstall(page, packageGroup, '3.0.0', { multipleVersions: true });
  const uninstalled = await uninstallResponse;
  assert.equal(uninstalled.status(), 200);
  assert.equal(uninstalled.request().postDataJSON().gateway_id, input.gatewayB);
  result.uninstall = (await uninstalled.json()).data;
  await waitForTargetInventory([input.versionB1, input.versionB2]);

  result.phase = 'delayed-b-write';
  await chooseTarget(input.remoteName);
  await waitForTargetInventory([input.versionB1, input.versionB2]);
  await openDetails(input.versionB1);
  holdNextBWrite = true;
  await (await pluginDetailAction(page, details, '编辑参数 JSON')).click({ delay: 150 });
  await selectPluginSource(page, 'gateway_mutable_override');
  await pick('编辑此来源的参数');
  await inputQuick(JSON.stringify({ marker: 'B-from-Workbench' }));
  const delayedUiResponse = page.waitForResponse(response => response.request().method() === 'PUT'
    && new URL(response.url()).pathname.endsWith('/config/sources/gateway_mutable_override'));
  await pick('确认保存Gateway插件参数');
  await Promise.race([delayedWriteSeen, new Promise((_, reject) => {
    setTimeout(() => reject(new Error('等待 Gateway B 原始配置 PUT 返回头超时')), 20_000);
  })]);
  assert.equal(delayedWriteResponse.status, 200);
  assert.equal(delayedWriteResponse.body.gateway_id, input.gatewayB);
  assert.equal(delayedWriteResponse.headers['x-backyard-target-gateway-id'], input.gatewayB);

  const savedB = await api('/api/gateway/config/sources/gateway_mutable_override', {}, input.gatewayB);
  const savedConfig = parseJsonc(savedB.jsonc);
  const bMarker = savedConfig.settings.gateway.plugins.configuration.values[input.packageId][input.pluginId].marker;
  assert.equal(bMarker, 'B-from-Workbench');
  const savedA = await api('/api/gateway/config/sources/gateway_mutable_override', {}, input.gatewayA);
  const aConfig = parseJsonc(savedA.jsonc);
  const aMarker = aConfig.settings.gateway.plugins.configuration.values[input.packageId][input.pluginId].marker;
  assert.equal(aMarker, 'A-unchanged');

  await chooseTarget('本地');
  await waitForTargetInventory([input.versionA]);
  await page.evaluate(() => globalThis.workbench.commands.executeCommand('workbench.extensions.action.refreshExtension'));
  await waitForTargetInventory([input.versionA]);
  releaseDelayedWrite();
  const delayedReceipt = await delayedUiResponse;
  assert.equal(delayedReceipt.status(), 200);
  const delayedEnvelope = await delayedReceipt.json();
  assert.equal(delayedEnvelope.data.edit.state, 'active');
  assert.equal(delayedEnvelope.request_id, delayedReceipt.headers()['x-request-id']);
  await expect(quick).not.toBeVisible();
  await expect(packageGroup.locator('[data-plugin-runtime-row]')).toHaveAttribute('data-package-version', input.versionA);
  result.delayedWrite = {
    gateway_id: delayedWriteResponse.body.gateway_id,
    status: delayedWriteResponse.status,
    b_marker: bMarker,
    a_marker: aMarker,
    page_owner_after_release: input.gatewayA,
  };

  result.phase = 'explicit-b-version-switch';
  await chooseTarget(input.remoteName);
  await waitForTargetInventory([input.versionB1, input.versionB2]);
  const v2Details = await openDetails(input.versionB2);
  await expect(v2Details.locator('.subtitle-entry.last-non-empty')).toHaveAttribute('title', `${input.gatewayB} · gateway`);
  await details.evaluate(root => {
    const history = [];
    const capture = () => {
      const value = root.querySelector('[aria-label="插件配置与运行版本"]')?.title;
      if (value && history.at(-1) !== value) history.push(value);
    };
    const observer = new MutationObserver(capture);
    capture();
    observer.observe(root, { subtree: true, childList: true, attributeFilter: ['title'] });
    globalThis.__targetPluginRuntimeHistory = history;
  });
  await details.getByRole('button', { name: '切换到此版本（保留开关）', exact: true }).click();
  await selectPluginSource(page, 'gateway_mutable_override');
  const submitted = page.waitForResponse(response => response.request().method() === 'PUT'
    && new URL(response.url()).pathname.endsWith('/config/sources/gateway_mutable_override'));
  await pick('确认保存Gateway插件绑定');
  const response = await submitted;
  assert.equal(response.status(), 200);
  const receipt = await response.json();
  assert.equal(receipt.data.gateway_id, input.gatewayB);
  assert.equal(receipt.data.edit.state, 'active');
  const versionLabel = details.getByLabel('插件配置与运行版本');
  await expect(versionLabel).toHaveAttribute('title', new RegExp(`配置：启用 @${RegExp.escape(input.versionB2)}`));
  const seenStages = new Set();
  const stageDeadline = Date.now() + 15_000;
  while (Date.now() < stageDeadline && !seenStages.has('ready')) {
    const text = await versionLabel.getAttribute('title') ?? '';
    if (text.includes('实际：正在启动')) seenStages.add('starting');
    if (text.includes(`实际：已就绪 @${input.versionB2}`)) seenStages.add('ready');
    await page.waitForTimeout(100);
  }
  result.runtimeLabelHistory = await page.evaluate(() => globalThis.__targetPluginRuntimeHistory);
  const visibleLabels = [...result.runtimeLabelHistory, await versionLabel.getAttribute('title') ?? '']
    .filter(text => text.includes(`配置：启用 @${input.versionB2}`));
  if (visibleLabels.some(text => text.includes('实际：正在启动'))) result.runtimeStages.push('starting');
  if (visibleLabels.some(text => text.includes(`实际：已就绪 @${input.versionB2}`))) result.runtimeStages.push('ready');
  assert(result.runtimeStages.includes('ready'), `Workbench 未显示 ready 阶段：${await versionLabel.getAttribute('title')}`);

  const slot = await api('/api/gateway/service-plugins/status', {
    method: 'POST', body: { gateway_id: input.gatewayB },
  });
  const switched = slot.plugins.find(item => item.binding.package_id === input.packageId
    && item.binding.plugin_id === input.pluginId);
  assert.equal(switched.binding.package_version, input.versionB2);
  assert.equal(switched.state, 'ready');
  const query = new URLSearchParams({ package_version: input.versionB2, instance_id: switched.instance.instance_id });
  const callEnvelope = await api(`/api/gateway/service-plugins/${input.packageId}/${input.pluginId}/instances/`
    + `${switched.instance.instance_id}/services/echo/value?${query}`, {}, input.gatewayB, 200, true);
  const call = callEnvelope;
  assert.equal(call.instance_id, switched.instance.instance_id);
  assert.equal(call.version, input.versionB2);
  assert.equal(call.pid, switched.instance.process_id);
  result.businessCall = { gateway_id: input.gatewayB, request_id: callEnvelope.request_id, ...call };
  const retiredQuery = new URLSearchParams({ package_version: input.versionB1, instance_id: input.initialBInstanceId });
  const retiredCall = await api(`/api/gateway/service-plugins/${input.packageId}/${input.pluginId}/instances/`
    + `${input.initialBInstanceId}/services/echo/value?${retiredQuery}`, {}, input.gatewayB, 409, true);
  assert.match(retiredCall.detail, /版本已切换/);
  result.retiredCall = {
    gateway_id: input.gatewayB,
    status: 409,
    request_id: retiredCall.request_id,
    detail: retiredCall.detail,
  };
  result.phase = 'complete';
} catch (error) {
  result.error = error instanceof Error ? error.stack : String(error);
  throw error;
} finally {
  releaseDelayedWrite?.();
  releaseInventory?.();
  releaseInstall?.();
  if (page) await page.unrouteAll({ behavior: 'wait' });
  if (page && result.phase !== 'complete') {
    const screenshotPath = input.resultPath.replace(/\.json$/, '-failure.png');
    try { await page.screenshot({ path: screenshotPath, fullPage: true }); result.screenshotPath = screenshotPath; }
    catch (error) { result.screenshotError = error instanceof Error ? error.message : String(error); }
  }
  if (browser) await browser.close();
  await writeFile(input.resultPath, `${JSON.stringify(result, null, 2)}\n`);
}
