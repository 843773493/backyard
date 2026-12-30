import assert from 'node:assert/strict';
import { execFile } from 'node:child_process';
import { writeFile } from 'node:fs/promises';
import { join } from 'node:path';
import { promisify } from 'node:util';
import { expect } from 'playwright/test';
import { workspaceDebugPane } from './debug_workspace_pane.mjs';

const paths = {
  configurations: '/api/v1/debug/node/workspace/configurations',
  runs: '/api/v1/debug/node/runs',
};
const firstScriptLine = 'const state = { counter: 1 };';

export async function measureConfigurationList(page, owner, configurationId, notes) {
  // 同一个真实入口 Gateway，在一份真实保存的配置及完整有效响应上记录所有暖样本。
  const samples = await page.evaluate(async ({ path, owner, configurationId }) => {
    const credential = await (await fetch('/api/gateway/auth/local-credential')).json();
    const headers = { 'X-Local-Token': credential.data.token,
      'X-Backyard-Target-Gateway-Id': owner.gatewayId, 'X-Backyard-Workspace-Id': owner.workspaceId };
    const measured = [];
    for (let i = 0; i <= 20; i++) {
      const start = performance.now();
      const response = await fetch(path, { headers });
      const bytes = await response.arrayBuffer();
      const payload = JSON.parse(new TextDecoder().decode(bytes));
      if (!response.ok || payload.code !== 0 || response.headers.get('X-Request-ID') !== payload.request_id
        || payload.data.length !== 1 || payload.data[0].configuration_id !== configurationId) {
        throw new Error('配置列表未返回真实工作区的精确配置：' + JSON.stringify(payload));
      }
      measured.push({ milliseconds: performance.now() - start, requestId: payload.request_id,
        bytes: bytes.byteLength, configurations: payload.data.length, breakpoints: payload.data[0].breakpoints.length });
    }
    return measured;
  }, { path: paths.configurations, owner, configurationId });
  const [first, ...warm] = samples;
  notes.firstList = first;
  const sorted = warm.map(item => item.milliseconds).sort((left, right) => left - right);
  notes.warmList = { samples: warm, p50: sorted[9], p95: sorted[18], max: sorted[19] };
  assert(first.milliseconds <= 3000);
  assert(notes.warmList.p95 <= 500 && notes.warmList.max <= 1500);
}

