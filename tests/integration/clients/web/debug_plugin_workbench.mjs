import assert from 'node:assert/strict';
import { writeFile } from 'node:fs/promises';
import { join } from 'node:path';
import { chromium } from 'playwright';
import { expect } from 'playwright/test';
import { testControl } from '../../../support/e2e_control/browser_client.mjs';
import { installPlugin } from '../../../support/plugin_package.mjs';
import { newOperationId } from '../../../support/operation_ids.mjs';
import { inspectSharedRuns } from './debug_native_shared_runs.mjs';

async function showModuleVariables(page) {
  const scope = page.locator('.debug-variables .monaco-list-row').filter({
    has: page.getByText('Module', { exact: true }),
  });
  await expect(scope).toBeVisible();
  if (await scope.getAttribute('aria-expanded') === 'false') await scope.locator('.monaco-tl-twistie').click();
  await expect(page.locator('.debug-variables')).toContainText('state');
}

const input = JSON.parse(process.env.BOXTEAM_DEBUG_UI_INPUT);
const result = { phase: 'initialization', pageErrors: [], dap: [] };
const errors = [];
let browser, page;
try {
  browser = await chromium.launch({ executablePath: process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH, headless: true });
  page = await browser.newPage({ viewport: { width: 1600, height: 1000 } });
  page.setDefaultTimeout(15_000);
  page.on('pageerror', error => result.pageErrors.push(error.message));
  let loseEvaluation = false;
  let lostEvaluationRequests = 0;
  let loseContinue = false;
  let lostContinueRequests = 0;
  // 只丢弃真实服务已经提交的求值回执；不替代执行、结果或状态。
  await page.routeWebSocket('**/api/v1/debug/node/runs/*/dap*', socket => {
    const server = socket.connectToServer();
    const channel = new URL(socket.url()).pathname;
    let lostSequence;
    let lostContinueSequence;
    socket.onMessage(raw => {
      const value = JSON.parse(raw.toString());
      result.dap.push({ direction: 'out', channel, value });
      if (loseEvaluation && value.command === 'evaluate' && value.arguments?.expression === 'state.counter += 1') {
        lostSequence = value.seq;
        lostEvaluationRequests++;
      }
      if (loseContinue && value.command === 'continue') {
        lostContinueSequence = value.seq;
        lostContinueRequests++;
      }
      server.send(raw);
    });
    server.onMessage(raw => {
      const value = JSON.parse(raw.toString());
      if (lostContinueSequence !== undefined && value.type === 'response' && value.request_seq === lostContinueSequence) {
        result.continueResponseLoss = { response: value, requestCount: lostContinueRequests };
        socket.close({ code: 1011, reason: 'integration_continue_response_lost' });
        server.close({ code: 1000, reason: 'integration_response_lost' });
        return;
      }
      if (lostSequence !== undefined && value.type === 'response' && value.request_seq === lostSequence) {
        result.responseLoss = { response: value, requestCount: lostEvaluationRequests };
        socket.close({ code: 1011, reason: 'integration_evaluate_response_lost' });
        server.close({ code: 1000, reason: 'integration_response_lost' });
        return;
      }
      result.dap.push({ direction: 'in', channel, value });
      socket.send(raw);
    });
  });
  await page.goto(input.baseUrl, { waitUntil: 'domcontentloaded' });
  await expect(page.locator('#workbench .monaco-workbench')).toBeVisible({ timeout: 30_000 });
  const api = async (path, options = {}, owner) => page.evaluate(async ({ path, options, owner }) => {
    const credential = await (await fetch('/api/gateway/auth/local-credential')).json();
    const response = await fetch(path, { ...options, headers: { 'X-Local-Token': credential.data.token,
      'Content-Type': 'application/json', ...(owner ? { 'X-BoxTeam-Target-Gateway-Id': owner.gatewayId,
        'X-BoxTeam-Workspace-Id': owner.workspaceId } : {}) }, body: options.body && JSON.stringify(options.body) });
    const value = await response.json();
    if (!response.ok || value.code !== 0 || value.request_id !== response.headers.get('X-Request-ID')) {
      throw new Error(`${path}: ${response.status} ${JSON.stringify(value)}`);
    }
    return value.data;
  }, { path, options, owner });
  result.initialization = [];
  for (const path of ['/api/gateway/health', '/api/gateway/workspaces', '/api/v1/workspace']) {
    result.initialization.push({ path, data: await api(path) });
  }
  const active = result.initialization[1].data.active_workspace;
  const owner = { gatewayId: active.gateway_id, workspaceId: active.workspace_id };
  result.owner = owner;
  const workspaceName = result.initialization[1].data.items.find(item =>
    item.gateway_id === owner.gatewayId && item.workspace_id === owner.workspaceId)?.name;
  assert(workspaceName, '活动工作区必须有可在 UI 中选择的登记名称');
  const bindDebugger = async (target, version, idempotencyKey) => {
    const path = `/api/v1/workspaces/${target.workspaceId}/config/sources/workspace_root_mutable_override`;
    const source = await api(path, {}, target), document = JSON.parse(source.jsonc);
    const workspace = document.settings.workspace;
    const runtime = (workspace.plugins ??= {}).runtime ??= {};
    runtime.entries = (runtime.entries ?? []).filter(entry =>
      entry.package_id !== 'boxteam.developer-tools' || entry.plugin_id !== 'debugging');
    if (version !== null) runtime.entries.push({
      package_id: 'boxteam.developer-tools', package_version: version, plugin_id: 'debugging', enabled: true,
    });
    const saved = await api(path, { method: 'PUT', body: { gateway_id: target.gatewayId, workspace_id: target.workspaceId,
      source_key: 'workspace_root_mutable_override', jsonc: JSON.stringify(document), base_file_digest: source.file_digest,
      base_layer_revision: source.layer_revision, base_layer_digest: source.layer_digest,
      expected_active_revision: source.active_revision, expected_active_digest: source.active_digest,
      idempotency_key: idempotencyKey } }, target);
    assert.equal(saved.edit.state, 'active');
  };
  await bindDebugger(owner, input.installedVersion, 'debug-ui-enable');
  let ready;
  await expect.poll(async () => {
    const snapshot = await api('/api/gateway/service-plugins/status', { method: 'POST', body: { gateway_id: owner.gatewayId } });
    ready = snapshot.plugins.find(item => item.binding.plugin_id === 'debugging' && item.binding.workspace_id === owner.workspaceId);
    if (ready?.state === 'failed') throw new Error(`Debug 插件启动失败: ${JSON.stringify(ready)}`);
    return ready?.state;
  }, { timeout: 45_000 }).toBe('ready');
  result.instance = ready.instance;
  if (input.scenario === 'native-ux') {
    const { inspectNativeDebugUX } = await import('./debug_native_ux.mjs');
    await inspectNativeDebugUX({ page, api, owner, result, artifacts: input.artifacts,
      workspaceName });
  } else {
  const session = await api('/api/v1/sessions', { method: 'POST', body: { title: 'Debug UI shared run' } }, owner);
  const thread = await api(`/api/v1/sessions/${session.session_id}/main-thread`, {}, owner);
  Object.assign(owner, { sessionId: session.session_id, threadId: thread.thread_id });
  if (input.scenario === 'native-collaboration') {
    await inspectSharedRuns({ api, browser, baseUrl: input.baseUrl, page, result, owner, workspaceName,
      sessionsRow: `catalog-node-${JSON.stringify([owner.gatewayId, owner.workspaceId])}-${owner.sessionId}`,
      replay: input.collaborationInteractions });
  } else {
  const registered = await api('/api/gateway/managed-workspaces', { method: 'POST', body: {
    root_path: input.siblingWorkspace, name: 'Debug sibling workspace', create_directory: false,
  } });
  const sibling = registered.items.find(item => item.gateway_id === owner.gatewayId && item.name === 'Debug sibling workspace');
  assert(sibling); assert.notEqual(sibling.workspace_id, owner.workspaceId);
  const otherOwner = { gatewayId: owner.gatewayId, workspaceId: sibling.workspace_id };
  await bindDebugger(otherOwner, input.installedVersion, 'debug-ui-enable-sibling');
  let siblingReady;
  await expect.poll(async () => {
    const snapshot = await api('/api/gateway/service-plugins/status', { method: 'POST', body: { gateway_id: owner.gatewayId } });
    siblingReady = snapshot.plugins.find(item => item.binding.plugin_id === 'debugging' && item.binding.workspace_id === otherOwner.workspaceId);
    if (siblingReady?.state === 'failed') throw new Error(`兄弟工作区Debug启动失败: ${JSON.stringify(siblingReady)}`);
    return siblingReady?.state;
  }, { timeout: 45_000 }).toBe('ready');
  assert.notEqual(siblingReady.instance.instance_id, ready.instance.instance_id);
  const otherSession = await api('/api/v1/sessions', { method: 'POST', body: { title: 'Debug focus destination' } }, otherOwner);
  const otherThread = await api(`/api/v1/sessions/${otherSession.session_id}/main-thread`, {}, otherOwner);
  Object.assign(otherOwner, { sessionId: otherSession.session_id, threadId: otherThread.thread_id });
  await api('/api/v1/debug/node/configurations', { method: 'POST', body: { session_id: owner.sessionId, thread_id: owner.threadId,
    name: 'UI shared Node', script_path: 'debug-ui.mjs', working_directory: '.', args: [], breakpoints: [] } }, owner);
  await api('/api/v1/debug/node/configurations', { method: 'POST', body: { session_id: otherOwner.sessionId, thread_id: otherOwner.threadId,
    name: 'Other Thread Node', script_path: 'debug-ui.mjs', working_directory: '.', args: [], breakpoints: [] } }, otherOwner);
  const threadScope = target => new URLSearchParams({ session_id: target.sessionId, thread_id: target.threadId });
  const configFor = async (target, name) => (await api(`/api/v1/debug/node/configurations?${threadScope(target)}`, {}, target))
    .find(item => item.name === name);
  const openScope = (target, title) => ({ ...target, title,
    workspaceKey: JSON.stringify([target.gatewayId, target.workspaceId]) });
  const isConfiguredStart = url => /^\/api\/v1\/debug\/node\/configurations\/[^/]+\/start$/.test(url.pathname);
  const mutations = [];
  page.on('request', request => {
    if (request.method() === 'PATCH' && new URL(request.url()).pathname.endsWith('/breakpoints')) mutations.push(request);
  });
  const state = () => api(`/api/v1/debug/node?${new URLSearchParams({ session_id: owner.sessionId, thread_id: owner.threadId })}`, {}, owner);
  const otherState = () => api(`/api/v1/debug/node?${new URLSearchParams({ session_id: otherOwner.sessionId,
    thread_id: otherOwner.threadId })}`, {}, otherOwner);
  const command = (id, ...args) => page.evaluate(async ({ id, args }) => {
    let timer;
    try {
      return await Promise.race([globalThis.workbench.commands.executeCommand(id, ...args),
        new Promise((_, reject) => { timer = setTimeout(() => reject(new Error(`工作台命令未完成: ${id}`)), 30_000); })]);
    } finally { clearTimeout(timer); }
  }, { id, args });
  const sessionRow = target => page.getByTestId(`catalog-node-${JSON.stringify([target.gatewayId, target.workspaceId])}-${target.sessionId}`)
    .locator(`button[data-session-id="${target.sessionId}"]`);
  await page.reload({ waitUntil: 'domcontentloaded' });
  await sessionRow(owner).dblclick();
  const groups = page.locator('.editor-group-container');
  const threadPane = groups.first().locator(`section.boxteam-thread[data-workspace-id="${owner.workspaceId}"][data-session-id="${owner.sessionId}"][data-thread-id="${owner.threadId}"]`);
  await expect(threadPane.getByTestId('composer-input')).toBeVisible();
  await threadPane.getByTestId('composer-input').click();
  await command('workbench.action.splitEditorRight');
  await expect(groups).toHaveCount(2);
  await command('workbench.action.focusSecondEditorGroup');
  await expect(groups.nth(1)).toHaveClass(/\bactive\b/);
  await command('_workbench.open', `boxteam-thread://${otherOwner.gatewayId}/${otherOwner.workspaceId}/${otherOwner.sessionId}/${otherOwner.threadId}`, [undefined, { pinned: true }]);
  const otherPane = groups.nth(1).locator(`section.boxteam-thread[data-session-id="${otherOwner.sessionId}"][data-thread-id="${otherOwner.threadId}"]`);
  await expect(threadPane.getByTestId('composer-input')).toBeVisible();
  await expect(otherPane.getByTestId('composer-input')).toBeVisible();
  await threadPane.getByTestId('composer-input').click();
  result.phase = 'editor-breakpoint';
  const roots = await api('/api/v1/workspace/files/roots', {}, owner);
  const quick = page.locator('.quick-input-widget');
  await command('workbench.action.focusFirstEditorGroup');
  await command('workbench.action.quickOpen', roots.workspace_uri + '/debug-ui.mjs');
  await quick.getByText('打开链接', { exact: true }).click();
  await expect(page.locator('.editor-instance .monaco-editor').filter({ visible: true }).locator('.view-lines')).toContainText('const state = { counter: 1 }');
  await page.locator('.editor-instance .monaco-editor').filter({ visible: true }).click();
  await command('workbench.action.gotoLine');
  await quick.locator('input').first().fill(':2'); await quick.locator('input').first().press('Enter');
  await expect(quick).not.toBeVisible();
  await expect(page.getByRole('button', { name: /^行 2，列 \d+$/ })).toBeVisible();
  await page.keyboard.press('F9');
  assert.equal((await configFor(owner, 'UI shared Node')).breakpoints.length, 0);
  assert.equal(mutations.length, 0, '未选择配置时 F9 不发送写请求');
  const selecting = command('boxteam.debug.threadConfiguration', openScope(owner, 'Debug UI shared run'));
  await quick.getByText('UI shared Node', { exact: true }).click();
  await quick.getByText('选中以编辑断点', { exact: true }).click();
  await selecting;
  const patchReply = page.waitForResponse(response => response.request().method() === 'PATCH'
    && new URL(response.url()).pathname.endsWith('/breakpoints'));
  await command('editor.debug.action.toggleBreakpoint');
  const patched = await patchReply;
  assert.equal(patched.status(), 200, await patched.text());
  const patchResult = await patched.json();
  assert.equal(patchResult.request_id, patched.headers()['x-request-id']);
  assert.equal(patchResult.data.breakpoints[0].line, 2);
  await expect(page.locator('.glyph-margin-widgets [class*="codicon-debug-breakpoint"]')).toHaveCount(1);
  const siblingConfig = await configFor(otherOwner, 'Other Thread Node');
  await api(`/api/v1/debug/node/configurations/${siblingConfig.configuration_id}?${threadScope(otherOwner)}&expected_revision=${siblingConfig.revision}`, {
    method: 'PUT', body: { session_id: otherOwner.sessionId, thread_id: otherOwner.threadId, name: siblingConfig.name,
      script_path: siblingConfig.script_path, breakpoints: [{ path: 'debug-ui.mjs', line: 2 }] },
  }, otherOwner);
  await command('workbench.action.focusFirstEditorGroup');
  await sessionRow(owner).dblclick();
  await expect(threadPane.getByTestId('composer-input')).toBeVisible();
  await threadPane.getByTestId('composer-input').click();
  result.phase = 'stale-launch-after-version-change';
  const originalPlugin = ready;
  const originalDeclaration = (await api(`/api/v1/debug/node/debugger-contributions?workspace_id=${owner.workspaceId}`, {}, owner)).debuggers[0];
  await installPlugin(api, { gateway_id: owner.gatewayId, path: input.upgradedPackage });
  let releaseStaleConfiguration, enterStaleConfiguration;
  const staleBarrier = new Promise(resolve => { releaseStaleConfiguration = resolve; });
  const staleEntered = new Promise(resolve => { enterStaleConfiguration = resolve; });
  const stalePattern = url => url.pathname === '/api/v1/debug/node/configurations'
    && url.searchParams.get('session_id') === owner.sessionId && url.searchParams.get('thread_id') === owner.threadId;
  const delayStaleConfiguration = async route => { enterStaleConfiguration(); await staleBarrier; await route.continue(); };
  await page.route(stalePattern, delayStaleConfiguration);
  // 原命令可由 DebugService 报错后返回 false，也可拒绝；业务入口的明确拒绝才是准入证据。
  const staleLaunching = command('boxteam.debug.start').then(value => ({ value }), error => ({ error: String(error) }));
  try {
    await Promise.race([staleEntered, staleLaunching.then(() => { throw new Error('旧启动没有进入冻结声明后的配置读取'); })]);
    await bindDebugger(owner, '0.2.0', 'debug-ui-switch-while-resolving');
    await expect.poll(async () => {
      const snapshot = await api('/api/gateway/service-plugins/status', { method: 'POST', body: { gateway_id: owner.gatewayId } });
      ready = snapshot.plugins.find(item => item.binding.plugin_id === 'debugging' && item.binding.workspace_id === owner.workspaceId);
      if (ready?.state === 'failed') throw new Error(`新版Debug插件启动失败: ${JSON.stringify(ready)}`);
      return [ready?.state, ready?.binding.package_version];
    }, { timeout: 45_000 }).toEqual(['ready', '0.2.0']);
    assert.notEqual(ready.instance.instance_id, originalPlugin.instance.instance_id);
    const siblingState = (await api('/api/gateway/service-plugins/status', { method: 'POST', body: { gateway_id: owner.gatewayId } }))
      .plugins.find(item => item.binding.workspace_id === otherOwner.workspaceId && item.binding.plugin_id === 'debugging');
    assert.equal(siblingState.instance.instance_id, siblingReady.instance.instance_id);
    const declaration = async target => (await api(`/api/v1/debug/node/debugger-contributions?workspace_id=${target.workspaceId}`, {}, target)).debuggers[0];
    const currentDeclaration = await declaration(owner), siblingDeclaration = await declaration(otherOwner);
    assert.equal(currentDeclaration.package_version, '0.2.0'); assert.equal(currentDeclaration.label, 'Node.js v2');
    assert.deepEqual(currentDeclaration.configuration_schema.properties.v2Only, { type: 'string' });
    assert.equal(siblingDeclaration.package_version, input.installedVersion); assert.equal(siblingDeclaration.label, 'Node.js');
    assert.equal(siblingDeclaration.configuration_schema.properties.v2Only, undefined);
    result.targetDeclarations = { current: currentDeclaration, sibling: siblingDeclaration };
    const rejected = page.waitForResponse(response => isConfiguredStart(new URL(response.url())));
    releaseStaleConfiguration();
    await expect(quick.getByText('UI shared Node', { exact: true })).toBeVisible();
    await quick.getByText('UI shared Node', { exact: true }).click();
    const response = await rejected;
    assert.equal(response.status(), 400);
    const sent = Object.fromEntries(new URL(response.url()).searchParams), failure = await response.json();
    assert.equal(sent.debugger_registration_id, originalDeclaration.registration_id);
    assert.equal(sent.session_id, owner.sessionId); assert.equal(sent.thread_id, owner.threadId);
    assert.equal(failure.request_id, response.headers()['x-request-id']);
    assert(JSON.stringify(failure).includes('冻结的 Node Debug 插件注册已失效'));
    const outcome = await staleLaunching;
    assert.match(outcome.error, /冻结的 Node Debug 插件注册已失效/);
    const unchanged = await state();
    assert.equal(unchanged.status, 'idle'); assert.equal(unchanged.run_id ?? null, null);
    assert.equal((await otherState()).status, 'idle');
    assert.equal(result.dap.length, 0, '被拒绝的旧声明不能创建目标或打开DAP');
    result.staleLaunch = { status: response.status(), request: sent, failure, outcome, ownerIdle: true,
      newVersion: ready.binding.package_version, oldPluginPid: originalPlugin.instance.process_id };
    result.instance = ready.instance;
  } finally {
    releaseStaleConfiguration();
    await page.unroute(stalePattern, delayStaleConfiguration);
  }
  result.phase = 'debug-start';
  let releaseConfiguration;
  const configurationBarrier = new Promise(resolve => { releaseConfiguration = resolve; });
  let enteredConfiguration;
  const configurationEntered = new Promise(resolve => { enteredConfiguration = resolve; });
  const configurationPattern = url => url.pathname === '/api/v1/debug/node/configurations'
    && url.searchParams.get('session_id') === owner.sessionId && url.searchParams.get('thread_id') === owner.threadId;
  const delayConfiguration = async route => {
    enteredConfiguration();
    await configurationBarrier;
    await route.continue();
  };
  await page.route(configurationPattern, delayConfiguration);
  const launching = command('boxteam.debug.start');
  try {
    await Promise.race([configurationEntered, launching.then(() => { throw new Error('调试启动未读取冻结 Thread 的配置'); })]);
    await otherPane.getByTestId('composer-input').click();
    releaseConfiguration();
    await expect(quick.getByText('UI shared Node', { exact: true })).toBeVisible();
    await expect(quick).toContainText('Node.js v2');
    await quick.getByText('UI shared Node', { exact: true }).click();
    await launching;
  } finally {
    releaseConfiguration();
    await page.unroute(configurationPattern, delayConfiguration);
  }
  let paused;
  await expect.poll(async () => { paused = await state(); return [paused.status, paused.call_stack[0]?.line]; }, { timeout: 20_000 }).toEqual(['paused', 2]);
  assert.equal(paused.debugger_binding.instance_id, ready.instance.instance_id);
  result.runId = paused.run_id; result.pid = paused.pid; result.initialBreakpoint = true;
  const untouched = await otherState();
  assert.equal(untouched.status, 'idle');
  assert.equal(untouched.run_id ?? null, null);
  result.frozenOrigin = { ...owner, focusMovedTo: otherOwner, otherThreadUntouched: true };
  await expect(page.locator('.debug-call-stack')).toBeVisible();
  await expect.poll(() => result.dap.some(item => item.direction === 'in' && item.value.command === 'stackTrace' && item.value.success)).toBe(true);
  const stack = result.dap.findLast(item => item.direction === 'in' && item.value.command === 'stackTrace').value.body.stackFrames;
  assert(stack[0].source.path.startsWith('boxteam://'));
  result.phase = 'fresh-workbench-attach';
  const fresh = await browser.newPage({ viewport: { width: 1400, height: 900 } });
  const attachTraffic = { requests: [], frames: [] };
  fresh.on('pageerror', error => result.pageErrors.push(error.message));
  fresh.on('request', request => {
    if (['POST', 'PATCH', 'PUT', 'DELETE'].includes(request.method())) attachTraffic.requests.push(new URL(request.url()).pathname);
  });
  fresh.on('websocket', socket => {
    if (new URL(socket.url()).pathname !== `/api/v1/debug/node/runs/${result.runId}/dap`) return;
    socket.on('framesent', ({ payload }) => attachTraffic.frames.push({ direction: 'out', value: JSON.parse(payload.toString()) }));
    socket.on('framereceived', ({ payload }) => attachTraffic.frames.push({ direction: 'in', value: JSON.parse(payload.toString()) }));
  });
  const beforeAttach = await state();
  const originalStops = result.dap.filter(item => item.direction === 'in' && item.value.event === 'stopped').length;
  try {
    await fresh.goto(input.baseUrl, { waitUntil: 'domcontentloaded' });
    await fresh.getByTestId(`catalog-node-${JSON.stringify([owner.gatewayId, owner.workspaceId])}-${owner.sessionId}`)
      .locator(`button[data-session-id="${owner.sessionId}"]`).dblclick();
    await fresh.getByTestId('composer-input').click();
    await fresh.keyboard.press('F1');
    const palette = fresh.locator('.quick-input-widget');
    await palette.locator('input').first().fill('>附加到 Thread 调试运行');
    await palette.getByText('附加到 Thread 调试运行…', { exact: true }).click();
    await palette.getByText('UI shared Node', { exact: true }).click();
    await showModuleVariables(fresh);
    await expect.poll(() => attachTraffic.frames.some(item => item.direction === 'in' && item.value.event === 'stopped')).toBe(true);
  } finally {
    await fresh.close();
  }
  const afterAttach = await state();
  assert(!attachTraffic.requests.some(path => path.startsWith('/api/v1/debug/node/') && !path.endsWith('/events')));
  assert(attachTraffic.frames.some(item => item.direction === 'out' && item.value.command === 'attach'));
  assert(!attachTraffic.frames.some(item => item.direction === 'out' && ['continue', 'launch', 'terminate'].includes(item.value.command)));
  assert.equal(result.dap.filter(item => item.direction === 'in' && item.value.event === 'stopped').length, originalStops);
  assert.equal(afterAttach.run_id, beforeAttach.run_id);
  assert.equal(afterAttach.pid, beforeAttach.pid);
  assert.equal(afterAttach.status, 'paused');
  assert.equal(afterAttach.configuration_revision, beforeAttach.configuration_revision);
  assert.deepEqual(afterAttach.breakpoints, beforeAttach.breakpoints);
  result.readOnlyAttach = { runId: afterAttach.run_id, paused: true, ...attachTraffic };
  await command('workbench.action.focusFirstEditorGroup');
  await command('workbench.view.explorer');
  await sessionRow(owner).dblclick();
  const toggleResources = threadPane.getByRole('button', { name: '切换会话资源' });
  if (await toggleResources.getAttribute('aria-expanded') !== 'true') await toggleResources.click();
  await threadPane.getByRole('tab', { name: '调试', exact: true }).click();
  const summary = threadPane.getByRole('region', { name: 'Node 源码调试' });
  await expect(summary).toContainText('已暂停');
  await expect(summary).toContainText('debug-ui.mjs:2');
  await expect(summary.getByRole('button')).toHaveCount(1);
  const beforeSummaryOpen = mutations.length;
  await summary.getByRole('button', { name: '在运行和调试中打开' }).click();
  await expect(page.locator('.debug-call-stack')).toBeVisible();
  assert.equal(mutations.length, beforeSummaryOpen);
  result.threadSummary = { paused: true, opensNative: true };
  // 第二个真实 DAP 消费者保留旧引用，用后续新暂停验证代际失效。
  result.referenceProbe = await page.evaluate(async ({ owner, runId }) => {
    globalThis.openDebugDapProbe = async ({ owner, runId }) => {
      const credential = await (await fetch('/api/gateway/auth/local-credential')).json();
      const url = new URL(`/api/v1/debug/node/runs/${runId}/dap`, location.href);
      url.protocol = 'ws:';
      for (const [key, value] of Object.entries({ token: credential.data.token, gateway_id: owner.gatewayId,
        workspace_id: owner.workspaceId, session_id: owner.sessionId, thread_id: owner.threadId })) url.searchParams.set(key, value);
      const socket = new WebSocket(url), pending = new Map();
      let sequence = 0, pauseGeneration;
      socket.addEventListener('message', event => {
        const message = JSON.parse(event.data);
        if (message.event === 'stopped') pauseGeneration = message.body.boxteamPauseGeneration;
        if (message.event === 'continued') pauseGeneration = undefined;
        if (message.type !== 'response') return;
        const entry = pending.get(message.request_seq);
        if (entry) { pending.delete(message.request_seq); clearTimeout(entry.timer); entry.resolve(message); }
      });
      socket.addEventListener('close', () => {
        for (const entry of pending.values()) {
          clearTimeout(entry.timer);
          entry.reject(new Error('DAP probe connection closed; response unknown'));
        }
        pending.clear();
      });
      const probe = {
        socket,
        request(command, args = {}) {
          if (['continue', 'next', 'stepIn', 'stepOut', 'evaluate'].includes(command)) args = { ...args, boxteamPauseGeneration: pauseGeneration };
          const seq = ++sequence;
          return new Promise((resolve, reject) => {
            const timer = setTimeout(() => { pending.delete(seq); reject(new Error(`DAP probe timeout: ${command}`)); }, 10_000);
            pending.set(seq, { resolve, reject, timer });
            socket.send(JSON.stringify({ seq, type: 'request', command, arguments: args }));
          });
        },
      };
      await new Promise((resolve, reject) => { socket.onopen = resolve; socket.onerror = () => reject(new Error('DAP probe connection failed')); });
      probe.capabilities = await probe.request('initialize', { adapterID: 'boxteam-debug-probe' });
      const attached = await probe.request('attach');
      const configured = await probe.request('configurationDone');
      for (const reply of [probe.capabilities, attached, configured]) if (!reply.success) throw new Error(reply.message);
      return probe;
    };
    globalThis.debugDapProbe = await globalThis.openDebugDapProbe({ owner, runId });
    const stack = await globalThis.debugDapProbe.request('stackTrace', { threadId: 1 });
    const frameId = stack.body.stackFrames[0].id;
    const scopes = await globalThis.debugDapProbe.request('scopes', { frameId });
    const variablesReference = scopes.body.scopes.find(scope => scope.presentationHint !== 'global').variablesReference;
    const rereadStack = await globalThis.debugDapProbe.request('stackTrace', { threadId: 1 });
    if (!rereadStack.success || rereadStack.body.stackFrames[0].id !== frameId) throw new Error('同一暂停内重读调用栈必须保留已发布句柄');
    const variables = await globalThis.debugDapProbe.request('variables', { variablesReference });
    if (!variables.success) throw new Error(variables.message);
    const source = await globalThis.debugDapProbe.request('source', { sourceReference: 0 });
    if (source.success) throw new Error('未提供源码引用时不能返回空正文伪装成功');
    return { frameId, variablesReference, variables: variables.body.variables };
  }, { owner, runId: result.runId });
  // 记录真实已暂停 run 的暖请求总耗时，不把网络耗时称为插件内部耗时。
  result.warmRequests = [];
  for (let sample = 0; sample < 3; sample++) {
    const started = performance.now();
    const current = await state();
    assert.equal(current.run_id, result.runId);
    result.warmRequests.push({ operation: 'state', milliseconds: performance.now() - started });
  }
  result.warmVariables = await page.evaluate(async reference => {
    const samples = [];
    for (let sample = 0; sample < 3; sample++) {
      const started = performance.now();
      const value = await globalThis.debugDapProbe.request('variables', { variablesReference: reference });
      if (!value.success) throw new Error(value.message);
      samples.push({ operation: 'dap.variables', milliseconds: performance.now() - started });
    }
    return samples;
  }, result.referenceProbe.variablesReference);
  result.phase = 'step-and-variables';
  await command('workbench.action.debug.stepOver');
  await expect.poll(async () => { paused = await state(); return [paused.status, paused.call_stack[0]?.line]; }).toEqual(['paused', 3]);
  result.stepOver = true;
  result.staleReferences = await page.evaluate(async probe => {
    const variables = await globalThis.debugDapProbe.request('variables', { variablesReference: probe.variablesReference });
    const evaluated = await globalThis.debugDapProbe.request('evaluate', { frameId: probe.frameId, expression: 'state.counter += 100' });
    return { variables, evaluated };
  }, result.referenceProbe);
  assert.equal(result.staleReferences.variables.success, false);
  assert.equal(result.staleReferences.evaluated.success, false);
  await command('workbench.view.debug');
  await showModuleVariables(page);
  await expect.poll(() => result.dap.some(item => item.direction === 'in' && item.value.command === 'variables'
    && item.value.success && item.value.body.variables.some(variable => variable.name === 'state' && variable.type === 'object'))).toBe(true);
  result.phase = 'parallel-thread-run';
  await command('workbench.action.focusSecondEditorGroup');
  await expect(otherPane.getByTestId('composer-input')).toBeVisible();
  await otherPane.getByTestId('composer-input').click();
  const otherLaunching = command('boxteam.debug.start');
  await expect(quick.getByText('Other Thread Node', { exact: true })).toBeVisible();
  await quick.getByText('Other Thread Node', { exact: true }).click();
  await otherLaunching;
  let otherPaused;
  await expect.poll(async () => { otherPaused = await otherState(); return [otherPaused.status, otherPaused.call_stack[0]?.line]; },
    { timeout: 20_000 }).toEqual(['paused', 2]);
  assert.notEqual(otherPaused.run_id, result.runId);
  assert.notEqual(otherPaused.pid, result.pid);
  assert.equal(otherPaused.debugger_binding.instance_id, siblingReady.instance.instance_id);
  assert.equal((await state()).call_stack[0].line, 3);
  const debugSessionName = name => page.locator('.debug-call-stack .session .name').getByText(name, { exact: true });
  const selectedDebugSessionName = () => page.locator('.debug-toolbar .select-container .monaco-select-box')
    .evaluate(element => element.selectedOptions[0]?.textContent);
  // 通过真实调用栈选择要停止的运行，并确认 Debug Session 选择器已同步焦点。
  const otherDebugSession = debugSessionName('Other Thread Node · Debug focus destination');
  await otherDebugSession.click();
  await expect.poll(selectedDebugSessionName).toBe('Other Thread Node · Debug focus destination');
  await showModuleVariables(page);
  await command('workbench.action.debug.stop');
  await expect.poll(async () => (await otherState()).status, { timeout: 15_000 }).toBe('exited');
  await expect(otherDebugSession).not.toBeVisible();
  assert.equal(result.dap.filter(item => item.channel === `/api/v1/debug/node/runs/${otherPaused.run_id}/dap`
    && item.value.event === 'terminated').length, 1);
  assert.equal((await state()).run_id, result.runId);
  assert.equal((await state()).status, 'paused');
  result.parallelThread = { runId: otherPaused.run_id, pid: otherPaused.pid, stopped: true, originalStillPaused: true };
  result.phase = 'agent-shared-run';
  const originalDebugSession = debugSessionName('UI shared Node · Debug UI shared run');
  await originalDebugSession.click();
  await expect.poll(selectedDebugSessionName).toBe('UI shared Node · Debug UI shared run');
  const raceStart = result.dap.length;
  const calls = await testControl({ action: 'plan_model', session_id: owner.sessionId, thread_id: owner.threadId, interactions: input.modelInteractions });
  result.modelCallIds = calls;
  const accepted = await api(`/api/v1/sessions/${owner.sessionId}/threads/${owner.threadId}/messages`, { method: 'POST', body: {
    operation_id: newOperationId(),
    message: { content: '读取当前 UI 暂停运行的 state，然后将 state.counter 加十，不要重新启动。' },
    run: { mode: 'single_agent', agent_id: 'default' } } }, owner);
  // 由真实 Node 求值输出标记进入临界区，原 UI 此时发出单步；不替代任何产品结果。
  const raceOutput = marker => result.dap.findIndex((item, index) => index >= raceStart
    && item.channel === `/api/v1/debug/node/runs/${result.runId}/dap`
    && item.direction === 'in' && item.value.event === 'output' && item.value.body.output.includes(marker));
  await expect.poll(() => raceOutput('debug-race-entered'), { timeout: 45_000 }).toBeGreaterThanOrEqual(0);
  const competingStep = command('workbench.action.debug.stepOver');
  await expect.poll(() => result.dap.slice(raceStart).some(item => item.direction === 'out'
    && item.value.command === 'next')).toBe(true);
  await competingStep;
  await expect.poll(async () => (await api(`/api/v1/jobs/${accepted.job_id}`, {}, owner)).status, { timeout: 45_000 }).toMatch(/^(completed|succeeded)$/);
  await expect.poll(async () => (await state()).call_stack[0]?.line).toBe(4);
  paused = await state(); assert.equal(paused.run_id, result.runId); assert.equal(paused.status, 'paused');
  const stepIndex = result.dap.findIndex((item, index) => index >= raceStart && item.direction === 'out'
    && item.channel === `/api/v1/debug/node/runs/${result.runId}/dap` && item.value.command === 'next');
  assert(raceOutput('debug-race-entered') < stepIndex && stepIndex < raceOutput('debug-race-leaving'),
    'UI单步必须在真实Agent求值执行期间发出，不能用先后独立调用代替竞争验收');
  const evaluationIndex = paused.actions.findIndex(item => item.actor === 'ai' && item.tool_name === 'evaluate_expression');
  const stepActionIndex = paused.actions.findIndex((item, index) => index > evaluationIndex
    && item.actor === 'human' && item.action === 'step_over');
  assert(evaluationIndex >= 0 && stepActionIndex > evaluationIndex);
  result.agentRace = { uiRequestDuringEvaluation: true, evaluationIndex, stepActionIndex, stoppedLine: 4 };
  assert(paused.actions.some(action => action.actor === 'ai' && action.tool_name === 'evaluate_expression'));
  const trace = await api(`/api/v1/sessions/${owner.sessionId}/traces`, {}, owner);
  const loaded = trace.items.find(item => item.type === 'tool_call_end' && item.raw?.payload?.tool_name === 'skill_load');
  assert(loaded, 'Agent 必须先通过产品入口加载插件 Skill');
  assert.equal(loaded.raw.payload.status, 'success');
  result.skillLoad = JSON.parse(loaded.raw.payload.result);
  assert.equal(result.skillLoad.status, 'loaded', JSON.stringify(result.skillLoad));
  assert.equal(result.skillLoad.name, 'debugging');
  assert.equal(result.skillLoad.queued, true);
  assert(result.skillLoad.display_uri.startsWith(`boxteam://gateway/${owner.gatewayId}/`));
  const discovered = trace.items.find(item => item.type === 'tool_call_end' && item.raw?.payload?.tool_name === 'search_tools');
  result.discovery = JSON.parse(discovered.raw.payload.result);
  assert.equal(result.discovery.results.length, 2);
  for (const definition of result.discovery.results) {
    assert.deepEqual(definition.skill_names, ['debugging']);
    assert.equal(definition.skill_associations.length, 1);
    assert.equal(definition.skill_associations[0].status, 'available');
    assert(definition.skill_associations[0].display_uri.startsWith(`boxteam://gateway/${owner.gatewayId}/`));
  }
  const toolNames = ['get_variables_values', 'evaluate_expression'];
  result.traces = trace.items.filter(item => ['tool_call_start', 'tool_call_end'].includes(item.type)
    && toolNames.includes(item.raw?.payload?.tool_name));
  for (const [index, name] of toolNames.entries()) {
    const entries = result.traces.filter(item => item.raw.payload.tool_name === name);
    assert.deepEqual(entries.map(item => item.type), ['tool_call_start', 'tool_call_end']);
    assert.equal(entries[0].part_id, entries[1].part_id);
    assert(entries[0].part_id);
    for (const entry of entries) assert.equal(entry.raw.payload.execution_id, entry.part_id);
    const toolCallId = `debug-ui-agent-${index + 2}`;
    assert.equal(entries[1].raw.payload.tool_call_id, toolCallId);
    assert(paused.actions.some(action => action.actor === 'ai' && action.tool_name === name
      && action.tool_call_id === toolCallId));
    const toolResult = JSON.parse(entries[1].raw.payload.result);
    assert.equal(toolResult.ok, true, JSON.stringify(toolResult));
    assert.equal(toolResult.state.run_id, result.runId);
    if (name === 'get_variables_values') assert(toolResult.variables.some(item => item.name === 'state' && item.type === 'object'));
    else assert.equal(toolResult.state.last_evaluation.value, '13');
  }
  result.agentSharedRun = true;
  result.phase = 'lost-evaluate-response';
  // REPL 命令使用当前 Debug 会话；停止另一个 Thread 后先显式选回暂停中的原 run。
  await originalDebugSession.click();
  await expect.poll(selectedDebugSessionName).toBe('UI shared Node · Debug UI shared run');
  await expect.poll(async () => (await state()).status).toBe('paused');
  result.replSelection = { sessionId: owner.sessionId, threadId: owner.threadId, runId: result.runId };
  loseEvaluation = true;
  await command('workbench.debug.action.focusRepl');
  const consoleInput = page.locator('.repl-input-wrapper .monaco-editor').filter({ visible: true });
  await consoleInput.click();
  await page.keyboard.insertText('state.counter += 1');
  await page.keyboard.press('Enter');
  await expect.poll(() => result.dap.filter(item => item.direction === 'out' && item.value.command === 'evaluate'
    && item.value.arguments?.expression === 'state.counter += 1').length).toBe(1);
  const evaluateRequests = result.dap.filter(item => item.direction === 'out' && item.value.command === 'evaluate'
    && item.value.arguments?.expression === 'state.counter += 1');
  assert.equal(evaluateRequests.length, 1);
  assert.equal(evaluateRequests[0].channel, `/api/v1/debug/node/runs/${result.runId}/dap`);
  await expect.poll(() => result.responseLoss?.response.success).toBe(true);
  assert.equal(result.responseLoss.response.body.result, '17');
  // UI 连接失效不停止目标；从原业务入口读取事实，副作用只执行一次。
  const afterLoss = await state();
  assert.equal(afterLoss.run_id, result.runId);
  assert.equal(afterLoss.status, 'paused');
  assert.equal(afterLoss.last_evaluation.value, '17');
  assert.equal(afterLoss.evaluations.filter(item => item.expression === 'state.counter += 1').length, 1);
  assert.equal(lostEvaluationRequests, 1);
  result.phase = 'lost-continue-response';
  const action = action => api('/api/v1/debug/node/action', { method: 'POST', body: {
    session_id: owner.sessionId, thread_id: owner.threadId, action,
  } }, owner);
  // 原 run 已有的第二个消费者发出继续；只丢已成功的回执，不替代实际执行。
  loseContinue = true;
  result.continueWait = await page.evaluate(async () => {
    try { return { response: await globalThis.debugDapProbe.request('continue', { threadId: 1 }) }; }
    catch (error) { return { error: String(error) }; }
  });
  loseContinue = false;
  assert.match(result.continueWait.error, /connection closed; response unknown/);
  assert.equal(result.continueResponseLoss.response.success, true);
  assert.equal(lostContinueRequests, 1);
  await expect.poll(async () => (await state()).output.join('\n')).toContain('debug-result 17');
  const afterContinueLoss = await state();
  assert.equal(afterContinueLoss.run_id, result.runId);
  assert.equal(afterContinueLoss.pid, result.pid);
  assert.equal(afterContinueLoss.status, 'running');
  assert.equal(afterContinueLoss.actions.filter(item => item.action === 'continue' && item.actor === 'human').length, 1);
  result.phase = 'stop-after-unknown-continue';
  await action('stop');
  await expect.poll(async () => (await state()).status, { timeout: 15_000 }).toBe('exited');
  assert.equal(lostEvaluationRequests, 1, '连接断开及后续操作不得重放有副作用的求值');
  assert.equal(lostContinueRequests, 1, '继续回执丢失后只读原运行事实，不重放控制操作');
  result.finalState = await state(); result.actualExit = true;
  result.phase = 'unbind-and-uninstall';
  await bindDebugger(owner, null, 'debug-ui-unbind-after-actual-exit');
  await expect.poll(async () => {
    const snapshot = await api('/api/gateway/service-plugins/status', { method: 'POST', body: { gateway_id: owner.gatewayId } });
    return snapshot.plugins.some(item => item.binding.package_id === 'boxteam.developer-tools'
      && item.binding.plugin_id === 'debugging' && item.binding.workspace_id === owner.workspaceId);
  }, { timeout: 15_000 }).toBe(false);
  result.phase = 'sibling-after-origin-unbind';
  const remaining = (await api('/api/gateway/service-plugins/status', { method: 'POST', body: { gateway_id: owner.gatewayId } }))
    .plugins.find(item => item.binding.workspace_id === otherOwner.workspaceId && item.binding.plugin_id === 'debugging');
  assert.equal(remaining.state, 'ready');
  assert.equal(remaining.instance.instance_id, siblingReady.instance.instance_id);
  await groups.nth(1).getByRole('tab', { name: /Debug focus destination/ }).click();
  await otherPane.getByTestId('composer-input').click();
  const siblingLaunching = command('boxteam.debug.start');
  await expect(quick.getByText('Other Thread Node', { exact: true })).toBeVisible();
  await expect(quick).toContainText('Node.js');
  await expect(quick).not.toContainText('Node.js v2');
  await quick.getByText('Other Thread Node', { exact: true }).click();
  await siblingLaunching;
  let siblingPaused;
  await expect.poll(async () => { siblingPaused = await otherState(); return [siblingPaused.status, siblingPaused.call_stack[0]?.line]; }).toEqual(['paused', 2]);
  assert.equal(siblingPaused.debugger_binding.instance_id, siblingReady.instance.instance_id);
  assert.notEqual(siblingPaused.run_id, otherPaused.run_id);
  result.phase = 'sibling-disconnect-and-restart';
  const beforeRestart = siblingPaused;
  result.disconnect = await page.evaluate(async ({ owner, runId }) => {
    const probe = await globalThis.openDebugDapProbe({ owner, runId });
    try {
      const disconnected = await probe.request('disconnect', { terminateDebuggee: false });
      if (!disconnected.success) throw new Error(disconnected.message);
      return disconnected;
    } finally {
      await new Promise(resolve => { probe.socket.addEventListener('close', resolve, { once: true }); probe.socket.close(); });
    }
  }, { owner: otherOwner, runId: beforeRestart.run_id });
  const afterDisconnect = await otherState();
  assert.equal(afterDisconnect.run_id, beforeRestart.run_id);
  assert.equal(afterDisconnect.pid, beforeRestart.pid);
  assert.equal(afterDisconnect.status, 'paused');
  result.beforeRestartReferences = await page.evaluate(async ({ owner, runId }) => {
    globalThis.debugLifecycleProbe = await globalThis.openDebugDapProbe({ owner, runId });
    const stack = await globalThis.debugLifecycleProbe.request('stackTrace', { threadId: 1 });
    if (!stack.success) throw new Error(stack.message);
    const frameId = stack.body.stackFrames[0].id;
    const scopes = await globalThis.debugLifecycleProbe.request('scopes', { frameId });
    if (!scopes.success) throw new Error(scopes.message);
    return { frameId, variablesReference: scopes.body.scopes.find(scope => scope.presentationHint !== 'global').variablesReference };
  }, { owner: otherOwner, runId: beforeRestart.run_id });
  const restartOperation = command('boxteam.debug.threadConfiguration', openScope(otherOwner, 'Debug focus destination'));
  const restartInput = quick.locator('input:visible').first();
  await expect(quick).toContainText('Thread 调试配置 · Debug focus destination');
  await restartInput.fill('Other Thread Node');
  await expect(quick.getByRole('option', { name: /Other Thread Node/ })).toBeVisible();
  await restartInput.press('Enter');
  await expect(quick).toContainText('Other Thread Node');
  await restartInput.fill('重启当前运行');
  await expect(quick.getByRole('option', { name: /重启当前运行/ })).toBeVisible();
  await restartInput.press('Enter');
  await restartOperation;
  await expect.poll(async () => {
    siblingPaused = await otherState();
    return [siblingPaused.run_id !== beforeRestart.run_id, siblingPaused.status, siblingPaused.call_stack[0]?.line];
  }, { timeout: 20_000 }).toEqual([true, 'paused', 2]);
  assert.notEqual(siblingPaused.pid, beforeRestart.pid);
  assert.equal(siblingPaused.debugger_binding.instance_id, siblingReady.instance.instance_id);
  result.staleRun = await page.evaluate(async references => {
    const replies = [];
    for (const [command, args] of [
      ['variables', { variablesReference: references.variablesReference }],
      ['evaluate', { frameId: references.frameId, expression: 'state.counter += 100' }],
      ['next', { threadId: 1 }], ['terminate', {}],
    ]) replies.push(await globalThis.debugLifecycleProbe.request(command, args));
    globalThis.debugLifecycleProbe.socket.close();
    return replies;
  }, result.beforeRestartReferences);
  for (const reply of result.staleRun) assert(!reply.success && reply.message.includes('run 已更换'));
  assert.equal((await otherState()).run_id, siblingPaused.run_id);
  assert.equal((await otherState()).call_stack[0].line, 2);
  result.siblingRestart = { oldRun: beforeRestart.run_id, oldPid: beforeRestart.pid, newRun: siblingPaused.run_id,
    newPid: siblingPaused.pid, samePluginInstance: siblingReady.instance.instance_id };
  // 仅剩一个真实会话时，原版调用栈会省略 session 行；由新 run 的变量回执确认已聚焦。
  await showModuleVariables(page);
  await expect.poll(() => result.dap.some(item => item.channel === `/api/v1/debug/node/runs/${siblingPaused.run_id}/dap`
    && item.direction === 'in' && item.value.command === 'variables' && item.value.success)).toBe(true);
  await command('workbench.action.debug.stepOver');
  await expect.poll(async () => (await otherState()).call_stack[0]?.line).toBe(3);
  assert.equal(result.dap.findLast(item => item.direction === 'out' && item.value.command === 'next').channel,
    `/api/v1/debug/node/runs/${siblingPaused.run_id}/dap`);
  result.phase = 'sibling-logpoint-and-natural-exit';
  const beforeLogpoint = await otherState();
  const siblingRoots = await api('/api/v1/workspace/files/roots', {}, otherOwner);
  result.logpoint = await page.evaluate(async ({ owner, runId, source }) => {
    const probe = await globalThis.openDebugDapProbe({ owner, runId });
    try {
      const initialized = probe.capabilities;
      if (!initialized.success || !initialized.body.supportsLogPoints || !initialized.body.supportsHitConditionalBreakpoints) {
        throw new Error('实际断点能力未在initialize中声明');
      }
      const cleared = await probe.request('setBreakpoints', { source: { path: source }, breakpoints: [] });
      if (!cleared.success || cleared.body.breakpoints.length !== 0) throw new Error('空断点投影未返回空集合');
      const replaced = await probe.request('setBreakpoints', { source: { path: source }, breakpoints: [
        { line: 4, condition: 'state.counter === 6', hitCondition: '1', logMessage: 'sibling-log={state.counter}' },
      ] });
      if (!replaced.success || replaced.body.breakpoints[0].verified) throw new Error('附加时不能安装日志点');
      return { initialized, cleared, replaced };
    } finally { probe.socket.close(); }
  }, { owner: otherOwner, runId: siblingPaused.run_id, source: siblingRoots.workspace_uri + '/debug-ui.mjs' });
  const siblingAction = (action, params) => api('/api/v1/debug/node/action', { method: 'POST', body: {
    session_id: otherOwner.sessionId, thread_id: otherOwner.threadId, action, params,
  } }, otherOwner);
  assert.deepEqual((await otherState()).breakpoints, beforeLogpoint.breakpoints);
  for (const breakpoint of beforeLogpoint.breakpoints) {
    await siblingAction('clear_breakpoint', { breakpoint_id: breakpoint.breakpoint_id });
  }
  await siblingAction('set_breakpoint', {
    path: 'debug-ui.mjs', line: 4, condition: 'state.counter === 6', hit_condition: 1, log_message: 'sibling-log={state.counter}',
  });
  const logpointState = await otherState();
  assert.equal(logpointState.breakpoints.length, 1);
  assert.equal(logpointState.breakpoints[0].line, 4);
  assert.equal(logpointState.breakpoints[0].log_message, 'sibling-log={state.counter}');
  await command('workbench.action.debug.continue');
  await expect.poll(async () => (await otherState()).status).toBe('exited');
  const siblingExited = await otherState();
  assert(siblingExited.output.includes('[日志点] sibling-log=6'));
  assert(siblingExited.output.includes('debug-result 6'));
  await expect.poll(() => result.dap.filter(item => item.channel === `/api/v1/debug/node/runs/${siblingPaused.run_id}/dap`
    && ['exited', 'terminated'].includes(item.value.event)).map(item => ({ event: item.value.event, body: item.value.body })))
    .toEqual([{ event: 'exited', body: { exitCode: 0 } }, { event: 'terminated', body: {} }]);
  await expect(page.locator('.debug-toolbar')).not.toBeVisible();
  result.naturalExit = { runId: siblingPaused.run_id, output: siblingExited.output };
  result.siblingAfterUnbind = { pid: siblingPaused.pid, pluginPid: siblingReady.instance.process_id, originalInstanceKept: true };
  result.phase = 'lost-launch-response';
  let launchRequests = 0;
  const lostLaunchPattern = isConfiguredStart;
  const dropLaunchResponse = async route => {
    const sent = Object.fromEntries(new URL(route.request().url()).searchParams);
    assert.equal(sent.session_id, otherOwner.sessionId);
    assert.equal(sent.thread_id, otherOwner.threadId);
    launchRequests++;
    const response = await route.fetch();
    const body = await response.json();
    assert.equal(response.status(), 200);
    assert.equal(body.request_id, response.headers()['x-request-id']);
    assert(body.data.run_id);
    const observed = await otherState();
    assert.equal(observed.run_id, body.data.run_id);
    assert(observed.pid);
    result.launchResponseLoss = { requestCount: launchRequests, requestId: body.request_id,
      runId: body.data.run_id, pid: observed.pid };
    await route.abort('failed');
  };
  await page.route(lostLaunchPattern, dropLaunchResponse);
  try {
    await groups.nth(1).getByRole('tab', { name: /Debug focus destination/ }).click();
    await otherPane.getByTestId('composer-input').click();
    const unknownLaunching = command('boxteam.debug.start').then(value => ({ value }), error => ({ error: String(error) }));
    await expect(quick.getByText('Other Thread Node', { exact: true })).toBeVisible();
    await quick.getByText('Other Thread Node', { exact: true }).click();
    assert.match((await unknownLaunching).error, /fetch|network|网络|请求/i);
    const retained = await otherState();
    assert.equal(retained.run_id, result.launchResponseLoss.runId);
    assert.equal(retained.pid, result.launchResponseLoss.pid);
    assert.equal(retained.debugger_binding.instance_id, siblingReady.instance.instance_id);
    assert.notEqual(retained.run_id, siblingPaused.run_id);
    assert(!result.dap.some(item => item.channel === `/api/v1/debug/node/runs/${retained.run_id}/dap`),
      '启动回执未知时不能自动重放启动或创建DAP会话');
    await api('/api/v1/debug/node/action', { method: 'POST', body: {
      session_id: otherOwner.sessionId, thread_id: otherOwner.threadId, action: 'stop',
    } }, otherOwner);
    await expect.poll(async () => (await otherState()).status).toBe('exited');
    assert.equal(launchRequests, 1);
    result.launchResponseLoss.stopped = true;
  } finally { await page.unroute(lostLaunchPattern, dropLaunchResponse); }
  await bindDebugger(otherOwner, null, 'debug-ui-unbind-sibling');
  result.uninstalled = [];
  for (const version of [input.installedVersion, '0.2.0']) {
    const removed = await api('/api/gateway/service-plugins/uninstall', { method: 'POST', body: {
      gateway_id: owner.gatewayId, package_id: 'boxteam.developer-tools', package_version: version,
    } });
    assert.deepEqual(removed, { package_id: 'boxteam.developer-tools', package_version: version, uninstalled: true });
    result.uninstalled.push(removed);
  }
  }
  }
  assert.equal(result.pageErrors.length, 0, result.pageErrors.join('\n'));
  result.phase = 'complete';
} catch (error) {
  result.error = String(error.stack ?? error);
  errors.push(error);
} finally {
  // 诊断失败不能跳过实际 Chromium 清理，原断言与清理错误一并保留。
  for (const cleanup of [
    async () => { if (page) await page.evaluate(() => {
      globalThis.debugDapProbe?.socket.close(); globalThis.debugLifecycleProbe?.socket.close();
    }); },
    async () => { if (page) await page.screenshot({ path: join(input.artifacts, 'debug-ui.png'), fullPage: true }); },
    () => writeFile(join(input.artifacts, 'debug-ui.json'), JSON.stringify(result, null, 2)),
    async () => { if (browser) await browser.close(); },
  ]) {
    try { await cleanup(); } catch (error) { errors.push(error); }
  }
}
if (errors.length) throw new AggregateError(errors, 'Workbench Debug 完整流程或资源清理失败');
