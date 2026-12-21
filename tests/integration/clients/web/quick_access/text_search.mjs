import { unlink, writeFile } from 'node:fs/promises';
import { resolve } from 'node:path';
import { chromium } from 'playwright';
import { expect } from 'playwright/test';
import { TestRunContext } from '../../../../harness/js/run-context.mjs';
import { verifySearchEditors } from './search_editor.mjs';
import { verifySearchContext } from './search_context.mjs';
import { verifySearchRecovery } from './search_recovery.mjs';
import { verifyFileWatch } from './file_watch.mjs';
import { verifyDefaultAccess } from './default_access.mjs';
import { verifyDefaultScope } from './default_scope.mjs';
import { fileSearchRequests, searchReceipt } from '../../../../support/workbench/search-observation.mjs';
import { writeUserSettings } from '../../../../support/workbench/settings.mjs';

const baseUrl = process.env.BACKYARD_BROWSER_BASE_URL;
const resultPath = process.env.BACKYARD_BROWSER_RESULT_PATH;
const screenshotPath = process.env.BACKYARD_BROWSER_SCREENSHOT_PATH;
const otherWorkspace = process.env.BACKYARD_SEARCH_OTHER_WORKSPACE;
const replacementWorkspace = process.env.BACKYARD_SEARCH_REPLACEMENT_WORKSPACE;
const workspacePath = process.env.BACKYARD_SEARCH_WORKSPACE;
if (!baseUrl || !resultPath || !screenshotPath || !otherWorkspace || !replacementWorkspace || !workspacePath) throw new Error('文件快速搜索缺少运行参数');
const run = TestRunContext.fromTestFile('tests/integration/clients/web/quick_access/test_text_search.py');
const result = { classification: 'Integration', phase: 'prepare', pageErrors: [], searches: [], initialization: [],
  boundary: '真实 Gateway、托管后端与正式 Workbench；无业务 HTTP 替身，源文件为隔离装具' };
let page, failure;
async function command(id, ...args) {
  await page.evaluate(async ({ id, args }) => { await globalThis.workbench.commands.executeCommand(id, ...args); }, { id, args });
}
async function api(path, init = {}) {
  return page.evaluate(async ({ path, init }) => {
    const credential = await (await fetch('/api/gateway/auth/local-credential')).json();
    const response = await fetch(path, { ...init, headers: { 'X-Local-Token': credential.data.token, 'Content-Type': 'application/json', ...init.headers } });
    const body = await response.json();
    if (!response.ok || body.request_id !== response.headers.get('X-Request-ID')) throw new Error(JSON.stringify({ status: response.status, body }));
    return body;
  }, { path, init });
}