export async function inspectNativeDebugUX({ page, browser, baseUrl, api, owner, workspaceName, result, artifacts, cdpPort }) {
  const pane = workspaceDebugPane(page);
  const sidebar = page.locator('.part.sidebar:visible');
  const picker = page.locator('.quick-input-widget:visible');
  const input = picker.locator('input').first();
  const name = '工作区逐步调试';
  const notes = result.ux = { stages: [] };
  const photograph = async label => {
    await page.screenshot({ path: join(artifacts, `debug-ux-${label}.png`) });
  };
  const checkContrast = async theme => {
    const scan = await promisify(execFile)('bun', ['run', 'check:theme-contrast', '--', page.url(),
      '--cdp', `http://127.0.0.1:${cdpPort}`, '--selector', '.backyard-debug-configurations'], { timeout: 45_000 });
    await writeFile(join(artifacts, `debug-contrast-${theme}.log`), scan.stdout + scan.stderr);
  };
  const openDebug = () => pane.open();
  const selectBreakpoints = async name => {
    await pane.menu(name, '选中以编辑断点');
    // 名称先显示，原生操作要等到此配置的实时快照就绪。
    await expect(page.locator('[id="backyard.status.debugBreakpoints"] a'))
      .toHaveAccessibleName(`断点：${name} · 工作区调试配置 · ${workspaceName}。修改作用于此配置，不跟随调试会话焦点。`);
  };

  result.phase = 'ux-visible-entry';
  await openDebug();
  await expect(pane.scope).toHaveAccessibleName(`调试工作区：${workspaceName}`);
  await expect(sidebar.locator('.start-debug-action-item')).toHaveCount(0);
  await expect(sidebar).not.toContainText(/launch\.json|Legacy launch file sentinel/);
  await page.keyboard.press('F5');
  await expect(picker).not.toContainText('Thread 调试配置');
  await expect(picker).not.toContainText('Legacy launch file sentinel');
  await page.keyboard.press('Escape');
  if (await picker.isVisible()) await page.keyboard.press('Escape');
  await expect(picker).not.toBeVisible();
  notes.welcome = await sidebar.innerText();
  await photograph('visible-entry');
  assert.deepEqual(await api(paths.configurations, {}, owner), []);
  result.phase = 'ux-create-configuration';
  await pane.create(name, 'debug-ui.mjs');
  const filter = pane.view.getByRole('textbox', { name: '按名称或脚本路径筛选' });
  await filter.fill('not-a-script');
  await expect(pane.row(name)).not.toBeVisible();
  await filter.fill('debug-ui.mjs');
  await expect(pane.row(name)).toBeVisible();
  await filter.clear();
  const configurations = () => api(paths.configurations, {}, owner);
  let draft;
  await expect.poll(async () => {
    draft = (await configurations()).find(value => value.name === name);
    return draft?.name;
  }).toBe(name);
  notes.stages.push({ step: '通过可见原生入口创建工作区配置', configurationId: draft.configuration_id });
  await measureConfigurationList(page, owner, draft.configuration_id, notes);

  result.phase = 'ux-open-file-by-name';
  await page.keyboard.press('Control+p');
  await input.fill('debug-ui.mjs');
  await picker.locator('.monaco-list-row').filter({ hasText: 'debug-ui.mjs' }).first().click();
  const view = page.locator('.editor-instance .monaco-editor:visible').first();
  await expect(view.locator('.view-lines')).toContainText(firstScriptLine);
  await view.locator('.view-lines').click({ position: { x: 12, y: 23 } });
  await page.keyboard.press('F9');
  await expect(view.getByText('先选择调试配置，再编辑断点。', { exact: true })).toBeVisible();
  notes.noConfiguration = await view.getByText('先选择调试配置，再编辑断点。', { exact: true }).count();
  await page.keyboard.press('Escape');
  await photograph('before-selection');
  assert.equal((await configurations()).find(value => value.name === name).breakpoints.length, 0);

  result.phase = 'ux-select-configuration-and-set-breakpoint';
  const selectionStarted = performance.now();
  await selectBreakpoints(name);
  const line = view.locator('.margin-view-overlays > div').nth(1);
  await line.hover({ position: { x: 4, y: 4 } });
  const hint = view.locator('.glyph-margin-widgets .codicon-debug-hint');
  await expect(hint).toBeVisible();
  notes.breakpointSelection = { milliseconds: performance.now() - selectionStarted,
    configurationId: draft.configuration_id, configurations: 1, breakpointsBefore: 0, editableLine: 2 };
  const breakpointResponse = page.waitForResponse(response => response.request().method() === 'PATCH'
    && new URL(response.url()).pathname.endsWith('/breakpoints'));
  await hint.click();
  const changed = await breakpointResponse;
  assert.equal(changed.status(), 200, await changed.text());
  await expect.poll(async () => (await configurations()).find(value => value.name === name).breakpoints[0]?.line).toBe(2);
  notes.stages.push({ step: '原生编辑器第一次实际写入行断点', line: 2 });
  await photograph('breakpoint');

  result.phase = 'ux-start-process';
  const before = await sidebar.innerText();
  const starting = page.waitForResponse(response => new URL(response.url()).pathname ===
    `/api/v1/debug/node/workspace/configurations/${draft.configuration_id}/start`);
  const launchStarted = performance.now();
  await pane.row(name).getByRole('button', { name: '启动或附加', exact: true }).click();
  const immediately = await sidebar.innerText();
  const launch = await starting;
  const receipt = await launch.json();
  assert.equal(launch.status(), 200, launch.url());
  assert.equal(launch.headers()['x-request-id'], receipt.request_id);
  const run = receipt.data;
  const stepOver = page.locator('.debug-toolbar .codicon-debug-step-over:visible');
  await expect(stepOver).toBeVisible();
  const callstack = sidebar.locator('.debug-call-stack');
  const frameAt = line => callstack.getByRole('row', { name: new RegExp(`行 ${line}，debug-ui[.]mjs$`) });
  await expect(frameAt(2)).toBeVisible();
  notes.stages.push({ step: '启动至暂停', before, immediately, complete: await sidebar.innerText(),
    runId: run.run_id, requestId: receipt.request_id, milliseconds: performance.now() - launchStarted });
  await photograph('paused-light');
  await expect(page.locator('.monaco-workbench')).toHaveClass(/(?:^| )vs(?: |$)/);
  await checkContrast('light');
  await stepOver.click();
  const exactRun = `${paths.runs}/current?configuration_id=${draft.configuration_id}`;
  await expect.poll(async () => {
    const current = await api(exactRun, {}, owner);
    return current.status === 'paused' ? current.pause_generation : 0;
  }).toBeGreaterThan(run.pause_generation);
  await expect(frameAt(3)).toBeVisible();

  result.phase = 'ux-narrow-dark-split';
  // 调用栈先出现，原生调试器稍后才把编辑器光标定位到暂停行。
  await expect(page.locator('[id="status.editor.selection"]')).toContainText(/行\s*3[,，]\s*列\s*1\b/);
  const selectedTheme = page.evaluate(() => globalThis.workbench.commands.executeCommand('workbench.action.selectTheme'));
  await expect(input).toBeFocused();
  await input.fill('Dark Modern');
  await picker.locator('.quick-input-list .monaco-list-row').filter({ hasText: 'Dark Modern' }).first().click();
  await selectedTheme;
  await expect(page.locator('.monaco-workbench')).toHaveClass(/vs-dark/);
  await view.locator('.view-lines').click();
  await page.keyboard.press('Control+\\');
  await page.setViewportSize({ width: 960, height: 740 });
  await openDebug();
  const sideBounds = await sidebar.boundingBox();
  if (sideBounds && sideBounds.width > 220) {
    const x = sideBounds.x + sideBounds.width, y = sideBounds.y + sideBounds.height / 2;
    await page.mouse.move(x, y);
    await page.mouse.down();
    await page.mouse.move(x - (sideBounds.width - 210), y, { steps: 8 });
    await page.mouse.up();
  }
  await expect(callstack).toContainText('debug-ui.mjs');
  await expect(page.locator('.editor-group-container:visible')).toHaveCount(2);
  await photograph('paused-dark-split');
  await expect(pane.row(name).getByRole('button', { name: '调试配置操作' })).toBeInViewport();
  await checkContrast('dark');
  notes.layout = { sidebarWidth: (await sidebar.boundingBox()).width, direction: 'split', theme: 'dark' };

  result.phase = 'ux-return-to-same-run';
  // 新浏览页面相当于关闭后重新打开；后端仍保留此前的实际运行。
  await page.reload({ waitUntil: 'domcontentloaded' });
  await openDebug();
  await expect(pane.row(name)).toBeVisible({ timeout: 30_000 });
  await expect(pane.row(name)).toContainText('已暂停 · 可附加');
  const attachStarted = performance.now();
  await pane.row(name).getByRole('button', { name: '附加已有运行', exact: true }).click();
  await expect(stepOver).toBeVisible();
  await expect(callstack).toContainText('debug-ui.mjs');
  const attachMilliseconds = performance.now() - attachStarted;
  const reopened = await api(exactRun, {}, owner);
  assert.equal(reopened.run_id, run.run_id);
  assert.equal(reopened.status, 'paused');
  await photograph('reattached');
  notes.stages.push({ step: '刷新后手动附加', runId: reopened.run_id,
    configurationId: reopened.configuration_id, milliseconds: attachMilliseconds });
  result.phase = 'ux-native-restart';
  const restarting = page.waitForResponse(response => {
    const url = new URL(response.url());
    return url.pathname === `/api/v1/debug/node/workspace/configurations/${draft.configuration_id}/start`
      && url.searchParams.get('replace_run_id') === run.run_id;
  });
  await page.locator('.debug-toolbar .codicon-debug-restart:visible').click();
  const restarted = await restarting;
  assert.equal(restarted.status(), 200, await restarted.text());
  const restartReceipt = await restarted.json();
  assert.equal(restartReceipt.request_id, restarted.headers()['x-request-id']);
  const next = restartReceipt.data;
  assert.notEqual(next.run_id, run.run_id);
  assert.equal(next.configuration_id, draft.configuration_id);
  await expect(frameAt(2)).toBeVisible();
  await expect(stepOver).toBeVisible();
  notes.stages.push({ step: '从原生重启按钮替换精确运行', previousRunId: run.run_id,
    runId: next.run_id, requestId: restartReceipt.request_id });
  result.phase = 'ux-native-stop';
  // 原生 attach 默认主要按钮是断开；使用原生的备选「停止」，不伪造命令或终态。
  await page.locator('.debug-toolbar .debug-stop-actions.codicon-chevron-down:visible').click();
  await page.getByRole('menuitem', { name: /^停止(?:$| )/ }).click();
  await expect.poll(async () => (await api(exactRun, {}, owner)).status, { timeout: 15_000 }).toBe('exited');
  assert.equal((await api(exactRun, {}, owner)).run_id, next.run_id);
  notes.stages.push({ step: '显式停止后核对终态', configurationId: draft.configuration_id, runId: next.run_id });

  result.phase = 'ux-configuration-invalidated-and-recovered';
  await pane.remove(name);
  await expect(page.getByText('所选调试配置或断点已不存在。', { exact: true })).toBeVisible();
  await photograph('invalidated');
  const source = page.locator('.editor-instance .monaco-editor:visible').first();
  await source.locator('.view-lines').click();
  await page.keyboard.press('F9');
  await expect(source.getByText('当前配置未就绪，请等待或重新选择调试配置。', { exact: true })).toBeVisible();
  assert.deepEqual(await configurations(), []);

  await pane.create(name, 'debug-ui.mjs');
  let replacement;
  await expect.poll(async () => {
    replacement = (await configurations())[0];
    return replacement?.name;
  }).toBe(name);
  assert.notEqual(replacement.configuration_id, draft.configuration_id);
  assert.deepEqual(replacement.breakpoints, []);
  await selectBreakpoints(name);
  await source.locator('.margin-view-overlays > div').nth(1).hover({ position: { x: 4, y: 4 } });
  await expect(source.locator('.glyph-margin-widgets .codicon-debug-hint')).toBeVisible();
  await photograph('recovered');
  notes.stages.push({ step: '删除后禁止写入，显式重新选择恢复', configurationId: replacement.configuration_id });

  result.phase = 'ux-stale-breakpoint-draft';
  const other = '另一份断点配置';
  await pane.menu(name, '复制配置…');
  await expect(picker).toContainText('复制配置');
  await input.fill(other);
  await input.press('Enter');
  await expect.poll(async () => (await configurations()).length).toBe(2);
  const listNames = client => workspaceDebugPane(client).view.locator('.debug-config-name').allTextContents();
  await expect.poll(() => listNames(page)).toEqual([other, name]);
  const peer = await browser.newPage();
  try {
    await peer.goto(baseUrl, { waitUntil: 'domcontentloaded' });
    await workspaceDebugPane(peer).open();
    await expect.poll(() => listNames(peer)).toEqual([other, name]);
    await pane.menu(name, '置顶配置');
    await expect.poll(() => listNames(page)).toEqual([name, other]);
    await expect.poll(() => listNames(peer)).toEqual([other, name]);
    await photograph('local-pin');
  } finally {
    await peer.close();
  }
  await source.locator('.margin-view-overlays > div').nth(1).click({ button: 'right', position: { x: 4, y: 4 } });
  await page.getByRole('menuitem', { name: /添加条件断点/ }).click();
  const draftEditor = source.locator('.zone-widget-container.breakpoint-widget');
  await expect(draftEditor).toBeVisible();
  await expect(draftEditor.locator('.monaco-editor')).toHaveClass(/\bfocused\b/);
  await page.keyboard.insertText('state.counter > 0');
  await expect(draftEditor.locator('.view-lines')).toContainText('state.counter > 0');
  await selectBreakpoints(other);
  await draftEditor.locator('.view-lines').click();
  await page.keyboard.press('Enter');
  await expect(page.getByText('断点配置已变化，请重新打开断点编辑。', { exact: true })).toBeVisible();
  await expect(draftEditor).toHaveCount(0);
  await expect(source.locator('.view-lines')).toContainText('state.counter += 2;');
  assert((await configurations()).every(value => value.breakpoints.length === 0));
  notes.stages.push({ step: '配置切换后旧条件断点草稿不得改写新配置' });

  result.phase = 'ux-many-configurations';
  const batchSize = 60;
  const batchName = index => `验收配置 ${String(index).padStart(2, '0')}`;
  for (let index = 1; index <= batchSize; index++) {
    await api(paths.configurations, { method: 'POST', body: {
      name: batchName(index), script_path: 'debug-ui.mjs', working_directory: '.',
    } }, owner);
  }
  const persisted = await configurations();
  assert.equal(persisted.length, batchSize + 2);
  assert.deepEqual(persisted.slice(0, 2).map(item => item.name), [batchName(batchSize), batchName(batchSize - 1)]);
  await expect.poll(async () => (await listNames(page)).slice(0, 2)).toEqual([name, batchName(batchSize)]);
  const renderedRows = (await listNames(page)).length;
  assert(renderedRows < persisted.length, '仅渲染列表可视区域');
  await pane.row(name).click();
  await page.keyboard.press('End');
  await expect(pane.row(other)).toBeVisible();
  await filter.fill(batchName(1));
  await expect.poll(() => listNames(page)).toEqual([batchName(1)]);
  await page.reload({ waitUntil: 'domcontentloaded' });
  await pane.open();
  await expect.poll(async () => (await listNames(page)).slice(0, 2)).toEqual([name, batchName(batchSize)]);
  await photograph('many-configurations');
  await page.keyboard.press('F5');
  await expect(picker).toBeVisible();
  await picker.getByText(workspaceName, { exact: true }).click();
  await input.fill('验收配置');
  const picks = picker.getByRole('option');
  await expect(picks.nth(0)).toContainText(batchName(batchSize));
  await expect(picks.nth(1)).toContainText(batchName(batchSize - 1));
  await input.press('Escape');
  notes.largeList = { stored: persisted.length, renderedRows, pinAfterReload: true };
}

