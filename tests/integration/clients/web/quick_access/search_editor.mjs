import { readFile } from 'node:fs/promises';
import { join } from 'node:path';
import { expect } from 'playwright/test';

/** 沿原命令、控件、复制与持久化入口验收；不直接写 Input 或模型配置。 */
export async function verifySearchEditors({ page, command, result, fileUri, ownerA, ownerB, saveRoot }) {
  const queryInput = editor => editor.getByRole('textbox', { name: '搜索: 键入搜索词，然后按 Enter 进行搜索', exact: true });
  const lines = editor => editor.locator('.monaco-editor .view-lines');
  const query = async (editor, value, expected, owner) => {
    const before = result.searches.length;
    await queryInput(editor).fill(value);
    await queryInput(editor).press('Enter');
    await expect.poll(() => result.searches.slice(before).some(request => request.query === value)).toBe(true);
    await expect(lines(editor)).toContainText(expected);
    // 另一分屏的输入防抖可能在本次回车后才提交，按两边各自的查询和来源核对。
    for (const request of result.searches.slice(before)) {
      const target = request.query === value ? owner : request.query === 'dirtyword' ? ownerA
        : request.query === 'foreign-buffer' ? ownerB : undefined;
      if (!target || request.workspaceId !== target.workspaceId || request.gatewayId !== target.gatewayId) {
        throw new Error('Search Editor 查询改投其它工作区：' + JSON.stringify(request));
      }
    }
  };

  result.phase = 'search-editor-from-transferred-view';
  const beforeTransfer = result.searches.length;
  const editors = page.locator('.search-editor');
  const transfer = result.editorTransfer = { consoleErrors: [], actionResolved: false };
  const observeTransferError = message => {
    if (message.type() === 'error') transfer.consoleErrors.push(message.text());
  };
  page.on('console', observeTransferError);
  try {
    transfer.visibleSearchView = await page.locator('.search-view').isVisible();
    transfer.activeViewResults = await page.evaluate(async () => {
      const value = await globalThis.workbench.commands.executeCommand('search.action.getSearchResults');
      return { available: value !== undefined, value: value ?? null };
    });
    await command('search.action.openInEditor');
    transfer.actionResolved = true;
    await expect(editors).toHaveCount(1);
  } finally { page.off('console', observeTransferError); }
  const a = editors.first();
  await expect(a.locator('.backyard-search-scope')).toContainText('home');
  await expect(lines(a)).toContainText('dirtyword');
  expect(result.searches.slice(beforeTransfer)).toEqual([]);
  await query(a, 'quickscope', 'dirtyword quickscope', ownerA);
  await expect(lines(a)).not.toContainText('foreign-buffer');
  // 原扩展必须把已保存的完整位置交给同一文件 Provider，不能拼到 workbench:/Workspace。
  await expect(lines(a)).toContainText(`backyard-file://${ownerA.gatewayId}/${ownerA.workspaceId}/`);
  result.editorViewScope = true;

  result.phase = 'independent-search-editor-and-prior-config';
  await command('workbench.action.splitEditorRight');
  await expect(editors).toHaveCount(2);
  await command('_workbench.open', await fileUri(ownerB), [undefined, { pinned: true }]);
  await command('search.action.openEditor', { query: 'quickscope', location: 'reuse', triggerSearch: true,
    filesToExclude: '*.code-search', useExcludeSettingsAndIgnoreFiles: false, contextLines: 0, onlyOpenEditors: false });
  await expect(editors).toHaveCount(2);
  const b = editors.nth(1);
  await expect(b.locator('.backyard-search-scope')).toContainText('搜索隔离 B');
  await expect(lines(b)).toContainText('foreign-buffer quickscope');
  await expect(lines(b)).not.toContainText('dirtyword');
  // A 复制的旧标签仍留在同组；复用命令只能复用同范围，不能把它改写为 B。
  const groups = page.locator('.editor-group-container');
  await expect(groups.nth(1).locator('.tabs-container .tab').filter({ hasText: '搜索:' })).toHaveCount(2);
  await query(a, 'dirtyword', 'dirtyword', ownerA);
  await query(b, 'foreign-buffer', 'foreign-buffer', ownerB);
  result.editorSplitScopes = true;

  result.phase = 'search-editor-save-as';
  await queryInput(a).click();
  await page.evaluate(() => {
    globalThis.searchEditorSave = { done: false };
    void globalThis.workbench.commands.executeCommand('workbench.action.files.saveAs').then(
      () => { globalThis.searchEditorSave = { done: true }; }, error => { globalThis.searchEditorSave = { done: true, error: String(error) }; });
  });
  const picker = page.locator('.quick-input-widget');
  await expect(picker).toBeVisible();
  await picker.getByText('搜索隔离 B', { exact: true }).click();
  const saveInput = picker.locator('input');
  await expect(saveInput).toHaveValue(/\.code-search$/);
  const suggestedPath = await saveInput.inputValue();
  const saveName = 'saved-A.code-search';
  await saveInput.fill(suggestedPath.replace(/[^/\\]+$/, saveName));
  await saveInput.press('Enter');
  await expect(picker).not.toBeVisible();
  await expect.poll(() => page.evaluate(() => globalThis.searchEditorSave)).toEqual({ done: true });
  const saved = await readFile(join(saveRoot, saveName), 'utf-8');
  const metadata = JSON.parse(saved.split('\n').find(line => line.startsWith('# BackyardScope: ')).slice('# BackyardScope: '.length));
  expect(metadata.workspaces.map(target => [target.gatewayId, target.workspaceId, target.rootUri])).toEqual([[ownerA.gatewayId, ownerA.workspaceId, ownerA.root]]);
  expect(saved).toContain('dirtyword');
  result.editorSavedScope = true;

  result.phase = 'search-editor-close-reopen-and-reload';
  await command('workbench.action.closeActiveEditor');
  await command('_workbench.open', await fileUri(ownerB, saveName), [undefined, { pinned: true }]);
  await expect(a.locator('.backyard-search-scope')).toContainText('home');
  await query(a, 'quickscope', 'dirtyword quickscope', ownerA);
  await command('backyard.flushViewState');
  await page.reload({ waitUntil: 'domcontentloaded' });
  await expect(editors).toHaveCount(2, { timeout: 30_000 });
  await expect(a.locator('.backyard-search-scope')).toContainText('home');
  await expect(b.locator('.backyard-search-scope')).toContainText('搜索隔离 B');
  await query(a, 'dirtyword', 'dirtyword quickscope', ownerA);
  await query(b, 'foreign-buffer', 'foreign-buffer quickscope', ownerB);
  result.editorReloadScopes = true;

  result.phase = 'saved-result-definition-opens-exact-file';
  // Monaco 的整行宽度包含完整资源 URI，居中双击会横滚到命中正文以外。
  const match = a.locator('.view-line span').filter({ hasText: 'dirtyword' }).last();
  await expect(match).toBeVisible();
  await match.dblclick();
  // 搜索结果自身也含命中文本，先核对实际打开的文件标签和所属编辑器组。
  const openedGroup = groups.filter({ has: page.locator('.tab.active').filter({ hasText: 'quick-scope.txt' }) });
  await expect(openedGroup).toHaveCount(1);
  const opened = openedGroup.locator('.editor-instance .monaco-editor').filter({ visible: true });
  await expect(opened.locator('.view-lines')).toContainText('dirtyword quickscope');
  await expect(opened.locator('.view-lines')).not.toContainText('foreign-buffer');
  result.editorDefinitionOwner = true;

  result.phase = 'legacy-results-require-explicit-scope';
  await command('_workbench.open', await fileUri(ownerB, 'legacy.code-search'), [undefined, { pinned: true }]);
  const legacy = page.locator('.editor-group-container.active .search-editor');
  await expect(lines(legacy)).toContainText('legacy-display-only');
  await expect(legacy.locator('.backyard-search-scope')).toContainText('没有明确范围');
  await lines(legacy).click();
  await page.keyboard.press('ControlOrMeta+End');
  await page.keyboard.type('must-not-edit-legacy');
  await expect(lines(legacy)).not.toContainText('must-not-edit-legacy');
  const beforeLegacy = result.searches.length;
  await queryInput(legacy).fill('quickscope');
  await queryInput(legacy).press('Enter');
  await expect(page.locator('.notifications-toasts')).toContainText('历史结果没有明确范围');
  expect(result.searches.slice(beforeLegacy)).toEqual([]);
  await legacy.locator('.backyard-search-scope').click();
  const scopes = page.locator('.quick-input-widget');
  await expect(scopes).toBeVisible();
  const targetB = scopes.locator('.monaco-list-row').filter({ hasText: '搜索隔离 B' });
  await targetB.getByRole('checkbox').click();
  await scopes.getByRole('button', { name: '确定', exact: true }).click();
  await expect(legacy.locator('.backyard-search-scope')).toContainText('搜索隔离 B');
  await expect(lines(legacy)).toContainText('foreign-buffer quickscope');
  await expect(lines(legacy)).not.toContainText('legacy-display-only');
  await expect(lines(legacy)).not.toContainText('dirtyword');
  expect(result.searches.slice(beforeLegacy).length).toBeGreaterThan(0);
  if (result.searches.slice(beforeLegacy).some(request => request.workspaceId !== ownerB.workspaceId || request.gatewayId !== ownerB.gatewayId)) throw new Error('旧结果选择范围后仍查询了其它工作区');
  result.editorLegacyScope = true;

  result.phase = 'invalid-scope-rejected-visibly';
  const beforeInvalid = result.searches.length;
  await command('_workbench.open', await fileUri(ownerB, 'unknown.code-search'), [undefined, { pinned: true }]);
  await expect(page.locator('.editor-group-container.active .editor-instance')).toContainText('搜索编辑器范围损坏或版本不受支持');
  await command('_workbench.open', await fileUri(ownerB, 'broken.code-search'), [undefined, { pinned: true }]);
  await expect(page.locator('.editor-group-container.active .editor-instance')).toContainText('JSON');
  expect(result.searches.slice(beforeInvalid)).toEqual([]);
  result.editorInvalidScope = true;
}
