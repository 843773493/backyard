import { writeFile } from 'node:fs/promises';
import { chromium } from 'playwright';
import { expect } from 'playwright/test';
import { TestRunContext } from '../../../../harness/js/run-context.mjs';

const required = name => {
  const value = process.env[name];
  if (!value) throw new Error(`Composer资源动作缺少 ${name}`);
  return value;
};
const output = required('BACKYARD_BROWSER_RESULT_PATH');
const run = TestRunContext.fromTestFile('tests/integration/clients/web/quick_access/test_composer_resource_actions.py');
const result = { classification: 'Integration', phase: 'initialize', pageErrors: [], executions: [], reads: [], addresses: [], receipts: [],
  boundary: '真实Gateway、双工作区、正式Workbench与原Composer/IndexedDB；产品入口创建Session，未预写草稿、历史或替换响应；model_stream仅用于后端启动' };
const phase = value => { result.phase = value; console.info(`Composer 资源动作阶段：${value}`); };
let page, failure;
try {
  const browser = await chromium.launch({ executablePath: required('PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH'),
    headless: true, args: ['--no-sandbox', '--disable-dev-shm-usage'] });
  run.addCleanup('composer-browser', () => browser.close());
  page = await browser.newPage({ viewport: { width: 2100, height: 1050 } });
  page.on('pageerror', error => result.pageErrors.push(String(error)));
  page.on('request', request => {
    const path = new URL(request.url()).pathname;
    if (request.method() === 'POST' && path.endsWith('/messages')) result.executions.push(path);
    if (request.method() === 'POST' && path === '/api/gateway/resource-addresses/parse') result.addresses.push({ phase: result.phase, body: request.postDataJSON() });
    if (request.method() === 'GET' && /\/workspace\/files\/(raw|content)$/.test(path)) result.reads.push({ phase: result.phase, path, url: request.url() });
    if (request.method() === 'POST' && path === '/api/v1/resources/navigation') result.reads.push({ phase: result.phase, path, body: request.postDataJSON() });
  });
  await page.goto(required('BACKYARD_BROWSER_BASE_URL'), { waitUntil: 'domcontentloaded' });
  await expect(page.locator('.native-session-navigation')).toBeVisible({ timeout: 30_000 });
  const api = async (path, init = {}) => {
    const response = await page.evaluate(async ({ path, init }) => {
      const token = (await (await fetch('/api/gateway/auth/local-credential')).json()).data.token;
      const response = await fetch(path, { ...init, headers: { 'Content-Type': 'application/json', 'X-Local-Token': token, ...init.headers } });
      const body = await response.json(), header = response.headers.get('X-Request-ID');
      if (!response.ok || body.code !== 0 || !body.request_id || body.request_id !== header) throw new Error(JSON.stringify({ path, status: response.status, body }));
      return { data: body.data, receipt: { path, status: response.status, requestId: body.request_id, header } };
    }, { path, init });
    result.receipts.push(response.receipt);
    return response.data;
  };
  const headers = target => ({ 'X-Backyard-Target-Gateway-Id': target.gateway_id, 'X-Backyard-Workspace-Id': target.workspace_id });
  const health = await api('/api/gateway/health'), listing = await api('/api/gateway/workspaces');
  const receiverOwner = listing.active_workspace;
  expect(receiverOwner.gateway_id).toBe(health.gateway_id);
  expect((await api('/api/v1/workspace', { headers: headers(receiverOwner) })).workspace_id).toBe(receiverOwner.workspace_id);
  const registered = await api('/api/gateway/managed-workspaces', { method: 'POST', body: JSON.stringify({
    root_path: required('BACKYARD_COMPOSER_OTHER_WORKSPACE'), name: 'Composer source B',
  }) });
  const sourceOwner = registered.items.find(item => item.name === 'Composer source B');
  expect(sourceOwner).toBeTruthy();
  expect(sourceOwner.workspace_id).not.toBe(receiverOwner.workspace_id);
  expect((await api('/api/v1/workspace', { headers: headers(sourceOwner) })).workspace_id).toBe(sourceOwner.workspace_id);
  const roots = await api('/api/v1/workspace/files/roots', { headers: headers(sourceOwner) });
  const receiverRoots = await api('/api/v1/workspace/files/roots', { headers: headers(receiverOwner) });
  const unopenedSource = receiverRoots.workspace_uri + '/thread-source-only.txt';
  const unopenedAddress = await api('/api/gateway/resource-addresses/parse', { method: 'POST', body: JSON.stringify({ uri: unopenedSource, local_gateway_id: health.gateway_id }) });
  const otherUnopenedSource = receiverRoots.workspace_uri + '/thread-source-other.txt';
  const otherUnopenedAddress = await api('/api/gateway/resource-addresses/parse', { method: 'POST', body: JSON.stringify({ uri: otherUnopenedSource, local_gateway_id: health.gateway_id }) });
  const unopenedChoices = [{ name: 'thread-source-only.txt', source: unopenedSource, address: unopenedAddress },
    { name: 'thread-source-other.txt', source: otherUnopenedSource, address: otherUnopenedAddress }];
  const source = roots.workspace_uri + '/selection.txt';
  const address = await api('/api/gateway/resource-addresses/parse', { method: 'POST', body: JSON.stringify({ uri: source, local_gateway_id: health.gateway_id }) });
  const file = await api(`/api/v1/workspace/files/content?path=${encodeURIComponent(source)}`, { headers: headers(sourceOwner) });
  expect(file.content).toBe('原选定正文😀\n下一行');
  // 外部 API 准备的新登记交回正式页面初始化，不能直接改写控制面镜像。
  await page.reload({ waitUntil: 'domcontentloaded' });
  await expect(page.locator('.native-session-navigation')).toContainText('Composer source B', { timeout: 30_000 });
  const sessions = [];
  for (const title of ['接收者 A1', '接收者 A2']) {
    const session = await api('/api/v1/sessions', { method: 'POST', headers: headers(receiverOwner), body: JSON.stringify({ title }) });
    const thread = await api(`/api/v1/sessions/${session.session_id}/main-thread`, { headers: headers(receiverOwner) });
    sessions.push({ ...session, threadId: thread.thread_id });
  }
  result.sourceOwner = sourceOwner; result.receiverOwner = receiverOwner; result.sessions = sessions;
  const command = (id, ...args) => {
    const pending = page.evaluate(({ id, args }) => globalThis.workbench.commands.executeCommand(id, ...args), { id, args });
    // 场景失败先保存原断言；清理关闭页面造成的未等候命令拒绝不能截断诊断落盘。
    void pending.catch(() => {});
    return pending;
  };
  const threadUri = session => `backyard://${receiverOwner.gateway_id}/workspace/${receiverOwner.workspace_id}/resources/session/${session.session_id}/threads/${session.threadId}`;
  const composer = index => page.locator(`section.backyard-thread[data-session-id="${sessions[index].session_id}"][data-thread-id="${sessions[index].threadId}"]`).locator('textarea[data-testid="composer-input"]').filter({ visible: true });
  await command('_workbench.open', threadUri(sessions[0]));
  await expect(composer(0)).toBeEnabled({ timeout: 30_000 });
  phase('composer-text-menu');
  await page.context().grantPermissions(['clipboard-read', 'clipboard-write']);
  const input = composer(0);
  const menu = page.locator('.context-view .monaco-menu').filter({ visible: true });
  const menuItem = label => menu.locator('.action-item')
    .filter({ has: page.locator('.action-label').filter({ hasText: label }) }).getByRole('menuitem');
  const chooseTextAction = async label => {
    // Workbench 会延迟启用菜单的 mouseup，避免打开菜单的那次鼠标操作误选。
    await menuItem(label).click({ delay: 120 });
    await expect(menu).not.toBeVisible();
  };
  const showTextMenu = async () => {
    await input.click({ button: 'right', position: { x: 22, y: 15 } });
    await expect(menu.getByRole('menuitem')).toHaveCount(5);
  };
  await input.fill('甲菜单乙');
  await input.evaluate(element => element.setSelectionRange(1, 3));
  await showTextMenu();
  const modifier = process.platform === 'darwin' ? '⌘' : 'Ctrl+';
  await expect(menu.locator('.keybinding:visible')).toHaveText(['X', 'C', 'V', 'A'].map(key => modifier + key));
  await chooseTextAction(/^(复制|Copy)$/);
  await expect.poll(() => page.evaluate(() => navigator.clipboard.readText())).toBe('菜单');
  await showTextMenu();
  await chooseTextAction(/^(剪切|Cut)$/);
  await expect(input).toHaveValue('甲乙');
  await input.press('Shift+F10');
  await expect(menu.getByRole('menuitem')).toHaveCount(5);
  await chooseTextAction(/^(粘贴|Paste)$/);
  await expect(input).toHaveValue('甲菜单乙');
  await input.press('ControlOrMeta+z');
  await expect(input).toHaveValue('甲乙');
  await showTextMenu();
  await chooseTextAction(/^(选择全部|全选|Select All)$/);
  expect(await input.evaluate(element => [element.selectionStart, element.selectionEnd])).toEqual([0, 2]);
  await composer(0).fill('A1 原草稿');
  await command('workbench.action.splitEditorRight');
  await command('_workbench.open', threadUri(sessions[1]));
  await expect(composer(1)).toBeEnabled({ timeout: 30_000 });
  await composer(1).fill('A2 原草稿');
  await command('workbench.action.splitEditorRight');
  await command('_workbench.open', source);
  const text = page.locator('.editor-instance .monaco-editor').filter({ visible: true });
  await expect(text.locator('.view-lines')).toContainText('原选定正文');
  const quick = page.locator('.quick-input-widget');
  const checkUnopenedSources = async () => {
    await quick.locator('input').fill('thread-source-');
    for (const choice of unopenedChoices) {
      await quick.locator('.monaco-list-row').filter({ hasText: choice.name }).getByRole('checkbox').check();
    }
    const rows = await quick.locator('.monaco-list-row').filter({ hasText: /thread-source-(only|other)\.txt/ }).allTextContents();
    expect(rows).toHaveLength(2);
    return rows.map(text => unopenedChoices.find(choice => text.includes(choice.name)));
  };
  phase('cancel-reference');
  let pending = command('backyard.resource.attachToChat');
  await expect(quick).toContainText('选择接收草稿的 Thread');
  await expect(quick.getByRole('option')).toHaveCount(2);
  await page.keyboard.press('Escape');
  await pending;
  await expect(composer(0)).toHaveValue('A1 原草稿');
  await expect(composer(1)).toHaveValue('A2 原草稿');
  expect(result.reads.filter(read => read.phase === result.phase)).toEqual([]);
  result.cancelUnchanged = true;

  phase('attach-reference');
  pending = command('backyard.resource.attachToChat');
  await expect(quick).toContainText('选择接收草稿的 Thread');
  await quick.getByRole('option').filter({ hasText: sessions[0].threadId }).click();
  await pending;
  let expectedA1 = `A1 原草稿\n${address.reference_uri}`;
  await expect(composer(0)).toHaveValue(expectedA1);
  await expect(composer(1)).toHaveValue('A2 原草稿');
  expect(result.reads.filter(read => read.phase === result.phase)).toEqual([]);
  expect(result.addresses.filter(read => read.phase === result.phase)).toEqual([{ phase: result.phase,
    body: { uri: source, local_gateway_id: health.gateway_id, resource_gateway_id: sourceOwner.gateway_id } }]);
  result.referenceRecipient = true;

  phase('cancel-source-picker');
  await command('workbench.action.focusFirstEditorGroup');
  const tabsBeforeSourcePicker = await page.locator('.tabs-container .tab').count();
  await command('workbench.action.showCommands');
  await quick.locator('input').fill('>将资源 URI 加入聊天草稿');
  await quick.getByRole('option').filter({ hasText: '将资源 URI 加入聊天草稿' }).click();
  await expect(quick).toBeVisible();
  await expect(quick.locator('input')).toHaveAttribute('placeholder', '选择要加入发起 Thread 草稿的文件 · 不打开文件');
  await checkUnopenedSources();
  await page.keyboard.press('Escape');
  await expect(quick).not.toBeVisible();
  await expect(composer(0)).toHaveValue(expectedA1);
  await expect(composer(1)).toHaveValue('A2 原草稿');
  expect(result.reads.filter(read => read.phase === result.phase)).toEqual([]);
  expect(result.addresses.filter(read => read.phase === result.phase)).toEqual([]);
  result.sourcePickerCancelUnchanged = true;

  phase('attach-unopened-source');
  pending = command('backyard.resource.attachToChat');
  await expect(quick).toBeVisible();
  await quick.locator('input').fill('thread-source-only');
  await quick.locator('.monaco-list-row').filter({ hasText: 'thread-source-only.txt' }).getByRole('checkbox').check();
  // 原复选框的 Enter 只切换勾选；从输入框确认整个选择。
  await quick.locator('input').press('Enter');
  await expect(quick).not.toBeVisible();
  await pending;
  expectedA1 += `\n${unopenedAddress.reference_uri}`;
  await expect(composer(0)).toHaveValue(expectedA1);
  await expect(composer(1)).toHaveValue('A2 原草稿');
  expect(await page.locator('.tabs-container .tab').count()).toBe(tabsBeforeSourcePicker);
  expect(result.reads.filter(read => read.phase === result.phase)).toEqual([]);
  expect(result.addresses.filter(read => read.phase === result.phase)).toEqual([{ phase: result.phase,
    body: { uri: unopenedSource, local_gateway_id: health.gateway_id, resource_gateway_id: receiverOwner.gateway_id } }]);
  result.unopenedSourceReference = true;

  phase('multi-source-grammar-failure');
  await command('workbench.action.focusFirstEditorGroup');
  let parseAttempts = 0;
  const rejectSecond = async route => {
    if (++parseAttempts !== 2) { await route.continue(); return; }
    // 具名 HTTP 故障边界：第二项交给真实 grammar 拒绝 query，不替换后端错误。
    const body = route.request().postDataJSON();
    const response = await route.fetch({ postData: JSON.stringify({ ...body, uri: body.uri + '?invalid=1' }) });
    result.multiSourceFailure = { status: response.status(), body: await response.json() };
    await route.fulfill({ response });
  };
  await page.route('**/api/gateway/resource-addresses/parse', rejectSecond);
  try {
    pending = command('backyard.resource.attachToChat').then(() => ({}), error => ({ failure: String(error) }));
    await expect(quick).toBeVisible();
    await checkUnopenedSources();
    await quick.locator('input').press('Enter');
    await expect(quick).not.toBeVisible();
    expect((await pending).failure).toBeTruthy();
  } finally { await page.unroute('**/api/gateway/resource-addresses/parse', rejectSecond); }
  expect(parseAttempts).toBe(2);
  expect(result.multiSourceFailure.status).toBe(400);
  expect(JSON.stringify(result.multiSourceFailure.body)).toContain('resource_uri_grammar');
  await expect(composer(0)).toHaveValue(expectedA1);
  await expect(composer(1)).toHaveValue('A2 原草稿');
  expect(result.reads.filter(read => read.phase === result.phase)).toEqual([]);
  expect(await page.locator('.tabs-container .tab').count()).toBe(tabsBeforeSourcePicker);
  result.multiSourceFailureNoAppend = true;

  phase('multi-source-keeps-recipient');
  let releaseMultiResponse, multiHeld = false;
  const multiBarrier = new Promise(resolve => { releaseMultiResponse = resolve; });
  let multiResponses = 0, selectedChoices;
  const delaySecond = async route => {
    const response = await route.fetch();
    if (++multiResponses === 2) { multiHeld = true; await multiBarrier; }
    await route.fulfill({ response });
  };
  await page.route('**/api/gateway/resource-addresses/parse', delaySecond);
  try {
    pending = command('backyard.resource.attachToChat');
    await expect(quick).toBeVisible();
    selectedChoices = await checkUnopenedSources();
    await quick.locator('input').press('Enter');
    await expect(quick).not.toBeVisible();
    await expect.poll(() => multiHeld).toBe(true);
    // 第一项已成功仍不能先写草稿；后来焦点只影响展示，不改接收者。
    await expect(composer(0)).toHaveValue(expectedA1);
    await expect(composer(1)).toHaveValue('A2 原草稿');
    await command('workbench.action.focusSecondEditorGroup');
    releaseMultiResponse();
    await pending;
  } finally {
    releaseMultiResponse();
    await page.unroute('**/api/gateway/resource-addresses/parse', delaySecond);
  }
  expectedA1 += '\n' + selectedChoices.map(choice => choice.address.reference_uri).join('\n');
  await expect(composer(0)).toHaveValue(expectedA1);
  await expect(composer(1)).toHaveValue('A2 原草稿');
  expect(result.addresses.filter(read => read.phase === result.phase)).toEqual(selectedChoices.map(choice => ({ phase: result.phase,
    body: { uri: choice.source, local_gateway_id: health.gateway_id, resource_gateway_id: receiverOwner.gateway_id } })));
  expect(result.reads.filter(read => read.phase === result.phase)).toEqual([]);
  expect(await page.locator('.tabs-container .tab').count()).toBe(tabsBeforeSourcePicker);
  result.multiSourceKeptRecipient = true;

  const chooseSourceWorkspace = async () => {
    await expect(quick).toContainText('选择快速访问搜索范围');
    const checkboxes = quick.getByRole('checkbox');
    for (const checkbox of await checkboxes.all()) await checkbox.uncheck();
    await quick.locator('.monaco-list-row').filter({ hasText: 'Composer source B' }).getByRole('checkbox').check();
    await quick.locator('input').press('Enter');
    await expect(quick.locator('input')).toHaveAttribute('placeholder', '选择来源资源 URI · 不读取正文或打开资源');
    await expect(quick.locator('.monaco-list-row').filter({ hasText: 'AGENTS.md' })).toBeVisible();
  };
  const selectSourceReferences = async () => {
    await quick.locator('.monaco-list-row').filter({ hasText: 'AGENTS.md' }).getByRole('checkbox').check();
    await quick.locator('.monaco-list-row').filter({ hasText: 'source-reference-skill' }).getByRole('checkbox').check();
  };
  phase('cancel-source-scope');
  await command('workbench.action.focusFirstEditorGroup');
  pending = command('backyard.resource.selectSourcesForChat');
  await expect(quick).toContainText('选择快速访问搜索范围');
  await page.keyboard.press('Escape');
  await pending;
  await expect(composer(0)).toHaveValue(expectedA1);
  expect(result.addresses.filter(read => read.phase === result.phase)).toEqual([]);
  expect(result.reads.filter(read => read.phase === result.phase)).toEqual([]);
  result.sourceScopeCancelUnchanged = true;

  phase('cancel-source-resources');
  pending = command('backyard.resource.selectSourcesForChat');
  await chooseSourceWorkspace();
  await selectSourceReferences();
  await page.keyboard.press('Escape');
  await pending;
  await expect(composer(0)).toHaveValue(expectedA1);
  await expect(composer(1)).toHaveValue('A2 原草稿');
  expect(result.addresses.filter(read => read.phase === result.phase)).toEqual([]);
  expect(result.reads.filter(read => read.phase === result.phase)).toEqual([]);
  result.sourceResourceCancelUnchanged = true;

  phase('source-resource-back');
  pending = command('backyard.resource.selectSourcesForChat');
  await chooseSourceWorkspace();
  await selectSourceReferences();
  const sourceBack = quick.locator('.quick-input-left-action-bar .action-label.codicon-quick-input-back');
  await expect(sourceBack).toBeVisible();
  await sourceBack.click();
  await expect(quick).toContainText('选择快速访问搜索范围');
  await expect(quick.locator('.monaco-list-row').filter({ hasText: 'Composer source B' }).getByRole('checkbox')).toBeChecked();
  await page.keyboard.press('Escape');
  await pending;
  await expect(composer(0)).toHaveValue(expectedA1);
  expect(result.addresses.filter(read => read.phase === result.phase)).toEqual([]);
  expect(result.reads.filter(read => read.phase === result.phase)).toEqual([]);
  result.sourceResourceBackUnchanged = true;

  phase('select-source-resources');
  multiResponses = 0; multiHeld = false;
  const sourceBarrier = Promise.withResolvers(), sourceReferences = [];
  const holdSources = async route => {
    const response = await route.fetch();
    sourceReferences.push((await response.json()).data.reference_uri);
    if (++multiResponses === 2) { multiHeld = true; await sourceBarrier.promise; }
    await route.fulfill({ response });
  };
  await page.route('**/api/gateway/resource-addresses/parse', holdSources);
  try {
    pending = command('backyard.resource.selectSourcesForChat');
    await chooseSourceWorkspace();
    await selectSourceReferences();
    await quick.locator('input').press('Enter');
    await expect.poll(() => multiHeld).toBe(true);
    await expect(composer(0)).toHaveValue(expectedA1);
    await command('workbench.action.focusSecondEditorGroup');
    sourceBarrier.resolve();
    await pending;
  } finally {
    sourceBarrier.resolve();
    await page.unroute('**/api/gateway/resource-addresses/parse', holdSources);
  }
  const sourceParses = result.addresses.filter(read => read.phase === result.phase);
  expect(sourceParses).toHaveLength(2);
  expect(sourceParses.every(read => read.body.resource_gateway_id === sourceOwner.gateway_id
    && read.body.uri.includes(sourceOwner.workspace_id))).toBe(true);
  expectedA1 += '\n' + sourceReferences.join('\n');
  await expect(composer(0)).toHaveValue(expectedA1);
  await expect(composer(1)).toHaveValue('A2 原草稿');
  expect(result.reads.filter(read => read.phase === result.phase)).toEqual([]);
  expect(await page.locator('.tabs-container .tab').count()).toBe(tabsBeforeSourcePicker);
  result.sourceResourcesKeptRecipient = true;

  phase('originating-thread-keeps-recipient');
  await command('workbench.action.focusFirstEditorGroup');
  const internalSource = await page.evaluate(({ owner, root }) => globalThis.workbench.URI.from({
    scheme: 'backyard-file', authority: owner.gateway_id,
    path: `/${owner.workspace_id}/${encodeURIComponent(root)}/selection.txt`,
  }).toString(), { owner: sourceOwner, root: roots.workspace_uri });
  let releaseResponse, held = false;
  const barrier = new Promise(resolve => { releaseResponse = resolve; });
  const delay = async route => {
    // 唯一具名故障边界：只延迟真实地址响应，不替换身份、状态或正文。
    const response = await route.fetch();
    held = true;
    await barrier;
    await route.fulfill({ response });
  };
  await page.route('**/api/gateway/resource-addresses/parse', delay);
  try {
    pending = page.evaluate(uri => globalThis.workbench.commands.executeCommand('backyard.resource.attachToChat', globalThis.workbench.URI.parse(uri)), internalSource);
    await expect.poll(() => held).toBe(true);
    await command('workbench.action.focusSecondEditorGroup');
    await expect(quick).not.toBeVisible();
    releaseResponse();
    await pending;
  } finally {
    releaseResponse();
    await page.unroute('**/api/gateway/resource-addresses/parse', delay);
  }
  expectedA1 += `\n${address.reference_uri}`;
  await expect(composer(0)).toHaveValue(expectedA1);
  await expect(composer(1)).toHaveValue('A2 原草稿');
  expect(result.reads.filter(read => read.phase === result.phase)).toEqual([]);
  result.originatingThreadKeptRecipient = true;

  phase('paste-selection');
  await text.getByRole('textbox').focus();
  await page.keyboard.press('ControlOrMeta+A');
  pending = command('backyard.resource.pasteSelectionToChat');
  await expect(quick).toContainText('选择接收草稿的 Thread');
  await quick.getByRole('option').filter({ hasText: sessions[1].threadId }).click();
  await pending;
  const expectedA2 = 'A2 原草稿\n原选定正文😀\n下一行';
  await expect(composer(1)).toHaveValue(expectedA2);
  await expect(composer(0)).toHaveValue(expectedA1);
  expect(result.reads.filter(read => read.phase === result.phase)).toEqual([]);
  result.pasteRecipient = true;

  phase('change-source');
  await api(`/api/v1/workspace/files/content?path=${encodeURIComponent(source)}`, { method: 'PUT', headers: headers(sourceOwner),
    body: JSON.stringify({ content: '来源后续正文', expected_revision: file.revision }) });
  await expect(composer(1)).toHaveValue(expectedA2);
  result.sourceChangePreservesPaste = true;
  phase('restore');
  await page.reload({ waitUntil: 'domcontentloaded' });
  await expect(composer(0)).toHaveValue(expectedA1, { timeout: 30_000 });
  await expect(composer(1)).toHaveValue(expectedA2, { timeout: 30_000 });
  expect(result.executions).toEqual([]);
  expect(result.pageErrors).toEqual([]);
  result.restoredDrafts = true;
  phase('complete');
} catch (error) {
  failure = error; result.failure = String(error);
  if (page) await page.screenshot({ path: required('BACKYARD_BROWSER_SCREENSHOT_PATH'), fullPage: true }).catch(cause => { result.screenshotFailure = String(cause); });
} finally {
  try { await run.close(); } catch (error) { failure ??= error; result.cleanupFailure = String(error); }
  await writeFile(output, JSON.stringify(result, null, 2));
}
if (failure) throw failure;
