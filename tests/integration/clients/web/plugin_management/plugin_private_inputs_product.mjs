import { activatePluginWorkspace, waitForPluginWorkbench, pluginDetailAction, selectPluginScope, pluginScopeAction, selectPluginWorkspace, selectPluginSource } from '../../../../support/workbench/service_plugin_controls.mjs';
import { observeRealtime } from '../../../../support/workbench/realtime.mjs';
import assert from 'node:assert/strict';
import { createHash } from 'node:crypto';
import { writeFile } from 'node:fs/promises';
import { chromium } from 'playwright';
import { expect } from 'playwright/test';
import { parse as parseJsonc } from 'jsonc-parser';

const input = JSON.parse(process.env.BACKYARD_PLUGIN_PRIVATE_INPUT_FIXTURE);
const result = { phase: 'initialization', pageErrors: [], privateWrites: [], configWrites: [], pluginResults: [],
  cancellations: [], gateway_rebuilt: false, workspace_rebuilt: false, secret_values_absent: false };
const secretValues = ['gateway-product-private-sentinel', 'workspace-product-private-sentinel',
  'cancelled-secret-sentinel', 'cancelled-confirm-secret-sentinel', 'structured-private-sentinel',
  'gateway-local-private-sentinel'];
let browser;
let page;
let privateWriteCount = 0;
let configWriteCount = 0;
try {
  browser = await chromium.launch({ executablePath: process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH, headless: true });
  page = await browser.newPage({ viewport: { width: 1500, height: 950 } });
  page.setDefaultTimeout(15_000);
  page.on('pageerror', error => result.pageErrors.push(error.message));
  const logHeaders = new WeakMap();
  const logSnapshots = new Map();
  observeRealtime(page, {
    headers(request, frame) {
      if (new URL(request.url).pathname === '/api/gateway/diagnostics/logs/stream') {
        logHeaders.set(request, frame);
      }
    },
    data(request, frame) {
      const response = logHeaders.get(request);
      if (response && frame.event === 'snapshot') {
        logSnapshots.set(frame.data.log_id, { request, response, log: frame.data });
      }
    },
  });
  page.on('request', request => {
    const url = new URL(request.url());
    if (request.method() === 'POST' && (url.pathname.endsWith('/service-plugins/private-inputs') || url.pathname.endsWith('/config/plugin-private-inputs'))) {
      privateWriteCount++;
      const body = JSON.parse(request.postData() ?? '{}');
      result.privateWrites.push({ path: url.pathname, scope: body.workspace_id ? 'workspace' : 'gateway',
        package_id: body.package_id, plugin_id: body.plugin_id, source_key: body.source_key, parameter_pointer: body.parameter_pointer });
    }
    if (request.method() === 'PUT' && url.pathname.includes('/config/sources/')) {
      configWriteCount++;
      const body = request.postData() ?? '';
      result.configWrites.push({ path: url.pathname, containsSecret: secretValues.some(value => body.includes(value)) });
    }
  });
  await page.goto(input.baseUrl, { waitUntil: 'domcontentloaded' });
  await waitForPluginWorkbench(page);
  const api = (path, options = {}, expectedStatus = 200) => page.evaluate(async ({ path, options, expectedStatus }) => {
    const credential = await (await fetch('/api/gateway/auth/local-credential')).json();
    const response = await fetch(path, { ...options, headers: { 'X-Local-Token': credential.data.token,
      'Content-Type': 'application/json', ...(options.headers ?? {}) },
      body: options.body && JSON.stringify(options.body) });
    const envelope = await response.json();
    if (path === '/api/v1/workspace' && response.status === 503 && envelope.detail?.code === 'workspace_starting') {
      return null;
    }
    if (response.status !== expectedStatus || (envelope.request_id && envelope.request_id !== response.headers.get('X-Request-ID'))) {
      throw new Error(`${path}: ${response.status} ${JSON.stringify(envelope)}`);
    }
    return Object.hasOwn(envelope, 'data') ? envelope.data : envelope;
  }, { path, options, expectedStatus });
  const health = await api('/api/gateway/health');
  const workspaces = await api('/api/gateway/workspaces');
  await expect.poll(() => api('/api/v1/workspace'), { timeout: 30000 }).not.toBeNull();
  const active = workspaces.active_workspace;
  assert(active?.workspace_id && active.gateway_id === health.gateway_id);
  const activeWorkspace = workspaces.items.find(item => item.workspace_id === active.workspace_id && item.gateway_id === active.gateway_id);
  assert(activeWorkspace);
  result.owner = { gateway_id: health.gateway_id, workspace_id: active.workspace_id, workspace_name: activeWorkspace.name };
  await page.evaluate(() => globalThis.workbench.commands.executeCommand('workbench.view.extensions'));
  const view = page.locator('.service-plugin-packages-view'), quick = page.locator('.quick-input-widget');
  const details = page.locator('.service-plugin-editor:visible');
  await expect(view).toBeVisible();
  const pick = async label => {
    await expect(quick).toBeVisible();
    await quick.locator('.monaco-list-row').filter({ hasText: label }).first().click();
  };
  const inputQuick = async value => {
    await expect(quick).toBeVisible();
    const field = quick.locator('input').first(); await field.fill(value); await field.press('Enter');
  };
  await (await pluginScopeAction(page, '安装插件包')).click({ delay: 150 });
  await pick('ZIP 文件'); await inputQuick(input.packagePath);
  await expect(view.locator('[data-plugin-runtime-row][data-package-id="product.private-inputs"]'))
    .toHaveAttribute('data-package-version', '1.0.0', { timeout: 30_000 });
  const selectScope = async scope => {
    if (scope === 'workspace') await selectPluginWorkspace(page, result.owner.workspace_name);
    else await selectPluginScope(page, scope);
  };
  const openPlugin = async (scope, name) => {
    await selectScope(scope); await expect(view.getByRole('listitem', { name, exact: true })).toBeVisible();
    await view.getByRole('listitem', { name, exact: true }).click();
    await expect(page.locator('.service-plugin-editor:visible')).toBeVisible();
  };
  const enable = async (scope, name, confirm) => {
    await openPlugin(scope, name);
    await details.getByRole('button', { name: '启用此范围', exact: true }).click();
    await pick(confirm); await expect(quick).not.toBeVisible();
  };
  const openSecret = async (scope, name, source, pointer) => {
    await openPlugin(scope, name);
    await (await pluginDetailAction(page, details, pointer ? '按位置管理秘密参数' : '管理秘密参数 /credential')).click({ delay: 150 });
    await selectPluginSource(page, source);
    if (pointer) { await expect(quick).toContainText('选择秘密参数位置'); await inputQuick(pointer); }
    await pick('设置秘密参数');
    const field = quick.locator('input[type="password"]'); await expect(field).toHaveCount(1); return field;
  };
  const setSecret = async (scope, name, source, value, pathSuffix, pointer) => {
    const field = await openSecret(scope, name, source, pointer); await field.fill(pointer ? JSON.stringify(value) : value); await field.press('Enter');
    const privatePromise = page.waitForResponse(response => response.request().method() === 'POST' && new URL(response.url()).pathname.endsWith(pathSuffix));
    const configPromise = page.waitForResponse(response => response.request().method() === 'PUT' && new URL(response.url()).pathname.endsWith(`/config/sources/${source}`));
    await pick('确认保存秘密');
    const privateResponse = await privatePromise, configResponse = await configPromise;
    assert.equal(privateResponse.status(), 200); assert.equal(configResponse.status(), 200);
    const privateReceipt = await privateResponse.json(), configReceipt = await configResponse.json();
    const privateRequest = result.privateWrites.at(-1);
    assert.equal(privateRequest.scope, scope);
    assert(!JSON.stringify(privateReceipt).includes(value));
    result.privateWrites.at(-1).status = privateResponse.status();
    result.privateWrites.at(-1).returnedValue = false;
    assert.equal(configReceipt.data.edit.source_saved, true);
    await expect(quick).not.toBeVisible();
  };
  const sourceIntent = (document, jsonc) => ({
    gateway_id: health.gateway_id, source_key: document.source_key, jsonc,
    ...(document.workspace_id ? { workspace_id: document.workspace_id } : {}),
    base_file_digest: document.file_digest, base_layer_revision: document.layer_revision,
    base_layer_digest: document.layer_digest, expected_active_revision: document.active_revision,
    expected_active_digest: document.active_digest, idempotency_key: crypto.randomUUID(),
  });
  result.phase = 'install';
  const sourceGateway = 'gateway_mutable_override', sourceWorkspace = 'workspace_root_mutable_override';
  await enable('gateway', 'Gateway 私有输入探针', '确认保存Gateway插件绑定');
  const cancelled = await openSecret('gateway', 'Gateway 私有输入探针', sourceGateway);
  const privateCount = privateWriteCount, configCount = configWriteCount;
  await cancelled.fill('cancelled-secret-sentinel'); await cancelled.press('Escape'); await expect(quick).not.toBeVisible();
  result.cancellations.push({ action: 'escape', privateWrites: privateWriteCount - privateCount, configWrites: configWriteCount - configCount });
  const cancelConfirm = await openSecret('gateway', 'Gateway 私有输入探针', sourceGateway);
  await cancelConfirm.fill('cancelled-confirm-secret-sentinel'); await cancelConfirm.press('Enter'); await pick('取消'); await expect(quick).not.toBeVisible();
  result.cancellations.push({ action: 'confirm-cancel', privateWrites: privateWriteCount - privateCount, configWrites: configWriteCount - configCount });
  assert(result.cancellations.every(item => item.privateWrites === 0 && item.configWrites === 0));
  result.phase = 'save-gateway-secret';
  const gatewaySecret = secretValues[0];
  await setSecret('gateway', 'Gateway 私有输入探针', sourceGateway, gatewaySecret, '/service-plugins/private-inputs');
  await enable('workspace', '工作区私有输入探针', '确认保存工作区插件绑定');
  result.phase = 'save-workspace-secret';
  const workspaceSecret = secretValues[1];
  await setSecret('workspace', '工作区私有输入探针', sourceWorkspace, workspaceSecret, '/config/plugin-private-inputs');
  const gatewayDocument = await api(`/api/gateway/config/sources/${sourceGateway}`);
  const workspaceDocument = await api(`/api/v1/workspaces/${active.workspace_id}/config/sources/${sourceWorkspace}`,
    { headers: { 'X-Backyard-Workspace-Id': active.workspace_id } });
  assert(!Object.hasOwn(gatewayDocument.effective.plugins, 'configuration'));
  const gatewayReference = gatewayDocument.source_effective.plugins.configuration.values['product.private-inputs']['gateway-probe'].credential;
  const workspaceReference = workspaceDocument.effective.plugins.configuration.values['product.private-inputs']['workspace-probe'].credential;
  assert.equal(gatewayReference.kind, 'plugin_secret'); assert.equal(workspaceReference.kind, 'plugin_secret');
  assert.equal(gatewayReference.source_key, sourceGateway);
  assert.equal(workspaceReference.source_key, sourceWorkspace);
  assert.equal(gatewayReference.package_version, workspaceReference.package_version);
  assert.match(gatewayReference.version, /^[a-f0-9]{32}$/);
  assert.match(workspaceReference.version, /^[a-f0-9]{32}$/);
  assert.equal(gatewayReference.workspace_id, null); assert.equal(workspaceReference.workspace_id, active.workspace_id);
  assert.equal(gatewayReference.package_id, 'product.private-inputs'); assert.equal(gatewayReference.plugin_id, 'gateway-probe');
  assert.equal(workspaceReference.package_id, 'product.private-inputs'); assert.equal(workspaceReference.plugin_id, 'workspace-probe');
  assert(gatewayDocument.jsonc.includes(gatewayReference.version)); assert(workspaceDocument.jsonc.includes(workspaceReference.version));
  const observed = JSON.stringify({ gatewayDocument, workspaceDocument, privateWrites: result.privateWrites });
  assert(!observed.includes(gatewaySecret) && !observed.includes(workspaceSecret));
  assert.deepEqual(result.privateWrites.map(item => item.scope).sort(), ['gateway', 'workspace']);
  assert(result.privateWrites.every(item => item.status === 200 && !item.returnedValue && item.parameter_pointer === '/credential'));
  assert(result.configWrites.every(item => !item.containsSecret));
  result.secret_values_absent = true;
  result.references = { gateway: gatewayReference, workspace: workspaceReference };

  result.phase = 'structured-secret';
  await openPlugin('workspace', '工作区私有输入探针');
  await (await pluginDetailAction(page, details, '编辑参数 JSON')).click({ delay: 150 });
  await selectPluginSource(page, sourceWorkspace); await pick('编辑此来源的参数');
  const parameterInput = quick.locator('input').first();
  const localParameters = JSON.parse(await parameterInput.inputValue());
  localParameters.entries = [{ label: 'first' }, { label: 'untouched' }];
  await inputQuick(JSON.stringify(localParameters));
  const [parametersSaved] = await Promise.all([
    page.waitForResponse(response => response.request().method() === 'PUT'
      && new URL(response.url()).pathname.endsWith(`/config/sources/${sourceWorkspace}`)),
    pick('确认保存工作区插件参数'),
  ]);
  assert.equal(parametersSaved.status(), 200);
  assert.equal((await parametersSaved.json()).data.edit.state, 'active');
  await expect(quick).not.toBeVisible();
  const structuredSecret = secretValues[4], structuredPointer = '/entries/0/credential';
  await setSecret('workspace', '工作区私有输入探针', sourceWorkspace,
    structuredSecret, '/config/plugin-private-inputs', structuredPointer);
  const structuredDocument = await api(`/api/v1/workspaces/${active.workspace_id}/config/sources/${sourceWorkspace}`,
    { headers: { 'X-Backyard-Workspace-Id': active.workspace_id } });
  const structured = structuredDocument.effective.plugins.configuration.values['product.private-inputs']['workspace-probe'];
  assert.deepEqual(structured.credential, workspaceReference);
  assert.equal(structured.entries.length, 2); assert.deepEqual(structured.entries[1], { label: 'untouched' });
  assert.equal(structured.entries[0].credential.kind, 'plugin_secret');
  assert.equal(structured.entries[0].credential.parameter_pointer, structuredPointer);
  result.structured_reference = structured.entries[0].credential;
  assert(!JSON.stringify(structuredDocument).includes(structuredSecret));
  assert.equal(result.privateWrites.at(-1).parameter_pointer, structuredPointer);
  assert(result.privateWrites.every(item => item.status === 200 && !item.returnedValue));
  assert(result.configWrites.every(item => !item.containsSecret));
  result.structured_private_input = true;

  const gatewayTarget = { gateway_id: health.gateway_id };
  const status = (data, plugin, workspaceId) => data.plugins.find(item => item.binding.plugin_id === plugin
    && (workspaceId ? item.binding.workspace_id === workspaceId : item.binding.workspace_id == null));
  const waitStatus = async (plugin, workspaceId, predicate) => {
    const deadline = Date.now() + 60_000; let last;
    while (Date.now() < deadline) {
      last = await api('/api/gateway/service-plugins/status', { method: 'POST', body: gatewayTarget });
      const item = status(last, plugin, workspaceId); if (item && predicate(item)) return item;
      await new Promise(resolve => setTimeout(resolve, 200));
    }
    throw new Error(`插件未进入预期状态 ${plugin}: ${JSON.stringify(last)}`);
  };
  const gatewayReady = await waitStatus('gateway-probe', undefined, item => item.state === 'ready');
  const sleeping = await waitStatus('workspace-probe', active.workspace_id, item => item.state === 'sleeping');
  assert.equal(sleeping.instance, null);
  await activatePluginWorkspace(input.baseUrl, api, active);
  const workspaceReady = await waitStatus('workspace-probe', active.workspace_id, item => item.state === 'ready');
  const call = async (item, workspaceId) => {
    const b = item.binding, instance = item.instance;
    const query = new URLSearchParams({ package_version: b.package_version, ...(workspaceId ? { workspace_id: workspaceId } : {}) });
    const path = `/api/gateway/service-plugins/${b.package_id}/${b.plugin_id}/instances/${instance.instance_id}/services/echo/value?${query}`;
    return api(path);
  };
  const gatewayValue = await call(gatewayReady), workspaceValue = await call(workspaceReady, active.workspace_id);
  const digest = value => requireDigest(value);
  assert.equal(gatewayValue.credential_digest, digest(gatewaySecret)); assert.equal(workspaceValue.credential_digest, digest(workspaceSecret));
  assert.equal(workspaceValue.nested_digest, digest(structuredSecret)); assert.deepEqual(workspaceValue.entry_labels, ['first', 'untouched']);
  result.pluginResults.push({ scope: 'gateway', credential_present: gatewayValue.credential_present, secretReturned: JSON.stringify(gatewayValue).includes(gatewaySecret) });
  result.pluginResults.push({ scope: 'workspace', credential_present: workspaceValue.credential_present, secretReturned: JSON.stringify(workspaceValue).includes(workspaceSecret) });
  assert(result.pluginResults.every(item => item.credential_present && !item.secretReturned));
  const restartFromWorkbench = async (scope, name) => {
    await openPlugin(scope, name);
    const completed = page.waitForResponse(response => response.request().method() === 'POST'
      && new URL(response.url()).pathname.endsWith('/service-plugins/restart'));
    await (await pluginDetailAction(page, details, '重启实例')).click({ delay: 150 });
    const response = await completed;
    assert.equal(response.status(), 200);
    const request = JSON.parse(response.request().postData() ?? '{}');
    assert.equal(request.gateway_id, health.gateway_id);
    assert.equal(request.workspace_id ?? null, scope === 'workspace' ? active.workspace_id : null);
    assert.equal(request.plugin_id, scope === 'workspace' ? 'workspace-probe' : 'gateway-probe');
  };
  await restartFromWorkbench('gateway', 'Gateway 私有输入探针');
  await restartFromWorkbench('workspace', '工作区私有输入探针');
  let gatewayRestart = await waitStatus('gateway-probe', undefined, item => item.state === 'ready'
    && item.instance.instance_id !== gatewayReady.instance.instance_id);
  const workspaceRestart = await waitStatus('workspace-probe', active.workspace_id, item => item.state === 'ready'
    && item.instance.instance_id !== workspaceReady.instance.instance_id);
  assert.notEqual(gatewayRestart.instance.instance_id, gatewayReady.instance.instance_id);
  assert.notEqual(workspaceRestart.instance.instance_id, workspaceReady.instance.instance_id);
  const gatewayAfterRestart = await call(gatewayRestart), workspaceAfterRestart = await call(workspaceRestart, active.workspace_id);
  assert.equal(gatewayAfterRestart.credential_digest, digest(gatewaySecret)); assert.equal(workspaceAfterRestart.credential_digest, digest(workspaceSecret));
  assert.equal(workspaceAfterRestart.nested_digest, digest(structuredSecret));
  const readInstanceLog = async (scope, name, instance, otherInstance, loggedInstance = instance.instance) => {
    await openPlugin(scope, name);
    logSnapshots.delete(instance.log_id);
    const diagnostics = details.locator('.service-plugin-diagnostics');
    if (!await diagnostics.evaluate(node => node.open)) await diagnostics.locator('summary').click();
    await details.getByRole('button', { name: '查看实例日志', exact: true }).click();
    await expect.poll(() => logSnapshots.has(instance.log_id)).toBe(true);
    const { request, response, log } = logSnapshots.get(instance.log_id);
    assert.equal(response.status, 200);
    assert(response.headers['x-request-id']);
    assert.equal(request.headers['x-backyard-target-gateway-id'], health.gateway_id);
    assert.equal(new URL(request.url).searchParams.get('log_id'), instance.log_id);
    assert.equal(log.log_id, instance.log_id);
    assert.equal(log.status, 'available');
    const marker = `plugin-instance-log ${instance.binding.plugin_id} ${loggedInstance.instance_id}`;
    assert(log.tail.includes(marker), log.log_id);
    assert(!log.tail.includes(otherInstance.instance.instance_id));
    assert(!secretValues.some(value => log.tail.includes(value)));
    const panel = page.locator('.part.panel');
    const channel = panel.getByRole('toolbar', { name: '输出操作', exact: true }).getByLabel('切换输出', { exact: true });
    await expect(channel).toHaveValue(log.label);
    const output = panel.locator('.output-view .view-lines');
    await expect(output).toBeVisible();
    const lastLine = log.tail.trimEnd().split('\n').at(-1).replace(/\s/g, '');
    await expect.poll(async () => (await output.innerText()).replace(/\s/g, '')).toContain(lastLine);
    assert(!(await output.innerText()).includes(otherInstance.instance.instance_id));
    (result.instanceLogs ??= []).push({
      gatewayId: health.gateway_id, logId: log.log_id, requestId: response.headers['x-request-id'],
    });
  };
  result.phase = 'instance-logs';
  await readInstanceLog('gateway', 'Gateway 私有输入探针', gatewayRestart, gatewayReady);
  result.instance_logs_gateway = true;
  await readInstanceLog('workspace', '工作区私有输入探针', workspaceRestart, gatewayRestart);
  result.instance_logs_workspace = true;

  result.phase = 'private-source-inheritance';
  const localSource = 'gateway_local_mutable_override', localSecret = secretValues[5];
  await setSecret('gateway', 'Gateway 私有输入探针', localSource, localSecret, '/service-plugins/private-inputs');
  const localReady = await waitStatus('gateway-probe', undefined, item => item.state === 'ready'
    && item.instance.instance_id !== gatewayRestart.instance.instance_id);
  assert.equal((await call(localReady)).credential_digest, digest(localSecret));
  const localDocument = await api(`/api/gateway/config/sources/${localSource}`);
  const localReference = localDocument.source_effective.plugins.configuration.values['product.private-inputs']['gateway-probe'].credential;
  assert.notEqual(localReference.version, gatewayReference.version);
  await openPlugin('gateway', 'Gateway 私有输入探针');
  await (await pluginDetailAction(page, details, '管理秘密参数 /credential')).click({ delay: 150 });
  await selectPluginSource(page, localSource);
  await expect(quick).toContainText(`来源合并：已配置加密凭据引用（来源 ${localSource}）`);
  await pick('清除此来源的秘密覆盖');
  await pick('确认保存Gateway插件秘密参数'); await expect(quick).not.toBeVisible();
  const inheritedNotice = page.locator('.notification-list-item')
    .filter({ hasText: `当前来源 ${localSource}：未配置` }).last();
  await expect(inheritedNotice).toContainText(`来源合并：已配置加密凭据引用（来源 ${sourceGateway}）`);
  await expect(inheritedNotice).toContainText('当前 active：Gateway 不公开生效参数');
  gatewayRestart = await waitStatus('gateway-probe', undefined, item => item.state === 'ready'
    && item.instance.instance_id !== localReady.instance.instance_id);
  assert.equal((await call(gatewayRestart)).credential_digest, digest(gatewaySecret));
  const inheritedDocument = await api(`/api/gateway/config/sources/${localSource}`);
  const lowerDocument = await api(`/api/gateway/config/sources/${sourceGateway}`);
  assert.equal(parseJsonc(inheritedDocument.jsonc).settings.gateway.plugins.configuration.values['product.private-inputs']['gateway-probe'].credential, undefined);
  assert.deepEqual(inheritedDocument.source_effective.plugins.configuration.values['product.private-inputs']['gateway-probe'].credential, gatewayReference);
  assert.deepEqual(parseJsonc(lowerDocument.jsonc).settings.gateway.plugins.configuration.values['product.private-inputs']['gateway-probe'].credential, gatewayReference);
  result.cleared_overlay = { lower: gatewayReference, upper: localReference };
  result.private_source_inheritance = true;

  await openPlugin('gateway', 'Gateway 私有输入探针');
  await details.getByRole('button', { name: '停用此范围', exact: true }).click();
  await pick('确认保存Gateway插件绑定'); await expect(quick).not.toBeVisible();
  const stopped = await waitStatus('gateway-probe', undefined, item => item.state === 'stopped' && !item.binding.enabled);
  assert.equal(stopped.log_id, gatewayRestart.log_id);
  assert.equal(stopped.instance, null);
  await readInstanceLog('gateway', 'Gateway 私有输入探针', stopped, workspaceRestart, gatewayRestart.instance);
  result.stopped_instance_logs = true;
  await openPlugin('workspace', '工作区私有输入探针');
  await (await pluginDetailAction(page, details, '按位置管理秘密参数')).click({ delay: 150 });
  await selectPluginSource(page, sourceWorkspace); await expect(quick).toContainText('选择秘密参数位置');
  await inputQuick(structuredPointer); await pick('清除此来源的秘密覆盖');
  await pick('确认保存工作区插件秘密参数'); await expect(quick).not.toBeVisible();
  const cleared = await waitStatus('workspace-probe', active.workspace_id, item => item.state === 'ready'
    && item.instance.instance_id !== workspaceRestart.instance.instance_id);
  const clearedValue = await call(cleared, active.workspace_id);
  assert.equal(clearedValue.nested_digest, digest('')); assert.deepEqual(clearedValue.entry_labels, ['first', 'untouched']);
  assert.equal(clearedValue.credential_digest, digest(workspaceSecret));
  assert(result.configWrites.every(item => !item.containsSecret));
  result.structured_private_cleared = true;

  result.phase = 'replacement-cas-conflict';
  result.replacementConflicts = [];
  for (const [scope, plugin, name, source, sourcePath, privateSuffix] of [
    ['gateway', 'gateway-probe', 'Gateway 私有输入探针', sourceGateway,
      `/api/gateway/config/sources/${sourceGateway}`, '/service-plugins/private-inputs'],
    ['workspace', 'workspace-probe', '工作区私有输入探针', sourceWorkspace,
      `/api/v1/workspaces/${active.workspace_id}/config/sources/${sourceWorkspace}`, '/config/plugin-private-inputs'],
  ]) {
    const headers = scope === 'workspace' ? { 'X-Backyard-Workspace-Id': active.workspace_id } : {};
    const before = await api(sourcePath, { headers });
    const reference = before.source_effective.plugins.configuration.values['product.private-inputs'][plugin].credential;
    const field = await openSecret(scope, name, source);
    await field.fill(`conflicting-${scope}-private-sentinel`); await field.press('Enter');
    await expect(quick).toContainText('确认目标、来源与秘密参数');
    // 另一客户端通过同一产品 writer 提交新来源，不能替测试预写磁盘或改 CAS。
    const concurrent = await api(sourcePath, { method: 'PUT', headers,
      body: sourceIntent(before, `${before.jsonc}\n// concurrent ${scope} edit\n`) });
    assert.equal(concurrent.edit.source_saved, true);
    const latest = await api(sourcePath, { headers });
    const privateCount = privateWriteCount, writeCount = configWriteCount;
    const privatePromise = page.waitForResponse(response => response.request().method() === 'POST'
      && new URL(response.url()).pathname.endsWith(privateSuffix));
    const preflightPromise = page.waitForResponse(response => response.request().method() === 'POST'
      && new URL(response.url()).pathname.endsWith(`/config/sources/${source}/preflight`));
    await pick('确认保存秘密');
    const privateResponse = await privatePromise, preflightResponse = await preflightPromise;
    assert.equal(privateResponse.status(), 200); assert.equal(preflightResponse.status(), 409);
    const prepared = (await privateResponse.json()).data;
    assert.notEqual(prepared.version, reference.version);
    const rejected = await preflightResponse.json();
    assert.equal(rejected.request_id, preflightResponse.headers()['x-request-id']);
    assert(!JSON.stringify(rejected).includes(`conflicting-${scope}-private-sentinel`));
    await expect(page.locator('.notification-list-item').filter({ hasText: '未提交' }).last()).toContainText('CAS');
    const after = await api(sourcePath, { headers });
    assert.equal(after.jsonc, latest.jsonc);
    assert.equal(after.file_digest, latest.file_digest);
    assert.deepEqual(after.source_effective.plugins.configuration.values['product.private-inputs'][plugin].credential, reference);
    assert.equal(privateWriteCount - privateCount, 1);
    assert.equal(configWriteCount - writeCount, 0);
    const plaintext = `plaintext-${scope}-private-sentinel`;
    const invalid = parseJsonc(after.jsonc);
    invalid.settings[scope].plugins.configuration.values['product.private-inputs'][plugin].credential = plaintext;
    const refusal = await api(`${sourcePath}/preflight`, { method: 'POST', headers,
      body: sourceIntent(after, JSON.stringify(invalid)) }, scope === 'gateway' ? 422 : 409);
    assert.match(refusal.detail, /writeOnly/);
    assert(!JSON.stringify(refusal).includes(plaintext));
    const unchanged = await api(sourcePath, { headers });
    assert.equal(unchanged.jsonc, latest.jsonc);
    assert.equal(unchanged.active_digest, after.active_digest);
    result.replacementConflicts.push({ scope, request_id: rejected.request_id,
      prepared_version: prepared.version, retained_version: reference.version,
      private_writes: 1, source_writes: 0, concurrent_source_preserved: true,
      plaintext_rejected: true, plaintext_request_id: refusal.request_id });
  }
  result.gateway_rebuilt = true; result.workspace_rebuilt = true; result.phase = 'complete';
  await writeFile(input.resultPath, `${JSON.stringify(result, null, 2)}\n`);
} catch (error) {
  result.failure = error instanceof Error ? error.stack : String(error);
  if (page) {
    result.startupError = await page.locator('#startup-error').textContent().catch(() => null);
    try { await page.screenshot({ path: `${input.resultPath}.png` }); } catch (diagnosticError) { result.screenshotError = String(diagnosticError); }
  }
  await writeFile(input.resultPath, `${JSON.stringify(result, null, 2)}\n`);
  throw error;
} finally { await browser?.close(); }

function requireDigest(value) {
  // 该消化值只用于测试秘密未被插件 HTTP 响应回显。
  return createHash('sha256').update(value).digest('hex');
}