export async function inspectPythonDebug({ page, api, owner, result }) {
  const pane = workspaceDebugPane(page);
  const picker = page.locator('.quick-input-widget');
  const input = picker.locator('input').first();
  const root = (await api('/api/v1/workspace/files/roots', {}, owner)).workspace_uri;
  const notes = result.python = { files: [], bindings: [] };
  const editor = page.locator('.editor-instance .monaco-editor:visible').first();
  const breakpoint = async (file, line, source) => {
    result.phase = 'breakpoint-' + file;
    await page.keyboard.press('Control+p');
    await input.fill(root + '/' + file);
    await picker.getByText('打开链接', { exact: true }).click();
    await expect(editor.locator('.view-lines')).toContainText(source);
    await editor.locator('.view-lines').click();
    await page.keyboard.press('Control+g');
    await input.fill(':' + line);
    await input.press('Enter');
    await expect(picker).not.toBeVisible();
    const response = page.waitForResponse(reply => reply.request().method() === 'PATCH'
      && new URL(reply.url()).pathname.endsWith('/breakpoints'));
    await page.keyboard.press('F9');
    const reply = await response;
    assert.equal(reply.status(), 200, await reply.text());
    assert((await reply.json()).data.breakpoints.some(item => item.path.endsWith(file) && item.line === line));
  };
  const select = async name => {
    await pane.menu(name, '选中以编辑断点');
    await expect(page.locator('[id="backyard.status.debugBreakpoints"] a')).toHaveAccessibleName(new RegExp('^断点：' + name + ' ·'));
  };
  const launch = async name => {
    result.phase = 'launch-' + name;
    const response = page.waitForResponse(reply => new URL(reply.url()).pathname.endsWith('/start'));
    await pane.row(name).getByRole('button', { name: '启动或附加', exact: true }).click();
    const reply = await response;
    assert.equal(reply.status(), 200, await reply.text());
    const run = (await reply.json()).data;
    notes.bindings.push(run.debugger_binding.type);
    return run;
  };
  const pause = async (file, line, source) => {
    result.phase = 'paused-' + file;
    await expect(page.locator('.debug-call-stack').getByRole('row', { name: new RegExp('行 ' + line + '，' + file + '$') })).toBeVisible();
    await expect(editor.locator('.view-lines')).toContainText(source);
    await expect(page.locator('[id="status.editor.selection"]')).toContainText(new RegExp('行\\s*' + line + '[,，]'));
  };
  const stop = async run => {
    await page.locator('.debug-toolbar .debug-stop-actions.codicon-chevron-down:visible').click();
    await page.getByRole('menuitem', { name: /^停止(?:$| )/ }).click();
    await expect.poll(async () => (await api(paths.runs + '/current?configuration_id=' + run.configuration_id, {}, owner)).status,
      { timeout: 15_000 }).toBe('exited');
  };
  await pane.open();
  await pane.create('Node', 'debug-ui.mjs');
  await select('Node');
  await breakpoint('debug-ui.mjs', 2, 'state.counter += 2');
  await pane.create('Python', 'main.py');
  await select('Python');
  await breakpoint('main.py', 3, 'answer = increment(value)');
  await breakpoint('helper.py', 2, 'result = value + 1');
  const run = await launch('Python');
  await pause('main.py', 3, 'answer = increment(value)');
  notes.files.push('main.py');
  await page.locator('.debug-toolbar .codicon-debug-continue:visible').click();
  await pause('helper.py', 2, 'result = value + 1');
  notes.files.push('helper.py');
  await page.reload({ waitUntil: 'domcontentloaded' });
  await pane.open();
  await pane.row('Python').getByRole('button', { name: '附加已有运行', exact: true }).click();
  await pause('helper.py', 2, 'result = value + 1');
  assert.equal((await api(paths.runs + '/current?configuration_id=' + run.configuration_id, {}, owner)).run_id, run.run_id);
  await page.locator('.debug-toolbar .codicon-debug-step-over:visible').click();
  await pause('helper.py', 3, 'return result');
  await stop(run);
  const node = await launch('Node');
  await pause('debug-ui.mjs', 2, 'state.counter += 2');
  await stop(node);
}
