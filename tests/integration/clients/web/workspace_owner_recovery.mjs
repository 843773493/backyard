import { mkdir, readFile, unlink, writeFile } from 'node:fs/promises';
import { execFile } from 'node:child_process';
import { dirname, join } from 'node:path';
import { fileURLToPath } from 'node:url';
import { promisify } from 'node:util';
import { chromium } from 'playwright';
import { expect } from 'playwright/test';
import { TestRunContext } from '../../../harness/js/run-context.mjs';
import { fileSearchRequests, searchReceipt } from '../../../support/workbench/search-observation.mjs';
import { readSavedSettings, writeUserSettings } from '../../../support/workbench/settings.mjs';

const baseUrl = process.env.BACKYARD_BROWSER_BASE_URL;
const resultPath = process.env.BACKYARD_BROWSER_RESULT_PATH;
const screenshotPath = process.env.BACKYARD_BROWSER_SCREENSHOT_PATH;
const cdpPort = process.env.BACKYARD_BROWSER_CDP_PORT;
const localWorkspace = process.env.BACKYARD_BROWSER_LOCAL_WORKSPACE;
const peerWorkspace = process.env.BACKYARD_BROWSER_PEER_WORKSPACE;
const gitRemote = process.env.BACKYARD_BROWSER_GIT_REMOTE;
if (!baseUrl || !resultPath || !screenshotPath || !cdpPort || !localWorkspace || !peerWorkspace || !gitRemote) throw new Error('工作区归属恢复验收缺少运行参数');
const run = TestRunContext.fromTestFile('tests/integration/clients/web/test_workspace_owner_recovery.py');
const result = { classification: 'Integration', phase: 'prepare', pageErrors: [], scmErrors: [], switches: [], restored: [], searches: [], breadcrumbs: [],
  boundary: '正式 Workbench、两个真实 Gateway／Backend；仅复用现有 SSH 本机执行及 loopback 隧道装具' };
let page, worktreeWindow, failure;
const responseReads = [];
const observeScmErrors = page => page.on('console', message => {
  if (message.type() === 'error' && /SCM Provider .* already exists|\[vscode\.git\]/.test(message.text())) {
    result.scmErrors.push(message.text());
  }
});

async function api(path, init = {}) {
  return page.evaluate(async ({ path, init }) => {
    const credential = await (await fetch('/api/gateway/auth/local-credential')).json();
    const response = await fetch(path, { ...init, headers: { 'X-Local-Token': credential.data.token,
      'Content-Type': 'application/json', ...init.headers } });
    const body = await response.json();
    if (!response.ok || body.request_id !== response.headers.get('X-Request-ID')) throw new Error(JSON.stringify({ path, status: response.status, body }));
    return body;
  }, { path, init });
}
const command = async (id, ...args) => {
  let timeout;
  try {
    await Promise.race([
      page.evaluate(async ({ id, args }) => { await globalThis.workbench.commands.executeCommand(id, ...args); }, { id, args }),
      new Promise((_, reject) => { timeout = setTimeout(() => reject(new Error(`Workbench 命令未结算：${id}`)), 18_000); }),
    ]);
  } finally {
    clearTimeout(timeout);
  }
};
const open = uri => command('_workbench.open', uri, [undefined, { pinned: true }]);
const key = owner => JSON.stringify([owner.gatewayId, owner.workspaceId]);
const threadUri = owner => `backyard-thread://${owner.gatewayId}/${owner.workspaceId}/${owner.sessionId}/${owner.threadId}`;
const thread = owner => page.locator(`section.backyard-thread[data-session-id="${owner.sessionId}"][data-thread-id="${owner.threadId}"]`);
const editor = () => page.locator('.editor-instance .monaco-editor').filter({ visible: true }).last();
const pathLabels = () => page.locator('.monaco-breadcrumbs:visible .monaco-breadcrumb-item .label-name');

async function switchTo(owner) {
  const row = page.getByTestId(`workspace-node-${key(owner)}`);
  await command('backyard.workspace.activate', owner);
  await expect(row).toHaveAttribute('aria-current', 'location');
  expect((await api('/api/gateway/workspaces')).data.active_workspace).toEqual({ gateway_id: owner.gatewayId, workspace_id: owner.workspaceId });
  result.switches.push(owner.gatewayId);
}

async function searchOwner(owner) {
  const start = result.searches.length;
  const receiptStart = responseReads.length;
  await command('workbench.action.quickOpen', '%identityowner');
  const quick = page.locator('.quick-input-widget');
  await expect(quick).toContainText(`identityowner ${owner.label} 正文`);
  await expect(quick).not.toContainText(`identityowner ${owner.label === 'A' ? 'B' : 'A'} 正文`);
  await expect.poll(() => result.searches.slice(start).length).toBeGreaterThan(0);
  expect(result.searches.slice(start).every(request => request.gatewayId === owner.gatewayId && request.workspaceId === owner.workspaceId)).toBe(true);
  // 命中先于 SSE 结算显示；等原协议 end 再关闭 Picker，避免验收自己取消取证响应。
  await expect.poll(() => responseReads.length).toBeGreaterThan(receiptStart);
  await Promise.all(responseReads.slice(receiptStart));
  await page.keyboard.press('Escape');
}