try {
  const browser = await chromium.launch({ executablePath: process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH,
    headless: true, args: ['--no-sandbox', '--disable-dev-shm-usage'] });
  run.addCleanup('Chromium', () => browser.close());
  const context = await browser.newContext();
  run.addCleanup('BrowserContext', () => context.close());
  page = await context.newPage();
  page.on('pageerror', error => result.pageErrors.push(String(error)));
  page.on('request', request => result.searches.push(...fileSearchRequests(request)));
  await page.goto(new URL('/api/gateway/health', baseUrl).href, { waitUntil: 'domcontentloaded' });
  // 先注册静态目标再加载页面，导航通过正式初始化取得 A/B 两个工作区。
  const registered = await api('/api/gateway/managed-workspaces', { method: 'POST', body: JSON.stringify({ root_path: otherWorkspace, name: '搜索隔离 B' }) });
  const initialUrl = new URL(baseUrl);
  initialUrl.searchParams.set('folder', 'workbench:/Workspace');
  initialUrl.searchParams.set('workspace', 'workbench:/legacy.code-workspace');
  await page.goto(initialUrl.href, { waitUntil: 'domcontentloaded' });
  await expect(page.getByTestId("workspace-navigation-root-drop-target")).toBeVisible({ timeout: 30_000 });
  for (const key of ['folder', 'workspace']) expect(new URL(page.url()).searchParams.has(key)).toBe(false);
  for (const action of ['vscode.openFolder', 'workbench.action.addRootFolder', 'workbench.action.saveWorkspaceAs']) {
    await expect(command(action, 'workbench:/Workspace')).rejects.toThrow(/项目/);
  }
  result.nativeProjectsRejected = true;
  const health = await api('/api/gateway/health'), workspaces = await api('/api/gateway/workspaces');
  const active = workspaces.data.active_workspace;
  const headers = { 'X-Backyard-Workspace-Id': active.workspace_id, 'X-Backyard-Target-Gateway-Id': active.gateway_id };
  const workspace = await api('/api/v1/workspace', { headers }), roots = await api('/api/v1/workspace/files/roots', { headers });
  result.initialization = [health, workspaces, workspace, roots].map(body => ({ requestId: body.request_id }));
  expect(workspace.data.workspace_id).toBe(active.workspace_id);
  result.owner = { gatewayId: active.gateway_id, workspaceId: active.workspace_id, root: roots.data.workspace_uri };

  result.phase = 'default-target-ignore-rules';
  await command('workbench.action.quickOpen', '%ignorescopeonly');
  const quick = page.locator('.quick-input-widget');
  await expect(quick).toBeVisible();
  await expect(quick).toContainText('visible ignorescopeonly');
  await expect(quick).not.toContainText('hidden ignorescopeonly');
  const ignoredRequests = result.searches.filter(request => request.query === 'ignorescopeonly');
  expect(ignoredRequests.length).toBeGreaterThan(0);
  expect(ignoredRequests.every(request => request.search_options.ignore_mode === 'respect')).toBe(true);
  result.defaultIgnoreRules = true;
  await page.keyboard.press('Escape');

  result.phase = 'configure-through-original-settings-editor';
  // 上游 Web 默认延时自动保存；关闭后才能检验搜索本身没有触发保存。
  await writeUserSettings({ page, command }, { 'search.useIgnoreFiles': false, 'files.autoSave': 'off',
    'search.searchEditor.defaultNumberOfContextLines': 0, 'search.searchEditor.reusePriorSearchConfiguration': true,
    'workbench.quickOpen.closeOnFocusLost': false, 'workbench.editor.enablePreviewFromQuickOpen': true });
  // IndexedDB 落盘后，等待原配置服务把新值发布给设置控件，再发起第一次搜索。
  await command('workbench.action.openSettings2', { query: '@id:search.useIgnoreFiles' });
  const ignoreSetting = page.locator('[data-key="search.useIgnoreFiles"]');
  await expect(ignoreSetting).toHaveClass(/is-configured/);
  await expect(ignoreSetting.getByRole('checkbox')).not.toBeChecked();
  await command('workbench.action.closeActiveEditor');
  await expect(ignoreSetting).not.toBeVisible();

  result.phase = 'explicitly-disabled-ignore-rules';
  const beforeDisabled = result.searches.length;
  await command('workbench.action.quickOpen', '%ignorescopeonly');
  await expect(quick).toContainText('visible ignorescopeonly');
  await expect(quick).toContainText('hidden ignorescopeonly');
  const unignoredRequests = result.searches.slice(beforeDisabled).filter(request => request.query === 'ignorescopeonly');
  expect(unignoredRequests.length).toBeGreaterThan(0);
  expect(unignoredRequests.every(request => request.search_options.ignore_mode === 'none')).toBe(true);
  result.disabledIgnoreRules = true;
  await page.keyboard.press('Escape');

  result.phase = 'other-owner-and-native-fixtures';
  const other = registered.data.items.find(item => item.name === '搜索隔离 B');
  if (!other) throw new Error('注册回执缺少 B');
  expect(other.status).toBe('ready');
  const otherHeaders = { 'X-Backyard-Workspace-Id': other.workspace_id, 'X-Backyard-Target-Gateway-Id': other.gateway_id };
  const otherIdentity = await api('/api/v1/workspace', { headers: otherHeaders });
  const otherRoots = await api('/api/v1/workspace/files/roots', { headers: otherHeaders });
  expect(otherIdentity.data.workspace_id).toBe(other.workspace_id);
  const otherOwner = { gatewayId: other.gateway_id, workspaceId: other.workspace_id,
    root: otherRoots.data.workspace_uri };
  if (otherOwner.workspaceId === result.owner.workspaceId) throw new Error('隔离工作区身份重复');
  result.otherOwner = otherOwner;
  const fileUri = (owner, filename = 'quick-scope.txt') => page.evaluate(({ owner, filename }) => globalThis.workbench.URI.from({ scheme: 'backyard-file', authority: owner.gatewayId,
    path: `/${owner.workspaceId}/${encodeURIComponent(owner.root)}/${filename}` }).toString(), { owner, filename });
  result.phase = 'native-open-file-in-new-empty-window';
  const openFile = (resource, withFolder) => page.evaluate(({ resource, withFolder }) => {
    const { commands, URI } = globalThis.workbench;
    const file = { fileUri: URI.parse(resource) };
    return commands.executeCommand('_files.windowOpen', withFolder
      ? [file, { folderUri: URI.parse('workbench:/Workspace') }] : [file], { forceNewWindow: true });
  }, { resource, withFolder });
  const openB = await fileUri(otherOwner, 'native-host-save.txt');
  await expect(openFile(openB, true)).rejects.toThrow(/项目/);
  expect(context.pages()).toHaveLength(1);
  const opened = context.waitForEvent('page');
  await openFile(openB, false);
  const fileWindow = await opened;
  try {
    const editor = fileWindow.locator('.editor-instance .monaco-editor:visible');
    await expect(editor.locator('.view-lines')).toContainText('source B before save', { timeout: 30_000 });
    expect(new URL(fileWindow.url()).hash).toBe('');
    result.nativeFileWindow = true;
    result.phase = 'split-thread-and-save-original-file';
    const session = await api('/api/v1/sessions', { method: 'POST', headers, body: JSON.stringify({ title: '空窗口分屏验收' }) });
    const sessionId = session.data.session_id;
    const thread = await api(`/api/v1/sessions/${sessionId}/main-thread`, { headers });
    const threadUri = `backyard://${active.gateway_id}/workspace/${active.workspace_id}/resources/session/${sessionId}/threads/${thread.data.thread_id}`;
    await fileWindow.evaluate(async uri => {
      const commands = globalThis.workbench.commands;
      await commands.executeCommand('workbench.action.splitEditorRight');
      await commands.executeCommand('_workbench.open', uri);
    }, threadUri);
    await expect(fileWindow.getByTestId('composer-input')).toBeVisible({ timeout: 30_000 });
    await expect(editor.locator('.view-lines')).toContainText('source B before save');
    const input = editor.getByRole('textbox');
    await input.press('ControlOrMeta+A');
    await fileWindow.keyboard.insertText('source B after save\n');
    await expect(editor.locator('.view-lines')).toContainText('source B after save');
    const saving = fileWindow.waitForResponse(response => response.request().method() === 'PUT'
      && new URL(response.url()).pathname === '/api/v1/workspace/files/content');
    const started = performance.now();
    await input.press('ControlOrMeta+S');
    const response = await saving;
    const saved = await response.json();
    expect(response.ok()).toBe(true);
    expect(response.request().headers()['x-backyard-workspace-id']).toBe(other.workspace_id);
    expect(response.request().headers()['x-backyard-target-gateway-id']).toBe(other.gateway_id);
    expect(saved.data.content).toBe('source B after save\n');
    expect(response.headers()['x-request-id']).toBe(saved.request_id);
    result.splitNativeSave = { requestId: saved.request_id, elapsedMs: performance.now() - started };
  } catch (error) {
    result.nativeFileWindowError = await fileWindow.locator('body').ariaSnapshot();
    throw error;
  } finally {
    await fileWindow.close();
    await page.bringToFront();
  }
  const reopening = context.waitForEvent('page');
  await openFile(openB, false);
  const reopenedFile = await reopening;
  try {
    await expect(reopenedFile.locator('.editor-instance .monaco-editor .view-lines')).toContainText('source B after save', { timeout: 30_000 });
  } finally {
    await reopenedFile.close();
    await page.bringToFront();
  }
  await verifyDefaultAccess({ page, command, api, result, fileUri, ownerA: result.owner, ownerB: otherOwner });
  const scopeSearchStart = result.searches.length;
  await verifyDefaultScope({ page, command, api, result, fileUri, ownerA: result.owner, ownerB: otherOwner, stoppedWorkspace: replacementWorkspace });
  const scopeSearchEnd = result.searches.length;
  result.phase = 'workspace-switch-until-file-editable';
  result.workspaceSwitches = [];
  for (const [owner, marker] of [[otherOwner, 'B'], [result.owner, 'A'], [otherOwner, 'B'], [result.owner, 'A']]) {
    await command('workbench.action.closeAllEditors');
    const navigation = page.getByTestId(`workspace-node-${JSON.stringify([owner.gatewayId, owner.workspaceId])}`);
    await expect(navigation).not.toHaveAttribute('aria-current', 'location');
    const activating = page.waitForResponse(response => response.request().method() === 'POST'
      && new URL(response.url()).pathname === `/api/gateway/workspaces/${owner.workspaceId}/activate`);
    const started = performance.now();
    await command('backyard.workspace.activate', { gatewayId: owner.gatewayId, workspaceId: owner.workspaceId });
    await expect(navigation).toHaveAttribute('aria-current', 'location');
    // 没有活跃编辑器，快速访问捕获刚切换的工作区，由用户选中该范围内的同名文件。
    await command('workbench.action.quickOpen', 'quickdiscover-file.txt');
    await quick.getByRole('option', { name: /^quickdiscover-file\.txt / }).click();
    const editor = page.locator('.editor-instance .monaco-editor:visible');
    await expect(editor.locator('.view-lines')).toContainText(`discover ${marker} line one`);
    await expect(editor.getByRole('textbox')).toBeEditable();
    const elapsedMs = performance.now() - started;
    const response = await activating;
    expect(response.ok()).toBe(true);
    const { request_id: requestId } = await response.json();
    expect(requestId).toBe(response.headers()['x-request-id']);
    result.workspaceSwitches.push({ workspaceId: owner.workspaceId, requestId, elapsedMs });
  }
  await command('workbench.action.closeAllEditors');
  await verifyFileWatch({ page, command, result, workspace: workspacePath, resource: await fileUri(result.owner, 'watch-contract.txt'), owner: result.owner });
  const edit = async (resource, original, value) => {
    await command('_workbench.open', resource, [undefined, { pinned: true }]);
    const editor = page.locator('.editor-instance .monaco-editor').filter({ visible: true }).last();
    await expect(editor.locator('.view-lines')).toContainText(original);
    await editor.locator('.view-lines').click();
    await page.keyboard.press('ControlOrMeta+A');
    await page.keyboard.insertText(value);
    await expect(editor.locator('.view-lines')).toContainText(value.trim());
  };
  await edit(await fileUri(otherOwner), 'foreign-disk', 'foreign-buffer quickscope\n');

  result.phase = 'dirty-business-file';
  const file = await fileUri(result.owner);
  await command('_workbench.open', file, [undefined, { pinned: true }]);
  const text = page.locator('.editor-instance .monaco-editor').filter({ visible: true }).last();
  await expect(text.locator('.view-lines')).toContainText('diskword');
  await text.locator('.view-lines').click();
  await page.keyboard.press('ControlOrMeta+A');
  await page.keyboard.insertText('dirtyword quickscope 🧪\n');
  await expect(text.locator('.view-lines')).toContainText('dirtyword');

  result.phase = 'cross-workspace-and-native-isolation';
  const otherNavigation = page.getByTestId(`workspace-node-${JSON.stringify([other.gateway_id, other.workspace_id])}`);
  await command('backyard.workspace.activate', { gatewayId: other.gateway_id, workspaceId: other.workspace_id });
  await expect(otherNavigation).toHaveAttribute('aria-current', 'location');
  const switched = await api('/api/gateway/workspaces');
  expect(switched.data.active_workspace).toEqual({ gateway_id: other.gateway_id, workspace_id: other.workspace_id });
  await command('workbench.action.quickOpen', '%quickscope');
  await expect(quick).toContainText('dirtyword quickscope');
  await expect.poll(() => result.searches.some(request => request.query === 'quickscope')).toBe(true);
  await expect(quick).not.toContainText('foreign-buffer');
  await page.keyboard.press('Escape');
  result.crossWorkspaceIsolation = true;

  result.phase = 'original-quick-search';
  await command('workbench.action.quickOpen', '%dirtyword');
  await expect(quick).toBeVisible();
  await expect(quick.locator('input')).toBeFocused();
  await expect(quick.locator('input')).toHaveAttribute('placeholder', /搜索文件内容/);
  await expect(quick).toContainText('dirtyword');
  await expect.poll(() => result.searches.some(request => request.query === 'dirtyword')).toBe(true);
  await quick.locator('input').fill('%diskword');
  await expect(quick).toContainText('没有匹配的结果');
  result.dirtyModelSearch = true;
  await quick.locator('input').fill('%dirtyword');
  await expect(quick).toContainText('dirtyword');

  result.phase = 'transfer-and-rerun-original-search-view';
  await quick.locator('.quick-input-header').getByRole('button', { name: '在搜索视图中打开', exact: true }).click();
  await expect(quick).not.toBeVisible();
  const searchView = page.locator('.search-view');
  await expect(searchView).toBeVisible();
  await expect(searchView).toContainText('dirtyword');
  const rerunRequests = result.searches.length;
  await command('workbench.action.findInFiles', { query: 'quickscope', triggerSearch: true, useExcludeSettingsAndIgnoreFiles: false });
  await expect.poll(() => result.searches.slice(rerunRequests).some(request => request.query === 'quickscope')).toBe(true);
  await expect(searchView.getByRole('tree')).toHaveAttribute('aria-label', /搜索: quickscope/);
  await expect(searchView).toContainText('dirtyword quickscope');
  result.viewTransferAndRerun = true;

  result.phase = 'partial-content-coverage';
  const overLimitFile = resolve(workspacePath, 'partial-coverage', 'over-limit.txt');
  await writeFile(overLimitFile, 'coverage needle\n' + 'x'.repeat(96 * 1024));
  try {
    const partialRequest = page.waitForRequest(request => fileSearchRequests(request).some(item => item.query === 'coverage needle'));
    await command('workbench.action.findInFiles', { query: 'coverage needle', filesToInclude: 'partial-coverage/*.txt',
      triggerSearch: true, useExcludeSettingsAndIgnoreFiles: false });
    const partial = await searchReceipt(await partialRequest);
    const partialPage = partial.pages.find(event => event.page?.files)?.page.files;
    expect(partialPage).toMatchObject({ coverage: 'partial', truncated: true, truncation_reason: 'skipped_files',
      skip_counts: { file_byte_limit: 1 }, next_cursor: null });
    expect(partial.summary.branches[0]).toMatchObject({ state: 'limited', cursor: null });
    await expect(searchView).toContainText('coverage needle from a readable file');
    await expect(searchView).toContainText('请缩小范围后检查');
    result.partialCoverage = { requestId: partial.requestId, skipCounts: partialPage.skip_counts };
  } finally {
    await unlink(overLimitFile);
  }

  const onlyOpenRequests = result.searches.length;
  await command('workbench.action.findInFiles', { query: '🧪', filesToInclude: '', onlyOpenEditors: true,
    triggerSearch: true, useExcludeSettingsAndIgnoreFiles: false });
  await expect(searchView.getByRole('tree')).toHaveAttribute('aria-label', /搜索: 🧪/);
  await expect(searchView).toContainText('dirtyword quickscope');
  await expect(searchView).not.toContainText('foreign-buffer');
  // A 的唯一已打开文件由本地模型完成；B 与 IndexedDB 不应触发额外精确文件查询。
  await expect(searchView).toContainText('仅在打开的文件中搜索');
  expect(result.searches.slice(onlyOpenRequests)).toEqual([]);
  result.onlyOpenIsolation = true;
  result.phase = 'move-original-search-view';
  await command('vscode.moveViews', { viewIds: ['workbench.view.search'], destinationId: 'workbench.panel.output' });
  await expect(page.locator('.part.panel .search-view')).toBeVisible();
  const beforeMoveQuery = result.searches.length;
  await command('workbench.action.findInFiles', { query: 'dirtyword', onlyOpenEditors: false, triggerSearch: true, useExcludeSettingsAndIgnoreFiles: false });
  await expect.poll(() => result.searches.slice(beforeMoveQuery).some(request => request.query === 'dirtyword')).toBe(true);
  await expect(page.locator('.part.panel .search-view').getByRole('tree')).toHaveAttribute('aria-label', /搜索: dirtyword/);
  await expect(page.locator('.part.panel .search-view')).toContainText('dirtyword');
  result.movedViewRerun = true;
  // 新增的 A+B 查询由范围场景独立核验；原 A 单范围断言仍覆盖其全部原有请求。
  if (result.searches.filter((_, index) => index < scopeSearchStart || index >= scopeSearchEnd)
    .filter(request => request.search_mode === 'content').some(request => request.uri !== result.owner.root || request.workspaceId !== result.owner.workspaceId || request.gatewayId !== result.owner.gatewayId)) throw new Error('文件搜索访问了未选择的目录或路由');
  result.phase = 'reverse-owner-isolation';
  await command('_workbench.open', await fileUri(otherOwner), [undefined, { pinned: true }]);
  const reverseRequests = result.searches.length;
  await command('workbench.action.quickOpen', '%quickscope');
  await expect(quick).toContainText('foreign-buffer quickscope');
  await expect.poll(() => result.searches.slice(reverseRequests).some(request => request.query === 'quickscope')).toBe(true);
  await expect(quick).not.toContainText('dirtyword');
  if (result.searches.slice(reverseRequests).some(request => request.uri !== otherOwner.root || request.workspaceId !== otherOwner.workspaceId || request.gatewayId !== otherOwner.gatewayId)) throw new Error('反向 B 查询串入其它范围');
  result.reverseOwnerIsolation = true;
  await page.keyboard.press('Escape');
  await verifySearchEditors({ page, command, result, fileUri, ownerA: result.owner, ownerB: otherOwner, saveRoot: otherWorkspace });
  await verifySearchContext({ page, command, result, fileUri, owner: result.owner });
  await verifySearchRecovery({ page, command, api, result, fileUri, ownerA: result.owner, ownerB: otherOwner,
    oldRoot: otherWorkspace, replacementRoot: replacementWorkspace });
  await expect(page.locator('#startup-error')).toBeEmpty();
  expect(result.pageErrors).toEqual([]);
  result.phase = 'complete';
  await writeFile(resultPath, JSON.stringify(result, null, 2));
} catch (error) {
  failure = error;
  if (page) await page.screenshot({ path: screenshotPath }).catch(screenshotError => { failure = new AggregateError([failure, screenshotError], '搜索验收与截图失败'); });
  const startupError = page ? await page.locator('#startup-error').textContent().catch(() => null) : null;
  await writeFile(resultPath, JSON.stringify({ ...result, error: String(failure), startupError }, null, 2)).catch(writeError => { failure = new AggregateError([failure, writeError], '搜索验收与收据失败'); });
} finally {
  try { await run.close(); } catch (error) { failure = failure ? new AggregateError([failure, error], '搜索验收与清理失败') : error; }
  if (failure) throw failure;
}
