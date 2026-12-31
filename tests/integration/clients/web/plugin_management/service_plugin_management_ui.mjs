import { activatePluginWorkspace, waitForPluginWorkbench, pluginDetailAction,
  confirmPackageUninstall, openInstalledPlugin, pluginPackageAction, pluginPackageGroup,
  pluginScopeAction, selectPluginScope, selectPluginWorkspace, selectPluginSource,
} from '../../../../support/workbench/service_plugin_controls.mjs';
import { observeRealtime } from '../../../../support/workbench/realtime.mjs';
import assert from 'node:assert/strict';
import { spawnSync } from 'node:child_process';
import { writeFile } from 'node:fs/promises';
import { chromium } from 'playwright';
import { expect } from 'playwright/test';
import { parse as parseJsonc } from 'jsonc-parser';

const input = JSON.parse(process.env.BACKYARD_PLUGIN_UI_FIXTURE);
const result = { phase: 'initialization', pageErrors: [], externalRequests: [], configOwners: [], configWrites: [],
  privateInputWrites: [], servicePluginRequests: [], installed: false, uninstalled: false, exitedPids: [], runtimeVersions: [] };
result.activationTimings = [];
const pluginRequests = [];
const managementReads = [];
const pluginStatusPath = '/api/gateway/service-plugins/status/events';
const pluginStatusSubscriptions = new Map();
let privateInputRequestCount = 0;
let sourceWriteRequestCount = 0;
let browser;
let page;
function enterPhase(phase) {
  result.phase = phase;
  console.info(`插件管理验证阶段：${phase}`);
}
try {
  enterPhase('initialization');
  const cdpPort = process.env.BACKYARD_PLUGIN_UI_CDP_PORT;
  assert(cdpPort, '插件管理真实页面验收需要 CDP 端口');
  browser = await chromium.launch({ executablePath: process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH, headless: true,
    args: [`--remote-debugging-port=${cdpPort}`] });
  page = await browser.newPage({ viewport: { width: 1500, height: 950 } });
  await page.context().grantPermissions(['clipboard-read', 'clipboard-write']);
  page.setDefaultTimeout(15_000);
  page.on('pageerror', error => result.pageErrors.push(error.message));
  page.on('request', request => {
    const url = new URL(request.url());
    if (['http:', 'https:'].includes(url.protocol) && url.origin !== new URL(input.baseUrl).origin) result.externalRequests.push(request.url());
    if (url.pathname.startsWith('/api/gateway/service-plugins/')) {
      pluginRequests.push(url.pathname);
      result.servicePluginRequests.push({ phase: result.phase, method: request.method(), path: url.pathname,
        resourceType: request.resourceType() });
    }
    if ((request.method() === 'POST' && /\/service-plugins\/(inventory|status(?:\/events)?)$/.test(url.pathname))
      || (request.method() === 'GET' && /^\/api\/(gateway|v1)\/config\/sources(?:\/[^/]+)?$/.test(url.pathname))) {
      managementReads.push({ method: request.method(), path: url.pathname });
    }
  });
  page.on('response', async response => {
    const request = response.request();
    const url = new URL(response.url());
    if (request.method() === 'POST' && (url.pathname.endsWith('/config/plugin-private-inputs')
      || url.pathname.endsWith('/service-plugins/private-inputs'))) {
      const requestBody = JSON.parse(request.postData() ?? '{}');
      result.privateInputWrites.push({ path: url.pathname, status: response.status(), gatewayId: requestBody.gateway_id,
        workspaceId: requestBody.workspace_id ?? null, packageId: requestBody.package_id, pluginId: requestBody.plugin_id,
        packageVersion: requestBody.package_version, sourceKey: requestBody.source_key,
        parameterPointer: requestBody.parameter_pointer, returnedReference: response.ok() && !JSON.stringify(await response.json()).includes(requestBody.value) });
      return;
    }
    if (request.method() !== 'PUT' || !url.pathname.includes('/config/sources/')) return;
    const headers = await request.allHeaders();
    result.configWrites.push({ path: url.pathname, sourceKey: url.pathname.split('/').at(-1), status: response.status(),
      gatewayId: headers['x-backyard-target-gateway-id'] ?? null, workspaceId: headers['x-backyard-workspace-id'] ?? null,
      body: request.postData() });
  });
  page.on('request', request => {
    const url = new URL(request.url());
    if (request.method() === 'POST' && (url.pathname.endsWith('/config/plugin-private-inputs')
      || url.pathname.endsWith('/service-plugins/private-inputs'))) privateInputRequestCount++;
    if (request.method() === 'PUT' && url.pathname.includes('/config/sources/')) sourceWriteRequestCount++;
  });
  const realtime = observeRealtime(page, {
    subscribe(request) {
      if (request.path === pluginStatusPath) pluginStatusSubscriptions.set(request, { snapshots: [] });
    },
    headers(request, frame) {
      const subscription = pluginStatusSubscriptions.get(request);
      if (subscription) subscription.status = frame.status;
    },
    data(request, frame) {
      if (frame.event === 'snapshot') pluginStatusSubscriptions.get(request)?.snapshots.push(frame.data);
    },
    end(request, frame) {
      const subscription = pluginStatusSubscriptions.get(request);
      if (subscription) subscription.termination = frame?.type ?? 'unsubscribe';
    },
  });
  await page.goto(input.baseUrl, { waitUntil: 'domcontentloaded' });
  await waitForPluginWorkbench(page);
  const api = (path, options = {}, raw = false, expectedStatus = 200) => page.evaluate(async ({ path, options, raw, expectedStatus }) => {
    const credential = await (await fetch('/api/gateway/auth/local-credential')).json();
    const response = await fetch(path, { ...options, headers: { 'X-Local-Token': credential.data.token,
      'Content-Type': 'application/json', ...(options.headers ?? {}) },
      body: options.body && JSON.stringify(options.body) });
    const envelope = await response.json();
    if (path === '/api/v1/workspace' && response.status === 503 && envelope.detail?.code === 'workspace_starting') return null;
    if (response.status !== expectedStatus || (response.ok && !raw && envelope.code !== 0)
      || envelope.request_id !== response.headers.get('X-Request-ID')) {
      throw new Error(`${path}: ${response.status} ${JSON.stringify(envelope)}`);
    }
    return raw ? envelope : envelope.data;
  }, { path, options, raw, expectedStatus });
  result.initialization = [];
  for (const path of ['/api/gateway/health', '/api/gateway/workspaces']) {
    result.initialization.push({ path, data: await api(path) });
  }
  await expect.poll(() => api('/api/v1/workspace'), { timeout: 30_000 }).not.toBeNull();
  result.initialization.push({ path: '/api/v1/workspace', data: await api('/api/v1/workspace') });
  const active = result.initialization[1].data.active_workspace;
  assert(active?.workspace_id && active.gateway_id === result.initialization[0].data.gateway_id);
  const installedVersions = async packageId => (await api('/api/gateway/service-plugins/inventory', {
    method: 'POST', body: { gateway_id: active.gateway_id },
  })).packages.filter(item => item.manifest?.package_id === packageId).map(item => item.manifest.version).sort();
  const targets = result.initialization[1].data.items.filter(item => item.workspace_id === active.workspace_id && item.gateway_id === active.gateway_id);
  assert.equal(targets.length, 1);
  const workspaceName = targets[0].name;
  result.owner = { gatewayId: active.gateway_id, workspaceId: active.workspace_id };
  const view = page.locator('.service-plugin-packages-view');
  const details = page.locator('.service-plugin-editor:visible');
  const verifyScopeReads = async scope => {
    const start = managementReads.length;
    await page.evaluate(() => globalThis.workbench.commands.executeCommand('workbench.extensions.action.refreshExtension'));
    await expect(view.locator('.service-plugin-package')).toBeVisible();
    const reads = managementReads.slice(start);
    const sourcePath = scope === 'workspace' ? '/api/v1/config/sources' : '/api/gateway/config/sources';
    assert.equal(reads.filter(item => item.path === '/api/gateway/service-plugins/inventory').length, 1);
    assert.equal(reads.filter(item => item.path === sourcePath).length, 1);
    assert.equal(reads.filter(item => item.path.startsWith(`${sourcePath}/`)).length, 1);
    assert.equal(reads.length, 3, JSON.stringify(reads));
    (result.scopeReads ??= {})[scope] = reads;
    const summary = view.locator('.service-plugin-packages-content > [data-plugin-workspace-handoff]');
    if (scope === 'workspace') {
      const status = await api('/api/gateway/service-plugins/status', { method: 'POST', body: { gateway_id: active.gateway_id } });
      const handoff = status.workspace_configurations.find(item => item.workspace_id === active.workspace_id);
      assert(handoff, '工作区启用后必须收到所属 owner 的配置交接状态');
      await expect(summary).toHaveAttribute('data-workspace-id', active.workspace_id);
      await expect(summary).toContainText(`工作区配置：${({ready:'已就绪',waiting:'等待中',failed:'失败'})[handoff.state] ?? handoff.state}`);
      result.workspaceHandoff = handoff;
    } else {
      await expect(summary).toHaveCount(0);
    }
  };

  const quick = page.locator('.quick-input-widget');
  const pick = async label => {
    await expect(quick).toBeVisible();
    await quick.locator('.monaco-list-row').filter({ hasText: label }).first().click();
  };
  const pickWorkspace = name => selectPluginWorkspace(page, name);
  const inputQuick = async value => {
    await expect(quick).toBeVisible();
    const field = quick.locator('input').first();
    await field.fill(value);
    await field.press('Enter');
  };
  const install = async () => (await pluginScopeAction(page, '安装插件包')).click({ delay: 150 });
  const showExtensions = () => page.evaluate(() => globalThis.workbench.commands.executeCommand('workbench.view.extensions'));
  const reloadWorkbench = async () => {
    await page.reload({ waitUntil: 'domcontentloaded' });
    await waitForPluginWorkbench(page);
    await showExtensions();
  };
  const leaveExtensions = async () => {
    await page.evaluate(() => globalThis.workbench.commands.executeCommand('workbench.view.explorer'));
    await expect(view).toBeHidden();
  };
  // 先让侧栏完成初始读取。快速访问的请求预算从离开插件侧栏后开始。
  await showExtensions();
  await expect(view).toContainText('尚无插件包');
  for (const [theme, scheme] of [['Dark Modern', 'vs-dark'], ['Light Modern', 'vs']]) {
    const selecting = page.evaluate(() => globalThis.workbench.commands.executeCommand('workbench.action.selectTheme'));
    await page.locator('.quick-input-widget input').fill(theme);
    await page.locator('.quick-input-list .monaco-list-row').filter({ hasText: theme }).first().click();
    await selecting;
    await expect(page.locator('.monaco-workbench')).toHaveClass(new RegExp(`(?:^| )${scheme}(?: |$)`));
    const checked = spawnSync('bun', ['run', 'check:theme-contrast', '--', page.url(), '--cdp',
      `http://127.0.0.1:${cdpPort}`, '--selector', '.service-plugin-packages-view'],
    { encoding: 'utf8', timeout: 25_000 });
    const output = checked.stdout + checked.stderr;
    await writeFile(`${input.artifacts}/contrast-plugin-management-${scheme}.log`, output);
    assert.equal(checked.status, 0, output);
    assert.match(output, /文字对比度：已判定 [1-9]\d* 项，警告 0 项/);
    await page.screenshot({ path: `${input.artifacts}/plugin-management-${scheme}.png` });
  }
  await leaveExtensions();
  enterPhase('cancel-install-picker');
  const beforeInstallPicker = result.servicePluginRequests.length;
  const beforePrivateInputWrites = privateInputRequestCount;
  const beforeSourceWrites = sourceWriteRequestCount;
  await page.evaluate(() => globalThis.workbench.commands.executeCommand('workbench.action.quickOpen', 'ext install '));
  await expect(quick).toContainText('安装自有插件包');
  await quick.locator('input').first().press('Escape');
  await expect(quick).not.toBeVisible();
  const installCancellationRequests = result.servicePluginRequests.slice(beforeInstallPicker);
  result.installCancellationRequests = installCancellationRequests;
  assert.equal(installCancellationRequests.filter(item => item.method === 'POST'
    && item.path === '/api/gateway/service-plugins/inventory').length, 0, '取消安装快速入口不能读取库存');
  assert.equal(installCancellationRequests.filter(item => item.method === 'POST'
    && item.path === '/api/gateway/service-plugins/install').length, 0, '取消安装快速入口不能发起安装');
  assert.equal(privateInputRequestCount, beforePrivateInputWrites, '取消安装不能写入插件秘密参数');
  assert.equal(sourceWriteRequestCount, beforeSourceWrites, '取消安装不能写入插件配置');
  await showExtensions();
  await expect(view).toContainText('尚无插件包');
  enterPhase('workspace-only-package');
  await selectPluginScope(page, 'gateway');
  const workspaceOnly = pluginPackageGroup(page, '仅工作区插件包');
  await install();
  await pick('ZIP 文件');
  await inputQuick(input.workspaceOnlyPaths[0]);
  await expect.poll(() => installedVersions('ui.workspace-only')).toEqual(['1.0.0']);
  await expect(workspaceOnly).toHaveCount(0);
  await pickWorkspace(workspaceName);
  await expect(workspaceOnly.getByRole('listitem', { name: '工作区偏好', exact: true })).toBeVisible();
  await (await pluginPackageAction(page, workspaceOnly, '重新安装/更新')).click({ delay: 150 });
  await pick('ZIP 文件');
  await inputQuick(input.workspaceOnlyPaths[1]);
  await expect.poll(() => installedVersions('ui.workspace-only')).toEqual(['1.0.0', '1.1.0']);
  for (const [index, version] of ['1.0.0', '1.1.0'].entries()) {
    const removed = page.waitForResponse(response => response.request().method() === 'POST'
      && new URL(response.url()).pathname === '/api/gateway/service-plugins/uninstall');
    await confirmPackageUninstall(page, workspaceOnly, version, { multipleVersions: index === 0 });
    const response = await removed;
    assert.equal(response.status(), 200);
    const receipt = (await response.json()).data;
    assert.equal(receipt.package_id, 'ui.workspace-only');
    assert.equal(receipt.package_version, version);
    assert.equal(receipt.uninstalled, true);
    await expect.poll(() => installedVersions('ui.workspace-only')).not.toContain(version);
  }
  await expect(workspaceOnly).toHaveCount(0);
  assert.equal(sourceWriteRequestCount, beforeSourceWrites, '跨范围管理整包不能创建或修改插件绑定');
  assert.equal(privateInputRequestCount, beforePrivateInputWrites);
  result.workspaceOnlyPackage = { installScope: 'gateway', managementScope: 'workspace', versions: ['1.0.0', '1.1.0'],
    uninstalled: ['1.0.0', '1.1.0'], configurationWrites: sourceWriteRequestCount - beforeSourceWrites };
  await selectPluginScope(page, 'gateway');
  enterPhase('after-install-picker-cancel');
  await page.evaluate(() => globalThis.workbench.commands.executeCommand('workbench.action.quickOpen', 'ext install '));
  await pick('安装自有插件包…');
  await expect(quick).toContainText(`插件安装 · 原生 Gateway ${active.gateway_id}`);
  await pick('ZIP 文件');
  await inputQuick(input.packagePath);
  await expect.poll(() => installedVersions('ui.preference-probe'), { timeout: 30_000 }).toEqual(['1.0.0']);
  await expect(page.locator('.notifications-toasts')).toContainText(
    `已在 原生 Gateway ${active.gateway_id} 安装 ui.preference-probe@1.0.0`);
  await expect(pluginPackageGroup(page, 'UI 配置验证包')).toBeVisible();
  await leaveExtensions();
  const beforePluginLookup = pluginRequests.filter(path => path.endsWith('/inventory')).length;
  await page.evaluate(() => globalThis.workbench.commands.executeCommand('workbench.action.quickOpen', 'ext ui.preference-probe'));
  await quick.locator('input').first().fill('ext gateway-preference@1.0.0');
  const gatewayPick = quick.locator('.monaco-list-row').filter({ hasText: 'gateway-preference@1.0.0' });
  await expect(gatewayPick).toHaveCount(1);
  await expect(gatewayPick).toContainText(active.gateway_id);
  assert.equal(pluginRequests.filter(path => path.endsWith('/inventory')).length, beforePluginLookup + 1,
    '逐键过滤只消费本次快速访问库存');
  await gatewayPick.click();
  const quickDetails = page.locator('.service-plugin-editor:visible');
  await expect(quickDetails).toHaveAttribute('data-package-id', 'ui.preference-probe');
  await expect(quickDetails).toHaveAttribute('data-plugin-id', 'gateway-preference');
  await expect(quickDetails.getByLabel('插件配置与运行版本')).toHaveAttribute('title', /配置：未绑定/);
  assert.equal(result.configWrites.length, 0); assert.equal(result.privateInputWrites.length, 0);
  result.pluginQuickAccess = true;
  const search = view.getByRole('searchbox', { name: '搜索已安装插件包' });
  await search.fill('不存在的插件包');
  await expect(view.locator('.service-plugin-package')).toBeHidden();
  await search.fill('ui.preference-probe');
  await expect(view.locator('.service-plugin-package')).toBeVisible();
  await page.evaluate(() => globalThis.workbench.commands.executeCommand('workbench.extensions.action.refreshExtension'));
  await expect(view.locator('.service-plugin-package')).toBeVisible();
  await expect(search).toHaveValue('ui.preference-probe');
  await search.clear();
  await verifyScopeReads('gateway');
  result.installed = true;
  enterPhase('gateway-binding');

  const packageGroup = pluginPackageGroup(page, 'UI 配置验证包');
  const pluginNames = { 'gateway-preference': 'Gateway 偏好', 'workspace-preference': '工作区偏好', 'workspace-guide': '工作区指南' };
  const openPlugin = async (pluginId, version = '1.0.0') => {
    await openInstalledPlugin(page, packageGroup, pluginNames[pluginId], version);
    await expect(details.locator('.title .version')).toHaveText(version);
    await expect(details).toHaveAttribute('data-plugin-id', pluginId);
  };
  const enable = async (pluginId, sourceKey, confirmLabel,
    { scope = 'bound', version = '1.0.0', expectedState = 'ready' } = {}) => {
    await openPlugin(pluginId, version);
    const enableLabel = scope === 'defaults' ? '设为新建时启用' : '启用此范围';
    const disableLabel = scope === 'defaults' ? '设为新建时停用' : '停用此范围';
    const toggle = details.getByRole('button', { name: enableLabel, exact: true });
    await expect(toggle).toHaveText(enableLabel);
    const activationStarted = performance.now();
    await toggle.click();
    if (scope === 'defaults') await selectPluginSource(page, sourceKey);
    await pick(confirmLabel);
    await expect(quick).not.toBeVisible();
    await expect(details.getByRole('button', { name: disableLabel, exact: true })).toBeVisible();
    if (scope !== 'defaults') {
      let slot = await runtimeSlot(pluginId, sourceKey === 'workspace_root_mutable_override' ? active.workspace_id : undefined);
      if (!slot.declarative) {
        // 配置保存不等于异步工作区交接已就绪，沿原15秒交互期限观察真实状态。
        await expect.poll(async () => {
          slot = await runtimeSlot(pluginId, sourceKey === 'workspace_root_mutable_override' ? active.workspace_id : undefined);
          return slot.state;
        }, { timeout: 15_000 }).toBe(expectedState);
        result.activationTimings.push({ pluginId, scope: slot.binding.workspace_id ? 'workspace' : 'gateway',
          gatewayId: active.gateway_id, workspaceId: slot.binding.workspace_id ?? null,
          packageVersion: slot.binding.package_version, instanceId: slot.instance?.instance_id ?? null,
          state: slot.state, milliseconds: performance.now() - activationStarted,
          boundary: '真实开关点击起，含自动操作确认／来源预检／CAS／就绪及浏览器完整状态读取；单次样本不外推启动p95' });
      }
    }
  };
  const unbind = async (pluginId, sourceKey, confirmLabel, workspaceId = active.workspace_id, scope = 'bound') => {
    const before = await runtimeSlot(pluginId,
      sourceKey === 'workspace_root_mutable_override' ? workspaceId : undefined);
    if (before?.instance) result.exitedPids.push(before.instance.process_id);
    await openPlugin(pluginId);
    const unbindLabel = scope === 'defaults' ? '从新建默认值移除' : '解除此范围绑定';
    await (await pluginDetailAction(page, details, unbindLabel)).click({ delay: 150 });
    if (scope === 'defaults') await selectPluginSource(page, sourceKey);
    await pick(confirmLabel);
    await expect(quick).not.toBeVisible();
    await expect(details.getByLabel('插件配置与运行版本')).toHaveText(scope === 'defaults' ? '未加入默认值' : /^未启用/);
  };

  const runtimeSlot = async (pluginId, workspaceId) => {
    const snapshot = await api('/api/gateway/service-plugins/status', { method: 'POST', body: { gateway_id: active.gateway_id } });
    return snapshot.plugins.find(item => item.binding.package_id === 'ui.preference-probe' && item.binding.plugin_id === pluginId
      && (item.binding.workspace_id ?? null) === (workspaceId ?? null));
  };
  const skillSourcePath = `/api/gateway/skill-sources/${active.gateway_id}/workspaces/${active.workspace_id}`;
  const guideEntries = async () => (await api(skillSourcePath)).entries.filter(entry =>
    entry.plugin?.package_id === 'ui.preference-probe' && entry.plugin.plugin_id === 'workspace-guide');
  const readGuide = async version => {
    await expect.poll(async () => (await guideEntries()).map(entry => entry.plugin.package_version)).toEqual([version]);
    const entries = await guideEntries();
    assert.equal(entries.length, 1);
    const entry = entries[0];
    assert.equal(entry.plugin.workspace_id, active.workspace_id);
    assert.equal(entry.plugin.package_version, version);
    const content = await api(`${skillSourcePath}/navigation`, { method: 'POST',
      body: { uri: entry.display_uri, operation: 'read' } });
    assert(content.content.includes(`UI_SKILL_${version}`));
    const slot = await runtimeSlot('workspace-guide', active.workspace_id);
    assert.equal(slot.declarative, true);
    assert.equal(slot.binding.enabled, true);
    assert.equal(slot.binding.package_version, version);
    assert.equal(slot.instance, null);
    assert.equal(slot.log_id, null);
    (result.declarativeSkillVersions ??= []).push(version);
    assert(content.binding_revision && slot.binding_uri);
    return { ...entry, bindingRevision: content.binding_revision, bindingUri: slot.binding_uri };
  };
  assert.deepEqual(await guideEntries(), []);
  assert.equal(await runtimeSlot('workspace-guide', active.workspace_id), undefined);
  const callRuntime = async slot => {
    assert.equal(slot.gateway_id, active.gateway_id); assert.equal(slot.state, 'ready'); assert(slot.instance);
    const query = new URLSearchParams({ package_version: slot.binding.package_version,
      ...(slot.binding.workspace_id ? { workspace_id: slot.binding.workspace_id } : {}) });
    const value = await api(`/api/gateway/service-plugins/${slot.binding.package_id}/${slot.binding.plugin_id}/instances/${slot.instance.instance_id}/services/echo/value?${query}`, {}, true);
    assert.equal(value.instance_id, slot.instance.instance_id); assert.equal(value.version, slot.binding.package_version);
    assert.equal(value.pid, slot.instance.process_id);
    result.exitedPids.push(value.pid);
    return value;
  };
  await enable('gateway-preference', 'gateway_local_mutable_override', '确认保存Gateway插件绑定');
  const firstGateway = await runtimeSlot('gateway-preference'); await callRuntime(firstGateway);
  result.configOwners.push('gateway');
  enterPhase('referenced-uninstall');
  const referencedUninstall = page.waitForResponse(response => response.request().method() === 'POST'
    && new URL(response.url()).pathname === '/api/gateway/service-plugins/uninstall');
  await (await pluginPackageAction(page, packageGroup, '卸载整个包')).click({ delay: 150 });
  await expect(quick).toContainText(active.gateway_id);
  await pick('卸载整包');
  const rejection = await referencedUninstall;
  const rejectionBody = await rejection.json();
  assert.equal(rejection.status(), 409);
  assert.equal(rejectionBody.request_id, rejection.headers()['x-request-id']);
  assert.match(JSON.stringify(rejectionBody), /插件包仍被引用，不能卸载/);
  assert.match(JSON.stringify(rejectionBody), /configuration:gateway-preference/);
  await expect(page.locator('.notifications-toasts')).toContainText('configuration:gateway-preference');
  await expect(await pluginDetailAction(page, details, '解除此范围绑定')).toBeVisible();
  await page.keyboard.press('Escape');
  await expect(await pluginPackageAction(page, packageGroup, '卸载整个包')).toBeEnabled();
  await page.keyboard.press('Escape');
  await page.keyboard.press('Escape');
  result.referencedUninstall = { status: rejection.status(), response: rejectionBody };
  enterPhase('gateway-binding');
  const editParameters = async (sourceKey, confirmation, label) => {
    await (await pluginDetailAction(page, details, '编辑参数 JSON')).click({ delay: 150 });
    await selectPluginSource(page, sourceKey);
    await pick('编辑此来源的参数');
    await inputQuick(JSON.stringify({ label }));
    const submitted = page.waitForResponse(response => response.request().method() === 'PUT'
      && new URL(response.url()).pathname.endsWith(`/config/sources/${sourceKey}`));
    await pick(confirmation);
    const response = await submitted;
    assert.equal(response.status(), 200);
    const receipt = await response.json();
    assert.equal(receipt.data.edit.state, 'active');
    assert.equal(receipt.data.edit.source_saved, true);
    await expect(quick).not.toBeVisible();
    await expect(await pluginDetailAction(page, details, '编辑参数 JSON')).toBeVisible();
    await page.keyboard.press('Escape');
  };
  const setSecret = async (name, sourceKey, value, scopeWorkspace) => {
    await openPlugin(name);
    await (await pluginDetailAction(page, details, '管理秘密参数 /credential')).click({ delay: 150 });
    await selectPluginSource(page, sourceKey);
    await pick('设置秘密参数');
    await inputQuick(value);
    const privateWrite = page.waitForResponse(response => response.request().method() === 'POST'
      && new URL(response.url()).pathname.endsWith(scopeWorkspace ? '/config/plugin-private-inputs' : '/service-plugins/private-inputs'));
    const configWrite = page.waitForResponse(response => response.request().method() === 'PUT'
      && new URL(response.url()).pathname.endsWith(`/config/sources/${sourceKey}`));
    await pick('确认保存秘密');
    const privateResponse = await privateWrite;
    assert.equal(privateResponse.status(), 200);
    const response = await configWrite;
    assert.equal(response.status(), 200);
    const receipt = await response.json();
    assert.equal(receipt.data.edit.source_saved, true);
    await expect(quick).not.toBeVisible();
  };
  const openSecretInput = async name => {
    await openPlugin(name);
    await (await pluginDetailAction(page, details, '管理秘密参数 /credential')).click({ delay: 150 });
    await selectPluginSource(page, 'gateway_mutable_override');
    await pick('设置秘密参数');
    const password = quick.locator('input[type="password"]');
    await expect(password).toHaveCount(1);
    return password;
  };
  const initialPrivateWrites = privateInputRequestCount;
  const initialSourceWrites = sourceWriteRequestCount;
  const cancelledPassword = await openSecretInput('gateway-preference');
  await cancelledPassword.fill('cancelled-password-sentinel');
  await cancelledPassword.press('Escape');
  await expect(quick).not.toBeVisible();
  assert.equal(privateInputRequestCount, initialPrivateWrites);
  assert.equal(sourceWriteRequestCount, initialSourceWrites);
  const cancelledConfirmationPassword = await openSecretInput('gateway-preference');
  await cancelledConfirmationPassword.fill('cancelled-confirmation-sentinel');
  await cancelledConfirmationPassword.press('Enter');
  await pick('取消');
  await expect(quick).not.toBeVisible();
  assert.equal(privateInputRequestCount, initialPrivateWrites);
  assert.equal(sourceWriteRequestCount, initialSourceWrites);
  await editParameters('gateway_mutable_override', '确认保存Gateway插件参数', 'Gateway 独立参数');
  await setSecret('gateway-preference', 'gateway_mutable_override',
    'gateway-secret-sentinel', false);
  await openPlugin('gateway-preference');
  await (await pluginDetailAction(page, details, '管理秘密参数 /credential')).click({ delay: 150 });
  await selectPluginSource(page, 'gateway_mutable_override');
  await pick('清除此来源的秘密覆盖');
  const gatewaySecretClear = page.waitForResponse(response => response.request().method() === 'PUT'
    && new URL(response.url()).pathname.endsWith('/config/sources/gateway_mutable_override'));
  await pick('确认保存Gateway插件秘密参数');
  assert.equal((await gatewaySecretClear).status(), 200);

  enterPhase('explicit-version-switch');
  const gatewaySource = () => api('/api/gateway/config/sources/gateway_local_mutable_override');
  const configuredGateway = document => document.source_effective.plugins.runtime.entries.find(item =>
    item.package_id === 'ui.preference-probe' && item.plugin_id === 'gateway-preference');
  const beforeInstall = await gatewaySource();
  const beforeInstallRuntime = await api('/api/gateway/service-plugins/status', { method: 'POST', body: { gateway_id: active.gateway_id } });
  result.incompatibleInstalls = [];
  for (const candidate of input.incompatiblePackages) {
    result.phase = `reject-incompatible-${candidate.runtime}`;
    const installing = page.waitForRequest(request => request.method() === 'POST'
      && new URL(request.url()).pathname.endsWith('/service-plugins/install'));
    await install(); await pick('ZIP 文件'); await inputQuick(candidate.path);
    const installingRequest = await installing;
    const request = installingRequest.postDataJSON();
    assert.equal(request.gateway_id, active.gateway_id);
    const accepted = await installingRequest.response();
    assert.equal(accepted?.status(), 200);
    await expect.poll(async () => (await api('/api/gateway/service-plugins/install-operation',
      { method: 'POST', body: { gateway_id: active.gateway_id, operation_id: request.operation_id } })).status).toBe('failed');
    const operation = await api('/api/gateway/service-plugins/install-operation',
      { method: 'POST', body: { gateway_id: active.gateway_id, operation_id: request.operation_id } });
    assert.equal(operation.artifact.package_id, 'ui.preference-probe');
    assert.equal(operation.artifact.package_version, candidate.version);
    assert.equal(operation.gateway_id, active.gateway_id);
    result.incompatibleInstalls.push(operation);
    assert(operation.error?.includes(`${candidate.runtime} 运行时不匹配`), JSON.stringify(operation));
    const failure = page.locator('.notifications-toasts .notification-toast')
      .filter({ hasText: `ui.preference-probe@${candidate.version}` });
    await expect(failure).toContainText('插件安装失败');
    await expect(failure).toContainText(active.gateway_id);
    await expect(failure).toContainText(operation.operation_id);
    await failure.hover();
    await failure.locator('.codicon-notifications-configure').click();
    await page.getByRole('menuitem', { name: '复制安全诊断', exact: true }).click();
    const diagnostic = await page.evaluate(() => navigator.clipboard.readText());
    assert(diagnostic.includes(`ui.preference-probe@${candidate.version}`));
    assert(diagnostic.includes(active.gateway_id));
    assert(diagnostic.includes(operation.operation_id));
    assert(diagnostic.includes(`${candidate.runtime} 运行时不匹配`));
    assert(diagnostic.includes(`package=${candidate.required}`));
    assert(diagnostic.includes(`gateway=${candidate.actual}`));
    assert(diagnostic.includes('完整插件 ZIP'));
    assert.equal((await gatewaySource()).jsonc, beforeInstall.jsonc);
    assert.deepEqual(await api('/api/gateway/service-plugins/status',
      { method: 'POST', body: { gateway_id: active.gateway_id } }), beforeInstallRuntime);
    await callRuntime(beforeInstallRuntime.plugins.find(item => item.binding.plugin_id === 'gateway-preference'));
    await page.evaluate(() => globalThis.workbench.commands.executeCommand('workbench.extensions.action.refreshExtension'));
    await expect(view.locator('.service-plugin-package')).toHaveCount(1);
    operation.bindingKept = true;
  }
  enterPhase('explicit-version-switch');
  for (const [index, path] of input.versionPaths.entries()) {
    await install();
    if (index === 0) {
      await pick('自有来源'); await pick('proof'); await inputQuick('ui.preference-probe');
      const installing = page.waitForRequest(request => request.method() === 'POST'
        && new URL(request.url()).pathname.endsWith('/service-plugins/install'));
      await pick('ui.preference-probe@1.1.0'); await pick('确认安装此制品');
      const request = (await installing).postDataJSON();
      assert.equal(request.gateway_id, active.gateway_id);
      assert.equal(request.source_id, 'proof'); assert.equal(request.catalog_revision, 'catalog-v1');
      assert.equal(request.source_base_url, input.sourceBaseUrl);
      assert.equal(request.source_query, 'ui.preference-probe'); assert.equal(request.source_cursor, undefined);
      assert.deepEqual(request.artifact, input.sourceArtifact);
      await expect.poll(() => installedVersions('ui.preference-probe')).toContain('1.1.0');
      result.sourceUpdate = await api('/api/gateway/service-plugins/install-operation',
        { method: 'POST', body: { gateway_id: active.gateway_id, operation_id: request.operation_id } });
      assert.equal(result.sourceUpdate.status, 'succeeded');
      assert.equal(result.sourceUpdate.artifact.digest, input.sourceArtifact.digest);
    } else { await pick('ZIP 文件'); await inputQuick(path); }
    await expect.poll(() => installedVersions('ui.preference-probe'))
      .toEqual(['1.0.0', '1.1.0', '2.0.0', '3.0.0'].slice(0, index + 2));
    await expect(packageGroup).toHaveCount(1);
  }
  assert.equal((await gatewaySource()).jsonc, beforeInstall.jsonc);
  assert.deepEqual(await api('/api/gateway/service-plugins/status', { method: 'POST', body: { gateway_id: active.gateway_id } }), beforeInstallRuntime);
  result.installKeptBindings = true;
  result.batchVersionPreservation = { confirmations: [], gateway: {}, workspace: {}, cleanup: false };
  const batchDialog = page.locator('.monaco-dialog-box');
  const runVersionBatch = async ({ scope, enabled, expectedBindings, excluded }) => {
    const operationLabel = enabled ? '全部启用此范围' : '全部停用此范围';
    await (await pluginPackageAction(page, packageGroup, operationLabel)).click({ delay: 150 });
    await expect(batchDialog).toBeVisible();
    const confirmation = await batchDialog.innerText();
    assert(confirmation.includes(`纳入：${expectedBindings.map(item => item.pluginId).join('、')}`), confirmation);
    assert(confirmation.includes(`绑定版本：${expectedBindings.map(item => `${item.pluginId}@${item.version}`).join('、')}`), confirmation);
    assert(confirmation.includes(`排除（固定范围不匹配）：${excluded}`), confirmation);
    result.batchVersionPreservation.confirmations.push({ scope, enabled,
      bindings: expectedBindings.map(item => `${item.pluginId}@${item.version}`), text: confirmation });
    await batchDialog.getByRole('button', { name: operationLabel, exact: true }).click();
    await expect(batchDialog).toContainText('插件批量操作结果', { timeout: 30_000 });
    const summary = await batchDialog.innerText();
    for (const item of expectedBindings) assert(summary.includes(`ui.preference-probe/${item.pluginId}@${item.version}`), summary);
    await batchDialog.locator('.dialog-buttons .monaco-button').first().click();
    await expect(batchDialog).toBeHidden();
  };
  const refreshPluginView = async () => {
    await page.evaluate(() => globalThis.workbench.commands.executeCommand('workbench.extensions.action.refreshExtension'));
    await expect(packageGroup).toBeVisible();
  };
  const reopenPluginFromSource = async pluginId => {
    // 候选未生效时，运行状态流不会刷新已打开详情的配置快照。
    await page.evaluate(() => globalThis.workbench.commands.executeCommand('workbench.action.closeAllEditors'));
    await expect(details).toHaveCount(0);
    await refreshPluginView();
    await openPlugin(pluginId);
  };

  enterPhase('gateway-batch-version-preservation');
  await selectPluginScope(page, 'gateway');
  const gatewayBatchBindings = [{ pluginId: 'gateway-preference', version: '1.0.0' }];
  const gatewayExcluded = 'workspace-preference（workspace）、workspace-guide（workspace）';
  await runVersionBatch({ scope: 'gateway', enabled: false, expectedBindings: gatewayBatchBindings,
    excluded: gatewayExcluded });
  const gatewayAfterBatchDisable = configuredGateway(await gatewaySource());
  assert.deepEqual(gatewayAfterBatchDisable, { package_id: 'ui.preference-probe',
    plugin_id: 'gateway-preference', package_version: '1.0.0', enabled: false });
  const gatewayStoppedByBatch = await runtimeSlot('gateway-preference');
  assert.equal(gatewayStoppedByBatch.binding.package_version, '1.0.0');
  assert.equal(gatewayStoppedByBatch.binding.enabled, false);
  assert.equal(gatewayStoppedByBatch.state, 'stopped');
  assert.equal(gatewayStoppedByBatch.instance, null);
  result.batchVersionPreservation.gateway.disabled = { bindingVersion: gatewayStoppedByBatch.binding.package_version,
    enabled: gatewayStoppedByBatch.binding.enabled, state: gatewayStoppedByBatch.state };
  await refreshPluginView();
  await runVersionBatch({ scope: 'gateway', enabled: true, expectedBindings: gatewayBatchBindings,
    excluded: gatewayExcluded });
  await expect.poll(async () => (await runtimeSlot('gateway-preference'))?.state).toBe('ready');
  const gatewayEnabledByBatch = await runtimeSlot('gateway-preference');
  assert.equal(gatewayEnabledByBatch.binding.package_version, '1.0.0');
  assert.equal(gatewayEnabledByBatch.binding.enabled, true);
  assert.deepEqual(configuredGateway(await gatewaySource()), { package_id: 'ui.preference-probe',
    plugin_id: 'gateway-preference', package_version: '1.0.0', enabled: true });
  const gatewayBatchEcho = await callRuntime(gatewayEnabledByBatch);
  result.batchVersionPreservation.gateway.enabled = { bindingVersion: gatewayEnabledByBatch.binding.package_version,
    enabled: gatewayEnabledByBatch.binding.enabled, state: gatewayEnabledByBatch.state, echoVersion: gatewayBatchEcho.version };

  enterPhase('workspace-batch-version-preservation');
  await pickWorkspace(workspaceName);
  await enable('workspace-preference', 'workspace_root_mutable_override', '确认保存工作区插件绑定',
    { expectedState: 'sleeping' });
  const sleepingPreference = await runtimeSlot('workspace-preference', active.workspace_id);
  assert.equal(sleepingPreference.state, 'sleeping');
  assert.equal(sleepingPreference.instance, null);
  const switchWorkspaceVersion = async (pluginId, version, expectedState) => {
    await openPlugin(pluginId, version);
    await details.getByRole('button', { name: '切换到此版本（保留开关）', exact: true }).click();
    await selectPluginSource(page, 'workspace_root_mutable_override');
    await expect(quick).toContainText(`切换至 ${version}，保留原开关`);
    const saved = page.waitForResponse(response => response.request().method() === 'PUT'
      && new URL(response.url()).pathname.endsWith('/config/sources/workspace_root_mutable_override'));
    await pick('确认保存工作区插件绑定');
    assert.equal((await saved).status(), 200);
    await expect.poll(async () => (await runtimeSlot(pluginId, active.workspace_id))?.state,
      { timeout: 30_000 }).toBe(expectedState);
    return runtimeSlot(pluginId, active.workspace_id);
  };
  const switchedSleepingPreference = await switchWorkspaceVersion('workspace-preference', '1.1.0', 'sleeping');
  assert.equal(switchedSleepingPreference.binding.package_version, '1.1.0');
  assert.equal(switchedSleepingPreference.binding.enabled, true);
  assert.equal(switchedSleepingPreference.state, 'sleeping');
  assert.equal(switchedSleepingPreference.instance, null);
  await enable('workspace-guide', 'workspace_root_mutable_override', '确认保存工作区插件绑定', { version: '1.1.0' });
  const inactiveGuide = await runtimeSlot('workspace-guide', active.workspace_id);
  assert.equal(inactiveGuide.binding.package_version, '1.1.0');
  assert.equal(inactiveGuide.declarative, true);
  assert.equal(inactiveGuide.state, 'stopped');
  assert.equal(inactiveGuide.instance, null);
  await activatePluginWorkspace(input.baseUrl, api, active);
  await expect.poll(async () => (await runtimeSlot('workspace-preference', active.workspace_id))?.state,
    { timeout: 30_000 }).toBe('ready');
  const workspaceBatchEchoBefore = await callRuntime(await runtimeSlot('workspace-preference', active.workspace_id));
  assert.equal(workspaceBatchEchoBefore.version, '1.1.0');
  const activePreferenceV1 = await switchWorkspaceVersion('workspace-preference', '1.0.0', 'ready');
  assert.equal(activePreferenceV1.state, 'ready');
  assert.equal(activePreferenceV1.binding.package_version, '1.0.0');
  assert.equal((await callRuntime(activePreferenceV1)).version, '1.0.0');
  assert.equal((await runtimeSlot('workspace-guide', active.workspace_id)).binding.package_version, '1.1.0');
  await refreshPluginView();
  const workspaceBatchBindings = [
    { pluginId: 'workspace-preference', version: '1.0.0' },
    { pluginId: 'workspace-guide', version: '1.1.0' },
  ];
  const workspaceExcluded = 'gateway-preference（gateway）';
  const workspaceSourceForBatch = () => api('/api/v1/config/sources/workspace_root_mutable_override', { headers: {
    'X-Backyard-Target-Gateway-Id': active.gateway_id, 'X-Backyard-Workspace-Id': active.workspace_id,
  } });
  const workspaceSourceBindings = async () => (await workspaceSourceForBatch()).source_effective.plugins.runtime.entries
    .filter(item => item.package_id === 'ui.preference-probe');
  const waitForWorkspaceBatch = async (enabled) => {
    await expect.poll(async () => (await workspaceSourceBindings()).map(item => [item.plugin_id, item.package_version, item.enabled]),
      { timeout: 15_000 }).toEqual(workspaceBatchBindings.map(item => [item.pluginId, item.version, enabled]));
    let slots;
    await expect.poll(async () => {
      const snapshot = await api('/api/gateway/service-plugins/status', { method: 'POST', body: { gateway_id: active.gateway_id } });
      const slotFor = pluginId => snapshot.plugins.find(item => item.binding.package_id === 'ui.preference-probe'
        && item.binding.plugin_id === pluginId && item.binding.workspace_id === active.workspace_id);
      const preference = slotFor('workspace-preference'), guide = slotFor('workspace-guide');
      slots = { preference, guide };
      return {
        preference: preference && [preference.binding.package_version, preference.binding.enabled, preference.state,
          preference.instance?.package_version ?? null],
        guide: guide && [guide.binding.package_version, guide.binding.enabled, guide.state, guide.declarative, guide.instance],
      };
    }, { timeout: 30_000 }).toEqual({
      preference: ['1.0.0', enabled, enabled ? 'ready' : 'stopped', enabled ? '1.0.0' : null],
      guide: ['1.1.0', enabled, 'stopped', true, null],
    });
    return slots;
  };
  await runVersionBatch({ scope: 'workspace', enabled: false, expectedBindings: workspaceBatchBindings,
    excluded: workspaceExcluded });
  const { preference: workspaceStoppedByBatch, guide: guideStoppedByBatch } = await waitForWorkspaceBatch(false);
  await expect.poll(guideEntries).toEqual([]);
  result.batchVersionPreservation.workspace.disabled = { preferenceVersion: workspaceStoppedByBatch.binding.package_version,
    preferenceEnabled: workspaceStoppedByBatch.binding.enabled, preferenceState: workspaceStoppedByBatch.state,
    guideVersion: guideStoppedByBatch.binding.package_version, guideEnabled: guideStoppedByBatch.binding.enabled,
    guideState: guideStoppedByBatch.state,
    guideDeclarative: guideStoppedByBatch.declarative, guideInstance: guideStoppedByBatch.instance };
  await refreshPluginView();
  await runVersionBatch({ scope: 'workspace', enabled: true, expectedBindings: workspaceBatchBindings,
    excluded: workspaceExcluded });
  const { preference: workspaceEnabledByBatch, guide: guideEnabledByBatch } = await waitForWorkspaceBatch(true);
  const workspaceBatchEcho = await callRuntime(workspaceEnabledByBatch);
  assert.equal(workspaceBatchEcho.version, '1.0.0');
  await expect.poll(async () => (await guideEntries()).map(entry => entry.plugin.package_version)).toEqual(['1.1.0']);
  result.batchVersionPreservation.workspace.enabled = { preferenceVersion: workspaceEnabledByBatch.binding.package_version,
    preferenceEnabled: workspaceEnabledByBatch.binding.enabled, preferenceState: workspaceEnabledByBatch.state,
    preferenceEchoVersion: workspaceBatchEcho.version, guideVersion: guideEnabledByBatch.binding.package_version,
    guideEnabled: guideEnabledByBatch.binding.enabled, guideDeclarative: guideEnabledByBatch.declarative,
    guideState: guideEnabledByBatch.state, guideInstance: guideEnabledByBatch.instance };

  await openPlugin('workspace-guide', '1.1.0');
  await (await pluginDetailAction(page, details, '解除此范围绑定')).click({ delay: 150 });
  await selectPluginSource(page, 'workspace_root_mutable_override'); await pick('确认保存工作区插件绑定');
  await expect.poll(() => runtimeSlot('workspace-guide', active.workspace_id)).toBeUndefined();
  await expect.poll(guideEntries).toEqual([]);
  await refreshPluginView();
  await unbind('workspace-preference', 'workspace_root_mutable_override', '确认保存工作区插件绑定');
  await expect.poll(() => runtimeSlot('workspace-preference', active.workspace_id)).toBeUndefined();
  assert.deepEqual(await workspaceSourceBindings(), []);
  result.batchVersionPreservation.cleanup = true;
  await selectPluginScope(page, 'gateway');
  await refreshPluginView();

  const openVersion = version => openPlugin('gateway-preference', version);
  const switchVersion = async (version, enabled) => {
    await openVersion(version);
    await expect(details.locator('.service-plugin-detail-actions').getByRole('button', { name: /^管理 / })).toHaveCount(0);
    await details.getByRole('button', { name: '切换到此版本（保留开关）', exact: true }).click();
    await expect(quick).toContainText(`切换至 ${version}，保留原开关`);
    const saved = page.waitForResponse(response => response.request().method() === 'PUT'
      && new URL(response.url()).pathname.endsWith('/config/sources/gateway_local_mutable_override'));
    await pick('确认保存Gateway插件绑定');
    assert.equal((await saved).status(), 200);
    await expect(details.getByLabel('插件配置与运行版本')).toHaveAttribute('title', new RegExp(`配置：${enabled ? '启用' : '停用'} @${version.replaceAll('.', '\\.')}\\s`));
    const slot = await runtimeSlot('gateway-preference');
    if (enabled) { await callRuntime(slot); result.runtimeVersions.push(slot.instance.package_version); }
    else { assert.equal(slot.state, 'stopped'); assert.equal(slot.instance, null); }
    assert.deepEqual(configuredGateway(await gatewaySource()), { package_id: 'ui.preference-probe', plugin_id: 'gateway-preference',
      package_version: version, enabled });
  };
  await switchVersion('1.1.0', true);
  await switchVersion('1.0.0', true);
  const beforeInvalid = await gatewaySource(), writesBeforeInvalid = sourceWriteRequestCount;
  await openVersion('2.0.0');
  await details.getByRole('button', { name: '切换到此版本（保留开关）', exact: true }).click();
  await expect(page.locator('.notifications-toasts')).toContainText('未提交');
  await expect(quick).not.toBeVisible();
  assert.equal(sourceWriteRequestCount, writesBeforeInvalid);
  assert.equal((await gatewaySource()).jsonc, beforeInvalid.jsonc);
  assert.equal((await runtimeSlot('gateway-preference')).binding.package_version, '1.0.0');
  result.invalidVersionKeptBinding = true;
  enterPhase('failed-version-and-explicit-retry');
  const beforeFailedSwitch = await runtimeSlot('gateway-preference');
  await openVersion('3.0.0');
  await details.getByRole('button', { name: '切换到此版本（保留开关）', exact: true }).click();
  const failedVersionSave = page.waitForResponse(response => response.request().method() === 'PUT'
    && new URL(response.url()).pathname.endsWith('/config/sources/gateway_local_mutable_override'));
  await pick('确认保存Gateway插件绑定');
  assert.equal((await failedVersionSave).status(), 200);
  await expect(details.getByLabel('插件配置与运行版本')).toHaveAttribute('title', /配置：启用 @3\.0\.0/);
  await expect(details.getByLabel('插件配置与运行版本')).toHaveAttribute('title', /实际：失败/);
  await expect(details.getByLabel('插件运行失败原因')).toContainText('启动实例失败');
  await expect(details.getByLabel('插件运行失败原因')).toContainText('ready 身份');
  result.failedVersion = await runtimeSlot('gateway-preference');
  assert.equal(result.failedVersion.binding.package_version, '3.0.0');
  assert.equal(result.failedVersion.binding.enabled, true);
  assert.equal(result.failedVersion.state, 'failed');
  assert.equal(result.failedVersion.instance, null);
  const oldBinding = beforeFailedSwitch.binding, oldInstance = beforeFailedSwitch.instance;
  await api(`/api/gateway/service-plugins/${oldBinding.package_id}/${oldBinding.plugin_id}/instances/${oldInstance.instance_id}/services/echo/value?package_version=${oldBinding.package_version}`,
    {}, true, 409);
  result.exitedPids.push(oldInstance.process_id);
  await details.locator('.service-plugin-diagnostics > summary').click();
  await details.getByRole('button', { name: '查看实例日志', exact: true }).click();
  const output = page.locator('.part.panel .output-view .view-lines');
  await expect(output).toBeVisible();
  await expect.poll(async () => (await output.innerText()).replace(/\s/g, '')).toContain('Uvicornrunning');
  await page.evaluate(() => globalThis.workbench.commands.executeCommand('workbench.extensions.action.refreshExtension'));
  await expect(details.getByLabel('插件运行失败原因')).toContainText('启动实例失败');
  const afterFailedReads = await runtimeSlot('gateway-preference');
  assert.deepEqual(afterFailedReads, result.failedVersion, '刷新与状态读取不能回滚旧版或自动重试');
  const explicitlyRetried = page.waitForResponse(response => response.request().method() === 'POST'
    && new URL(response.url()).pathname.endsWith('/service-plugins/restart'));
  await details.getByRole('button', { name: '重试启动', exact: true }).click({ delay: 150 });
  assert.equal((await explicitlyRetried).status(), 200);
  result.explicitRetry = await runtimeSlot('gateway-preference');
  assert.equal(result.explicitRetry.binding.package_version, '3.0.0');
  await callRuntime(result.explicitRetry);
  await expect(details.getByLabel('插件配置与运行版本')).toHaveAttribute('title', /实际：已就绪 @3\.0\.0/);
  await expect(details.getByLabel('插件运行失败原因')).toBeHidden();
  // 旧 `/status` 快照保持 ready；真实配置停用后，打开的视图必须由共享 WebSocket 显示 stopped。
  const staleStatusEnvelope = await api('/api/gateway/service-plugins/status',
    { method: 'POST', body: { gateway_id: active.gateway_id } }, true);
  const staleStatusSlot = staleStatusEnvelope.data.plugins.find(item => item.binding?.plugin_id === 'gateway-preference');
  assert.equal(staleStatusSlot?.state, 'ready');
  assert.equal(staleStatusSlot?.binding?.package_version, '3.0.0');
  let staleStatusResponses = 0;
  const runtimeStatusSnapshotUrl = url => url.pathname === '/api/gateway/service-plugins/status';
  await page.route(runtimeStatusSnapshotUrl, async route => {
    const requestId = `plugin-ui-stale-status-${++staleStatusResponses}`;
    await route.fulfill({ status: 200, contentType: 'application/json', headers: { 'X-Request-ID': requestId },
      body: JSON.stringify({ ...staleStatusEnvelope, request_id: requestId }) });
  });
  const setGatewayPluginEnabled = async enabled => {
    const document = await gatewaySource();
    const source = parseJsonc(document.jsonc);
    const binding = source.settings.gateway.plugins.runtime.entries.find(item =>
      item.package_id === 'ui.preference-probe' && item.plugin_id === 'gateway-preference');
    assert(binding);
    binding.enabled = enabled;
    return api('/api/gateway/config/sources/gateway_local_mutable_override', { method: 'PUT', body: {
      gateway_id: active.gateway_id, source_key: 'gateway_local_mutable_override', jsonc: JSON.stringify(source),
      base_file_digest: document.file_digest, base_layer_revision: document.layer_revision,
      base_layer_digest: document.layer_digest, expected_active_revision: document.active_revision,
      expected_active_digest: document.active_digest,
      idempotency_key: `plugin-ui-status-realtime-${enabled ? 'enable' : 'disable'}-${Date.now()}`,
    } });
  };
  const snapshotsBefore = new Set([...pluginStatusSubscriptions.values()].flatMap(subscription => subscription.snapshots));
  const disabledByConfig = await setGatewayPluginEnabled(false);
  assert.equal(disabledByConfig.edit.state, 'active');
  await expect(details.getByLabel('插件配置与运行版本')).toHaveAttribute('title', /实际：已停止/);
  const staleStatusRead = await runtimeSlot('gateway-preference');
  assert.equal(staleStatusRead.state, 'ready', '固定的 /status 旧快照仍应是 ready');
  assert.equal(staleStatusResponses, 1);
  await expect(details.getByLabel('插件配置与运行版本'),
    '页面运行状态应采用已到达的实时快照').toHaveAttribute('title', /实际：已停止/);
  assert([...pluginStatusSubscriptions.values()].flatMap(subscription => subscription.snapshots).some(snapshot =>
    !snapshotsBefore.has(snapshot) && snapshot.plugins.some(slot =>
      slot.binding.plugin_id === 'gateway-preference' && slot.binding.package_version === '3.0.0'
      && slot.state === 'stopped')));
  await page.unroute(runtimeStatusSnapshotUrl);
  // 外部停用后，已打开详情的动作也必须更新；旧“停用”闭包不能覆盖这次权威变更。
  await expect(details.getByRole('button', { name: '停用此范围', exact: true })).toHaveCount(0);
  await expect(await pluginDetailAction(page, details, '重启实例')).toHaveCount(0);
  await page.keyboard.press('Escape');
  const enableAfterExternalChange = details.getByRole('button', { name: '启用此范围', exact: true });
  await expect(enableAfterExternalChange).toBeVisible();
  const sourceReadsBeforeEnable = sourceWriteRequestCount;
  await enableAfterExternalChange.click();
  await pick('确认保存Gateway插件绑定');
  await expect(quick).not.toBeVisible();
  assert.equal(sourceWriteRequestCount, sourceReadsBeforeEnable + 1);
  await expect(details.getByLabel('插件配置与运行版本')).toHaveAttribute('title', /实际：已就绪 @3\.0\.0/);
  await expect(details.getByRole('button', { name: '停用此范围', exact: true })).toBeVisible();
  result.externalBindingActionsUpdated = true;
  result.runtimeStatusRealtime = { path: pluginStatusPath, staleStatus: staleStatusSlot.state,
    stalePollState: staleStatusRead.state, renderedState: 'stopped', staleResponses: staleStatusResponses,
    configurationOwner: 'gateway_local_mutable_override' };
  await switchVersion('1.0.0', true);
  await openVersion('1.0.0');
  await details.getByRole('button', { name: '停用此范围', exact: true }).click();
  await pick('确认保存Gateway插件绑定');
  await expect(details.getByRole('button', { name: '启用此范围', exact: true })).toBeVisible();
  result.exitedPids.push(beforeInstallRuntime.plugins.find(item => item.binding.plugin_id === 'gateway-preference').instance.process_id);
  const disabledUninstall = page.waitForResponse(response => response.request().method() === 'POST'
    && new URL(response.url()).pathname.endsWith('/service-plugins/uninstall'));
  await confirmPackageUninstall(page, packageGroup, '1.0.0', { multipleVersions: true });
  assert.equal((await disabledUninstall).status(), 409);
  assert.equal((await runtimeSlot('gateway-preference')).binding.enabled, false);
  result.closedBindingBlockedUninstall = true;
  await switchVersion('1.1.0', false);
  await switchVersion('1.0.0', false);
  result.disabledVersionStayedDisabled = true;

  enterPhase('declarative-skill-lifecycle');
  await pickWorkspace(workspaceName);
  await enable('workspace-guide', 'workspace_root_mutable_override', '确认保存工作区插件绑定');
  await expect(await pluginDetailAction(page, details, '重启实例')).toHaveCount(0);
  await page.keyboard.press('Escape');
  await expect(details.getByLabel('插件配置与运行版本')).toHaveAttribute('title', '配置：启用 @1.0.0 · 声明式，无运行实例');
  const firstGuide = await readGuide('1.0.0');
  await openPlugin('workspace-guide', '1.1.0');
  await details.getByRole('button', { name: '切换到此版本（保留开关）', exact: true }).click();
  await selectPluginSource(page, 'workspace_root_mutable_override');
  const [guideSaved] = await Promise.all([
    page.waitForResponse(response => response.request().method() === 'PUT'
      && new URL(response.url()).pathname === '/api/v1/config/sources/workspace_root_mutable_override'),
    pick('确认保存工作区插件绑定'),
  ]);
  assert.equal(guideSaved.status(), 200, await guideSaved.text());
  const guideSaveReceipt = await guideSaved.json();
  assert.equal(guideSaveReceipt.request_id, guideSaved.headers()['x-request-id']);
  result.declarativeVersionSave = { request_id: guideSaveReceipt.request_id,
    edit: guideSaveReceipt.data.edit, binding: guideSaveReceipt.data.source_effective.plugins.runtime.entries
      .find(item => item.package_id === 'ui.preference-probe' && item.plugin_id === 'workspace-guide') };
  assert.equal(guideSaveReceipt.data.workspace_id, active.workspace_id);
  assert.equal(result.declarativeVersionSave.binding?.package_version, '1.1.0');
  await expect(details.getByLabel('插件配置与运行版本')).toHaveAttribute('title', /配置：启用 @1\.1\.0/);
  const updatedGuide = await readGuide('1.1.0');
  assert.equal(firstGuide.display_uri, updatedGuide.display_uri);
  assert.equal(firstGuide.bindingUri, updatedGuide.bindingUri);
  assert.notEqual(firstGuide.bindingRevision, updatedGuide.bindingRevision);
  await api(`${skillSourcePath}/navigation`, { method: 'POST',
    body: { uri: firstGuide.display_uri, binding_revision: firstGuide.bindingRevision, operation: 'read' } }, true, 404);
  await details.getByRole('button', { name: '停用此范围', exact: true }).click();
  await selectPluginSource(page, 'workspace_root_mutable_override'); await pick('确认保存工作区插件绑定');
  await expect(details.getByRole('button', { name: '启用此范围', exact: true })).toBeVisible();
  await expect.poll(guideEntries).toEqual([]);
  const stoppedGuide = await runtimeSlot('workspace-guide', active.workspace_id);
  assert.equal(stoppedGuide.binding.enabled, false);
  assert.equal(stoppedGuide.instance, null);
  assert.equal(stoppedGuide.binding_uri, firstGuide.bindingUri);
  await page.evaluate(() => globalThis.workbench.commands.executeCommand('workbench.action.closeAllEditors'));
  await page.evaluate(uri => globalThis.workbench.commands.executeCommand('workbench.action.quickOpen', uri), firstGuide.bindingUri);
  const guideLink = quick.locator(`[data-quick-input-id="link:${firstGuide.bindingUri}"]`);
  await expect(guideLink).toBeVisible();
  await guideLink.click();
  await expect(details).toHaveAttribute('data-plugin-id', 'workspace-guide');
  await expect(details.locator('.title .version')).toHaveText('1.1.0');
  await expect(details.getByRole('button', { name: '启用此范围', exact: true })).toBeVisible();
  await (await pluginDetailAction(page, details, '复制 URI')).click();
  await expect.poll(() => page.evaluate(() => navigator.clipboard.readText())).toBe(firstGuide.bindingUri);
  result.stableBindingUri = firstGuide.bindingUri;
  await api(`${skillSourcePath}/navigation`, { method: 'POST',
    body: { uri: updatedGuide.display_uri, operation: 'read' } }, true, 404);
  const guideUninstall = page.waitForResponse(response => response.request().method() === 'POST'
    && new URL(response.url()).pathname.endsWith('/service-plugins/uninstall'));
  await confirmPackageUninstall(page, packageGroup, '1.1.0', { multipleVersions: true });
  const guideConflict = await guideUninstall;
  assert.equal(guideConflict.status(), 409);
  const guideConflictBody = await guideConflict.json();
  assert.equal(guideConflictBody.request_id, guideConflict.headers()['x-request-id']);
  assert.match(JSON.stringify(guideConflictBody), new RegExp(`workspace-configuration:${active.workspace_id}:workspace-guide`));
  await (await pluginDetailAction(page, details, '解除此范围绑定')).click({ delay: 150 });
  await selectPluginSource(page, 'workspace_root_mutable_override'); await pick('确认保存工作区插件绑定');
  await expect(details.getByLabel('插件配置与运行版本')).toHaveAttribute('title', /配置：未绑定/);
  await expect.poll(() => runtimeSlot('workspace-guide', active.workspace_id)).toBeUndefined();
  assert.equal((await runtimeSlot('gateway-preference')).binding.enabled, false);
  result.declarativeSkillLoop = true;
  await selectPluginScope(page, 'gateway');
  enterPhase('explicit-version-switch');
  for (const version of ['1.1.0', '2.0.0', '3.0.0']) {
    await confirmPackageUninstall(page, packageGroup, version, { multipleVersions: true });
    await expect.poll(() => installedVersions('ui.preference-probe')).not.toContain(version);
  }
  await enable('gateway-preference', 'gateway_local_mutable_override', '确认保存Gateway插件绑定');
  result.explicitVersionSwitch = true;

  await pickWorkspace(workspaceName);
  await expect(view.getByRole('listitem', { name: '工作区偏好', exact: true })).toBeVisible();
  await enable('workspace-preference', 'workspace_root_mutable_override', '确认保存工作区插件绑定');
  await verifyScopeReads('workspace');

  await expect.poll(async () => (await runtimeSlot('workspace-preference', active.workspace_id))?.state).toBe('ready');
  const workspaceReady = await runtimeSlot('workspace-preference', active.workspace_id); await callRuntime(workspaceReady);
  enterPhase('workspace-pending-expectation');
  const workspaceSourcePath = '/api/v1/config/sources/workspace_root_mutable_override';
  const workspaceHeaders = { 'X-Backyard-Target-Gateway-Id': active.gateway_id,
    'X-Backyard-Workspace-Id': active.workspace_id };
  const originalWorkspaceSource = await api(workspaceSourcePath, { headers: workspaceHeaders });
  const pendingSource = parseJsonc(originalWorkspaceSource.jsonc);
  const pendingWorkspace = pendingSource.settings.workspace;
  pendingWorkspace.plugins.runtime.entries.find(binding => binding.package_id === 'ui.preference-probe'
    && binding.plugin_id === 'workspace-preference').enabled = false;
  pendingWorkspace.mcp ??= {};
  pendingWorkspace.mcp.supervision = { ...(pendingWorkspace.mcp.supervision ?? {}),
    sealed_call_timeout_seconds: originalWorkspaceSource.effective.mcp.supervision.sealed_call_timeout_seconds + 1 };
  const saveWorkspaceSource = async (document, jsonc, suffix) => api(workspaceSourcePath, {
    method: 'PUT', headers: workspaceHeaders, body: {
      gateway_id: active.gateway_id, workspace_id: active.workspace_id, source_key: 'workspace_root_mutable_override',
      jsonc, base_file_digest: document.file_digest, base_layer_revision: document.layer_revision,
      base_layer_digest: document.layer_digest, expected_active_revision: document.active_revision,
      expected_active_digest: document.active_digest, idempotency_key: `plugin-ui-workspace-pending-${suffix}-${Date.now()}`,
    },
  });
  const pendingWorkspaceSource = await saveWorkspaceSource(originalWorkspaceSource, JSON.stringify(pendingSource), 'save');
  assert.equal(pendingWorkspaceSource.edit.state, 'pending_restart');
  assert.equal(pendingWorkspaceSource.effective.plugins.runtime.entries.find(binding =>
    binding.package_id === 'ui.preference-probe' && binding.plugin_id === 'workspace-preference').enabled, true);
  assert.equal(pendingWorkspaceSource.source_effective.plugins.runtime.entries.find(binding =>
    binding.package_id === 'ui.preference-probe' && binding.plugin_id === 'workspace-preference').enabled, false);
  await reopenPluginFromSource('workspace-preference');
  await expect(details.getByLabel('插件配置与运行版本')).toHaveAttribute('title', /配置：待重启停用 · 实际：已就绪 @1\.0\.0/);
  await expect(details.getByLabel('插件配置与运行版本')).toHaveAttribute('title', /实际：已就绪 @1\.0\.0/);
  await expect(details.getByRole('button', { name: '启用此范围', exact: true })).toBeVisible();
  await expect(await pluginDetailAction(page, details, '重启实例')).toHaveCount(0);
  await page.keyboard.press('Escape');
  assert.equal((await runtimeSlot('workspace-preference', active.workspace_id)).instance.instance_id,
    workspaceReady.instance.instance_id, 'pending 停用不能被伪报为 active 或关闭原实例');
  await callRuntime(workspaceReady);
  result.workspacePendingExpectation = { candidateRef: pendingWorkspaceSource.status.candidate_ref,
    sourceEnabled: false, activeEnabled: true, instanceId: workspaceReady.instance.instance_id };
  await api(`/api/v1/config/pending/discard?${new URLSearchParams({ candidate_ref: pendingWorkspaceSource.status.candidate_ref })}`, {
    method: 'POST', headers: workspaceHeaders, body: { expected_active_revision: pendingWorkspaceSource.active_revision,
      expected_active_digest: pendingWorkspaceSource.active_digest },
  });
  const discardedWorkspaceSource = await api(workspaceSourcePath, { headers: workspaceHeaders });
  const restoredWorkspaceSource = await saveWorkspaceSource(discardedWorkspaceSource, originalWorkspaceSource.jsonc, 'restore');
  assert.equal(restoredWorkspaceSource.edit.state, 'active');
  await reopenPluginFromSource('workspace-preference');
  await expect(details.getByLabel('插件配置与运行版本')).toHaveAttribute('title', /配置：启用 @1\.0\.0/);
  assert.equal((await runtimeSlot('workspace-preference', active.workspace_id)).instance.instance_id, workspaceReady.instance.instance_id);
  enterPhase('gateway-pending-expectation');
  const gatewayPendingReady = await runtimeSlot('gateway-preference'); await callRuntime(gatewayPendingReady);
  const originalGatewaySource = await gatewaySource();
  const pendingGateway = parseJsonc(originalGatewaySource.jsonc);
  const pendingGatewayBinding = pendingGateway.settings.gateway.plugins.runtime.entries.find(binding =>
    binding.package_id === 'ui.preference-probe' && binding.plugin_id === 'gateway-preference');
  assert(pendingGatewayBinding?.enabled);
  pendingGatewayBinding.enabled = false;
  const healthTimeoutBefore = originalGatewaySource.effective.runtime.gateway.process.health.request_timeout_seconds;
  assert.equal(typeof healthTimeoutBefore, 'number');
  // Gateway schema 将此健康策略路径声明为 restart_gateway；候选仍由原 source writer 接纳。
  pendingGateway.settings.gateway.runtime ??= {};
  pendingGateway.settings.gateway.runtime.gateway ??= {};
  pendingGateway.settings.gateway.runtime.gateway.process ??= {};
  pendingGateway.settings.gateway.runtime.gateway.process.health ??= {};
  pendingGateway.settings.gateway.runtime.gateway.process.health.request_timeout_seconds = healthTimeoutBefore + 1;
  const saveGatewaySource = (document, jsonc, suffix) => api('/api/gateway/config/sources/gateway_local_mutable_override', {
    method: 'PUT', body: { gateway_id: active.gateway_id, source_key: 'gateway_local_mutable_override', jsonc,
      base_file_digest: document.file_digest, base_layer_revision: document.layer_revision,
      base_layer_digest: document.layer_digest, expected_active_revision: document.active_revision,
      expected_active_digest: document.active_digest, idempotency_key: `plugin-ui-gateway-pending-${suffix}-${Date.now()}` },
  });
  const pendingGatewaySource = await saveGatewaySource(originalGatewaySource, JSON.stringify(pendingGateway), 'save');
  assert.equal(pendingGatewaySource.edit.state, 'pending_restart');
  assert.equal(pendingGatewaySource.source_effective.plugins.runtime.entries.find(binding =>
    binding.package_id === 'ui.preference-probe' && binding.plugin_id === 'gateway-preference').enabled, false);
  assert.equal(pendingGatewaySource.effective.plugins.runtime.entries.find(binding =>
    binding.package_id === 'ui.preference-probe' && binding.plugin_id === 'gateway-preference').enabled, true);
  assert.equal(pendingGatewaySource.source_effective.runtime.gateway.process.health.request_timeout_seconds,
    healthTimeoutBefore + 1);
  assert.equal(pendingGatewaySource.effective.runtime.gateway.process.health.request_timeout_seconds, healthTimeoutBefore);
  await selectPluginScope(page, 'gateway');
  await expect(view.locator('.service-plugin-package')).toBeVisible();
  await reopenPluginFromSource('gateway-preference');
  await expect(details.getByLabel('插件配置与运行版本')).toHaveAttribute('title', /配置：停用 @1\.0\.0/);
  await expect(details.getByLabel('插件配置与运行版本')).toHaveAttribute('title', /实际：已就绪 @1\.0\.0/);
  await expect(details.getByRole('button', { name: '启用此范围', exact: true })).toBeVisible();
  await expect(await pluginDetailAction(page, details, '重启实例')).toHaveCount(0);
  await page.keyboard.press('Escape');
  const gatewayPendingSlot = await runtimeSlot('gateway-preference');
  assert.equal(gatewayPendingSlot.binding.enabled, true);
  assert.equal(gatewayPendingSlot.state, 'ready');
  assert.equal(gatewayPendingSlot.instance.instance_id, gatewayPendingReady.instance.instance_id);
  await callRuntime(gatewayPendingReady);
  result.gatewayPendingExpectation = { candidateRef: pendingGatewaySource.status.candidate_ref,
    policyPath: 'runtime.gateway.process.health.request_timeout_seconds',
    policyBefore: healthTimeoutBefore, policyCandidate: healthTimeoutBefore + 1,
    sourceEnabled: false, activeEnabled: true, instanceId: gatewayPendingReady.instance.instance_id };
  const discardedGatewayStatus = await api(`/api/gateway/config/discard-restart?${new URLSearchParams({ candidate_ref: pendingGatewaySource.status.candidate_ref })}`, {
    method: 'POST', body: { expected_active_revision: pendingGatewaySource.active_revision,
      expected_active_digest: pendingGatewaySource.active_digest },
  });
  assert.equal(discardedGatewayStatus.restart_required, false);
  const discardedGatewaySource = await gatewaySource();
  const restoredGatewaySource = await saveGatewaySource(discardedGatewaySource, originalGatewaySource.jsonc, 'restore');
  assert.equal(restoredGatewaySource.edit.state, 'active');
  assert.equal(restoredGatewaySource.jsonc, originalGatewaySource.jsonc);
  assert.equal((await runtimeSlot('gateway-preference')).instance.instance_id, gatewayPendingReady.instance.instance_id);
  await callRuntime(gatewayPendingReady);
  await reopenPluginFromSource('gateway-preference');
  await expect(details.getByLabel('插件配置与运行版本')).toHaveAttribute('title', /配置：启用 @1\.0\.0/);
  await expect(details.getByLabel('插件配置与运行版本')).toHaveAttribute('title', /实际：已就绪 @1\.0\.0/);
  await expect(await pluginDetailAction(page, details, '重启实例')).toBeVisible();
  await page.keyboard.press('Escape');
  enterPhase('runtime-reload-and-independent-restart');
  let gatewayReady = await runtimeSlot('gateway-preference'); await callRuntime(gatewayReady);
  assert.notEqual(gatewayReady.instance.process_id, workspaceReady.instance.process_id);
  await reloadWorkbench();
  assert.equal((await runtimeSlot('gateway-preference')).instance.instance_id, gatewayReady.instance.instance_id);
  assert.equal((await runtimeSlot('workspace-preference', active.workspace_id)).instance.instance_id, workspaceReady.instance.instance_id);
  await selectPluginScope(page, 'gateway');
  await openPlugin('gateway-preference');
  const gatewayRestarted = page.waitForResponse(response => response.request().method() === 'POST'
    && new URL(response.url()).pathname.endsWith('/service-plugins/restart'));
  await (await pluginDetailAction(page, details, '重启实例')).click({ delay: 150 });
  const gatewayRestartResponse = await gatewayRestarted;
  assert.equal(gatewayRestartResponse.status(), 200);
  const gatewayRestart = await runtimeSlot('gateway-preference');
  assert.notEqual(gatewayRestart.instance.instance_id, gatewayReady.instance.instance_id);
  await callRuntime(gatewayRestart);
  assert.equal((await runtimeSlot('workspace-preference', active.workspace_id)).instance.instance_id, workspaceReady.instance.instance_id);
  result.exitedPids.push(gatewayReady.instance.process_id);
  result.gatewayRestartedIndependently = true;
  gatewayReady = gatewayRestart;
  await pickWorkspace(workspaceName);
  await openPlugin('workspace-preference');
  const restarted = page.waitForResponse(response => response.request().method() === 'POST' && new URL(response.url()).pathname.endsWith('/service-plugins/restart'));
  await (await pluginDetailAction(page, details, '重启实例')).click({ delay: 150 }); assert.equal((await restarted).status(), 200);
  const workspaceRestart = await runtimeSlot('workspace-preference', active.workspace_id);
  assert.notEqual(workspaceRestart.instance.instance_id, workspaceReady.instance.instance_id); await callRuntime(workspaceRestart);
  assert.equal((await runtimeSlot('gateway-preference')).instance.instance_id, gatewayReady.instance.instance_id);
  result.exitedPids.push(workspaceReady.instance.process_id);
  result.reloadKeptInstances = true;
  result.configOwners.push('workspace');
  await editParameters('workspace_root_mutable_override', '确认保存工作区插件参数', '工作区独立参数');
  await setSecret('workspace-preference', 'workspace_root_mutable_override',
    'workspace-secret-sentinel', true);
  const gatewayDocument = await api('/api/gateway/config/sources/gateway_mutable_override');
  const workspaceDocument = await api(`/api/v1/workspaces/${active.workspace_id}/config/sources/workspace_root_mutable_override`,
    { headers: { 'X-Backyard-Workspace-Id': active.workspace_id } });
  assert(!Object.hasOwn(gatewayDocument.effective.plugins, 'configuration'));
  assert.equal(gatewayDocument.source_effective.plugins.configuration.values['ui.preference-probe']['gateway-preference'].label, 'Gateway 独立参数');
  assert.equal(workspaceDocument.effective.plugins.configuration.values['ui.preference-probe']['workspace-preference'].label, '工作区独立参数');
  assert.equal(workspaceDocument.effective.plugins.configuration.values['ui.preference-probe']['workspace-preference'].credential.kind, 'plugin_secret');
  assert.equal(gatewayDocument.source_effective.plugins.configuration.values['ui.preference-probe']['gateway-preference'].credential, undefined);
  assert.equal(result.privateInputWrites.length, 2);
  assert.ok(result.privateInputWrites.every(write => write.status === 200 && write.returnedReference
    && write.packageVersion === '1.0.0' && write.sourceKey === (write.workspaceId ? 'workspace_root_mutable_override' : 'gateway_mutable_override')
    && write.parameterPointer === '/credential'));
  assert.ok(result.configWrites.every(write => !write.body?.includes('gateway-secret-sentinel')
    && !write.body?.includes('workspace-secret-sentinel')));
  result.parametersEdited = true;

  await selectPluginScope(page, 'defaults');
  await expect(view.getByRole('listitem', { name: '工作区偏好', exact: true })).toBeVisible();
  await verifyScopeReads('defaults');
  const existingBeforeDefaults = await runtimeSlot('workspace-preference', active.workspace_id);
  const gatewayBeforeDefaults = await runtimeSlot('gateway-preference');
  await enable('workspace-preference', 'gateway_mutable_override', '确认保存Gateway新工作区模板', { scope: 'defaults' });
  result.configOwners.push('defaults');
  assert.deepEqual(new Set(result.configOwners), new Set(['gateway', 'workspace', 'defaults']));
  assert.equal((await runtimeSlot('workspace-preference', active.workspace_id)).instance.instance_id, existingBeforeDefaults.instance.instance_id);
  assert.equal((await runtimeSlot('gateway-preference')).instance.instance_id, gatewayBeforeDefaults.instance.instance_id);

  enterPhase('create-from-defaults');
  // 使用真实创建入口生成目录、身份、创建 intent 和配置交接，不由测试预写绑定。
  const createWorkspace = async (rootPath, name) => {
    const directory = await api('/api/gateway/managed-workspaces', { method: 'POST',
      body: { root_path: rootPath, name, create_directory: true } });
    const created = directory.items.find(item => item.name === name && item.gateway_id === active.gateway_id);
    assert(created, JSON.stringify(directory));
    return created;
  };
  const workspaceSource = workspaceId => api(`/api/v1/workspaces/${workspaceId}/config/sources/workspace_root_mutable_override`,
    { headers: { 'X-Backyard-Workspace-Id': workspaceId } });
  const created = await createWorkspace(input.newWorkspacePath, 'Plugin Defaults Created');
  result.newWorkspace = { gateway_id: created.gateway_id, workspace_id: created.workspace_id };
  await expect.poll(async () => (await runtimeSlot('workspace-preference', created.workspace_id))?.state,
    { timeout: 30_000 }).toBe('sleeping');
  await activatePluginWorkspace(input.baseUrl, api, created);
  await expect.poll(async () => (await runtimeSlot('workspace-preference', created.workspace_id))?.state,
    { timeout: 30_000 }).toBe('ready');
  const createdRuntime = await runtimeSlot('workspace-preference', created.workspace_id);
  await callRuntime(createdRuntime);
  assert.notEqual(createdRuntime.instance.instance_id, existingBeforeDefaults.instance.instance_id);
  assert.notEqual(createdRuntime.instance.process_id, existingBeforeDefaults.instance.process_id);
  assert.deepEqual((await workspaceSource(created.workspace_id)).effective.plugins.runtime.entries,
    [{ package_id: 'ui.preference-probe', plugin_id: 'workspace-preference', package_version: '1.0.0', enabled: true }]);
  assert.equal((await workspaceSource(active.workspace_id)).jsonc, workspaceDocument.jsonc);
  assert.equal((await runtimeSlot('workspace-preference', active.workspace_id)).instance.instance_id, existingBeforeDefaults.instance.instance_id);
  result.defaultsCreatedIndependentInstance = true;

  await unbind('workspace-preference', 'gateway_mutable_override', '确认保存Gateway新工作区模板', undefined, 'defaults');
  assert.equal((await runtimeSlot('workspace-preference', created.workspace_id)).instance.instance_id, createdRuntime.instance.instance_id);
  const later = await createWorkspace(input.laterWorkspacePath, 'Plugin Defaults Cleared');
  assert.deepEqual((await workspaceSource(later.workspace_id)).effective.plugins.runtime.entries, []);
  assert.equal(await runtimeSlot('workspace-preference', later.workspace_id), undefined);
  result.clearedDefaultsOnlyAffectFuture = true;

  enterPhase('unbind-and-uninstall');
  await selectPluginScope(page, 'gateway');
  await expect(view.getByRole('listitem', { name: 'Gateway 偏好', exact: true })).toBeVisible();
  await unbind('gateway-preference', 'gateway_local_mutable_override', '确认保存Gateway插件绑定');
  await pickWorkspace(workspaceName);
  await unbind('workspace-preference', 'workspace_root_mutable_override', '确认保存工作区插件绑定');
  const createdReference = page.waitForResponse(response => response.request().method() === 'POST'
    && new URL(response.url()).pathname.endsWith('/service-plugins/uninstall'));
  await (await pluginPackageAction(page, packageGroup, '卸载整个包')).click({ delay: 150 });
  await pick('卸载整包');
  const createdRejection = await createdReference;
  assert.equal(createdRejection.status(), 409);
  const createdConflict = await createdRejection.json();
  assert.equal(createdConflict.request_id, createdRejection.headers()['x-request-id']);
  assert.match(JSON.stringify(createdConflict), new RegExp(`workspace-configuration:${created.workspace_id}:workspace-preference`));
  await callRuntime(createdRuntime);
  result.createdWorkspaceBlockedUninstall = true;
  // 工作区由测试经 API 创建。重新进入页面，从 Gateway 获取新目录再选择真实工作区。
  await reloadWorkbench();
  await pickWorkspace(created.name);
  await unbind('workspace-preference', 'workspace_root_mutable_override', '确认保存工作区插件绑定', created.workspace_id);
  await expect.poll(() => runtimeSlot('workspace-preference', created.workspace_id)).toBeUndefined();
  await selectPluginScope(page, 'gateway');
  enterPhase('stopped-plugin-settings');
  await expect(view.getByRole('listitem', { name: 'Gateway 偏好', exact: true })).toBeVisible();
  await page.evaluate(() => globalThis.workbench.commands.executeCommand('workbench.action.closeAllEditors'));
  await leaveExtensions();
  const settingsRequestStart = pluginRequests.length;
  const openSettings = async () => {
    await page.evaluate(() => { void globalThis.workbench.commands.executeCommand('backyard.settings.pluginParameters'); });
    await pick('Gateway 插件参数');
    await pick('Gateway 偏好');
  };
  await openSettings();
  await pick('查看参数 schema');
  const schemaDialog = page.locator('.monaco-dialog-box[role="dialog"]');
  await expect(schemaDialog).toContainText('ui.preference-probe/gateway-preference@1.0.0');
  await expect(schemaDialog).toContainText(active.gateway_id);
  await expect(schemaDialog).toContainText('writeOnly');
  await schemaDialog.locator('.dialog-buttons .monaco-button').click();
  await openSettings();
  await pick('编辑参数 JSON');
  await selectPluginSource(page, 'gateway_mutable_override');
  await pick('编辑此来源的参数');
  await inputQuick(JSON.stringify({ label: '设置入口独立参数' }));
  const settingsSave = page.waitForResponse(response => response.request().method() === 'PUT'
    && new URL(response.url()).pathname.endsWith('/config/sources/gateway_mutable_override'));
  await pick('确认保存Gateway插件参数');
  assert.equal((await settingsSave).status(), 200);
  await expect(quick).not.toBeVisible();
  assert.deepEqual(pluginRequests.slice(settingsRequestStart), [
    '/api/gateway/service-plugins/configuration-schemas', '/api/gateway/service-plugins/configuration-schemas',
  ]);
  const stoppedSettings = await api('/api/gateway/config/sources/gateway_mutable_override');
  assert.equal(parseJsonc(stoppedSettings.jsonc).settings.gateway.plugins.configuration.values['ui.preference-probe']['gateway-preference'].label, '设置入口独立参数');
  assert(!stoppedSettings.effective.plugins.configuration);
  result.stoppedSettingsWithoutRuntimeRequests = true;
  enterPhase('uninstall');
  await showExtensions();
  const uninstallRequest = page.waitForRequest(request => request.method() === 'POST'
    && new URL(request.url()).pathname.endsWith('/service-plugins/uninstall'));
  const uninstalled = page.waitForResponse(response => response.request().method() === 'POST'
    && new URL(response.url()).pathname.endsWith('/service-plugins/uninstall'));
  await (await pluginPackageAction(page, packageGroup, '卸载整个包')).click({ delay: 150 });
  await expect(quick).toContainText(active.gateway_id);
  await pick('卸载整包');
  const uninstallResponse = await uninstalled;
  const uninstallBody = (await uninstallRequest).postDataJSON();
  assert.equal(uninstallBody.gateway_id, active.gateway_id);
  assert.equal(uninstallBody.package_id, 'ui.preference-probe');
  assert.equal(uninstallBody.package_version, '1.0.0');
  assert.ok(uninstallBody.installation_id);
  assert.ok(uninstallBody.operation_id);
  assert.equal(uninstallResponse.status(), 200);
  const uninstallReceipt = await uninstallResponse.json();
  assert.equal(uninstallReceipt.data.uninstalled, true);
  assert.equal(uninstallReceipt.data.package_id, 'ui.preference-probe');
  assert.equal(uninstallReceipt.data.package_version, '1.0.0');
  assert.equal(uninstallReceipt.data.gateway_id, uninstallBody.gateway_id);
  assert.equal(uninstallReceipt.data.operation_id, uninstallBody.operation_id);
  await expect(page.locator('.notifications-toasts')).toContainText(
    `已从 原生 Gateway ${active.gateway_id} 卸载 ui.preference-probe@1.0.0`);
  await expect(view).toContainText('尚无插件包', { timeout: 30_000 });
  assert.equal(await runtimeSlot('gateway-preference'), undefined);
  assert.equal(await runtimeSlot('workspace-preference', active.workspace_id), undefined);
  result.exitedPids.push(gatewayReady.instance.process_id, workspaceRestart.instance.process_id);
  result.actualRuntimeLoop = true;
  result.uninstalled = true;
  const residual = await api('/api/gateway/config/sources/gateway_mutable_override');
  assert.equal(parseJsonc(residual.jsonc).settings.gateway.plugins.configuration.values['ui.preference-probe']['gateway-preference'].label, '设置入口独立参数');
  assert(!residual.effective.plugins.configuration);
  enterPhase('mcp-search-entry');
  await page.evaluate(() => globalThis.workbench.commands.executeCommand('workbench.extensions.search', '@mcp'));
  const mcpView = page.locator('.part.sidebar .pane-body').filter({ has: page.locator('.mcp-servers-list') });
  const mcpEmpty = mcpView.locator('.message-container .message');
  await expect(mcpEmpty).toBeVisible();
  await expect(mcpEmpty).toContainText(/此工作区尚未添加 MCP 服务|No MCP services in this workspace/);
  await expect(view.getByRole('button', { name: '插件包操作', exact: true })).toBeHidden();
  await page.evaluate(() => globalThis.workbench.commands.executeCommand('workbench.extensions.action.installedExtensions'));
  await expect(mcpView).toBeHidden();
  await expect(view.getByRole('button', { name: '插件包操作', exact: true })).toBeVisible();
  await expect(view).toContainText('尚无插件包');
  await page.evaluate(() => globalThis.workbench.commands.executeCommand('workbench.action.closeAllEditors'));
  await expect(details).toHaveCount(0);
  // MCP 和底部面板仍在观察同一个 Gateway。列表来回切换应复用这一条订阅。
  await selectPluginScope(page, 'defaults');
  await expect(view).toContainText('尚无插件包');
  const listSubscriptions = () => [...realtime.active.keys()].filter(request =>
    pluginStatusSubscriptions.get(request)?.snapshots.length
    && JSON.parse(request.body).gateway_id === active.gateway_id);
  await expect.poll(() => listSubscriptions().map(request => pluginStatusSubscriptions.get(request).status)).toEqual([200]);
  const [request] = listSubscriptions();
  const subscription = pluginStatusSubscriptions.get(request);
  const socket = realtime.active.get(request);
  const count = pluginStatusSubscriptions.size;
  await selectPluginScope(page, 'gateway');
  await expect(view).toContainText('尚无插件包');
  assert.deepEqual(listSubscriptions(), [request]);
  await selectPluginScope(page, 'defaults');
  await expect(view.getByRole('button', { name: /^配置范围 · / })).toHaveText('新工作区模板');
  await expect(view).toContainText('尚无插件包');
  assert.deepEqual(listSubscriptions(), [request]);
  assert.equal(pluginStatusSubscriptions.size, count);
  assert.equal(subscription.termination, undefined);
  assert.equal(socket.isClosed(), false);
  assert.equal(pluginRequests.filter(path => path === pluginStatusPath).length, 0);
  result.runtimeStatusSubscription = { path: request.path, method: request.method,
    responseStatus: subscription.status, sharedAcrossScopeChanges: true };
  result.mcpSearchAvailable = true;
  enterPhase('complete');
  assert(result.configWrites.some(item => item.path === '/api/gateway/config/sources/gateway_mutable_override'
    && item.body?.includes('workspace_defaults')));
  assert(result.configWrites.some(item => item.path === '/api/gateway/config/sources/gateway_local_mutable_override'
    && item.body?.includes('gateway-preference')));
  assert(result.configWrites.some(item => item.path === '/api/v1/config/sources/workspace_root_mutable_override'
    && item.workspaceId === active.workspace_id && item.body?.includes('workspace-preference')));
  for (const write of result.configWrites) {
    const intent = JSON.parse(write.body);
    const source = parseJsonc(intent.jsonc);
    if (write.workspaceId) assert(source.settings.workspace.plugins.runtime.entries.every(binding => !Object.hasOwn(binding, 'workspace_id')));
  }
  assert.deepEqual(result.externalRequests, []);
  await writeFile(input.resultPath, `${JSON.stringify(result, null, 2)}\n`);
} catch (error) {
  result.failure = error instanceof Error ? error.stack : String(error);
  if (page) {
    result.startupError = await page.locator('#startup-error').textContent().catch(() => null);
    try { await page.screenshot({ path: `${input.artifacts}/plugin-management-ui-failure.png` }); }
    catch (diagnosticError) { result.screenshotError = String(diagnosticError); }
  }
  await writeFile(input.resultPath, `${JSON.stringify(result, null, 2)}\n`);
  throw error;
} finally {
  await browser?.close();
}