try {
  const browser = await chromium.launch({ executablePath: process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH,
    headless: true, args: ['--no-sandbox', '--disable-dev-shm-usage', '--remote-debugging-address=127.0.0.1',
      '--remote-debugging-port=' + cdpPort] });
  run.addCleanup('Chromium', () => browser.close());
  const context = await browser.newContext();
  run.addCleanup('BrowserContext', () => context.close());
  page = await context.newPage();
  page.setDefaultTimeout(10_000);
  page.on('pageerror', error => result.pageErrors.push(String(error)));
  observeScmErrors(page);
  page.on('popup', observeScmErrors);
  page.on('request', request => {
    result.searches.push(...fileSearchRequests(request));
    const match = new URL(request.url()).pathname.match(/^\/api\/v1\/session-catalog\/breadcrumb\/([^/]+)$/);
    if (match) result.breadcrumbs.push({ sessionId: match[1], gatewayId: request.headers()['x-backyard-target-gateway-id'],
      workspaceId: request.headers()['x-backyard-workspace-id'], phase: result.phase });
  });
  page.on('response', response => {
    const request = response.request();
    if (new URL(request.url()).pathname === '/api/gateway/search') responseReads.push(searchReceipt(request));
  });
  await page.goto(baseUrl, { waitUntil: 'domcontentloaded' });
  await expect(page.getByTestId("workspace-navigation-root-drop-target")).toBeVisible({ timeout: 30_000 });
  const health = await api('/api/gateway/health'), listing = await api('/api/gateway/workspaces');
  const targets = [...listing.data.items].sort((a, b) => Number(b.gateway_id === health.data.gateway_id) - Number(a.gateway_id === health.data.gateway_id));
  expect(targets).toHaveLength(2);
  expect(targets[0].workspace_id).toBe(targets[1].workspace_id);
  expect(targets[0].gateway_id).not.toBe(targets[1].gateway_id);
  expect(targets[0].name).toBe(targets[1].name);
  result.phase = 'independent-files-and-scm-target';
  const firstDirectoryAt = performance.now();
  const files = page.locator('.browse-workspace-files');
  const filesHeader = page.locator('.pane-header').filter({ hasText: /^文件$/ });
  if (!await files.isVisible()) await filesHeader.click();
  await expect(files.getByText('only-owner-A.txt', { exact: true })).toBeVisible();
  result.firstDirectoryMs = Math.round(performance.now() - firstDirectoryAt);
  for (const [name, marker] of [['only-owner-A.txt', 'U'], ['identity-owner.txt', 'M']]) {
    await expect(files.locator('.files-tree-item').filter({ hasText: name }).locator('.files-tree-meta')).toHaveText(marker);
  }
  const firstScmAt = performance.now();
  await command('workbench.view.scm');
  const scm = page.locator('.scm-view');
  const rootChange = scm.getByRole('treeitem').filter({ hasText: 'only-owner-A.txt' });
  await expect(rootChange).toHaveAccessibleName(/^only-owner-A\.txt, (未跟踪的|Untracked)$/);
  await expect(rootChange.locator('.label-description').filter({ hasText: /\S/ })).toHaveCount(0);
  result.firstScmMs = Math.round(performance.now() - firstScmAt);
  result.phase = 'native-scm-count-badge';
  const badge = page.locator('.activitybar .action-item').filter({ has: page.locator('.codicon-source-control-view-icon') })
    .locator('.badge-content:visible');
  let count;
  await expect.poll(async () => count = await badge.textContent()).toMatch(/^[1-9]\d*$/);
  const setGitSetting = async (key, change) => {
    await command('workbench.action.openSettings2', { query: `@id:git.${key}` });
    const setting = page.locator(`.settings-editor [data-key="git.${key}"]`);
    await change(setting);
    await Promise.all([command('workbench.action.closeModalEditor'),
      page.getByRole('dialog').getByRole('button', { name: /^(保存|Save)(\(S\))?$/ }).click()]);
    await expect(page.locator('.monaco-modal-editor-block')).not.toBeVisible();
  };
  const expectGitSetting = async (key, check) => {
    await command('workbench.action.openSettings2', { query: `@id:git.${key}` });
    await check(page.locator(`.settings-editor [data-key="git.${key}"]`));
    await command('workbench.action.closeModalEditor');
    await expect(page.locator('.monaco-modal-editor-block')).not.toBeVisible();
  };
  await setGitSetting('countBadge', setting => setting.locator('select').selectOption({ label: 'off' }));
  await expect(badge).toHaveCount(0);
  await setGitSetting('countBadge', setting => setting.locator('select').selectOption({ label: 'all' }));
  await expect(badge).toHaveText(count);
  result.phase = 'native-scm-realtime-default';
  const realtimeStatus = async (owner, root, parentId) => {
    const query = parentId ? '?parent_repository_id=' + parentId : '';
    return (await api('/api/v1/workspace/git/status' + query, { headers: {
      'x-backyard-target-gateway-id': owner.gateway_id, 'x-backyard-workspace-id': owner.workspace_id,
    } })).data.repositories.find(repo => repo.watch_native_root === root);
  };
  await expect.poll(async () => (await realtimeStatus(targets[0], localWorkspace))?.watch_state).toBe('disabled');
  result.gitWarmStatus = await page.evaluate(async owner => {
    const credential = await (await fetch('/api/gateway/auth/local-credential')).json();
    const samples = [];
    for (let sample = 0; sample < 20; sample++) {
      const start = performance.now();
      const response = await fetch('/api/v1/workspace/git/status', { cache: 'no-store', headers: {
        'X-Local-Token': credential.data.token, 'x-backyard-workspace-id': owner.workspace_id,
        'x-backyard-target-gateway-id': owner.gateway_id,
      } });
      const text = await response.text();
      const ms = Math.round((performance.now() - start) * 100) / 100;
      const body = JSON.parse(text);
      if (!response.ok || body.request_id !== response.headers.get('X-Request-ID') || body.data.workspace_id !== owner.workspace_id
          || !body.data.repositories.some(repo => repo.changes.some(entry => entry.repository_path === 'only-owner-A.txt'))) {
        throw new Error('真实 Git 状态暖读缺少完整仓库、请求或工作区归属');
      }
      const timing = performance.getEntriesByName(response.url).findLast(entry => entry.startTime >= start);
      samples.push({ ms, requestId: body.request_id, bytes: new TextEncoder().encode(text).length,
        networkMs: timing ? Math.round(timing.duration * 100) / 100 : null });
    }
    return samples;
  }, targets[0]);
  const durations = result.gitWarmStatus.map(sample => sample.ms).sort((a, b) => a - b);
  result.gitWarmBudget = { p50: durations[9], p95: durations[18], max: durations[19] };
  const externalName = 'scm-external-refresh.txt';
  const externalFile = join(localWorkspace, externalName);
  const externalRow = scm.getByRole('treeitem').filter({ hasText: externalName });
  const externalStaged = scm.getByRole('treeitem', { name: /^scm-external-refresh\.txt, (已添加索引|Index Added)/ });
  const externalUntracked = scm.getByRole('treeitem', { name: /^scm-external-refresh\.txt, (未跟踪的|Untracked)/ });
  await writeFile(externalFile, 'external edit\n');
  expect((await realtimeStatus(targets[0], localWorkspace)).changes
    .some(change => change.repository_path === externalName)).toBe(false);
  await expect(externalRow).toHaveCount(0);
  await command('git.refresh');
  await expect(externalRow).toBeVisible();
  await expect(scm.locator('.resource.faded')).toHaveCount(0);
  await externalRow.hover();
  await externalRow.getByRole('button', { name: /^(暂存更改|Stage Changes?)$/ }).click();
  await expect(externalStaged).toBeVisible();
  await externalStaged.click({ button: 'right' });
  await page.getByRole('menuitem', { name: /^(取消暂存更改|撤消暂存更改|Unstage Changes?)$/ }).click({ delay: 160 });
  await expect(externalUntracked).toBeVisible();
  await unlink(externalFile);
  await command('git.refresh');
  await expect(externalRow).toHaveCount(0);
  result.phase = 'native-scm-realtime-menu';
  const previousScmSettings = JSON.parse((await readSavedSettings(page))['/User/settings.json'] ?? '{}');
  const localRepositoryRow = () => scm.getByRole('treeitem', { name: new RegExp('^' + localWorkspace.split(/[/\\]/).at(-1) + ' Git$') });
  result.gitRealtimeMenuContrast = [];
  for (const [theme, css] of [['Dark Modern', 'vs-dark'], ['Light Modern', 'vs']]) {
    await writeUserSettings({ page, command }, { ...previousScmSettings,
      'scm.alwaysShowRepositories': true, 'workbench.colorTheme': theme });
    await expect(page.locator('.monaco-workbench')).toHaveClass(new RegExp('(?:^| )' + css + '(?: |$)'));
    await localRepositoryRow().locator('.label-name').click({ button: 'right' });
    await expect(page.getByRole('menuitem', { name: /^(Git 实时刷新|Git Live Refresh)…$/ })).toBeVisible();
    const receipt = await promisify(execFile)('bun', ['run', 'check:theme-contrast', '--', page.url(),
      '--cdp', 'http://127.0.0.1:' + cdpPort, '--selector', '.context-view .monaco-menu'], { timeout: 25_000 });
    result.gitRealtimeMenuContrast.push({ theme, ...receipt });
    await page.keyboard.press('Escape');
    await expect(page.getByRole('menuitem', { name: /^(Git 实时刷新|Git Live Refresh)…$/ })).toBeHidden();
  }
  const selectRealtime = async (menuPage, row, nativeRoot, option) => {
    await row.locator('.label-name').click({ button: 'right' });
    await menuPage.getByRole('menuitem', { name: /^(Git 实时刷新|Git Live Refresh)…$/ }).click({ delay: 160 });
    const picker = menuPage.locator('.quick-input-widget:visible');
    await expect(picker).toContainText(nativeRoot);
    const saved = menuPage.waitForResponse(reply => reply.request().method() === 'PUT'
      && new URL(reply.url()).pathname.endsWith('/config/sources/workspace_root_mutable_override'));
    await picker.getByRole('option', { name: option }).click();
    const response = await saved;
    expect(response.ok()).toBe(true);
    expect((await response.json()).data.edit.source_saved).toBe(true);
  };
  const expectRealtimeNotifications = async (menuPage, runCommand) => {
    await runCommand('notifications.showList');
    const notifications = menuPage.locator('.notifications-center .notification-list-item-message');
    await expect(notifications.filter({ hasText: /已保存 Git 实时刷新配置|Git live refresh configuration saved/ })).toBeVisible();
    await expect(notifications.filter({ hasText: /Git 实时刷新已就绪|Git live refresh ready for/ })).toBeVisible();
    await runCommand('notifications.hideList');
  };
  await selectRealtime(page, localRepositoryRow(), localWorkspace, /开启 Git 实时刷新|Enable Git Live Refresh/);
  await expect.poll(async () => (await realtimeStatus(targets[0], localWorkspace))?.watch_state).toBe('ready');
  await expectRealtimeNotifications(page, command);
  const sideContext = await browser.newContext();
  try {
    const side = await sideContext.newPage();
    await side.goto(baseUrl, { waitUntil: 'domcontentloaded' });
    await expect(side.getByTestId('workspace-navigation-root-drop-target')).toBeVisible({ timeout: 30_000 });
    await side.evaluate(() => globalThis.workbench.commands.executeCommand('workbench.view.scm'));
    await expect(side.locator('.scm-view').getByRole('treeitem').filter({ hasText: 'only-owner-A.txt' })).toBeVisible();
    await writeFile(externalFile, 'external while enabled\n');
    await expect(externalUntracked).toBeVisible();
    await expect(side.locator('.scm-view').getByRole('treeitem').filter({ hasText: externalName })).toBeVisible();
  } finally { await sideContext.close(); }
  await unlink(externalFile);
  await expect(externalRow).toHaveCount(0);
  const source = join(localWorkspace, '.bkyd/workspace.jsonc');
  const enabledSource = await readFile(source, 'utf8');
  expect(enabledSource).toMatch(/"realtime_worktrees"\s*:\s*\[\s*"\."\s*\]/);
  const edited = enabledSource.replace(/("realtime_worktrees"\s*:)\s*\[[^\]]*\]/, '$1 []');
  expect(edited).not.toBe(enabledSource);
  await writeFile(source, edited);
  await expect.poll(async () => (await realtimeStatus(targets[0], localWorkspace))?.watch_state).toBe('disabled');
  await writeFile(externalFile, 'external after disable\n');
  await expect(externalRow).toHaveCount(0);
  await unlink(externalFile);
  await writeUserSettings({ page, command }, previousScmSettings);
  result.autoRefresh = { externalChangeWaitedForManualRefresh: true, nativeActionsRefreshed: true,
    nativeMenuEnabled: true, twoContextsReceivedUpdate: true, manualConfigDisabled: true };
  result.phase = 'native-scm-realtime-parent';
  const parentNativeRoot = dirname(peerWorkspace);
  const parentStatus = (await api('/api/v1/workspace/git/status', { headers: {
    'x-backyard-target-gateway-id': targets[1].gateway_id, 'x-backyard-workspace-id': targets[1].workspace_id,
  } })).data.parent;
  const parentContext = await browser.newContext();
  try {
    const parentPage = await parentContext.newPage();
    const parentCommand = (id, ...args) => parentPage.evaluate(
      ([id, args]) => globalThis.workbench.commands.executeCommand(id, ...args), [id, args]);
    await parentPage.goto(baseUrl, { waitUntil: 'domcontentloaded' });
    await expect(parentPage.getByTestId('workspace-navigation-root-drop-target')).toBeVisible({ timeout: 30_000 });
    await parentCommand('workbench.view.scm');
    await Promise.all([parentCommand('backyard.workspaceFiles.selectWorkspace'),
      parentPage.locator('.backyard-search-dropdown').getByRole('option').filter({ hasText: targets[1].remote_gateways[0].name }).click()]);
    await parentPage.locator('.part.sidebar .welcome-view').getByRole('button', { name: '打开存储库' }).click();
    await parentPage.locator('.quick-input-widget:visible').getByRole('option').filter({ hasText: /peer/ }).click();
    await writeUserSettings({ page: parentPage, command: parentCommand }, { 'scm.alwaysShowRepositories': true });
    const parentRow = parentPage.locator('.scm-view').getByRole('treeitem', { name: /^peer Git$/ });
    await selectRealtime(parentPage, parentRow, parentNativeRoot, /开启 Git 实时刷新|Enable Git Live Refresh/);
    await expect.poll(async () => (await realtimeStatus(targets[1], parentNativeRoot, parentStatus.repository_id))?.watch_state).toBe('ready');
    await expectRealtimeNotifications(parentPage, parentCommand);
    expect((await realtimeStatus(targets[0], localWorkspace))?.watch_state).toBe('disabled');
    result.autoRefresh.parentRootVerified = true;
  } finally { await parentContext.close(); }
  result.phase = 'native-scm-presentation-settings';
  const scmCommitInput = scm.locator('.scm-editor').getByRole('textbox');
  const emptyIndexGroup = scm.getByRole('treeitem', { name: /^(暂存的更改|Staged Changes)(?:[, (]|$)/ });
  await expect(emptyIndexGroup).toHaveCount(0);
  await setGitSetting('alwaysShowStagedChangesResourceGroup', setting => setting.getByRole('checkbox').click());
  await expect(emptyIndexGroup).toBeVisible();
  await setGitSetting('alwaysShowStagedChangesResourceGroup', setting => setting.getByRole('checkbox').click());
  await expect(emptyIndexGroup).toHaveCount(0);
  await setGitSetting('showCommitInput', setting => setting.getByRole('checkbox').click());
  await expect(scmCommitInput).toHaveCount(0);
  await setGitSetting('showCommitInput', setting => setting.getByRole('checkbox').click());
  await expect(scmCommitInput).toBeVisible();
  result.phase = 'native-scm-input-diagnostics';
  await setGitSetting('inputValidation', setting => setting.getByRole('checkbox').click());
  const commitWidget = scm.locator('.scm-editor');
  const tooLong = 'first ' + 'word '.repeat(14) + 'tail';
  await scmCommitInput.focus();
  await page.keyboard.insertText(tooLong);
  const warning = commitWidget.locator('.squiggly-warning');
  await expect(warning.first()).toBeVisible();
  await page.keyboard.press('Control+.');
  await page.getByText(/^(硬换行|Hard wrap line)$/).click({ delay: 160 });
  await expect(warning).toHaveCount(0);
  await expect(commitWidget.locator('.view-lines')).toContainText('first');
  await expect(commitWidget.locator('.view-lines')).toContainText('tail');
  await scmCommitInput.focus();
  await page.keyboard.press('Control+z');
  await expect(warning.first()).toBeVisible();
  await page.keyboard.press('Control+a');
  await page.keyboard.press('Backspace');
  await setGitSetting('inputValidation', setting => setting.getByRole('checkbox').click());
  result.commitInputDiagnostics = { warned: true, appliedNativeQuickFix: true };
  result.phase = 'native-scm-open-file-or-change';
  const trackedRow = scm.getByRole('treeitem').filter({ hasText: 'scm-chunks.txt' });
  const useDiff = () => setGitSetting('openDiffOnClick', setting => setting.getByRole('checkbox').click());
  await useDiff();
  await trackedRow.click();
  await expect(editor().locator('.view-lines')).toContainText('hunk first new');
  await expect(page.locator('.monaco-diff-editor:visible')).toHaveCount(0);
  await trackedRow.click({ button: 'right' });
  // Code OSS 在右键菜单打开 100ms 后才接收 mouseup，防止右键释放误触。
  const firstDiffAt = performance.now();
  await page.getByRole('menuitem', { name: /^(打开更改|Open Changes?)$/ }).click({ delay: 160 });
  await expect(page.locator('.monaco-diff-editor:visible .editor.original .view-lines')).toContainText('hunk first old');
  await expect(page.locator('.monaco-diff-editor:visible .editor.modified .view-lines[role="presentation"]')).toContainText('hunk first new');
  result.firstDiffMs = Math.round(performance.now() - firstDiffAt);
  await trackedRow.click({ button: 'right' });
  await page.getByRole('menuitem', { name: /^(打开文件|Open File)$/ }).click({ delay: 160 });
  await expect(page.locator('.monaco-diff-editor:visible')).toHaveCount(0);
  await trackedRow.click({ button: 'right' });
  await page.getByRole('menuitem', { name: /^(在资源管理器视图中显示|Reveal in Explorer View)$/ }).click({ delay: 160 });
  const revealedFile = files.getByRole('button', { name: /scm-chunks\.txt/ });
  await expect(revealedFile).toBeFocused();
  await command('workbench.view.scm');
  result.phase = 'native-git-blame';
  const blame = page.waitForResponse(reply => reply.status() === 200 &&
    new URL(reply.url()).pathname.endsWith('/api/v1/workspace/git/history/blame') &&
    new URL(reply.url()).searchParams.get('path')?.endsWith('/scm-chunks.txt'));
  await command('git.blame.toggleEditorDecoration');
  await editor().getByRole('textbox').focus();
  await page.keyboard.press('Control+Home');
  await page.keyboard.press('ArrowDown');
  expect((await blame).request().headers()['x-backyard-target-gateway-id']).toBe(targets[0].gateway_id);
  await expect(editor().locator('.backyard-git-blame')).toContainText('fixture, Fixture');
  const blameStatus = page.locator('[id="git.blame"]');
  await expect(blameStatus).toContainText('Fixture');
  await page.keyboard.press('ArrowUp');
  await expect(blameStatus).toContainText(/Not Committed Yet|尚未提交|未提交/);
  await page.keyboard.press('ArrowDown');
  await blameStatus.click();
  await expect(page.locator('.multiDiffEditor:visible .view-lines').filter({ hasText: 'hunk first old' })).toBeVisible();
  await command('workbench.action.closeActiveEditor');
  await command('git.blame.toggleEditorDecoration');
  await command('git.blame.toggleStatusBarItem');
  await expect(blameStatus).toHaveCount(0);
  result.blame = { committedOwner: true, unstagedLine: true, openedCommit: true };
  result.phase = 'native-git-file-timeline';
  const timeline = page.locator('.timeline-tree-view');
  const timelineRead = page.waitForResponse(reply => reply.status() === 200 &&
    new URL(reply.url()).pathname.endsWith('/api/v1/workspace/git/history/timeline') &&
    new URL(reply.url()).searchParams.get('path')?.endsWith('/scm-chunks.txt'));
  await command('files.openTimeline');
  expect((await timelineRead).request().headers()['x-backyard-target-gateway-id']).toBe(targets[0].gateway_id);
  // 在紧凑侧栏里收起文件树，给原生时间线留出实际可点击的空间。
  await expect(filesHeader).toHaveAttribute('aria-expanded', 'true');
  await filesHeader.click();
  const fileCommit = timeline.getByRole('treeitem').filter({ hasText: 'fixture' });
  await expect(fileCommit).toBeVisible();
  await fileCommit.click();
  await expect(page.locator('.monaco-diff-editor:visible .editor.modified .view-lines[role="presentation"]')).toContainText('hunk first old');
  await command('workbench.action.closeActiveEditor');
  await command('timeline.showWorkspaceTimeline');
  const workspaceCommit = timeline.getByRole('treeitem').filter({ hasText: 'history parent' });
  await expect(workspaceCommit).toBeVisible();
  await filesHeader.click();
  result.timeline = { fileCommit: true, pinnedWorkspaceHistory: true };
  await command('workbench.view.scm');
  await trackedRow.click({ button: 'right' });
  await page.getByRole('menuitem', { name: /^(打开文件 \(HEAD\)|Open File \(HEAD\))$/ }).click({ delay: 160 });
  await expect(editor().locator('.view-lines')).toContainText('hunk first old');
  await expect(page.locator('.monaco-diff-editor:visible')).toHaveCount(0);
  await command('workbench.action.closeAllEditors');
  result.phase = 'native-git-gutter-peek';
  await trackedRow.click();
  const glyph = editor().locator('.margin-view-overlays .dirty-diff-glyph.primary').first();
  await expect(glyph).toBeVisible();
  // Code OSS 仅在折叠区之前的 6px gutter 接收点击。
  await glyph.click({ position: { x: 1, y: 5 } });
  const peek = page.locator('.dirty-diff .peekview-widget');
  // 原生 Quick Diff 是内联视图，被删除的行由 view zone 呈现。
  await expect(peek).toBeVisible();
  await expect(peek).toContainText('hunk first old');
  await expect(peek).toContainText('hunk first new');
  const peekAction = type => page.waitForResponse(reply => reply.request().method() === 'POST'
    && reply.url().endsWith('/api/v1/workspace/git/local-action') && reply.request().postDataJSON().action === type, { timeout: 12_000 });
  const [peekStage] = await Promise.all([peekAction('stage_selection'),
    peek.locator('.head .action-label.codicon-add').click()]);
  const peekIndex = (await peekStage.json()).data.selection.content.trimEnd().split('\n');
  expect(peekIndex[0]).toBe('hunk first new');
  expect(peekIndex.at(-1)).toBe('hunk last old');
  const editorSurface = page.locator('.editor-instance .monaco-editor:visible').first();
  const worktreeGlyphs = editorSurface.locator('.margin-view-overlays .dirty-diff-glyph.primary');
  await expect(worktreeGlyphs).toHaveCount(1);
  if (await peek.isVisible()) {
    await page.keyboard.press('Escape');
    await expect(peek).not.toBeVisible();
  }
  await worktreeGlyphs.first().click({ position: { x: 1, y: 5 } });
  await expect(peek).toContainText('hunk last new');
  const [peekRevert] = await Promise.all([peekAction('verify_revert_selection'),
    peek.locator('.head .action-label.codicon-discard').click()]);
  expect((await peekRevert.json()).data.outcome).toBe('succeeded');
  await expect(editorSurface.locator('.view-lines').first()).toContainText('hunk last old');
  await expect(peek).not.toBeVisible();
  await command('git.unstage');
  await editorSurface.getByRole('textbox').focus();
  await page.keyboard.press('Control+End');
  await page.keyboard.press('ArrowUp');
  await page.keyboard.press('Home');
  await page.keyboard.press('Shift+End');
  await page.keyboard.insertText('hunk last new');
  await command('workbench.action.files.save');
  await command('workbench.action.closeAllEditors');
  result.quickDiff = { nativeGutter: true, indexAndWorktree: true, stagedOneBlock: true, revertedOneBlock: true };
  await useDiff();
  result.resourceOpen = { settingOpensFile: true, explicitDiffAndFile: true, originalSide: true };
  result.phase = 'native-scm-group-multi-diff';
  const workingGroup = scm.getByRole('treeitem', { name: /^(更改|Changes)(?:[, (]|$)/ }).first();
  await workingGroup.hover();
  const viewChanges = workingGroup.getByRole('button', { name: /^(打开更改|Open Changes)$/ });
  await viewChanges.click();
  const groupDiff = page.locator('.multiDiffEditor:visible');
  // 原生多文件 Diff 虚拟化；从首屏第二项核对两侧，不要求后续文件预先渲染。
  await groupDiff.locator('.multiDiffEntry').first().waitFor({ state: 'visible', timeout: 30000 });
  const trackedDiff = groupDiff.locator('.multiDiffEntry').filter({ hasText: 'identity-owner.txt' });
  const fileStatus = name => page.locator('.multi-diff-file-list-item:visible').filter({ hasText: name })
    .locator('.multi-diff-file-list-item-status');
  await expect(trackedDiff.locator('.editor.original .view-lines')).toContainText('identityowner A Git 基线');
  await expect(trackedDiff.locator('.editor.modified .view-lines[role="presentation"]')).toContainText('identityowner A 正文');
  await expect(fileStatus('identity-owner.txt')).toHaveText('M');
  await expect(trackedDiff.locator('.file-path .label-name:visible')).toHaveText(['identity-owner.txt']);
  await trackedDiff.locator(':scope > .header').hover();
  await trackedDiff.locator('.codicon-add').click();
  const stagedGroup = scm.getByRole('treeitem', { name: /^(暂存的更改|Staged Changes)(?:[, (]|$)/ }).first();
  await stagedGroup.hover();
  await stagedGroup.getByRole('button', { name: /^(打开暂存更改|Open Staged Changes)$/ }).click();
  await expect(fileStatus('identity-owner.txt')).toHaveText('M');
  await expect(trackedDiff.locator('.file-path .label-name:visible')).toHaveText(['identity-owner.txt']);
  await trackedDiff.locator(':scope > .header').hover();
  await trackedDiff.locator('.codicon-remove').click();
  await expect(stagedGroup).toHaveCount(0);
  await command('workbench.action.closeActiveEditor');
  await workingGroup.click();
  await command('git.openAllChanges');
  await expect(page.locator('.tabs-container .tab').filter({ hasText: 'scm-chunks.txt' })).toBeAttached();
  await expect(page.locator('.tabs-container .tab').filter({ hasText: 'only-owner-A.txt' })).toBeAttached();
  expect(await workingGroup.evaluate(el => document.activeElement?.closest('.scm-view') === el.closest('.scm-view'))).toBe(true);
  await command('workbench.action.closeAllEditors');
  result.groupChanges = { nativeMultiDiff: true, backgroundFileTabs: true };
  result.phase = 'native-diff-stage-hunk';
  const chunk = scm.getByRole('treeitem').filter({ hasText: 'scm-chunks.txt' });
  await chunk.click();
  const diff = page.locator('.monaco-diff-editor');
  await expect(diff.locator('.editor.modified .view-lines[role="presentation"]')).toContainText('hunk first new');
  await diff.locator('.editor.modified .monaco-editor').getByRole('textbox').focus();
  await page.keyboard.press('Control+Home');
  const gutter = diff.locator('.gutterItem.showAlways');
  // 单行片段的高度只容纳溢出入口，仍从原生 gutter 菜单点击上游命令。
  await gutter.locator('.codicon-toolbar-more').click();
  const stageHunk = page.getByRole('menuitem', { name: /^(暂存块|Stage Block)$/ });
  await expect(stageHunk).toBeVisible();
  const [staged] = await Promise.all([
    page.waitForResponse(reply => reply.request().method() === 'POST' &&
      reply.url().endsWith('/api/v1/workspace/git/local-action') && reply.request().postDataJSON().action === 'stage_selection'),
    stageHunk.click(),
  ]);
  expect(staged.status()).toBe(200);
  expect(staged.request().headers()['x-backyard-target-gateway-id']).toBe(targets[0].gateway_id);
  const indexLines = (await staged.json()).data.selection.content.trimEnd().split('\n');
  expect(indexLines[0]).toBe('hunk first new');
  expect(indexLines.at(-1)).toBe('hunk last old');
  await expect(diff.locator('.editor.original .view-lines')).toContainText(indexLines[0]);
  await expect(diff.locator('.editor.modified .view-lines[role="presentation"]')).toContainText('hunk last new');
  result.selection = { index: indexLines[0], worktree: 'hunk last new', remaining: indexLines.at(-1) };
  await command('workbench.action.closeActiveEditor');
  const stagedChunk = chunk.filter({ has: page.locator('.codicon-remove') });
  result.phase = 'native-diff-unstage-revert-selection';
  await stagedChunk.click();
  let right = diff.locator('.editor.modified');
  await expect(right.locator('.view-lines')).toContainText('hunk first new');
  await right.getByRole('textbox').focus();
  await page.keyboard.press('Control+Home');
  await page.keyboard.press('Shift+End');
  const action = (action) => page.waitForResponse(reply => reply.request().method() === 'POST' &&
    reply.url().endsWith('/api/v1/workspace/git/local-action') && reply.request().postDataJSON().action === action);
  const unstaged = action('unstage_selection');
  await page.keyboard.press('Control+k');
  await page.keyboard.press('Control+n');
  const unstageReply = await unstaged;
  expect(unstageReply.status()).toBe(200);
  expect((await unstageReply.json()).data.selection.content.split('\n')[0]).toBe('hunk first old');
  await command('workbench.action.closeActiveEditor');
  await expect(chunk).toHaveCount(1);
  await chunk.click();
  right = diff.locator('.editor.modified');
  await expect(right.locator('.view-lines')).toContainText('hunk last new');
  await right.getByRole('textbox').focus();
  await page.keyboard.press('Control+End');
  await page.keyboard.press('ArrowUp');
  await page.keyboard.press('Home');
  await page.keyboard.press('Shift+End');
  const verified = action('verify_revert_selection');
  await page.keyboard.press('Control+k');
  await page.keyboard.press('Control+r');
  expect((await verified).status()).toBe(200);
  await expect(right.locator('.view-lines')).toContainText('hunk last old');
  await expect(right.locator('.view-lines')).toContainText('hunk first new');
  await expect(page.locator('.tabs-container .tab.active')).not.toHaveClass(/\bdirty\b/);
  await command('workbench.action.closeActiveEditor');
  result.phase = 'native-scm-discard';
  const discardable = scm.getByRole('treeitem').filter({ hasText: 'scm-discard.txt' });
  const discardPrompt = page.getByRole('dialog');
  const discardRequests = [];
  page.on('request', request => {
    if (request.method() === 'POST' && request.url().endsWith('/api/v1/workspace/git/local-action')
      && request.postDataJSON().action === 'discard') discardRequests.push(request.postDataJSON());
  });
  async function discardPromptOpen() {
    await discardable.hover();
    await discardable.locator('.codicon-discard').click();
    await expect(discardPrompt).toContainText('scm-discard.txt');
  }
  await discardPromptOpen();
  await discardPrompt.getByRole('button', { name: /^(取消|Cancel)$/ }).click();
  await expect(discardable).toBeVisible();
  expect(discardRequests).toHaveLength(0);
  await discardPromptOpen();
  await discardPrompt.getByRole('button', { name: /^(删除文件|Delete File)$/ }).click();
  await expect(discardable).toHaveCount(0);
  expect(discardRequests).toHaveLength(1);
  expect(discardRequests[0].discard_untracked).toEqual({ paths: ['scm-discard.txt'] });
  result.discard = { cancelledWithoutWrite: true, confirmed: true };
  result.phase = 'native-scm-ignore-file';
  for (const name of ['scm-ignore-first.txt', 'scm-ignore-second.txt']) {
    const row = scm.getByRole('treeitem').filter({ hasText: name });
    await row.click({ button: 'right' });
    await page.getByRole('menuitem', { name: /^(添加到|Add to) \.gitignore$/ }).click({ delay: 160 });
    await expect(row).toHaveCount(0);
    await expect(editor().locator('.view-lines')).toContainText(name);
  }
  await command('workbench.action.closeActiveEditor');
  result.phase = 'native-scm-local-write';
  const branchStatus = page.locator('[id="status.scm.0"]');
  const syncStatus = page.locator('[id="status.scm.1"]');
  await expect(branchStatus).toContainText('main');
  await expect(branchStatus.getByRole('button')).toHaveAccessibleName(/^workspace \(Git\) - main/);
  await expect(syncStatus.locator('.codicon-cloud-upload')).toBeVisible();
  const changeToStage = scm.getByRole('treeitem').filter({ hasText: 'scm-write.txt' });
  const stageOrUnstage = async (operation, label) => {
    const pending = action(operation);
    await changeToStage.click({ button: 'right' });
    await page.getByRole('menuitem', { name: label }).click({ delay: 160 });
    expect((await pending).status()).toBe(200);
  };
  const stageFile = () => stageOrUnstage('stage', /^(暂存更改|Stage Changes)$/);
  await changeToStage.click({ button: 'right' });
  await page.getByRole('menuitem', { name: /^(打开文件|Open File)$/ }).click({ delay: 160 });
  await expect(editor().locator('.view-lines')).toContainText('只提交显式暂存的文件');
  const editorActions = page.locator('.editor-group-container.active .title .editor-actions .codicon-toolbar-more:visible');
  const applyEditorAction = async (operation, name) => {
    const pending = action(operation);
    await editorActions.click();
    await page.getByRole('menuitem', { name }).click({ delay: 160 });
    const reply = await pending;
    expect(reply.status()).toBe(200);
    expect(reply.request().postDataJSON().repository_paths).toEqual(['scm-write.txt']);
    expect(reply.request().headers()['x-backyard-target-gateway-id']).toBe(targets[0].gateway_id);
  };
  await applyEditorAction('stage', /^(暂存更改|Stage Changes)$/);
  await expect(changeToStage.locator('.codicon-remove')).toHaveCount(1);
  await applyEditorAction('unstage', /^(取消暂存更改|撤消暂存更改|Unstage Changes)$/);
  await expect(changeToStage.locator('.codicon-add')).toHaveCount(1);
  await command('workbench.action.closeActiveEditor');
  await stageFile();
  await expect(changeToStage.locator('.codicon-remove')).toHaveCount(1);
  const scmInput = scm.locator('.scm-editor').getByRole('textbox');
  await scmInput.focus();
  await page.keyboard.insertText('Workbench 本地提交');
  const commitButton = scm.locator('.button-container').getByRole('button').filter({ hasText: /^提交$|^Commit$/ });
  await expect(commitButton).toHaveText(/^提交$|^Commit$/);
  await scm.locator('.button-container .monaco-dropdown-button').click();
  const postCommitMenu = page.locator('.context-view .monaco-menu:visible').last();
  const pushItem = postCommitMenu.getByRole('menuitem', { name: /提交和推送|Commit & Push/ });
  await expect(pushItem).toBeVisible();
  await pushItem.click({ delay: 160 });
  const publishing = page.getByRole('dialog').filter({ hasText: /main/ });
  await expect(publishing).toBeVisible();
  const [pushedCommit] = await Promise.all([
    page.waitForResponse(reply => reply.request().method() === 'GET'
      && /\/api\/v1\/workspace\/git\/network-action\/[a-f0-9]{32}$/.test(new URL(reply.url()).pathname), { timeout: 25_000 }),
    publishing.getByRole('button', { name: /^(确定|好|OK)$/ }).click(),
  ]);
  const followUp = (await pushedCommit.json()).data;
  expect(followUp.workspace_id).toBe(targets[0].workspace_id);
  expect(followUp.outcome).toBe('succeeded');
  result.commitAndPush = { action: followUp.action, completed: followUp.completed };
  await expect(syncStatus.locator('.codicon-sync')).toBeVisible();
  await expect(changeToStage).toHaveCount(0);
  await expect(scm.getByRole('treeitem').filter({ hasText: 'identity-owner.txt' })).toBeVisible();
  const gitQuick = page.locator('.quick-input-widget');
  const settings = JSON.parse((await readSavedSettings(page))['/User/settings.json'] ?? '{}');
  await writeUserSettings({ page, command }, { ...settings, 'git.branchRandomName.enable': true,
    'git.branchRandomName.dictionary': ['numbers'], 'git.branchPrefix': 'feature-', 'git.pullBeforeCheckout': true });
  await expectGitSetting('branchPrefix', setting => expect(setting.getByRole('textbox')).toHaveValue('feature-'));
  await Promise.all([command('git.branch'), (async () => {
    const input = gitQuick.getByPlaceholder(/^(分支名称|Branch name)$/);
    await expect(input).toHaveValue(/^feature-\d{3}$/);
    await input.hover();
    await gitQuick.getByRole('button', { name: /^(重新生成分支名称|Regenerate Branch Name)$/ }).click();
    await expect(input).toHaveValue(/^feature-\d{3}$/);
    await input.fill('feature-ui');
    await input.press('Enter');
  })()]);
  result.phase = 'native-scm-rename-branch';
  const renameBranch = command('git.renameBranch');
  const renameInput = gitQuick.getByPlaceholder(/^(分支名称|Branch name)$/);
  await expect(renameInput).toBeFocused();
  await expect(renameInput).toHaveValue('feature-ui');
  await renameInput.press('Control+a');
  await page.keyboard.insertText('renamed-feature-ui');
  await expect(renameInput).toHaveValue('renamed-feature-ui');
  const renameReply = action('rename_branch');
  await renameInput.press('Enter');
  const renamed = await renameReply;
  await renameBranch;
  await expect(scm.locator('.scm-editor')).toContainText('renamed-feature-ui');
  expect((await renamed.json()).data.outcome).toBe('succeeded');
  expect(renamed.request().headers()['x-backyard-target-gateway-id']).toBe(targets[0].gateway_id);
  const refItem = name => gitQuick.getByRole('option', { name: new RegExp(`(?:^|\\s)${name}(?:[\\s,]|$)`) });
  const quickEntry = refItem('main');
  await expect(branchStatus).toContainText('renamed-feature-ui');
  await branchStatus.locator('a').click();
  const checkoutReply = action('checkout');
  await quickEntry.click();
  const checkout = await checkoutReply;
  expect(checkout.request().postDataJSON()).toMatchObject({ pull_before_checkout: true });
  expect((await checkout.json()).data.outcome).toBe('succeeded');
  await expect(gitQuick).not.toBeVisible();
  await expect(branchStatus).toContainText('main');
  result.nativeStatus = { checkoutFromStatusBar: true, publishBecameSync: true, pullBeforeCheckout: true, randomBranchName: true };
  result.phase = 'native-scm-branch-protection';
  await writeUserSettings({ page, command }, { ...settings, 'git.branchProtection': ['ma?n'],
    'git.branchProtectionPrompt': 'alwaysPrompt' });
  const protectedChange = scm.getByRole('treeitem').filter({ hasText: 'scm-protected.txt' });
  await protectedChange.hover();
  await protectedChange.locator('.codicon-add').click();
  await expect(protectedChange.locator('.codicon-remove')).toHaveCount(1);
  await expect(scm.locator('.button-container .codicon-lock')).toBeVisible();
  const protectedMessage = 'Workbench 保护分支转移提交';
  await scmInput.focus();
  await page.keyboard.insertText(protectedMessage);
  const protectedPrompt = page.getByRole('dialog').filter({ hasText: /受保护分支|protected branch/ });
  await page.keyboard.press('Control+Enter');
  await expect(protectedPrompt).toBeVisible();
  await protectedPrompt.getByRole('button', { name: /^(取消|Cancel)$/ }).click();
  await expect(scm.locator('.scm-editor')).toContainText(protectedMessage);
  await expect(protectedChange.locator('.codicon-remove')).toHaveCount(1);
  await expect(branchStatus).toContainText('main');
  await scmInput.focus();
  await page.keyboard.press('Control+Enter');
  await protectedPrompt.getByRole('button', { name: /^(提交到新分支|Commit to a New Branch)$/ }).click();
  const protectedBranch = gitQuick.getByPlaceholder(/^(分支名称|Branch name)$/);
  await protectedBranch.fill('protected-commit');
  const protectedReceipt = action('commit');
  await protectedBranch.press('Enter');
  const protectedCommit = await protectedReceipt;
  expect(protectedCommit.request().postDataJSON().expected_branch).toBe('protected-commit');
  expect((await protectedCommit.json()).data.outcome).toBe('succeeded');
  await expect(branchStatus).toContainText('protected-commit');
  await expect(protectedChange).toHaveCount(0);
  await writeUserSettings({ page, command }, settings);
  await branchStatus.locator('a').click();
  await quickEntry.click();
  await expect(branchStatus).toContainText('main');
  result.protectedCommit = { keptDraftOnCancel: true, committedOnNewBranch: true };
  result.phase = 'native-scm-delete-unmerged-branch';
  const deleteUnmerged = async confirm => {
    const deletion = command('git.deleteBranch');
    const pending = action('delete_branch');
    await gitQuick.getByRole('option', { name: /unmerged-fixture/ }).click();
    const reply = await pending;
    expect((await reply.json()).data.outcome).toBe('confirmation_required');
    expect(reply.request().postDataJSON().ref.id).toBe('refs/heads/unmerged-fixture');
    const prompt = page.getByRole('dialog');
    await expect(prompt).toContainText('unmerged-fixture');
    if (!confirm) {
      await prompt.getByRole('button', { name: /^(取消|Cancel)$/ }).click();
      await deletion;
      return;
    }
    const forced = action('force_delete_branch');
    await prompt.getByRole('button', { name: /^(删除分支|Delete Branch)$/ }).click();
    const result = await forced;
    expect(result.request().postDataJSON().ref).toEqual(reply.request().postDataJSON().ref);
    expect((await result.json()).data.outcome).toBe('succeeded');
    await deletion;
  };
  await deleteUnmerged(false);
  await deleteUnmerged(true);
  result.phase = 'native-scm-create-from-and-checkout-detached';
  await Promise.all([command('git.branchFrom'), (async () => {
    await refItem('renamed-feature-ui').click();
    const input = gitQuick.getByPlaceholder(/^(分支名称|Branch name)$/);
    await expect(input).toBeFocused();
    await input.fill('from-picked-ref');
    await input.press('Enter');
  })()]);
  await expect(scm.locator('.scm-editor')).toContainText('from-picked-ref');
  const detachedAction = action('checkout');
  await Promise.all([command('git.checkoutDetached'), quickEntry.click()]);
  const detachedReply = await detachedAction;
  expect((await detachedReply.json()).data.outcome).toBe('succeeded');
  expect(detachedReply.request().postDataJSON()).toMatchObject({ detached: true, ref: { id: 'refs/heads/main' } });
  const homeBranch = action('checkout');
  await Promise.all([command('git.checkout'), quickEntry.click()]);
  expect((await (await homeBranch).json()).data.outcome).toBe('succeeded');
  result.phase = 'native-scm-local-tags';
  const createTag = action('create_tag');
  await Promise.all([command('git.createTag'), (async () => {
    const tagName = gitQuick.getByPlaceholder(/^(标记名称|Tag name)$/);
    await expect(tagName).toBeFocused();
    await tagName.fill('acceptance-v1');
    await tagName.press('Enter');
    const annotation = gitQuick.getByPlaceholder(/^(消息|Message)$/);
    await expect(annotation).toBeFocused();
    await annotation.fill('Native tag annotation');
    await annotation.press('Enter');
  })()]);
  const createdTag = await createTag;
  expect((await createdTag.json()).data.outcome).toBe('succeeded');
  const tags = await api('/api/v1/workspace/git/history/refs?repository_id='
    + createdTag.request().postDataJSON().repository_id, { headers: {
      'X-Backyard-Target-Gateway-ID': targets[0].gateway_id, 'X-Backyard-Workspace-ID': targets[0].workspace_id,
    } });
  const tag = tags.data.refs.find(ref => ref.id === 'refs/tags/acceptance-v1');
  expect(tag.tag_object).not.toBe(tag.revision);
  const deleteTag = action('delete_tag');
  await Promise.all([command('git.deleteTag'), refItem('acceptance-v1').click()]);
  const tagReply = await deleteTag;
  expect(tagReply.request().postDataJSON().ref).toEqual({ id: tag.id, revision: tag.tag_object });
  expect((await tagReply.json()).data.outcome).toBe('succeeded');
  result.phase = 'native-scm-stash-view-and-apply';
  const stashPick = gitQuick.getByRole('option', { name: /acceptance-stash/ });
  const repositorySettings = JSON.parse((await readSavedSettings(page))['/User/settings.json'] ?? '{}');
  await writeUserSettings({ page, command }, { ...repositorySettings,
    'scm.repositories.selectionMode': 'single', 'scm.repositories.explorer': true });
  await command('workbench.scm.repositories.open');
  const repositoriesPane = page.locator('.pane').filter({ has: page.locator('.pane-header .title').filter({
    hasText: /^(存储库|Repositories)$/ }) });
  const repoToggle = repositoriesPane.locator('.monaco-list-row .monaco-tl-twistie').first();
  if (await repoToggle.evaluate(el => el.classList.contains('collapsed'))) await repoToggle.click();
  const artifactGroup = (name) => repositoriesPane.locator('.monaco-list-row').filter({
    has: page.locator('.scm-artifact-group').filter({ hasText: name }) });
  const expandArtifactGroup = async name => {
    const twistie = artifactGroup(name).locator('.monaco-tl-twistie');
    if (await twistie.evaluate(el => el.classList.contains('collapsed'))) await twistie.click();
  };
  await expandArtifactGroup(/^(分支|Branches)$/);
  await expect(repositoriesPane.locator('.scm-artifact').getByText('main', { exact: true })).toBeVisible();
  await artifactGroup(/^(分支|Branches)$/).locator('.monaco-tl-twistie').click();
  await expandArtifactGroup(/^(储藏|Stashes)$/);
  const stagedFile = scm.getByRole('treeitem').filter({ hasText: 'identity-owner.txt' });
  await Promise.all([command('git.stash'), (async () => {
    const message = gitQuick.getByPlaceholder(/^(储藏消息|储藏条目消息|Stash message)$/);
    await expect(message).toBeFocused();
    await message.fill('acceptance-stash');
    await message.press('Enter');
  })()]);
  await expect(stagedFile).toHaveCount(0);
  await expect(scm.getByRole('treeitem').filter({ hasText: 'only-owner-A.txt' })).toBeVisible();
  const stashRow = repositoriesPane.locator('.scm-artifact').filter({ hasText: 'acceptance-stash' });
  await stashRow.click({ button: 'right' });
  await page.getByRole('menuitem', { name: /^(查看储藏|查看储藏条目|View Stash)$/ }).click({ delay: 160 });
  await expect(page.locator('.tabs-container .tab.active')).toContainText('acceptance-stash');
  await expect(page.locator('.multiDiffEditor')).toContainText('identity-owner.txt');
  const stashApply = action('stash');
  await command('git.stashApplyEditor');
  expect((await stashApply).request().postDataJSON().stash).toMatchObject({ mode: 'apply', index: 0 });
  await expect(stagedFile).toBeVisible();
  const stashDrop = command('git.stashDrop');
  await stashPick.click();
  const dropPrompt = page.getByRole('dialog');
  await expect(dropPrompt).toContainText('acceptance-stash');
  await dropPrompt.getByRole('button', { name: /^(是|Yes)$/ }).click();
  await stashDrop;
  await expect(stashRow).toHaveCount(0);
  result.repositoryArtifacts = { branches: true, stashView: true, stashUpdatedAfterDrop: true };
  await writeUserSettings({ page, command }, repositorySettings);
  await repositoriesPane.locator('.pane-header').click();
  result.branchDeletion = { cancelledWithoutForce: true, confirmed: true };
  result.phase = 'native-scm-network';
  const runNetwork = async (id, trigger) => {
    const response = page.waitForResponse(reply => reply.request().method() === 'GET' &&
      /\/api\/v1\/workspace\/git\/network-action\/[a-f0-9]{32}$/.test(new URL(reply.url()).pathname), { timeout: 12_000 });
    const [reply] = await Promise.all([response, command(id), trigger?.()]);
    const body = await reply.json();
    expect(reply.status()).toBe(200);
    expect(body.data.workspace_id).toBe(targets[0].workspace_id);
    expect(body.data.outcome).toBe('succeeded');
    return { action: body.data.action, completed: body.data.completed };
  };
  await writeUserSettings({ page, command }, { ...repositorySettings, 'git.fetchOnPull': true, 'git.pullTags': false,
    'git.autoStash': true, 'git.showPushSuccessNotification': true });
  const pullRequest = page.waitForRequest(request => request.method() === 'POST' &&
    new URL(request.url()).pathname.endsWith('/git/network-action') && request.postDataJSON().action === 'sync');
  const [synchronized, requestedPull] = await Promise.all([runNetwork('git.sync', async () => {
    await page.getByRole('dialog').getByRole('button', { name: /^(确定|好|OK)$/ }).click();
  }), pullRequest]);
  expect(requestedPull.postDataJSON()).toMatchObject({ fetch_before_pull: true, pull_tags: false, auto_stash: true });
  expect(synchronized.completed.slice(0, 2)).toEqual(['fetch', 'pull']);
  const pushed = await runNetwork('git.pushTo', () => refItem('origin').click());
  await expect(page.getByText(/^(已成功推送。|Successfully pushed\.)$/)).toBeVisible();
  await writeUserSettings({ page, command }, repositorySettings);
  result.network = [
    synchronized,
    pushed,
    await runNetwork('git.pullFrom', () => refItem('origin/main').click()),
    await runNetwork('git.pushTags'),
    await runNetwork('git.addRemote', async () => {
      const url = gitQuick.getByRole('textbox');
      await expect(url).toBeFocused();
      await url.fill(gitRemote);
      await url.press('Enter');
      const name = gitQuick.getByPlaceholder(/^(远程存储库名称|Remote name)$/);
      await expect(name).toBeFocused();
      await name.fill('acceptance-remote');
      await name.press('Enter');
    }),
    await runNetwork('git.removeRemote', () => refItem('acceptance-remote').click()),
    await runNetwork('git.deleteRemoteBranch', () => refItem('origin/palette-delete').click()),
    await runNetwork('git.deleteRemoteTag', () => refItem('remote-delete-fixture').click()),
  ];
  result.phase = 'native-scm-pull-tag-conflict';
  const fixtureGit = (root, ...args) => promisify(execFile)('git', ['-C', root, ...args], { timeout: 10_000 });
  const bareRemote = fileURLToPath(gitRemote);
  const conflictingTag = 'acceptance-tag-conflict';
  await fixtureGit(localWorkspace, 'tag', conflictingTag, 'HEAD^');
  const previousTag = (await fixtureGit(localWorkspace, 'rev-parse', conflictingTag)).stdout.trim();
  await fixtureGit(bareRemote, 'tag', conflictingTag, 'refs/heads/main');
  await writeUserSettings({ page, command }, { ...repositorySettings, 'git.pullTags': true });
  await expectGitSetting('pullTags', setting => expect(setting.getByRole('checkbox')).toBeChecked());
  const tagPrompt = page.getByRole('dialog').filter({ hasText: conflictingTag });
  const cancelledTag = command('git.pull');
  await tagPrompt.getByRole('button', { name: /^(取消|Cancel)$/ }).click();
  await cancelledTag;
  expect((await fixtureGit(localWorkspace, 'rev-parse', conflictingTag)).stdout.trim()).toBe(previousTag);
  const replacedTag = command('git.pull');
  const replacement = page.waitForResponse(reply => reply.request().method() === 'POST' &&
    reply.url().endsWith('/git/network-action') && reply.request().postDataJSON().confirmed_conflicting_tags?.length === 1);
  await tagPrompt.getByRole('button', { name: /^(替换本地标记|Replace Local Tag\(s\))$/ }).click();
  const confirmedTag = (await replacement).request().postDataJSON().confirmed_conflicting_tags[0];
  expect(confirmedTag).toEqual({ id: 'refs/tags/' + conflictingTag, revision: previousTag });
  await replacedTag;
  expect((await fixtureGit(localWorkspace, 'rev-parse', conflictingTag)).stdout)
    .toBe((await fixtureGit(bareRemote, 'rev-parse', conflictingTag)).stdout);
  await writeUserSettings({ page, command }, repositorySettings);
  result.pullTagConflict = { cancelRetainsTag: true, replaceMatchesRemote: true };
  result.phase = 'native-scm-history';
  const graph = page.locator('.scm-history-view');
  const graphHeader = page.locator('.pane').filter({ has: graph }).locator('.pane-header .title');
  if (!await graph.isVisible()) await graphHeader.click();
  const initial = graph.getByRole('treeitem', { name: /^fixture,/ });
  await expect(graph.getByRole('treeitem').filter({ hasText: 'Workbench 本地提交' })).toBeVisible();
  await expect(initial).toBeVisible();
  await initial.hover();
  const commitChanges = page.waitForResponse(reply => reply.status() === 200 &&
    new URL(reply.url()).pathname.endsWith('/api/v1/workspace/git/history/changes'));
  await initial.getByRole('button', { name: /打开更改|Open Changes/ }).click();
  const history = (await (await commitChanges).json()).data;
  expect(history.base_commit).toMatch(/^[0-9a-f]+$/);
  const historyEditor = page.locator('.multiDiffEditor');
  await expect(historyEditor.locator('.view-lines[role="presentation"]:visible').filter({ hasText: 'identityowner A Git 基线' })).toBeVisible();
  await expect(historyEditor).not.toContainText('identityowner A 正文');
  await expect(historyEditor).not.toContainText('/history/modified');
  await command('workbench.action.closeActiveEditor');
  await initial.click({ button: 'right' });
  const compareWithRemote = page.getByRole('menuitem', { name: /^(与远程比较|Compare with Remote)$/i });
  const [comparison] = await Promise.all([page.waitForResponse(reply => reply.status() === 200 &&
    new URL(reply.url()).pathname.endsWith('/api/v1/workspace/git/history/changes')
    && new URL(reply.url()).searchParams.get('base_commit') !== history.base_commit),
  compareWithRemote.click({ delay: 160 })]);
  const compared = (await comparison.json()).data;
  expect(compared.commit).toBe(history.commit);
  expect(compared.changes.some(change => change.path.endsWith('/scm-write.txt') && change.kind === 'D')).toBe(true);
  await expect(historyEditor.locator('.view-lines[role="presentation"]:visible').filter({ hasText: '只提交显式暂存的文件' })).toBeVisible();
  await command('workbench.action.closeActiveEditor');
  await initial.click({ button: 'right' });
  const compareWithMergeBase = page.getByRole('menuitem', { name: /与合并基础比较|Compare with Merge Base/i });
  const [baseComparison] = await Promise.all([page.waitForResponse(reply => reply.status() === 200 &&
    new URL(reply.url()).pathname.endsWith('/api/v1/workspace/git/history/changes')
    && new URL(reply.url()).searchParams.get('base_commit') === history.base_commit),
  compareWithMergeBase.click({ delay: 160 })]);
  expect((await baseComparison.json()).data.commit).toBe(history.commit);
  await expect(historyEditor.locator('.view-lines[role="presentation"]:visible').filter({ hasText: 'identityowner A Git 基线' })).toBeVisible();
  await command('workbench.action.closeActiveEditor');
  result.phase = 'native-scm-graph-reference-actions';
  await initial.click({ button: 'right' });
  const branchFromHistory = action('create_branch');
  await page.getByRole('menuitem', { name: /^(创建分支|Create Branch)(?:\.\.\.|…)?$/ }).click({ delay: 160 });
  const graphBranch = gitQuick.getByPlaceholder(/^(分支名称|Branch name)$/);
  await expect(graphBranch).toBeFocused();
  await graphBranch.fill('graph-created-branch');
  await graphBranch.press('Enter');
  const createdFromHistory = await branchFromHistory;
  expect(createdFromHistory.request().postDataJSON().commit_id).toBe(history.commit);
  expect((await createdFromHistory.json()).data.outcome).toBe('succeeded');
  await expect(branchStatus).toContainText('graph-created-branch');
  await Promise.all([command('git.checkout'), quickEntry.click()]);
  await expect(branchStatus).toContainText('main');

  await initial.click({ button: 'right' });
  const deleteGraphBranch = action('delete_branch');
  await page.getByRole('menuitem', { name: /^(删除分支|Delete Branch)$/ }).hover();
  await page.getByRole('menuitem', { name: 'graph-created-branch', exact: true }).click({ delay: 160 });
  const deletedGraphBranch = await deleteGraphBranch;
  expect(deletedGraphBranch.request().postDataJSON().ref).toEqual({ id: 'refs/heads/graph-created-branch', revision: history.commit });
  expect((await deletedGraphBranch.json()).data.outcome).toBe('succeeded');

  await initial.click({ button: 'right' });
  const deleteGraphTag = action('delete_tag');
  await page.getByRole('menuitem', { name: /^(删除标签|Delete Tag)$/ }).hover();
  await page.getByRole('menuitem', { name: 'graph-delete-tag', exact: true }).click({ delay: 160 });
  const deletedGraphTag = await deleteGraphTag;
  const tagRef = deletedGraphTag.request().postDataJSON().ref;
  expect(tagRef.id).toBe('refs/tags/graph-delete-tag');
  expect(tagRef.revision).not.toBe(history.commit);
  expect((await deletedGraphTag.json()).data.outcome).toBe('succeeded');
  await initial.click({ button: 'right' });
  const remoteDeletion = page.waitForResponse(reply => reply.request().method() === 'GET' &&
    /\/api\/v1\/workspace\/git\/network-action\/[a-f0-9]{32}$/.test(new URL(reply.url()).pathname));
  await page.getByRole('menuitem', { name: /^(删除分支|Delete Branch)$/ }).hover();
  await page.getByRole('menuitem', { name: 'origin/graph-delete', exact: true }).click({ delay: 160 });
  const remoteResult = (await (await remoteDeletion).json()).data;
  expect(remoteResult).toMatchObject({ action: 'delete_remote_branch', outcome: 'succeeded', completed: ['push'] });
  result.graphRefActions = { createdFromSelectedCommit: true, deletedBranch: true, deletedAnnotatedTag: true, deletedRemoteBranch: true };
  await graphHeader.click();
  result.history = { committedBody: 'identityowner A Git 基线', comparedWithRemote: true, comparedWithMergeBase: true };
  result.phase = 'native-scm-contrast';
  const theme = async (name, scheme) => {
    await Promise.all([command('workbench.action.selectTheme'), (async () => {
      await gitQuick.getByRole('textbox').fill(name);
      await gitQuick.locator('.quick-input-list .monaco-list-row').filter({ hasText: name }).first().click();
    })()]);
    await expect(page.locator('.monaco-workbench.' + scheme)).toBeVisible();
  };
  result.themeContrast = [];
  const themes = [['Light Modern', 'vs'], ['Dark Modern', 'vs-dark'], ['Dark High Contrast', 'hc-black']];
  const checkContrast = async (name, selector) => {
    const scan = await promisify(execFile)('bun', ['run', 'check:theme-contrast', '--', page.url(), '--cdp',
      'http://127.0.0.1:' + cdpPort, '--selector', selector], { timeout: 20_000 });
    result.themeContrast.push({ name, selector, ...scan });
  };
  for (const [name, scheme] of themes) {
    await theme(name, scheme);
    await expect(scm.locator('.editorPlaceholder')).toBeVisible();
    await expect(scm.locator('.resource .label-description').filter({ hasText: /\S/ }).first()).toBeVisible();
    await expect(scm.locator('.resource.faded')).toHaveCount(0);
    await page.locator('.part.sidebar').screenshot({ path: join(dirname(resultPath), 'scm-' + scheme + '.png') });
    await checkContrast(name, '.scm-view');
  }
  await theme('Light Modern', 'vs');
  // 同时有「更改」和「图表」时，原生 ViewPane 的标题操作只在悬停或聚焦时显示。
  await page.locator('.part.sidebar .pane-header .title').filter({ hasText: /^(更改|Changes)$/ }).hover();
  const refresh = page.locator('.part.sidebar .monaco-action-bar .codicon-refresh:visible[aria-label="刷新"], .part.sidebar .monaco-action-bar .codicon-refresh:visible[aria-label="Refresh"]');
  await expect(refresh).toBeVisible();
  const release = Promise.withResolvers();
  let previousReply;
  let refreshFailure;
  const oldRequest = url => url.pathname.endsWith('/api/v1/workspace/git/status') && url.searchParams.has('refresh');
  await page.route(oldRequest, async route => {
    const headers = route.request().headers();
    if (headers['x-backyard-target-gateway-id'] !== targets[0].gateway_id) return route.fallback();
    try {
      const response = await route.fetch({ timeout: 8_000 });
      previousReply = { status: response.status(), gatewayId: headers['x-backyard-target-gateway-id'],
        workspaceId: headers['x-backyard-workspace-id'] };
      await release.promise;
      await route.fulfill({ response });
    } catch (error) { refreshFailure = String(error); }
  });
  try {
    result.phase = 'native-scm-refresh';
    await Promise.all([
      page.waitForRequest(request => oldRequest(new URL(request.url())), { timeout: 10_000 }),
      refresh.click(),
    ]);
    await expect.poll(() => previousReply ?? refreshFailure, { timeout: 10_000 }).toBeTruthy();
    expect(previousReply).toEqual({ status: 200, gatewayId: targets[0].gateway_id, workspaceId: targets[0].workspace_id });
    result.phase = 'native-scm-parent-picker';
    await Promise.all([command('backyard.workspaceFiles.selectWorkspace'),
      page.locator('.backyard-search-dropdown').getByRole('option').filter({ hasText: targets[1].remote_gateways[0].name }).click()]);
    await expect(scm.getByRole('treeitem').filter({ hasText: 'only-owner-B.txt' })).toHaveCount(0);
    await expect(refresh).not.toBeVisible();
    await page.locator('.part.sidebar .welcome-view').getByRole('button', { name: '打开存储库' }).click();
    await page.locator('.quick-input-widget').getByRole('option').filter({ hasText: /peer/ }).click();
    await expect(scm.getByRole('treeitem').filter({ hasText: 'only-owner-B.txt' })).toBeVisible();
    release.resolve();
    await page.unrouteAll({ behavior: 'wait' });
    expect((await api('/api/gateway/workspaces')).data.active_workspace).toEqual(listing.data.active_workspace);
    await expect(scm.getByRole('treeitem').filter({ hasText: 'only-owner-B.txt' })).toBeVisible();
    await expect(scm.getByRole('treeitem').filter({ hasText: 'only-owner-A.txt' })).toHaveCount(0);
    result.phase = 'native-scm-rename-diff';
    await scm.getByRole('treeitem').filter({ hasText: 'sibling-renamed.txt' }).click();
    await expect(page.locator('.monaco-diff-editor .editor.original .view-lines')).toContainText('Git 父仓库基线 B');
    await expect(page.locator('.monaco-diff-editor .editor.modified .view-lines[role="presentation"]')).toContainText('Git 父仓库暂存变更');
    await command('workbench.action.closeActiveEditor');
    await scm.getByRole('treeitem').filter({ hasText: 'identity-owner.txt' }).click();
    await expect(page.locator('.monaco-diff-editor .editor.original .view-lines')).toContainText('identityowner B Git 基线');
    await expect(page.locator('.monaco-diff-editor .editor.modified .view-lines[role="presentation"]')).toContainText('identityowner B 正文');
    result.phase = 'native-scm-worktree-save';
    const editable = page.locator('.monaco-diff-editor .editor.modified .monaco-editor').getByRole('textbox');
    await editable.focus();
    await page.keyboard.press('End');
    await page.keyboard.insertText(' · 差异编辑保存');
    await expect(page.locator('.monaco-diff-editor .editor.modified .view-lines[role="presentation"]')).toContainText('差异编辑保存');
    await command('workbench.action.files.save');
    await command('workbench.action.closeActiveEditor');
    result.phase = 'native-scm-stage-all-conflicts-confirmation';
    const conflicts = scm.getByRole('treeitem', { name: /^(合并更改|合并的更改|Merge Changes)$/ });
    await conflicts.hover();
    await conflicts.getByRole('button', { name: /^(暂存所有合并更改|Stage All Merge Changes)$/ }).click();
    await expect(page.getByRole('dialog')).toContainText('scm-conflict.txt');
    await page.getByRole('dialog').getByRole('button', { name: /^(取消|Cancel)$/ }).click();
    await expect(scm.getByRole('treeitem').filter({ hasText: 'scm-conflict.txt' })).toBeVisible();
    result.phase = 'native-scm-merge-editor';
    await command('workbench.action.openSettings2', { query: '@id:git.mergeEditor' });
    const toggleMerge = page.locator('.settings-editor [data-key="git.mergeEditor"]').getByRole('checkbox');
    await expect(toggleMerge).toBeVisible();
    await toggleMerge.click();
    await expect(toggleMerge).toHaveAttribute('aria-checked', 'true');
    await Promise.all([command('workbench.action.closeModalEditor'),
      page.getByRole('dialog').getByRole('button', { name: /^(保存|Save)(\(S\))?$/ }).click()]);
    await expect(page.locator('.monaco-modal-editor-block')).not.toBeVisible();
    await scm.getByRole('treeitem').filter({ hasText: 'scm-conflict.txt' }).click();
    const mergeEditor = page.locator('.merge-editor:visible');
    const mergeInput = name => mergeEditor.locator('.code-view.input').filter({
      has: page.locator('.header .title').filter({ hasText: name }),
    }).locator('.view-lines');
    await expect(mergeInput(/^(传入|Incoming)$/)).toContainText('merge incoming');
    await expect(mergeInput(/^(当前|Current)$/)).toContainText('merge current');
    const mergeResult = mergeEditor.locator('.result .view-lines');
    await command('git.runGitMergeDiff3');
    await expect(mergeResult).toContainText('||||||| Base');
    await command('git.runGitMerge');
    await expect(mergeResult).toContainText('<<<<<<< Current');
    await expect(mergeResult).not.toContainText('||||||| Base');
    await command('mergeEditor.resetResultToBaseAndAutoMerge');
    await mergeEditor.getByRole('button', { name: /^(接受 传入|Accept Incoming)$/ }).click();
    await expect(mergeEditor.locator('.result .view-lines')).toContainText('merge incoming');
    await mergeEditor.getByRole('button', { name: /^(完成合并|Complete Merge)$/ }).click();
    await expect(mergeEditor).not.toBeVisible();
    await expect(scm.getByRole('treeitem').filter({ hasText: 'scm-conflict.txt' }).locator('.codicon-remove')).toHaveCount(1);
    result.phase = 'native-scm-multi-diff-rename';
    await stagedGroup.hover();
    await stagedGroup.getByRole('button', { name: /^(打开暂存更改|Open Staged Changes)$/ }).click();
    const renamePath = groupDiff.locator('.header .file-path').filter({ hasText: 'sibling-renamed.txt' });
    await expect(fileStatus('sibling-renamed.txt')).toHaveText('R');
    await expect(renamePath.locator('.status.renamed')).toHaveText('R');
    await expect(renamePath.locator('.label-name')).toHaveText(['sibling-renamed.txt', 'sibling-original.txt']);
    for (const [name, scheme] of themes) {
      await theme(name, scheme);
      expect(await renamePath.evaluate(el => el.clientHeight <= el.closest('.header-content').clientHeight)).toBe(true);
      await renamePath.screenshot({ path: join(dirname(resultPath), 'rename-' + scheme + '.png') });
      await checkContrast(name, '.multiDiffEntry[style*="visibility: visible"] > .header .file-path, .multi-diff-file-list-item');
    }
    await theme('Light Modern', 'vs');
    await command('workbench.action.closeActiveEditor');
    result.phase = 'native-scm-nested-repository';
    const nestedRoot = join(peerWorkspace, 'nested');
    await mkdir(nestedRoot, { recursive: true });
    await promisify(execFile)('git', ['init', '--initial-branch=main'], { cwd: nestedRoot, timeout: 10000 });
    await writeFile(join(nestedRoot, 'nested-owner-B.txt'), 'nested worktree B\n');
    const nestedRepository = scm.getByRole('treeitem', { name: /^nested Git$/ });
    await expect(nestedRepository).toBeVisible();
    expect((await realtimeStatus(targets[1], nestedRoot, parentStatus.repository_id))?.watch_state).toBe('disabled');
    await expect(scm.getByRole('treeitem').filter({ hasText: 'only-owner-B.txt' })).toBeVisible();
    const parentRepository = scm.getByRole('treeitem', { name: /^peer Git$/ });
    const treeToggle = repository => repository.locator('.monaco-tl-twistie');
    if (await nestedRepository.getAttribute('aria-expanded') === 'true') await treeToggle(nestedRepository).click();
    const parentChanges = scm.getByRole('treeitem', { name: /^(更改|Changes)(?:[, (]|$)/ }).first();
    await parentChanges.hover();
    await parentChanges.getByRole('button', { name: /^(打开更改|Open Changes)$/ }).click();
    const parentDiff = page.locator('.multiDiffEditor:visible');
    await expect(parentDiff).toBeVisible();
    await command('multiDiffEditor.collapseAll');
    const overlappingDiff = parentDiff.locator('.multiDiffEntry').filter({ hasText: 'nested-owner-B.txt' });
    const overlappingHeader = overlappingDiff.locator(':scope > .header');
    await expect(overlappingHeader).toHaveAttribute('aria-expanded', 'false');
    for (const name of ['identity-owner.txt', 'nested-owner-B.txt']) {
      await expect(fileStatus(name)).toHaveText('M');
      const header = parentDiff.locator('.header .file-path').filter({ hasText: name });
      await expect(header.locator('.label-name:visible')).toHaveText([name]);
      await expect(header.locator('.status.renamed')).toHaveCount(0);
    }
    await page.screenshot({ path: join(dirname(resultPath), 'multi-diff-modified.png') });
    await overlappingHeader.locator('.collapse-button [role=button]').click();
    await expect(overlappingDiff.locator('.editor.original .view-lines')).toContainText('parent worktree B');
    await overlappingHeader.hover();
    const stageParentPath = action('stage');
    await overlappingDiff.locator('.codicon-add').click();
    const parentStage = await stageParentPath;
    expect((await parentStage.json()).data.outcome).toBe('succeeded');
    expect(parentStage.request().postDataJSON().repository_paths[0]).toMatch(/\/nested\/nested-owner-B\.txt$/);
    await command('workbench.action.closeActiveEditor');
    // 原生 SCM 会虚拟化列表；收起父仓库再操作同一视图下方的嵌套条目。
    await treeToggle(parentRepository).click();
    await expect(parentRepository).toHaveAttribute('aria-expanded', 'false');
    if (await nestedRepository.getAttribute('aria-expanded') === 'false') await treeToggle(nestedRepository).click();
    const nested = scm.getByRole('treeitem').filter({ hasText: 'nested-owner-B.txt' });
    await expect(nested).toBeVisible();
    await writeFile(join(nestedRoot, 'nested-owner-B.txt'), 'nested index only B\n');
    await nested.click();
    await expect(page.locator('.monaco-diff-editor .editor.modified .view-lines[role="presentation"]')).toContainText('nested index only B');
    await nested.hover();
    await nested.locator('.codicon-add').click();
    await expect(nested.locator('.codicon-remove')).toHaveCount(1);
    await command('workbench.view.explorer');
    await expect(files.getByText('only-owner-B.txt', { exact: true })).toBeVisible();
    await expect(files.getByText('only-owner-A.txt', { exact: true })).toHaveCount(0);
    await expect(files.getByText('sibling-renamed.txt', { exact: true })).toHaveCount(0);
    result.browse = { from: targets[0].gateway_id, to: targets[1].gateway_id, previousReply, savedWorktree: true, nestedWorktree: true };
  } finally { release.resolve(); }
  const owners = [];
  for (const [index, target] of targets.entries()) {
    const headers = { 'X-Backyard-Workspace-Id': target.workspace_id, 'X-Backyard-Target-Gateway-Id': target.gateway_id };
    const workspace = await api('/api/v1/workspace', { headers });
    expect(workspace.data.workspace_id).toBe(target.workspace_id);
    const roots = await api('/api/v1/workspace/files/roots', { headers });
    const session = (await api('/api/v1/sessions', { method: 'POST', headers,
      body: JSON.stringify({ title: `身份恢复 ${index === 0 ? 'A' : 'B'}`, agent_id: 'default' }) })).data;
    const main = (await api(`/api/v1/sessions/${session.session_id}/main-thread`, { headers })).data;
    const owner = { gatewayId: target.gateway_id, workspaceId: target.workspace_id, rootUri: roots.data.workspace_uri,
      sessionId: session.session_id, threadId: main.thread_id, label: index === 0 ? 'A' : 'B', rootLabel: target.name };
    owner.fileUri = await page.evaluate(owner => globalThis.workbench.URI.from({ scheme: 'backyard-file', authority: owner.gatewayId,
      path: `/${owner.workspaceId}/${encodeURIComponent(owner.rootUri)}/identity-owner.txt` }).toString(), owner);
    owners.push(owner);
  }
  result.owners = owners;
  result.phase = 'switch-file-search-and-draft';
  for (const owner of owners) {
    await switchTo(owner);
    await open(owner.fileUri);
    await expect(editor().locator('.view-lines')).toContainText(`identityowner ${owner.label} 正文`);
    await expect(pathLabels()).toHaveText([owner.rootLabel, 'identity-owner.txt']);
    await searchOwner(owner);
    await open(threadUri(owner));
    await thread(owner).getByTestId('composer-input').fill(`仅 ${owner.label} 草稿`);
  }
  // 活动目标改变后重开 A，再回到 B；既有标签及草稿不随当前选择改投。
  for (const owner of owners) {
    await switchTo(owner);
    await open(threadUri(owner));
    await expect(thread(owner).getByTestId('composer-input')).toHaveValue(`仅 ${owner.label} 草稿`);
  }
  await command('backyard.flushViewState');
  result.phase = 'reload-original-owners';
  await page.reload({ waitUntil: 'domcontentloaded' });
  await expect(page.getByTestId(`workspace-node-${key(owners[1])}`)).toHaveAttribute('aria-current', 'location');
  // 从原生已打开编辑器列表检查恢复，覆盖标签栏只显示活动编辑器的布局。
  await command('workbench.action.showAllEditors');
  const restoredEditors = page.locator('.quick-input-widget:visible').getByRole('option');
  await expect(restoredEditors.filter({ hasText: 'identity-owner.txt' })).toHaveCount(2);
  for (const owner of owners) {
    await expect(restoredEditors.filter({ hasText: `身份恢复 ${owner.label}` })).toHaveCount(1);
  }
  await page.keyboard.press('Escape');
  for (const owner of owners) {
    // 确认原版编辑器已恢复后，再激活同 URI 检查正文归属和草稿。
    await open(threadUri(owner));
    await expect(thread(owner).getByTestId('composer-input')).toHaveValue(`仅 ${owner.label} 草稿`);
    await open(owner.fileUri);
    await expect(editor().locator('.view-lines')).toContainText(`identityowner ${owner.label} 正文`);
    await expect(pathLabels()).toHaveText([owner.rootLabel, 'identity-owner.txt']);
    if (owner === owners[1]) {
      const viewport = page.viewportSize();
      await page.setViewportSize({ width: 640, height: 720 });
      const root = page.locator('.monaco-breadcrumbs:visible .backyard-workspace-root .monaco-icon-label-container');
      await expect.poll(() => root.evaluate(element => element.scrollWidth > element.clientWidth)).toBe(true);
      await expect(pathLabels().last()).toBeInViewport({ ratio: 1 });
      await page.setViewportSize(viewport);
    }
    await pathLabels().first().click();
    const picker = page.locator('.monaco-breadcrumbs-picker:visible .picker-item');
    await expect(picker.getByText(`only-owner-${owner.label}.txt`, { exact: true })).toBeVisible();
    await page.keyboard.press('Escape');
    await searchOwner(owner);
    result.restored.push(owner.gatewayId);
  }
  const receipts = await Promise.all(responseReads);
  expect(receipts.length).toBeGreaterThanOrEqual(4);
  for (const receipt of receipts) {
    expect(receipt.status).toBe(200);
    expect(receipt.scope.owners).toHaveLength(1);
    const owner = owners.find(value => value.gatewayId === receipt.scope.owners[0].gateway_id);
    expect(owner).toBeDefined();
    expect(receipt.scope.owners[0].workspace_id).toBe(owner.workspaceId);
    for (const page of receipt.pages) {
      expect(page.branch.branch.owner).toEqual({ gateway_id: owner.gatewayId, workspace_id: owner.workspaceId });
    }
  }
  result.receipts = receipts;
  for (const request of result.breadcrumbs) {
    const owner = owners.find(value => value.sessionId === request.sessionId);
    expect(owner).toBeDefined();
    expect(request.gatewayId).toBe(owner.gatewayId);
    expect(request.workspaceId).toBe(owner.workspaceId);
  }
  result.phase = 'native-scm-clone-selected-target';
  result.cloneStatus = [];
  page.on('response', async reply => {
    const url = new URL(reply.url());
    if (url.pathname !== '/api/v1/workspace/git/status' || !url.searchParams.has('scan_path')) return;
    const entry = { paths: url.searchParams.getAll('scan_path'), status: reply.status(), id: reply.headers()['x-request-id'] };
    result.cloneStatus.push(entry);
    try {
      const status = (await reply.json()).data;
      entry.repositories = status.repositories.map(repo => repo.name);
      entry.partial = status.partial;
    } catch (error) { entry.error = String(error); }
  });
  await command('workbench.view.scm');
  const cloneSettings = JSON.parse((await readSavedSettings(page))['/User/settings.json'] ?? '{}');
  await writeUserSettings({ page, command }, {
    ...cloneSettings, 'git.defaultCloneDirectory': join(peerWorkspace, 'clones'), 'git.branchPrefix': 'clone-acceptance-',
  });
  // 用同次保存的字符串设置等待配置生效，默认克隆目录由实际选择器验证。
  await expectGitSetting('branchPrefix', setting => expect(setting.getByRole('textbox')).toHaveValue('clone-acceptance-'));
  const clonePost = page.waitForResponse(reply => reply.request().method() === 'POST' && reply.url().endsWith('/api/v1/workspace/git/clone'));
  await Promise.all([command('git.clone', gitRemote), (async () => {
    const picker = page.locator('.quick-input-widget:visible');
    await expect(picker.getByRole('textbox')).toHaveValue(/\/clones\/?$/);
    await picker.getByRole('button', { name: /^(选择为存储库目标|Select as Repository Destination)$/ }).click();
    await page.getByRole('dialog').getByRole('button', { name: /^(打开|Open)$/ }).click();
  })()]);
  const cloned = await clonePost;
  expect(cloned.status()).toBe(202);
  const receipt = (await cloned.json()).data;
  expect(cloned.request().headers()['x-backyard-target-gateway-id']).toBe(targets[1].gateway_id);
  result.clone = { gatewayId: targets[1].gateway_id, operationId: receipt.operation_id };
  await writeUserSettings({ page, command }, cloneSettings);
  await command('workbench.scm.action.collapseAllRepositories');
  const cloneRepository = scm.getByRole('treeitem', { name: 'remote Git', exact: true });
  await expect(cloneRepository).toBeVisible({ timeout: 20000 });
  await cloneRepository.click();

  result.phase = 'native-scm-create-linked-worktree';
  const sourceClone = join(peerWorkspace, 'clones/remote');
  await writeFile(join(sourceClone, '.git/info/exclude'), '\n/local-worktree.txt\n', { flag: 'a' });
  await writeFile(join(sourceClone, 'local-worktree.txt'), '目标端忽略文件\n');
  await writeUserSettings({ page, command }, { ...cloneSettings, 'git.worktreeIncludeFiles': ['local-worktree.txt'] });
  await expectGitSetting('worktreeIncludeFiles', setting => expect(setting).toContainText('local-worktree.txt'));
  const [created] = await Promise.all([page.waitForResponse(reply => reply.request().method() === 'POST'
    && reply.url().endsWith('/api/v1/workspace/git/local-action') && reply.request().postDataJSON().action === 'create_worktree'),
  command('git.createWorktree'), (async () => {
    const picker = page.locator('.quick-input-widget:visible');
    await expect(picker.getByRole('option', { name: /(?:^|\s)peer(?:[\s,]|$)/ })).toBeVisible();
    await picker.getByRole('option', { name: /^remote(?:[\s,]|$)/ }).click();
    await picker.getByRole('option', { name: /(?:创建新分支|Create new branch)(?:\.\.\.|…)$/i }).click();
    await picker.getByRole('textbox').fill('linked-acceptance');
    await page.keyboard.press('Enter');
    await expect(picker.getByRole('textbox')).toHaveValue('clones/remote.worktrees/linked-acceptance');
    await page.keyboard.press('Enter');
  })()]);
  expect(created.status()).toBe(200);
  expect(created.request().headers()['x-backyard-target-gateway-id']).toBe(targets[1].gateway_id);
  const worktreeRoot = (await created.json()).data.created_root_uri;
  expect(worktreeRoot).toMatch(/\/clones\/remote\.worktrees\/linked-acceptance$/);
  expect(await readFile(join(peerWorkspace, 'clones/remote.worktrees/linked-acceptance/local-worktree.txt'), 'utf8'))
    .toBe('目标端忽略文件\n');
  await writeUserSettings({ page, command }, cloneSettings);
  await command('workbench.scm.action.collapseAllRepositories');
  const linkedRepository = scm.getByRole('treeitem', { name: 'linked-acceptance Git', exact: true });
  await expect(linkedRepository).toBeVisible();
  result.worktree = { gatewayId: targets[1].gateway_id };
  result.phase = 'native-scm-close-reopen-repository';
  await Promise.all([command('git.close'), (async () => {
    await page.locator('.quick-input-widget:visible').getByRole('option', { name: /^linked-acceptance(?:[\s,]|$)/ }).click();
  })()]);
  await expect(linkedRepository).toHaveCount(0);
  await expect(cloneRepository).toBeVisible();
  await Promise.all([command('git.reopenClosedRepositories'), (async () => {
    await page.locator('.quick-input-widget:visible').getByRole('option', { name: /linked-acceptance/ }).click();
  })()]);
  await command('workbench.scm.action.collapseAllRepositories');
  await expect(linkedRepository).toBeVisible();
  result.phase = 'native-scm-open-worktree-window';
  const worktreeFile = 'linked-window-only.txt';
  await writeFile(join(peerWorkspace, 'clones/remote.worktrees/linked-acceptance', worktreeFile), '独立工作树窗口\n');
  await linkedRepository.click();
  const worktreeReceipts = result.worktree.windowStatus = [];
  const observeWindowStatus = async reply => {
    const request = reply.request();
    const url = new URL(reply.url());
    if (reply.status() !== 200 || url.pathname !== '/api/v1/workspace/git/status'
      || request.frame().page() === page) return;
    const { data, request_id } = await reply.json();
    const worktree = data.repositories.find(repo => repo.root_uri === worktreeRoot);
    const change = worktree?.changes.find(entry => entry.repository_path === worktreeFile);
    worktreeReceipts.push({ repositoryId: worktree?.repository_id, workspaceId: data.workspace_id,
      gatewayId: request.headers()['x-backyard-target-gateway-id'], watchState: worktree?.watch_state,
      untracked: change?.untracked ?? false, refresh: url.searchParams.get('refresh') === 'true', requestId: request_id });
  };
  context.on('response', observeWindowStatus);
  [worktreeWindow] = await Promise.all([page.waitForEvent('popup'), command('git.openWorktreeInNewWindow')]);
  await worktreeWindow.waitForURL(url => url.searchParams.has('backyard-git'), { waitUntil: 'domcontentloaded' });
  const requested = new URL(worktreeWindow.url()).searchParams.get('backyard-git');
  const repositoryId = new URL(requested).pathname.split('/').at(-1);
  await expect.poll(() => worktreeReceipts, { timeout: 20_000 }).toContainEqual(expect.objectContaining({
    repositoryId, workspaceId: targets[1].workspace_id, gatewayId: targets[1].gateway_id,
    watchState: 'disabled', untracked: true,
  }));
  await expect(worktreeWindow.locator('.scm-view').getByRole('treeitem').filter({ hasText: worktreeFile }))
    .toBeVisible({ timeout: 20_000 });
  context.off('response', observeWindowStatus);
  result.worktree.repositoryId = repositoryId;
  expect(new URL(worktreeWindow.url()).searchParams.get('folder')).toBe(new URL(page.url()).searchParams.get('folder'));
  expect(new URL(worktreeWindow.url()).searchParams.get('workspace')).toBe(new URL(page.url()).searchParams.get('workspace'));
  await worktreeWindow.close();
  result.phase = 'native-scm-migrate-worktree';
  await cloneRepository.click();
  const worktreeNative = join(peerWorkspace, 'clones/remote.worktrees/linked-acceptance');
  const migratedFile = join(peerWorkspace, 'clones/remote', worktreeFile);
  const migrationPrompt = page.getByRole('dialog').filter({ hasText: /是否继续将更改迁移|Proceed with migrating changes/ });
  const beginMigration = async () => {
    const prepared = action('inspect_worktree_migration');
    const migration = command('git.migrateWorktreeChanges');
    await refItem('remote').click();
    const reply = await prepared;
    expect(reply.request().postDataJSON().worktree_repository_id).toBe(repositoryId);
    expect(reply.request().headers()['x-backyard-target-gateway-id']).toBe(targets[1].gateway_id);
    expect((await reply.json()).data.outcome).toBe('confirmation_required');
    await expect(migrationPrompt).toBeVisible();
    return { migration };
  };
  const cancelledMigration = await beginMigration();
  await migrationPrompt.getByRole('button', { name: /^(取消|Cancel)$/ }).click();
  await cancelledMigration.migration;
  await expect(readFile(join(worktreeNative, worktreeFile), 'utf8')).resolves.toBe('独立工作树窗口\n');
  await expect(readFile(migratedFile, 'utf8')).rejects.toMatchObject({ code: 'ENOENT' });
  const acceptedMigration = await beginMigration();
  const migrated = action('migrate_worktree');
  await migrationPrompt.getByRole('button', { name: /^(继续|Proceed)$/ }).click();
  expect((await (await migrated).json()).data.outcome).toBe('succeeded');
  await acceptedMigration.migration;
  await expect(readFile(migratedFile, 'utf8')).resolves.toBe('独立工作树窗口\n');
  await expect(readFile(join(worktreeNative, worktreeFile), 'utf8')).rejects.toMatchObject({ code: 'ENOENT' });
  result.worktree.migrated = true;
  await writeFile(join(worktreeNative, 'delete-worktree-only.txt'), '应由强制删除移除\n');
  await linkedRepository.click();
  result.phase = 'native-scm-delete-worktree';
  const worktreePrompt = page.getByRole('dialog').filter({ hasText: /强制删除|force delete/i });
  const confirmWorktree = async (id, pick) => {
    const pending = action('delete_worktree'), deletion = command(id);
    if (pick) await pick();
    const proposed = await pending;
    expect(proposed.request().postDataJSON().worktree_repository_id).toBe(repositoryId);
    expect(proposed.request().headers()['x-backyard-target-gateway-id']).toBe(targets[1].gateway_id);
    expect((await proposed.json()).data.outcome).toBe('confirmation_required');
    await expect(worktreePrompt).toContainText('linked-acceptance');
    return { deletion };
  };
  const cancelled = await confirmWorktree('git.deleteWorktree', async () => {
    await refItem('remote').click();
    await refItem('linked-acceptance').click();
  });
  await worktreePrompt.getByRole('button', { name: /^(取消|Cancel)$/ }).click();
  await cancelled.deletion;
  await expect(linkedRepository).toBeVisible();
  const confirmed = await confirmWorktree('git.deleteWorktree2');
  const forced = action('force_delete_worktree');
  await worktreePrompt.getByRole('button', { name: /^(强制删除|Force Delete)$/ }).click();
  expect((await (await forced).json()).data.outcome).toBe('succeeded');
  await confirmed.deletion;
  await expect(linkedRepository).toHaveCount(0);
  result.worktree.deleted = true;
  result.phase = 'native-scm-commit-message-editor';
  const cloneRoot = join(peerWorkspace, 'clones/remote');
  const runGit = (...args) => promisify(execFile)('git', ['-C', cloneRoot, ...args], { timeout: 10_000 });
  await runGit('config', 'user.name', 'Fixture');
  await runGit('config', 'user.email', 'fixture@example.test');
  await runGit('config', 'commit.gpgsign', 'false');
  await runGit('config', 'commit.template', '.git/test-message.txt');
  await writeFile(join(cloneRoot, '.git/test-message.txt'), 'template summary\n\n# template comment\n');
  await writeFile(join(cloneRoot, 'editor-commit-only.txt'), '目标端的提交说明编辑器\n');
  await command('git.refresh');
  if (await cloneRepository.getAttribute('aria-expanded') === 'false') {
    await cloneRepository.locator('.monaco-tl-twistie').click();
  }
  await expect(cloneRepository).toHaveAttribute('aria-expanded', 'true');
  const commitFile = scm.getByRole('treeitem').filter({ hasText: 'editor-commit-only.txt' });
  await commitFile.hover();
  const [stagedCommitFile] = await Promise.all([action('stage'),
    commitFile.getByRole('button', { name: /^(暂存更改|Stage Changes?)$/ }).click()]);
  expect((await stagedCommitFile.json()).data.outcome).toBe('succeeded');
  expect((await runGit('show', ':editor-commit-only.txt')).stdout).toBe('目标端的提交说明编辑器\n');
  await setGitSetting('verboseCommit', setting => setting.getByRole('checkbox').click());
  const cloneCommitInput = scm.locator('.scm-editor').filter({ hasText: 'template summary' });
  await expect(cloneCommitInput).toBeVisible();
  const clearCommitTemplate = async () => {
    await cloneCommitInput.getByRole('textbox').focus();
    await page.keyboard.press('Control+a');
    await page.keyboard.press('Backspace');
    await expect(cloneCommitInput).toHaveCount(0);
  };
  await clearCommitTemplate();
  const messageEditor = page.locator('.editor-instance').filter({ has: page.locator('.monaco-editor:visible') }).last();
  const cancelledCommit = command('git.commit');
  await expect(messageEditor).toContainText('template summary');
  await expect(messageEditor.locator('.view-lines')).toContainText('diff --git a/editor-commit-only.txt b/editor-commit-only.txt');
  await command('git.commitMessageDiscard');
  await cancelledCommit;
  expect((await runGit('rev-parse', 'HEAD')).stdout.trim()).toBe((await runGit('rev-parse', 'origin/main')).stdout.trim());
  // 取消提交会重新显示上一个编辑器，SCM 自动定位可能已把克隆仓库滚出虚拟列表。
  await command('workbench.scm.action.collapseAllRepositories');
  await expect(cloneRepository).toHaveAttribute('aria-expanded', 'false');
  await cloneRepository.locator('.monaco-tl-twistie').click();
  await commitFile.click({ button: 'right' });
  await page.getByRole('menuitem', { name: /^(打开文件|Open File)$/ }).click({ delay: 160 });
  await expect(messageEditor).toContainText('目标端的提交说明编辑器');
  await messageEditor.getByRole('textbox').focus();
  await page.keyboard.press('Control+Home');
  await page.keyboard.press('Shift+End');
  await page.keyboard.insertText('提交前保存的文件修改');
  const savePrompt = page.getByRole('dialog').filter({ hasText: 'editor-commit-only.txt' });
  const cancelledSave = command('git.commit');
  await savePrompt.getByRole('button', { name: /^(取消|Cancel)$/ }).click();
  await cancelledSave;
  expect((await runGit('show', ':editor-commit-only.txt')).stdout.trim()).toBe('目标端的提交说明编辑器');
  // 重建仓库输入框时原生 SCM 重新填入模板，只有空草稿才走提交编辑器。
  if (await cloneCommitInput.isVisible()) await clearCommitTemplate();
  const editorCommit = command('git.commit');
  await savePrompt.getByRole('button', { name: /^(保存所有和提交更改|Save All & Commit Changes)$/ }).click();
  await expect(messageEditor).toContainText('template summary');
  const body = messageEditor.getByRole('textbox');
  await body.focus();
  await page.keyboard.press('Control+Home');
  await page.keyboard.press('Shift+End');
  await page.keyboard.insertText('native editor commit');
  await expect(messageEditor.locator('.view-lines')).toContainText('native editor commit');
  const [sentCommit] = await Promise.all([action('commit'), command('git.commitMessageAccept'), editorCommit]);
  expect(sentCommit.request().postDataJSON().commit_options.editor_message).toBe(true);
  expect(sentCommit.request().postDataJSON().commit_options.require_user_config).toBe(true);
  expect(sentCommit.request().headers()['x-backyard-target-gateway-id']).toBe(targets[1].gateway_id);
  expect((await runGit('log', '-1', '--format=%B')).stdout.trim()).toBe('native editor commit');
  expect((await runGit('show', 'HEAD:editor-commit-only.txt')).stdout.trim()).toBe('提交前保存的文件修改');
  await command('git.showOutput');
  await expect(page.locator('.part.panel select').first().locator('option:checked')).toHaveText('Git');
  await expect(page.locator('.panel .monaco-editor:visible').filter({ hasText: /commit.*succeeded/ })).toBeVisible();
  result.commitEditor = { nativeInputTemplate: true, reusedTemplate: true, cancelledWithoutCommit: true, savedAndRestaged: true,
    acceptedTargetCommit: true, nativeOutput: true };
  expect(result.pageErrors).toEqual([]);
  expect(result.scmErrors).toEqual([]);
  result.phase = 'complete';
} catch (error) { failure = error; result.failure = String(error.stack ?? error); }
finally {
  const errors = failure ? [failure] : [];
  await Promise.allSettled(responseReads);
  if (failure && page) {
    const capture = worktreeWindow && !worktreeWindow.isClosed() ? worktreeWindow : page;
    if (capture === worktreeWindow) result.worktreeWindow = capture.url();
    try { await capture.screenshot({ path: screenshotPath, fullPage: true }); } catch (error) { errors.push(error); }
  }
  try { await writeFile(resultPath, JSON.stringify(result, null, 2) + '\n'); } catch (error) { errors.push(error); }
  try { await run.close(); } catch (error) { errors.push(error); }
  if (errors.length) throw new AggregateError(errors, '工作区归属恢复验收失败');
}
