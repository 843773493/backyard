import assert from 'node:assert/strict';
import { spawnSync } from 'node:child_process';
import { installPlugin } from '../../../support/plugin_package.mjs';
import { selectPluginScope } from '../../../support/workbench/service_plugin_controls.mjs';
import { writeFile } from 'node:fs/promises';
import { randomUUID } from 'node:crypto';
import { chromium } from 'playwright';
import { expect } from 'playwright/test';
import { parse, modify, applyEdits } from 'jsonc-parser';

const input = JSON.parse(process.env.BACKYARD_SETTINGS_SOURCE_FIXTURE);
const result = { phase: 'initialization', pageErrors: [], writes: [], preflights: [], sourceReads: [], responses: [], sourceDiscoveries: [] };
const pendingDiscovery = new Set();
const discoveryRequest = request => {
  const path = new URL(request.url()).pathname;
  return request.method() === 'GET' && (path.endsWith('/config/sources') || path.startsWith('/api/v1/resources/')
    || path === '/api/v1/resources' || path.startsWith('/api/v1/mcp/'));
};
let browser, page;
try {
  browser = await chromium.launch({ executablePath: process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH, headless: true,
    args: [`--remote-debugging-port=${input.cdpPort}`] });
  page = await browser.newPage({ viewport: { width: 1500, height: 950 } });
  page.setDefaultTimeout(15_000);
  await page.context().grantPermissions(['clipboard-read', 'clipboard-write']);
  page.on('pageerror', error => result.pageErrors.push(error.message));
  result.consoleErrors = [];
  page.on('console', message => { if (message.type() === 'error') result.consoleErrors.push(message.text()); });
  page.on('request', request => {
    if (discoveryRequest(request)) pendingDiscovery.add(request);
    const url = new URL(request.url());
    if (url.pathname.endsWith('/config/sources')) result.sourceDiscoveries.push({ phase: result.phase, path: url.pathname,
      method: request.method(), gateway: request.headers()['x-backyard-target-gateway-id'], workspace: request.headers()['x-backyard-workspace-id'] });
    if (!url.pathname.includes('/config/sources/')) return;
    const body = request.postData() ? JSON.parse(request.postData()) : undefined;
    const record = { path: url.pathname, query: url.search, gateway_id: body?.gateway_id, workspace_id: body?.workspace_id,
      idempotency_key: body?.idempotency_key, expected_active_revision: body?.expected_active_revision, jsonc_bytes: body?.jsonc?.length };
    if (request.method() === 'PUT') result.writes.push(record);
    else if (request.method() === 'POST') result.preflights.push(record);
    else result.sourceReads.push(record);
  });
  page.on('requestfinished', request => pendingDiscovery.delete(request));
  page.on('requestfailed', request => pendingDiscovery.delete(request));
  page.on('response', response => { if (new URL(response.url()).pathname.includes('/config/sources/')) result.responses.push({ path: new URL(response.url()).pathname, status: response.status() }); });
  const command = (id, ...args) => page.evaluate(async ({ id, args }) => { await globalThis.workbench.commands.executeCommand(id, ...args); }, { id, args });
  const api = (path, options = {}) => page.evaluate(async ({ path, options }) => {
    const auth = (await (await fetch('/api/gateway/auth/local-credential')).json()).data;
    const response = await fetch(path, { ...options, headers: { 'X-Local-Token': auth.token, 'Content-Type': 'application/json', ...(options.headers ?? {}) },
      body: options.body && JSON.stringify(options.body) });
    const envelope = await response.json();
    if (!response.ok || envelope.code !== 0 || envelope.request_id !== response.headers.get('X-Request-ID')) throw new Error(`${path}: ${response.status} ${JSON.stringify(envelope)}`);
    return envelope.data;
  }, { path, options });
  await page.goto(input.baseUrl, { waitUntil: 'domcontentloaded' });
  await expect(page.getByTestId('workspace-navigation-root-drop-target')).toBeVisible({ timeout: 30_000 });
  await page.waitForFunction(() => !!globalThis.workbench?.commands?.executeCommand);
  const health = await api('/api/gateway/health');
  const workspaces = await api('/api/gateway/workspaces');
  await api('/api/v1/workspace');
  const active = workspaces.active_workspace;
  assert(active?.workspace_id && active.gateway_id === health.gateway_id);
  const workspace = workspaces.items.find(item => item.workspace_id === active.workspace_id && item.gateway_id === health.gateway_id);
  const gatewayHeaders = { 'X-Backyard-Target-Gateway-Id': health.gateway_id };
  const workspaceHeaders = { ...gatewayHeaders, 'X-Backyard-Workspace-Id': active.workspace_id };
  result.owner = { gatewayId: health.gateway_id, workspaceId: active.workspace_id };
  const quick = page.locator('.quick-input-widget');
  const modal = page.locator('.monaco-dialog-box[role="dialog"]');
  const text = page.locator('.editor-instance:visible .monaco-editor .view-lines').last();
  const tab = page.locator('.tabs-container .tab.active:visible').last();
  const pick = async label => {
    await page.mouse.move(5, 5);
    await expect(quick).toBeVisible();
    await quick.locator('.monaco-list-row').filter({ hasText: label }).first().click();
  };
  const open = async (target, source) => {
    const opened = command('backyard.settings.openSource');
    await pick(target); await pick(source); await opened;
    await expect(text).toBeVisible();
    await expect(tab).toContainText(source + '.jsonc');
  };
  const replace = async content => {
    await text.click(); await page.keyboard.press('Control+Home'); await page.keyboard.press('Control+A');
    await page.evaluate(value => navigator.clipboard.writeText(value), content);
    await page.keyboard.press('Control+V');
    await expect(tab).toHaveClass(/\bdirty\b/);
  };
  const save = async () => {
    await command('workbench.action.files.save');
    await expect(modal).toBeHidden();
    await expect(tab).not.toHaveClass(/\bdirty\b/);
  };
  const gatewayPath = '/api/gateway/config/sources/gateway_mutable_override';
  const workspacePath = '/api/v1/config/sources/workspace_root_mutable_override';
  const update = (jsonc, path, value) => applyEdits(jsonc, modify(jsonc, path, value, { formattingOptions: { insertSpaces: true, tabSize: 2 } }));
  const resourceSource = (source, gatewayScope) => quick.locator('.monaco-list-row').filter({ hasText: source + '.jsonc' })
    .filter({ hasText: gatewayScope ? '配置来源 · Gateway ·' : `配置来源 · ${workspace.name} ·` });
  const chooseSource = async (source, gatewayScope = false, modifiers = []) => {
    // 原列表在异步来源结算后会替换键盘焦点；点击当时的精确资源项，不沿旧 focused 行回车。
    await resourceSource(source, gatewayScope).click({ modifiers });
    await expect(quick).toBeHidden();
  };
  const showSources = async (source = 'workspace_root_mutable_override', gatewayScope = false) => {
    await page.mouse.move(5, 5);
    await command('backyard.quickAccess.resources', result.owner);
    await expect(quick.locator('input').first()).toHaveValue('resource ');
    await quick.locator('input').first().fill('resource ' + source);
    await expect(resourceSource(source, gatewayScope)).toBeVisible();
    // 只等本次有限来源发现请求；页面的常驻通道与后台轮询不属于Picker完成条件。
    await expect.poll(() => pendingDiscovery.size).toBe(0);
    await expect(quick.locator('[role="progressbar"]')).toHaveAttribute('aria-hidden', 'true');
  };
  const contrast = async (name, selector) => {
    await page.mouse.move(5, 5);
    const check = spawnSync('bun', ['run', 'check:theme-contrast', '--', page.url(), '--cdp',
      `http://127.0.0.1:${input.cdpPort}`, '--selector', selector], { encoding: 'utf8', timeout: 18000 });
    await writeFile(`${input.artifacts}/contrast-${name}.log`, check.stdout + check.stderr);
    await page.screenshot({ path: `${input.artifacts}/${name}.png` });
    assert.equal(check.status, 0, check.stderr);
    assert.match(check.stdout, /警告 0 项/);
  };
  result.phase = 'remember-settings-scope';
  const settingsScope = page.locator('.settings-category-context:visible .settings-scope-button').last();
  const owner = { gatewayId: active.gateway_id, workspaceId: active.workspace_id };
  await command('backyard.settings.modelPlans', owner);
  await expect(settingsScope).toHaveText('所有工作区');
  await settingsScope.click();
  await page.locator('.backyard-search-dropdown:visible').getByRole('option', { name: workspace.name, exact: true }).click();
  await expect(settingsScope).toHaveText(workspace.name);
  await command('workbench.action.closeAllEditors');
  await page.reload({ waitUntil: 'domcontentloaded' });
  await expect(page.getByTestId('workspace-navigation-root-drop-target')).toBeVisible({ timeout: 30_000 });
  await page.waitForFunction(() => !!globalThis.workbench?.commands?.executeCommand);
  await command('backyard.settings.agents', owner);
  await expect(settingsScope).toHaveText(workspace.name);
  await settingsScope.click();
  await page.locator('.backyard-search-dropdown:visible').getByRole('option', { name: '所有工作区', exact: true }).click();
  await expect(settingsScope).toHaveText('所有工作区');
  await command('workbench.action.closeAllEditors');
  await command('backyard.settings.modelsProviders', owner);
  await expect(settingsScope).toHaveText('所有工作区');
  for (const [theme, width] of [['Light Modern', 840], ['Dark Modern', 1500]]) {
    await page.setViewportSize({ width, height: 950 });
    const choosing = command('workbench.action.selectTheme');
    await quick.locator('input').first().fill(theme);
    await quick.locator('.monaco-list-row').filter({ hasText: theme }).first().click();
    await choosing;
    await contrast('scope-' + width, '.settings-category-context');
  }
  await command('workbench.action.closeAllEditors');
  assert.equal(result.writes.length, 0);
  result.scope_restored = true;

  result.phase = 'form-draft-recovery';
  await command('backyard.settings.openTarget', undefined, { source_key: 'gateway_mutable_override' });
  const form = page.locator('.settings-editor:visible').last();
  await expect(form).toBeVisible();
  await command('settings.action.search');
  await page.keyboard.insertText('@id:logging.runtime.pretty');
  const draftCheckbox = form.locator('[data-key="logging.runtime.pretty"]').getByRole('checkbox');
  const draftValue = await draftCheckbox.getAttribute('aria-checked') === 'true' ? 'false' : 'true';
  await draftCheckbox.click();
  await expect(draftCheckbox).toHaveAttribute('aria-checked', draftValue);
  await expect(tab).toHaveClass(/\bdirty\b/);
  const review = command('backyard.settings.rebaseSource');
  await expect(modal).toContainText('以最新来源重新预检');
  await modal.getByRole('button', { name: '取消', exact: true }).click();
  await review;
  await expect(draftCheckbox).toHaveAttribute('aria-checked', draftValue);
  const gatewayJsonTab = page.locator('.tabs-container .tab').filter({ hasText: 'gateway_mutable_override.jsonc' });
  // 跨过原生文件追踪器的 800ms 批处理窗口，再确认草稿只出现在设置页。
  await page.waitForTimeout(1000);
  await expect(gatewayJsonTab).toHaveCount(0);
  page.once('dialog', dialog => dialog.accept());
  await page.reload({ waitUntil: 'domcontentloaded' });
  await expect(form).toBeVisible({ timeout: 30_000 });
  await expect(tab).toHaveClass(/\bdirty\b/);
  await command('settings.action.search');
  await page.keyboard.press('Control+A');
  await page.keyboard.insertText('@id:logging.runtime.pretty');
  await expect(draftCheckbox).toHaveAttribute('aria-checked', draftValue);
  await page.waitForTimeout(1000);
  await expect(gatewayJsonTab).toHaveCount(0);
  await command('settings.switchToJSON');
  await expect(gatewayJsonTab).toBeVisible();
  await expect(gatewayJsonTab).toHaveClass(/\bdirty\b/);
  await command('workbench.action.files.revert');
  await command('workbench.action.closeAllEditors');
  result.form_draft_recovered_without_json_tab = true;

  result.phase = 'resource-discovery';
  const readsBeforeDiscovery = result.sourceReads.length;
  await showSources();
  assert.equal(result.sourceDiscoveries.filter(item => item.phase === result.phase).length, 2);
  assert.equal(result.sourceReads.length, readsBeforeDiscovery, '浏览配置来源不能提前读正文');
  assert.equal(result.writes.length, 0);
  await quick.locator('input').first().fill('resource gateway_mutable_override');
  await expect(resourceSource('gateway_mutable_override', true)).toBeVisible();
  assert.equal(result.sourceDiscoveries.filter(item => item.phase === result.phase).length, 2, '逐键筛选不能重读目录');
  await page.keyboard.press('Escape');
  assert.equal(result.sourceReads.length, readsBeforeDiscovery);
  result.resource_browse_only = true;
  result.phase = 'gateway-save';
  await showSources('gateway_mutable_override', true); await chooseSource('gateway_mutable_override', true);
  await expect(tab).toContainText('gateway_mutable_override.jsonc');
  let gatewayDocument = await api(gatewayPath, { headers: gatewayHeaders });
  const gatewayDraft = '// Gateway 来源注释\n' + update(gatewayDocument.jsonc, ['settings', 'gateway', 'logging', 'runtime', 'level'], 'debug');
  await replace(gatewayDraft);
  // 保留 Web 默认 autoSave；来源编辑必须自行只允许显式保存。
  await page.waitForTimeout(1500);
  assert.equal(result.writes.length, 0);
  await save();
  gatewayDocument = await api(gatewayPath, { headers: gatewayHeaders });
  assert.equal(parse(gatewayDocument.jsonc).settings.gateway.logging.runtime.level, 'debug');
  assert(gatewayDocument.jsonc.includes('// Gateway 来源注释'));
  assert(gatewayDocument.edit === null || gatewayDocument.edit === undefined);
  result.gateway_saved = true;
  result.phase = 'manifest-settings-without-runtime';
  await installPlugin(api, { gateway_id: health.gateway_id, path: input.packagePath });
  const beforeBinding = await api(gatewayPath, { headers: gatewayHeaders });
  const binding = { package_id: 'source.settings-probe', package_version: '1.0.0', plugin_id: 'preference', enabled: false };
  const bindingIntent = { gateway_id: health.gateway_id, source_key: beforeBinding.source_key,
    jsonc: update(beforeBinding.jsonc, ['settings', 'gateway', 'plugins', 'runtime', 'entries'], [binding]), base_file_digest: beforeBinding.file_digest,
    base_layer_revision: beforeBinding.layer_revision, base_layer_digest: beforeBinding.layer_digest,
    expected_active_revision: beforeBinding.active_revision, expected_active_digest: beforeBinding.active_digest, idempotency_key: randomUUID() };
  await api(gatewayPath + '/preflight', { method: 'POST', headers: gatewayHeaders, body: bindingIntent });
  await api(gatewayPath, { method: 'PUT', headers: gatewayHeaders, body: bindingIntent });
  // 原 JSON 标签仍持有旧 CAS；先沿正式 revert 读回新来源，不能由测试给模型注入基线。
  await open('Gateway 配置', 'gateway_mutable_override');
  await command('workbench.action.files.revert');

  {
    const settings = page.locator('.settings-editor:visible').last();
    await command('workbench.view.extensions');
    const plugins = page.locator('.service-plugin-packages-view');
    await selectPluginScope(page, 'gateway');
    const preference = plugins.locator('[data-package-id="source.settings-probe"][data-plugin-id="preference"]');
    await preference.getByRole('button', { name: /^管理 / }).click();
    await page.getByRole('menuitem', { name: '插件设置', exact: true }).click({ delay: 160 });
    await expect(settings.locator('.settings-header .view-lines')).toHaveText('@ext:source.settings-probe/preference');
    const parameter = settings.locator('[data-key="plugins.configuration.values.source%2Esettings-probe.preference.visible"]');
    await expect(parameter).toBeVisible();
    await parameter.getByRole('checkbox').click();
    const writablePluginSource = '/api/gateway/config/sources/gateway_local_mutable_override';
    await command('workbench.action.files.save');
    assert.equal(result.writes.at(-1).path, writablePluginSource);
    const pluginDocument = await api(writablePluginSource, { headers: gatewayHeaders });
    assert.equal(parse(pluginDocument.jsonc).settings.gateway.plugins.configuration.values['source.settings-probe'].preference.visible, true);
    const runtime = await api('/api/gateway/service-plugins/status', { method: 'POST', body: { gateway_id: health.gateway_id } });
    assert(runtime.plugins.filter(plugin => plugin.binding.package_id === binding.package_id).every(plugin => !plugin.instance));
    result.plugin_schema_saved_without_runtime = true;
    await command('workbench.action.closeActiveEditor');
    await command('workbench.view.explorer');
  }

  result.phase = 'shared-workspace-source-save';
  const sharedPath = '/api/v1/config/sources/workspace_mutable_override';
  const sharedBefore = await api(sharedPath, { headers: workspaceHeaders });
  assert.equal(sharedBefore.writable, true);
  await showSources('workspace_mutable_override');
  await chooseSource('workspace_mutable_override');
  await expect(tab).toContainText('workspace_mutable_override.jsonc');
  await replace(sharedBefore.jsonc + '\n// 共享用户来源经正式编辑器保存\n');
  await command('notifications.hideToasts');
  await command('workbench.action.files.save');
  await expect(modal).toBeHidden();
  await expect(page.locator('.notifications-toasts').getByText('配置已保存；当前生效的设置没有变化。', { exact: true })).toBeVisible();
  await expect(tab).not.toHaveClass(/\bdirty\b/);
  const sharedAfter = await api(sharedPath, { headers: workspaceHeaders });
  assert(sharedAfter.jsonc.includes('// 共享用户来源经正式编辑器保存'));
  assert(sharedAfter.fanout.source_generation > sharedBefore.fanout.source_generation);
  assert.equal(sharedAfter.fanout.coverage, 'observed_only');
  const sharedResult = sharedAfter.fanout.workspaces.find(item => item.workspace_id === active.workspace_id);
  assert.equal(sharedResult.status, 'applied');
  assert.equal(sharedResult.result, 'unchanged');
  result.shared_user_source = { generation: sharedAfter.fanout.source_generation,
    fanout_id: sharedAfter.fanout.fanout_id, result: sharedResult.result, unchanged_notice_shown: true };

  // 并发编辑者走真实预检和写入，原工作台仍持有自己的草稿和旧基线。
  const concurrentSave = async (jsonc, document = workspaceDocument, path = workspacePath) => {
    const external = { gateway_id: health.gateway_id, workspace_id: active.workspace_id, source_key: document.source_key,
      jsonc, base_file_digest: document.file_digest, base_layer_revision: document.layer_revision,
      base_layer_digest: document.layer_digest, expected_active_revision: document.active_revision,
      expected_active_digest: document.active_digest, idempotency_key: randomUUID() };
    await api(path + '/preflight', { method: 'POST', headers: workspaceHeaders, body: external });
    await api(path, { method: 'PUT', headers: workspaceHeaders, body: external });
  };
  result.phase = 'workspace-save-with-frozen-owner';
  await showSources(); await chooseSource('workspace_root_mutable_override', false, ['Alt']);
  await expect(page.locator('.editor-group-container')).toHaveCount(2);
  await expect(tab).toContainText('workspace_root_mutable_override.jsonc');
  result.resource_open_and_save = true;
  let workspaceDocument = await api(workspacePath, { headers: workspaceHeaders });
  const workspaceDraft = '// Workspace 来源注释\n' + update(workspaceDocument.jsonc, ['settings', 'workspace', 'default_agent'], 'default');
  await replace(workspaceDraft);
  // 焦点切换到 Gateway 设置再返回，原工作区文件的目标不随管理选择变化。
  await command('workbench.action.previousEditor');
  await command('workbench.action.nextEditor');
  result.phase = 'inherited-active-revision';
  const inheritedPath = '/api/v1/config/sources/workspace_local_mutable_override';
  const inherited = await api(inheritedPath, { headers: workspaceHeaders });
  const observed = page.waitForResponse(async response => {
    if (response.request().method() !== 'GET' || new URL(response.url()).pathname !== workspacePath || !response.ok()) return false;
    return (await response.json()).data.active_revision > workspaceDocument.active_revision;
  });
  const turns = inherited.source_effective.session_history.loading.initial.turns === 7 ? 6 : 7;
  await concurrentSave(update(inherited.jsonc, ['settings', 'workspace', 'session_history', 'loading', 'initial', 'turns'], turns),
    inherited, inheritedPath);
  const refreshed = (await (await observed).json()).data;
  assert.equal(refreshed.file_digest, workspaceDocument.file_digest);
  assert.equal(refreshed.layer_revision, workspaceDocument.layer_revision);
  assert.equal(refreshed.layer_digest, workspaceDocument.layer_digest);
  await expect(tab).toHaveClass(/\bdirty\b/);
  const preflightCount = result.preflights.length, writeCount = result.writes.length;
  await save();
  assert.equal(result.preflights.length, preflightCount + 1, '已收到继承层更新时首次预检就应通过');
  assert.equal(result.preflights.at(-1).expected_active_revision, refreshed.active_revision);
  assert.equal(result.writes.length, writeCount + 1);
  assert.equal(result.writes.at(-1).idempotency_key, result.preflights.at(-1).idempotency_key);
  result.inherited_revision = { previous: workspaceDocument.active_revision, observed: refreshed.active_revision,
    submitted: result.writes.at(-1).expected_active_revision };
  workspaceDocument = await api(workspacePath, { headers: workspaceHeaders });
  assert.equal(parse(workspaceDocument.jsonc).settings.workspace.default_agent, 'default');
  assert(workspaceDocument.jsonc.includes('// Workspace 来源注释'));
  const workspaceWrite = result.writes.find(record => record.path === workspacePath);
  assert.equal(workspaceWrite.workspace_id, active.workspace_id);
  result.workspace_saved = true; result.frozen_owner = true;

  result.phase = 'real-validation-marker-and-stale-array';
  const validBeforeValidation = workspaceDocument.jsonc;
  const proxyPath = ['settings', 'network', 'proxy'];
  const arrayPath = [...proxyPath, 'bypass'];
  // 原文档 schema 直接校验网络互斥块；合并后的业务路径不能冒充原文坐标。
  const invalidArray = update(validBeforeValidation, proxyPath, { mode: 'explicit', url: 'http://proxy.invalid', bypass: ['有效条目', 7] });
  await replace(invalidArray);
  await command('notifications.clearAll');
  const failureReady = page.waitForResponse(response => response.request().method() === 'POST'
    && new URL(response.url()).pathname === workspacePath + '/preflight' && response.status() === 422);
  const writesBeforeValidation = result.writes.length;
  await command('workbench.action.files.save');
  const validationResponse = await failureReady, validationBody = await validationResponse.json();
  assert.equal(validationBody.request_id, validationResponse.headers()['x-request-id']);
  const sourceUri = workspaceDocument.nodes.find(node => node.source_key === workspaceDocument.source_key).source_uri;
  assert.equal(validationBody.detail.details.source_uri, sourceUri);
  // oneOf 的真实诊断指向完整 proxy 块，不擅自把 union 失败改成数组元素坐标。
  const validationIssue = validationBody.detail.details.issues.find(issue => JSON.stringify(issue.path) === JSON.stringify(proxyPath));
  assert(validationIssue?.path_exact === true, JSON.stringify(validationBody));
  assert.equal(validationIssue.code, 'oneOf');
  assert.equal(result.writes.length, writesBeforeValidation, '失败预检不能进入真实PUT');
  const validationNotice = page.locator('.notification-list-item').filter({ hasText: '草稿已保留' }).filter({ has: page.locator('.notification-list-item-message') });
  await expect(validationNotice).toHaveCount(1);
  const summary = await validationNotice.locator('.notification-list-item-message').innerText();
  assert(Array.from(summary).length <= 160 && !summary.includes(validationBody.request_id), summary);
  await page.setViewportSize({ width: 720, height: 950 });
  await expect(validationNotice).toBeVisible();
  assert.equal(await validationNotice.locator('.notification-list-item-message').innerText(), summary);
  await page.setViewportSize({ width: 1500, height: 950 });
  await validationNotice.locator('.codicon-notifications-configure').click();
  await page.getByRole('menuitem', { name: '复制安全诊断', exact: true }).click();
  const copiedValidation = await page.evaluate(() => navigator.clipboard.readText());
  assert(copiedValidation.includes(validationBody.request_id) && copiedValidation.includes(sourceUri), copiedValidation);
  await command('workbench.actions.view.problems');
  const exactProblems = page.locator('.markers-panel .monaco-list-row').filter({ has: page.locator('.marker-source', { hasText: 'Backyard' }) });
  await expect(exactProblems).toHaveCount(1);
  const originalProblem = await exactProblems.innerText();
  assert(originalProblem.includes(validationIssue.message), originalProblem);
  await command('workbench.action.closePanel');
  await command('notifications.hideToasts');
  await text.click(); await page.keyboard.press('Control+Home'); await page.keyboard.press('F8');
  const markerWidget = page.locator('.editor-instance:visible .marker-widget').last();
  await expect(markerWidget).toBeVisible();
  await expect(markerWidget).toContainText('Backyard');
  await expect(markerWidget).toContainText(validationIssue.message);
  await page.keyboard.press('Escape');
  // 原生复制读取当前草稿；诊断动作不得改写用户正文。
  await text.click(); await page.keyboard.press('Control+A'); await page.keyboard.press('Control+C');
  assert.equal(await page.evaluate(() => navigator.clipboard.readText()), invalidArray);

  let releaseLate, lateFetched;
  const held = new Promise(resolve => { lateFetched = resolve; });
  const release = new Promise(resolve => { releaseLate = resolve; });
  let heldResponse;
  const delayRealValidation = async route => {
    if (route.request().method() !== 'POST') { await route.continue(); return; }
    // 延迟真实owner产生的422，保留正文和身份；不构造诊断metadata。
    const response = await route.fetch();
    assert.equal(response.status(), 422);
    heldResponse = { body: await response.json(), request_id: response.headers()['x-request-id'] };
    lateFetched(); await release;
    await route.fulfill({ response });
  };
  await page.route('**/api/v1/config/sources/workspace_root_mutable_override/preflight', delayRealValidation);
  await command('notifications.clearAll');
  const lateSave = command('workbench.action.files.save');
  try {
    await held;
    const reordered = update(invalidArray, arrayPath, [7, '有效条目']);
    await replace(reordered);
    releaseLate(); await lateSave;
    await command('workbench.actions.view.problems');
    await expect(exactProblems).toHaveCount(0);
    await expect(page.locator('.notification-list-item-message').filter({ hasText: '草稿已保留' })).toBeVisible();
    result.validation = { request_id: validationBody.request_id, source_uri: sourceUri, issue: validationIssue,
      wide_and_narrow_summary: summary, copied_original: true, f8_problem: originalProblem,
      late_request_id: heldResponse.request_id, late_issue: heldResponse.body.detail.details.issues[0],
      same_uri_array_reordered_without_marker: true };
  } finally {
    releaseLate(); await page.unroute('**/api/v1/config/sources/workspace_root_mutable_override/preflight', delayRealValidation);
    await lateSave;
  }
  await command('workbench.action.closePanel');
  // 两次无效预检均未写入，直接恢复已保存版本，再开始独立的冲突场景。
  await command('workbench.action.files.revert');
  await expect(tab).not.toHaveClass(/\bdirty\b/);
  workspaceDocument = await api(workspacePath, { headers: workspaceHeaders });
  assert.equal(workspaceDocument.jsonc, validBeforeValidation);

  result.phase = 'merge-independent-settings';
  const retention = ['settings', 'workspace', 'logging', 'llm_requests', 'retention'];
  await replace(update(workspaceDocument.jsonc, [...retention, 'max_records'], 17));
  await concurrentSave(update(workspaceDocument.jsonc, [...retention, 'max_bytes'], 2097152));
  const beforeMerge = result.writes.length;
  await save();
  assert.equal(result.writes.length, beforeMerge + 1);
  workspaceDocument = await api(workspacePath, { headers: workspaceHeaders });
  assert.deepEqual(parse(workspaceDocument.jsonc).settings.workspace.logging.llm_requests.retention, { max_records: 17, max_bytes: 2097152 });
  assert(workspaceDocument.jsonc.includes('// Workspace 来源注释'));
  result.phase = 'resolve-overlapping-settings';
  await replace(update(workspaceDocument.jsonc, [...retention, 'max_records'], 18));
  await concurrentSave(update(update(workspaceDocument.jsonc, [...retention, 'max_records'], 19), [...retention, 'max_bytes'], 3145728));
  const beforeChoice = result.writes.length;
  const resolveConflict = command('workbench.action.files.save');
  await expect(modal).toContainText('/settings/workspace/logging/llm_requests/retention/max_records');
  assert.equal(result.writes.length, beforeChoice);
  await contrast('merge-dialog', '.monaco-dialog-box');
  await modal.getByRole('button', { name: '保留我的修改', exact: true }).click();
  await resolveConflict;
  await expect(tab).not.toHaveClass(/\bdirty\b/);
  assert.equal(result.writes.length, beforeChoice + 1);
  workspaceDocument = await api(workspacePath, { headers: workspaceHeaders });
  assert.deepEqual(parse(workspaceDocument.jsonc).settings.workspace.logging.llm_requests.retention, { max_records: 18, max_bytes: 3145728 });
  result.merged_settings = true;

  result.phase = 'real-cas-conflict';
  const draft = workspaceDocument.jsonc + '\n// 冲突时必须保留的草稿\n';
  await replace(draft);
  await concurrentSave(workspaceDocument.jsonc + '\n// 另一编辑者已提交\n');
  // 原热退出备份须带上编辑时的 CAS；刷新不能把旧草稿换成最新来源基线。
  page.once('dialog', dialog => dialog.accept());
  await page.reload({ waitUntil: 'domcontentloaded' });
  await expect(page.getByTestId('workspace-navigation-root-drop-target')).toBeVisible({ timeout: 30_000 });
  await page.waitForFunction(() => !!globalThis.workbench?.commands?.executeCommand);
  await expect(text).toContainText('冲突时必须保留的草稿');
  await expect(tab).toHaveClass(/\bdirty\b/);
  result.draft_restored_after_reload = true;
  const count = result.writes.length;
  const rejectedPreflight = page.waitForResponse(response => response.request().method() === 'POST'
    && new URL(response.url()).pathname === workspacePath + '/preflight' && response.status() === 409);
  await command('workbench.action.files.save');
  await rejectedPreflight;
  await expect(page.locator('.notification-list-item-message').filter({ hasText: '草稿已保留' })).toBeVisible();
  assert.equal(result.writes.length, count, '预检冲突不得发起 PUT');
  await expect(text).toContainText('冲突时必须保留的草稿');
  await expect(tab).toHaveClass(/\bdirty\b/);
  assert((await api(workspacePath, { headers: workspaceHeaders })).jsonc.includes('另一编辑者已提交'));
  result.conflict_kept_draft = true;
  const rebased = command('backyard.settings.rebaseSource');
  await expect(modal).toContainText('以最新来源重新预检');
  await modal.getByRole('button', { name: '使用最新基线', exact: true }).click(); await rebased;
  await expect(text).toContainText('冲突时必须保留的草稿'); await save();

  result.phase = 'committed-response-lost';
  await replace(draft + '// 本次提交响应丢失\n');
  let intercepted = 0;
  const dropSavedResponse = async route => {
    if (route.request().method() !== 'PUT') { await route.continue(); return; }
    intercepted++;
    // 真正的 owner 已完成提交后丢弃响应；这是显式传输故障替身。
    const response = await route.fetch();
    assert.equal(response.status(), 200);
    await route.abort('connectionreset');
  };
  await page.route('**/api/v1/config/sources/workspace_root_mutable_override', dropSavedResponse);
  const beforeUnknown = result.writes.length;
  await save();
  await page.unroute('**/api/v1/config/sources/workspace_root_mutable_override', dropSavedResponse);
  assert.equal(intercepted, 1); assert.equal(result.writes.length, beforeUnknown + 1);
  const originalKey = result.writes.at(-1).idempotency_key;
  assert(result.sourceReads.some(record => new URLSearchParams(record.query).get('idempotency_key') === originalKey));
  assert((await api(workspacePath, { headers: workspaceHeaders })).jsonc.includes('本次提交响应丢失'));
  result.unknown_not_replayed = true;
  result.transportFault = '真实 PUT 提交成功后由 Playwright 丢弃响应；原键 GET 确认，不重发 PUT';

  result.phase = 'original-settings-editor';
  const oldHostRequests = [];
  const hostRequest = request => { if (new URL(request.url()).pathname.includes('/extension-configurations/')) oldHostRequests.push(request.url()); };
  page.on('request', hostRequest);
  const openingForm = command('backyard.settings.openTarget');
  await pick('Gateway 配置'); await pick('gateway_mutable_override'); await openingForm;
  const settings = page.locator('.settings-editor:visible').last();
  await expect(settings).toBeVisible();
  await expect(settings.locator('.settings-context-label')).toContainText(health.gateway_id);
  const configStatus = settings.locator('.settings-context-label details').first();
  const configStatusToggle = configStatus.locator(':scope > summary');
  const revisionDetail = configStatus.getByText(/生效版本：.*待应用版本：/);
  await expect(revisionDetail).toBeHidden();
  await configStatusToggle.click();
  await expect(revisionDetail).toBeVisible();
  await expect(revisionDetail).toHaveCSS('white-space', 'pre-line');
  await configStatusToggle.click();
  await command('settings.action.search');
  await page.keyboard.insertText('@id:logging.runtime.pretty');
  const pretty = settings.locator('[data-key="logging.runtime.pretty"]');
  await expect(pretty).toBeVisible();
  const expectedPretty = !(await api(gatewayPath, { headers: gatewayHeaders })).source_effective.logging.runtime.pretty;
  const beforeFormWrite = result.writes.length;
  await pretty.getByRole('checkbox').click();
  await expect(tab).toHaveClass(/\bdirty\b/);
  // 表单先改原文本草稿；打开 JSON、回到表单仍共享同一 dirty 模型，未自动提交。
  await command('settings.switchToJSON');
  await expect(tab).toContainText('gateway_mutable_override');
  await expect(tab).toHaveClass(/\bdirty\b/);
  await text.click(); await page.keyboard.press('Control+A'); await page.keyboard.press('Control+C');
  const sharedDraft = await page.evaluate(() => navigator.clipboard.readText());
  assert.equal(parse(sharedDraft).settings.gateway.logging.runtime.pretty, expectedPretty);
  const returningForm = command('backyard.settings.openTarget');
  await pick('Gateway 配置'); await pick('gateway_mutable_override'); await returningForm;
  await expect(settings).toBeVisible();
  assert.equal(result.writes.length, beforeFormWrite);
  result.form_and_json_share_draft = true;
  const groupsBeforeGrid = await page.locator('.editor-group-container').count();
  await command('workbench.action.splitEditorRight');
  await expect(page.locator('.editor-group-container')).toHaveCount(groupsBeforeGrid + 1);
  await expect(page.locator('.settings-editor:visible')).toHaveCount(2);
  const dirtySettingsGroups = await page.locator('.settings-editor:visible').evaluateAll(editors => editors.map(editor => {
    const group = editor.closest('.editor-group-container');
    return group ? [...group.querySelectorAll('.tabs-container .tab.dirty')].length : 0;
  }));
  assert(dirtySettingsGroups.every(count => count > 0), JSON.stringify(dirtySettingsGroups));
  result.grid_kept_shared_dirty_source = true;
  await command('workbench.action.files.save');
  await expect.poll(async () => parse((await api(gatewayPath, { headers: gatewayHeaders })).jsonc).settings.gateway.logging.runtime.pretty).toBe(expectedPretty);
  await command('settings.action.search');
  await page.keyboard.press('Control+A'); await page.keyboard.insertText('@modified @id:logging.runtime.pretty');
  await expect(pretty).toBeVisible();
  await command('settings.switchToJSON');
  await expect(text).toBeVisible();
  await expect(tab).toContainText('gateway_mutable_override');
  assert.deepEqual(oldHostRequests, [], '正式来源设置不能调用旧 profile/view 配置桥');
  page.off('request', hostRequest);
  result.original_settings_form_saved = true;

  result.phase = 'readonly-and-state';
  const sources = await api('/api/gateway/config/sources', { headers: gatewayHeaders });
  const inline = sources.sources.find(source => source.layer === 'inline' && source.source_key);
  assert(inline);
  await open('Gateway 配置', inline.source_key);
  const readonlyBefore = result.writes.length;
  await text.click(); await page.keyboard.press('Control+Home'); await page.keyboard.insertText('// 不得写入\n');
  await expect(tab).not.toHaveClass(/\bdirty\b/);
  assert.equal(result.writes.length, readonlyBefore);
  await expect(text).not.toContainText('不得写入');
  const workspaceSources = await api('/api/v1/config/sources', { headers: workspaceHeaders });
  const workspaceInline = workspaceSources.sources.find(source => source.layer === 'inline' && source.source_key && source.uri);
  assert(workspaceInline, 'Workspace inline 来源必须由原 owner 提供 URI');
  await showSources(workspaceInline.source_key); await chooseSource(workspaceInline.source_key);
  await expect(tab).toContainText(workspaceInline.source_key + '.jsonc');
  await text.click(); await page.keyboard.press('Control+Home'); await page.keyboard.insertText('// 工作区内置来源不得写入\n');
  await expect(tab).not.toHaveClass(/\bdirty\b/);
  await expect(text).not.toContainText('工作区内置来源不得写入');
  assert.equal(result.writes.length, readonlyBefore);
  result.readonly = true;
  result.resource_readonly = true;
  result.phase = 'configuration-resource-uri';
  const openConfigurationUri = async (uri, sourceKey, modifiers = []) => {
    const parsed = await api('/api/gateway/resource-addresses/parse', { method: 'POST',
      body: { uri, local_gateway_id: health.gateway_id } });
    await command('workbench.action.quickOpen', parsed.reference_uri);
    const link = quick.locator(`[data-quick-input-id="link:${parsed.reference_uri}"]`);
    await expect(link).toBeVisible();
    await link.click({ modifiers });
    await expect(tab).toContainText(sourceKey + '.jsonc');
    await expect(text).toBeVisible();
    return parsed;
  };
  assert(inline.uri, 'Gateway inline 来源必须由原 owner 提供 URI');
  await openConfigurationUri(inline.uri, inline.source_key);
  const gatewayUser = sources.sources.find(source => source.source_key === 'gateway_mutable_override');
  assert(gatewayUser?.uri, 'Gateway 文件来源必须由原 owner 提供 URI');
  result.sourceCatalogs = { gateway: sources, workspace: workspaceSources };
  await openConfigurationUri(workspaceInline.uri, workspaceInline.source_key, ['Alt']);
  await text.click(); await page.keyboard.press('Control+Home'); await page.keyboard.insertText('// URI 打开仍只读\n');
  await expect(tab).not.toHaveClass(/\bdirty\b/);
  await expect(text).not.toContainText('URI 打开仍只读');
  assert.equal(result.writes.length, readonlyBefore, '配置 URI 打开不得绕过原来源 writer');
  result.configuration_uri_opened = true;
  result.phase = 'configuration-resource-reference';
  result.configurationReferences = [];
  const workspaceRoot = workspaceSources.sources.find(source => source.source_key === 'workspace_root_mutable_override');
  assert.equal(workspaceRoot?.layer, 'workspace');
  assert(workspaceRoot.uri, '工作区文件来源必须由原 owner 提供 URI');
  const workspaceAddress = await api('/api/gateway/resource-addresses/parse', { method: 'POST',
    body: { uri: workspaceRoot.uri, local_gateway_id: health.gateway_id, resource_gateway_id: health.gateway_id } });
  assert.equal(workspaceAddress.gateway_id, health.gateway_id);
  assert.equal(workspaceAddress.scope, 'workspace');
  assert.equal(workspaceAddress.scope_id, active.workspace_id);
  assert.equal(workspaceAddress.kind, 'config');
  for (const [source, gatewayScope] of [[inline, true], [gatewayUser, true], [workspaceInline, false], [workspaceRoot, false]]) {
    const parsed = await api('/api/gateway/resource-addresses/parse', { method: 'POST',
      body: { uri: source.uri, local_gateway_id: health.gateway_id, resource_gateway_id: health.gateway_id } });
    await showSources(source.source_key, gatewayScope);
    const discoveries = result.sourceDiscoveries.length, reads = result.sourceReads.length;
    await resourceSource(source.source_key, gatewayScope).hover();
    await resourceSource(source.source_key, gatewayScope).getByRole('button', { name: '复制资源链接', exact: true }).click();
    await expect.poll(() => page.evaluate(() => navigator.clipboard.readText())).toBe(parsed.reference_uri);
    await expect(quick).toBeVisible();
    await expect(quick.locator('input').first()).toBeFocused();
    assert.equal(result.sourceDiscoveries.length, discoveries, '候选复制复用已发现 URI，不重查目录');
    assert.equal(result.sourceReads.length, reads, '候选复制不得读取正文');
    await page.keyboard.press('Escape');
    await openConfigurationUri(source.uri, source.source_key);
    const openedReads = result.sourceReads.length, openedDiscoveries = result.sourceDiscoveries.length;
    await page.evaluate(() => navigator.clipboard.writeText('等待当前配置来源引用'));
    await command('backyard.resource.copyUri');
    assert.equal(await page.evaluate(() => navigator.clipboard.readText()), parsed.reference_uri);
    assert.equal(result.sourceReads.length, openedReads, '编辑器复制只查原来源目录，不读取正文');
    assert.equal(result.sourceDiscoveries.length, openedDiscoveries + 1);
    result.configurationReferences.push({ sourceKey: source.source_key, gatewayScope, uri: parsed.reference_uri });
  }
  assert.equal(result.writes.length, readonlyBefore);
  const status = command('backyard.settings.sourceStatus');
  await expect(quick).toBeVisible(); await expect(quick).toContainText('来源层');
  await page.keyboard.press('Escape'); await status;
  assert(!result.sourceReads.some(record => /\/(gateway_schema|workspace_schema)$/.test(record.path)), 'schema 必须复用 owner 文档，不能请求虚构来源');
  assert.deepEqual(result.pageErrors, []);
  result.phase = 'complete';
} catch (error) {
  result.error = error.stack ?? String(error);
  if (page) await page.screenshot({ path: `${input.artifacts}/settings-source-editor-failure.png`, fullPage: true });
  throw error;
} finally {
  await writeFile(input.resultPath, JSON.stringify(result, null, 2) + '\n');
  await browser?.close();
}
