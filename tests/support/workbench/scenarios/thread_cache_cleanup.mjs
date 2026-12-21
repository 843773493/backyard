// Integration：真实执行生成历史；离开产品文档后仅对原恢复记录注入具名格式故障。
import { writeFile } from 'node:fs/promises';
import { expect } from 'playwright/test';
import { readThreadViews, threadHistoryCacheKey } from '../history-cache.mjs';
import { readSavedSettings, writeUserSettings } from '../settings.mjs';

const required = name => { const value = process.env[name]; if (!value) throw new Error(`历史缓存验收缺少 ${name}`); return value; };
export async function runThreadCacheCleanup({ run, launch }) {
const output = required('BACKYARD_BROWSER_RESULT_PATH');
const identities = JSON.parse(required('BACKYARD_CACHE_THREADS'));
const result = { classification: 'Integration', phase: 'initialize', pageErrors: [], forbiddenWrites: [],
  boundary: '真实 Gateway、产品执行、model_stream 精确回放及正式 Workbench；正常状态由产品生成，仅离开产品文档后破坏并修复一条备份和历史记录，故障页为空同origin页面，不替换业务响应。' };
let page, quick, groups, dialog, failure;
const checkpoint = async phase => { result.phase = phase; await writeFile(output, JSON.stringify(result, null, 2) + '\n'); };
try {
  const host = await launch({ run, result, usePage(next) {
  page = next;
  quick = page.locator('.quick-input-widget');
  groups = page.locator('.editor-group-container');
  dialog = page.locator('.monaco-dialog-box');
  page.on('pageerror', cause => result.pageErrors.push(String(cause)));
  page.on('request', request => {
    const path = new URL(request.url()).pathname;
    if (request.method() !== 'GET' && (/\/(messages|jobs)(\/|$)/.test(path)
      || /session-catalog\/operations:enqueue|\/config(?:\/|$)|\/workspaces\/[^/]+\/(activate|reconnect|runtime\/)/.test(path))) {
      result.forbiddenWrites.push({ phase: result.phase, method: request.method(), path });
    }
  });
  } });
  await page.setViewportSize({ width: 1700, height: 1000 });
  const command = (id, ...args) => page.evaluate(async ({ id, args }) => {
    await globalThis.workbench.commands.executeCommand(id, ...args);
  }, { id, args });
  const ready = () => expect(page.locator('.native-session-navigation')).toBeVisible({ timeout: 30_000 });
  const pane = target => page.locator(`section.backyard-thread[data-workspace-id="${target.workspace_id}"]`
    + `[data-session-id="${target.session_id}"][data-thread-id="${target.thread_id}"]`);
  const resource = target => `backyard-thread://${target.gateway_id}/${target.workspace_id}/${target.session_id}/${target.thread_id}`;
  // 只读原 WorkingCopyBackup／History 的实际产物，不代替编辑器生成恢复状态。
  const recoveryRecords = () => page.evaluate(async () => {
    const read = request => new Promise((resolve, reject) => {
      request.onsuccess = () => resolve(request.result); request.onerror = () => reject(request.error);
    });
    const db = await read(indexedDB.open('vscode-web-db'));
    try {
      const store = db.transaction('vscode-userdata-store').objectStore('vscode-userdata-store');
      const [keys, values] = await Promise.all([read(store.getAllKeys()), read(store.getAll())]);
      return keys.flatMap((key, index) => /\/(History|Backups)\//.test(String(key))
        ? [{ key: String(key), text: new TextDecoder().decode(values[index]) }] : []);
    } finally { db.close(); }
  });
  await page.goto(host.baseUrl, { waitUntil: 'domcontentloaded' }); await ready();
  await writeUserSettings({ page, command }, { 'files.autoSave': 'off', 'editor.fontSize': 17 });
  const savedSettings = await readSavedSettings(page);
  const open = async target => {
    const uri = `backyard://${target.gateway_id}/workspace/${target.workspace_id}/resources/session/${target.session_id}/threads/${target.thread_id}`;
    await command('workbench.action.quickOpen', uri);
    await quick.locator(`[data-quick-input-id="link:${uri}"]`).click();
    await expect(pane(target)).toContainText(target.answer);
    await expect(pane(target).getByTestId('composer-input')).toBeVisible();
  };
  const [a, b] = identities;
  for (const [index, target] of identities.entries()) {
    await open(target); await pane(target).getByTestId('composer-input').fill(`保留草稿 ${index}`);
    await expect.poll(async () => (await readThreadViews(page))[threadHistoryCacheKey(target)]?.timeline.orderedTurnIds.length)
      .toBeGreaterThan(0);
  }
  await checkpoint('product-file-save-local-history-and-dirty-backup');
  const fileUri = await page.evaluate(({ target, root }) => globalThis.workbench.URI.from({
    scheme: 'backyard-file', authority: target.gateway_id,
    path: `/${target.workspace_id}/${encodeURIComponent(root)}/cache-protected.txt`,
  }).toString(), { target: a, root: required('BACKYARD_CACHE_FILE_ROOT_URI') });
  await command('_workbench.open', fileUri, [undefined, { pinned: true }]);
  const editor = group => group.locator('.editor-instance .monaco-editor').filter({ visible: true });
  // Go To 接受可视列；ASCII 行让下方的列断言直接对应模型列，避免全角字符的宽度换算。
  const savedBody = '已保存的历史正文\n' + Array.from({ length: 160 }, (_, index) => `recovery line ${index + 1}`).join('\n');
  const dirtyBody = savedBody.replace('已保存的历史正文', '尚未保存的正文');
  const replaceText = async text => {
    const input = editor(groups.first()).getByRole('textbox');
    await input.focus(); await input.press('ControlOrMeta+A');
    await page.evaluate(text => navigator.clipboard.writeText(text), text);
    await input.press('ControlOrMeta+V');
  };
  await replaceText(savedBody);
  const saved = page.waitForResponse(response => response.request().method() === 'PUT'
    && new URL(response.url()).pathname.endsWith('/workspace/files/content'));
  await command('workbench.action.files.save');
  expect((await saved).status()).toBe(200);
  const historyListing = records => records.filter(record => record.key.endsWith('/entries.json'))
    .map(record => ({ ...record, data: JSON.parse(record.text) })).find(record => record.data.resource === fileUri);
  await expect.poll(async () => !!historyListing(await recoveryRecords())?.data.entries.length).toBe(true);
  expect((await recoveryRecords()).some(record => record.text === savedBody)).toBe(true);
  result.automaticLocalHistory = true;
  await command('workbench.action.localHistory.create');
  await expect(quick).toBeVisible();
  await quick.locator('input').first().fill('清理后仍保留的文件历史'); await page.keyboard.press('Enter');
  await expect.poll(async () => historyListing(await recoveryRecords())?.data.entries.some(entry => entry.source === '清理后仍保留的文件历史')).toBe(true);
  result.manualLocalHistory = true;
  await command('timeline.focus');
  await expect(page.locator('.timeline-tree-view')).toContainText('清理后仍保留的文件历史');
  result.timelineOwnerPreserved = true;
  await command('workbench.action.focusFirstEditorGroup');
  await replaceText(dirtyBody);
  await expect.poll(async () => (await recoveryRecords()).some(record => record.key.includes('/Backups/')
    && record.text.includes(fileUri) && record.text.endsWith(dirtyBody))).toBe(true);
  const protectedHistory = (await recoveryRecords()).filter(record => record.key.includes('/History/'));
  await command('workbench.action.splitEditorRight');
  const editorViewMetrics = async index => page.evaluate(index => {
    const groups = [...document.querySelectorAll('.editor-group-container')];
    const root = groups[index]?.querySelector('.editor-instance .monaco-editor');
    const viewport = root?.querySelector('.overflow-guard')?.getBoundingClientRect();
    const visibleNumbers = [...(root?.querySelectorAll('.line-numbers') ?? [])].map(node => {
      const bounds = node.getBoundingClientRect();
      return { text: node.textContent, top: bounds.top, bottom: bounds.bottom,
        left: bounds.left, right: bounds.right };
    }).filter(number => viewport && number.top < viewport.bottom && number.bottom > viewport.top
      && number.left < viewport.right && number.right > viewport.left)
      .sort((left, right) => left.top - right.top);
    return {
      viewport: viewport?.toJSON() ?? null,
      firstVisibleLine: visibleNumbers[0]?.text ?? null,
      lastVisibleLine: visibleNumbers.at(-1)?.text ?? null,
      visibleLineCount: visibleNumbers.length,
      visibleLines: visibleNumbers.map(number => number.text),
    };
  }, index);
  const goTo = async (group, line, column) => {
    await command(group === 0 ? 'workbench.action.focusFirstEditorGroup' : 'workbench.action.focusSecondEditorGroup');
    await command('workbench.action.quickOpen', `:${line}:${column}`); await page.keyboard.press('Enter');
    await expect(page.locator('#status\\.editor\\.selection')).toContainText(new RegExp(`\\b${line}\\b.*\\b${column}\\b`));
  };
  await goTo(1, 120, 6); await goTo(0, 20, 5);
  const splitScroll = await Promise.all([0, 1].map(async group =>
    (await editorViewMetrics(group)).firstVisibleLine));
  expect(Number(splitScroll[1])).toBeGreaterThan(Number(splitScroll[0]));
  result.splitScroll = splitScroll;
  result.preReloadEditorViews = await Promise.all([editorViewMetrics(0), editorViewMetrics(1)]);
  await open(a);
  await page.evaluate(() => globalThis.backyardWorkbenchLifecycle.prepareToClose());
  const before = await readThreadViews(page);
  for (const target of identities) expect(before[threadHistoryCacheKey(target)].timeline.orderedTurnIds.length).toBeGreaterThan(0);
  const drafts = Object.fromEntries(Object.entries(before).filter(([key]) => key.startsWith('draft:')));
  expect(Object.values(drafts).sort()).toEqual(['保留草稿 0', '保留草稿 1']);
  const tabCount = await page.locator('.tabs-container .tab').count();

  await checkpoint('cancel-command-from-f1');
  await command('workbench.action.showCommands');
  await quick.locator('input').first().fill('>清除当前 Thread 历史展示缓存');
  const action = quick.locator('.monaco-list-row').filter({ hasText: '清除当前 Thread 历史展示缓存' });
  await expect(action).toHaveCount(1); result.commandDiscoverable = true; await action.click();
  await expect(dialog).toBeVisible();
  for (const id of [a.gateway_id, a.workspace_id, a.session_id, a.thread_id]) await expect(dialog).toContainText(id);
  await dialog.getByRole('button', { name: '取消', exact: true }).click();
  await expect(dialog).toBeHidden();
  expect((await readThreadViews(page))[threadHistoryCacheKey(a)]).toEqual(before[threadHistoryCacheKey(a)]); result.cancelPreserved = true;

  await checkpoint('clear-captured-owner-after-focus-change');
  await page.evaluate(() => {
    globalThis.cacheCleanup = { done: false };
    void globalThis.workbench.commands.executeCommand('backyard.thread.clearHistoryCache')
      .then(() => { globalThis.cacheCleanup.done = true; }, error => { globalThis.cacheCleanup.error = String(error); });
  });
  await expect(dialog).toBeVisible();
  await command('workbench.action.nextEditor');
  await expect(pane(b).getByTestId('composer-input')).toHaveValue('保留草稿 1');
  await expect(dialog).toContainText(a.thread_id);
  await dialog.getByRole('button', { name: '清除展示缓存', exact: true }).click();
  await expect(dialog).toBeHidden();
  await expect.poll(() => page.evaluate(() => globalThis.cacheCleanup.done || globalThis.cacheCleanup.error)).toBe(true);
  const cleared = await readThreadViews(page);
  expect(cleared[threadHistoryCacheKey(a)]).toBeUndefined(); result.capturedOwnerCleared = true;
  expect(cleared[threadHistoryCacheKey(b)].timeline.turnsById).toEqual(before[threadHistoryCacheKey(b)].timeline.turnsById);
  result.otherThreadPreserved = true;
  expect(Object.fromEntries(Object.entries(cleared).filter(([key]) => key.startsWith('draft:')))).toEqual(drafts);
  expect(await readSavedSettings(page)).toEqual(savedSettings);
  expect(await page.locator('.tabs-container .tab').count()).toBe(tabCount);
  expect((await recoveryRecords()).filter(record => record.key.includes('/History/'))).toEqual(protectedHistory);
  expect((await recoveryRecords()).some(record => record.key.includes('/Backups/') && record.text.endsWith(dirtyBody))).toBe(true);
  await command('workbench.action.quickOpen', '');
  for (const target of identities) await expect(quick.locator(`[data-quick-input-id="${resource(target)}"]`)).toHaveCount(1);
  await page.keyboard.press('Escape');

  await checkpoint('normal-reload-and-authoritative-rebuild');
  await page.evaluate(() => globalThis.backyardWorkbenchLifecycle.prepareToClose());
  result.savedBeforeReloadEditorViews = await Promise.all([editorViewMetrics(0), editorViewMetrics(1)]);
  await host.reload();
  await page.setViewportSize({ width: 1700, height: 1000 });
  await ready();
  await expect(groups.getByRole('tab', { name: /cache-protected\.txt/ })).toHaveCount(2);
  for (const group of await groups.all()) await expect(group.getByRole('tab', { name: /cache-protected\.txt/ })).toHaveClass(/dirty/);
  expect(await readSavedSettings(page)).toEqual(savedSettings); result.settingsRestored = true;
  for (const [index, target] of identities.entries()) {
    await open(target); await expect(pane(target).getByTestId('composer-input')).toHaveValue(`保留草稿 ${index}`);
  }
  result.draftsRestored = true;
  for (const [index, position] of [[0, [20, 5]], [1, [120, 6]]]) {
    await command(index === 0 ? 'workbench.action.focusFirstEditorGroup' : 'workbench.action.focusSecondEditorGroup');
    // 原内部命令的列从 0 开始，不是扩展 API 的 ViewColumn 枚举。
    await command('_workbench.open', fileUri, [index, { pinned: true }]);
    await expect(groups.nth(index).getByRole('tab', { name: /cache-protected\.txt/ })).toHaveClass(/dirty/);
    await expect(page.locator('#status\\.editor\\.selection')).toContainText(new RegExp(`\\b${position[0]}\\b.*\\b${position[1]}\\b`));
    const restoredView = await editorViewMetrics(index);
    result.restoredEditorViews = result.restoredEditorViews ?? [];
    result.restoredEditorViews.push({ group: index, view: restoredView });
    expect(restoredView.firstVisibleLine).toBe(splitScroll[index]);
  }
  expect((await recoveryRecords()).some(record => record.key.includes('/Backups/') && record.text.endsWith(dirtyBody))).toBe(true);
  result.dirtyBackupRestored = true; result.splitViewsRestored = true;
  expect((await recoveryRecords()).filter(record => record.key.includes('/History/'))).toEqual(protectedHistory);
  result.localHistoryPreserved = true;
  await page.evaluate(() => globalThis.backyardWorkbenchLifecycle.prepareToClose());
  const rebuilt = await readThreadViews(page);
  expect(rebuilt[threadHistoryCacheKey(a)].timeline.turnsById).toEqual(before[threadHistoryCacheKey(a)].timeline.turnsById);
  result.historyRebuilt = true;
  await checkpoint('corrupt-one-product-backup-after-document-unload');
  const storageUrl = new URL('/__working_copy_backup_storage__', host.baseUrl).href;
  await page.route(storageUrl, route => route.fulfill({ contentType: 'text/html', body: '<title>工作副本备份故障注入</title>' }));
  await page.goto(storageUrl, { waitUntil: 'domcontentloaded' });
  const backup = (await recoveryRecords()).filter(record => record.key.includes('/Backups/')
    && record.text.includes(fileUri) && record.text.endsWith(dirtyBody));
  expect(backup).toHaveLength(1);
  const original = backup[0], broken = original.text.replace(/ \{[^\n]*\}\n/, ' {"typeId":\n');
  expect(broken).not.toBe(original.text);
  const writeRecoveryRecord = async (record, text) => page.evaluate(async ({ key, text }) => {
    const request = indexedDB.open('vscode-web-db');
    const db = await new Promise((resolve, reject) => {
      request.onsuccess = () => resolve(request.result); request.onerror = () => reject(request.error);
    });
    try {
      await new Promise((resolve, reject) => {
        const transaction = db.transaction('vscode-userdata-store', 'readwrite');
        transaction.oncomplete = resolve; transaction.onabort = () => reject(transaction.error);
        transaction.objectStore('vscode-userdata-store').put(new TextEncoder().encode(text), key);
      });
    } finally { db.close(); }
  }, { key: record.key, text });
  await writeRecoveryRecord(original, broken);
  result.backupCorruption = { key: original.key, original: original.text, broken };
  await checkpoint('corrupt-backup-recovery-rejects-with-original-preserved');
  await page.goto(host.baseUrl, { waitUntil: 'domcontentloaded' }); await ready();
  await expect(page.locator('.notifications-toasts')).toContainText('Backup: Invalid metadata in');
  expect((await recoveryRecords()).find(record => record.key === original.key)?.text).toBe(broken);
  expect((await recoveryRecords()).filter(record => record.key.includes('/History/'))).toEqual(protectedHistory);
  expect(await readSavedSettings(page)).toEqual(savedSettings);
  expect(Object.fromEntries(Object.entries(await readThreadViews(page)).filter(([key]) => key.startsWith('draft:')))).toEqual(drafts);
  result.backupCorruption.rejectedAndPreserved = true;
  // 仅修复已声明的故障原件；重新进入产品后由原恢复服务读取，不预先填模型。
  await page.goto(storageUrl, { waitUntil: 'domcontentloaded' });
  await writeRecoveryRecord(original, original.text);
  await checkpoint('repaired-backup-restores-original-dirty-model');
  await page.goto(host.baseUrl, { waitUntil: 'domcontentloaded' }); await ready();
  // 导航先可用，编辑器恢复仍异步进行；等真实working copy恢复后再发起后续操作。
  await expect(groups.getByRole('tab', { name: /cache-protected\.txt/ })).toHaveCount(2);
  for (const group of await groups.all()) await expect(group.getByRole('tab', { name: /cache-protected\.txt/ })).toHaveClass(/dirty/);
  await command('workbench.action.focusFirstEditorGroup');
  await command('_workbench.open', fileUri, [0, { pinned: true }]);
  await goTo(0, 1, 1);
  await expect(editor(groups.first()).locator('.view-lines')).toContainText('尚未保存的正文');
  result.backupCorruption.recoveredAfterRepair = true;
  for (const [index, target] of identities.entries()) {
    await open(target); await expect(pane(target).getByTestId('composer-input')).toHaveValue(`保留草稿 ${index}`);
  }
  await checkpoint('unknown-history-version-retains-original-and-rejects-command');
  await page.evaluate(() => globalThis.backyardWorkbenchLifecycle.prepareToClose());
  await page.goto(storageUrl, { waitUntil: 'domcontentloaded' });
  const history = historyListing(await recoveryRecords());
  expect(history.data.version).toBe(1);
  const incompatible = JSON.stringify({ ...history.data, version: 2 });
  await writeRecoveryRecord(history, incompatible);
  await page.goto(host.baseUrl, { waitUntil: 'domcontentloaded' }); await ready();
  const commandFailure = await page.evaluate(async () => {
    try {
      await globalThis.workbench.commands.executeCommand('workbench.action.localHistory.restoreViaPicker');
      return null;
    } catch (error) { return { message: error.message, cause: String(error.cause) }; }
  });
  expect(commandFailure.message).toContain('Local History: Invalid entries in');
  expect(commandFailure.cause).toContain('Invalid local history format, version or resource');
  await expect(quick).toBeHidden();
  await command('_workbench.open', fileUri, [0, { pinned: true }]);
  await command('workbench.action.localHistory.create');
  await expect(quick).toBeVisible();
  await quick.locator('input').first().fill('不得覆盖损坏的历史'); await page.keyboard.press('Enter');
  await expect(dialog).toBeVisible();
  await expect(dialog).toContainText('Local History: Invalid entries in');
  await dialog.getByRole('button', { name: '确定', exact: true }).click();
  await expect(dialog).toBeHidden();
  const historyAfterFailure = (await recoveryRecords()).filter(record => record.key.includes('/History/'));
  expect(historyAfterFailure).toEqual(protectedHistory.map(record => record.key === history.key
    ? { key: record.key, text: incompatible } : record));
  expect(await readSavedSettings(page)).toEqual(savedSettings);
  result.historyCorruption = { key: history.key, commandFailure, rejectedAndPreserved: true };
  // 只修复本次故障原件，产品下次读取继续使用原历史服务和Timeline。
  await page.goto(storageUrl, { waitUntil: 'domcontentloaded' });
  await writeRecoveryRecord(history, history.text);
  await page.goto(host.baseUrl, { waitUntil: 'domcontentloaded' }); await ready();
  await expect(groups.getByRole('tab', { name: /cache-protected\.txt/ })).toHaveCount(2);
  for (const group of await groups.all()) await expect(group.getByRole('tab', { name: /cache-protected\.txt/ })).toHaveClass(/dirty/);
  await command('_workbench.open', fileUri, [0, { pinned: true }]);
  await command('timeline.focus');
  await expect(page.locator('.timeline-tree-view')).toContainText('清理后仍保留的文件历史');
  expect((await recoveryRecords()).filter(record => record.key.includes('/History/'))).toEqual(protectedHistory);
  for (const [index, target] of identities.entries()) {
    await open(target); await expect(pane(target).getByTestId('composer-input')).toHaveValue(`保留草稿 ${index}`);
  }
  expect(await readSavedSettings(page)).toEqual(savedSettings);
  result.historyCorruption.recoveredAfterRepair = true;
  await page.unroute(storageUrl);
  expect(result.forbiddenWrites).toEqual([]); expect(result.pageErrors).toEqual([]);
  await checkpoint('complete');
} catch (cause) { failure = cause; }
finally {
  if (failure) {
    result.error = String(failure.stack ?? failure);
    try { if (page) await page.screenshot({ path: output.replace(/\.json$/, '.failure.png'), fullPage: true }); }
    catch (cause) { result.screenshotError = String(cause); }
  }
  // 原生退出回执由 owner 清理写入，先结清后保存，不能漏掉最后一次实际退出。
  try { await run.close(); }
  catch (cause) {
    result.cleanupError = String(cause);
    failure = failure ? new AggregateError([failure, cause], '历史缓存验收及关闭均失败') : cause;
  }
  await writeFile(output, JSON.stringify(result, null, 2) + '\n');
}
if (failure) throw failure;
console.log(JSON.stringify({ phase: result.phase, output }));
return result;
}
