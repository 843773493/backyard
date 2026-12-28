import { writeFile } from 'node:fs/promises';
import { execFile } from 'node:child_process';
import { promisify } from 'node:util';
import { dirname, join } from 'node:path';
import { chromium } from 'playwright';
import { expect } from 'playwright/test';
import { TestRunContext } from '../../../../harness/js/run-context.mjs';
import { testControl } from '../../../../support/e2e_control/browser_client.mjs';
import { newOperationId } from '../../../../support/operation_ids.mjs';

const base = process.env.BACKYARD_BROWSER_BASE_URL, output = process.env.BACKYARD_BROWSER_RESULT_PATH;
const screenshot = process.env.BACKYARD_BROWSER_SCREENSHOT_PATH;
const contrastPort = process.env.BACKYARD_BROWSER_CONTRAST_PORT;
if (!base || !output || !screenshot) throw new Error('Thread 大纲缺少隔离目标或产物目录');
const run = TestRunContext.fromTestFile('tests/integration/clients/web/quick_access/test_thread_outline.py');
const result = { classification: 'Integration', phase: 'prepare', pageErrors: [], history: [], searches: [], viewWrites: [], executions: [], apiReceipts: [], workspaceRequests: [],
  boundary: '真实 Gateway、正式 Workbench、canonical 产品执行及 fork；模型使用现有 model_stream，未手写历史或浏览器状态' };
const responseReads = [], responseErrors = [];
let page, failure;
try {
  const browser = await chromium.launch({ executablePath: process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH,
    headless: true, args: ['--no-sandbox', '--disable-dev-shm-usage',
      ...(contrastPort ? [`--remote-debugging-port=${contrastPort}`] : [])] });
  run.addCleanup('Chromium', () => browser.close());
  page = await browser.newPage({ viewport: { width: 1500, height: 1000 }, reducedMotion: 'reduce' });
  page.on('pageerror', error => result.pageErrors.push(String(error)));
  const historyReads = new Map();
  const requestOwner = request => ({ gateway_id: request.headers()['x-backyard-target-gateway-id'], workspace_id: request.headers()['x-backyard-workspace-id'] });
  page.on('request', request => {
    const path = new URL(request.url()).pathname;
    if (path.startsWith('/api/v1/')) result.workspaceRequests.push({ path, targetOwner: requestOwner(request) });
    if (path.endsWith('/history')) {
      const read = { path, body: request.postDataJSON(), targetOwner: requestOwner(request) };
      result.history.push(read);
      historyReads.set(request, read);
    }
    if (path.endsWith('/search')) result.searches.push(path);
    if (request.method() !== 'GET' && path.includes('/view-state')) result.viewWrites.push({ path, body: request.postDataJSON() });
  });
  page.on('requestfinished', request => {
    const read = historyReads.get(request);
    if (!read) return;
    responseReads.push((async () => {
      const response = await request.response(), body = await response.json(), header = response.headers()['x-request-id'];
      expect(body.request_id).toBeTruthy(); expect(body.request_id).toBe(header);
      read.receipt = { status: response.status(), requestId: body.request_id, header };
      if (read.body.include?.join(',') === 'input_preview' && response.ok()) {
        expect(body.data.items ?? []).toEqual([]);
        expect(body.data.internal_executions ?? []).toEqual([]);
        expect(body.data.context_notices ?? []).toEqual([]);
        expect(body.data.summaries.length).toBeLessThanOrEqual(20);
        read.latestTurn = body.data.summaries.at(-1)?.turn_id;
        for (const summary of body.data.summaries) {
          expect(summary.response_items ?? []).toEqual([]);
          expect(summary.response_preview ?? '').toBe('');
          expect(summary.tool_summary ?? []).toEqual([]);
          expect(summary.user_messages ?? []).toEqual([]);
          expect(summary.input_summary.source).toBe('user');
          expect([...summary.input_summary.preview].length).toBeLessThanOrEqual(200);
          expect(summary.input_summary).not.toHaveProperty('content');
          expect(summary.input_summary).not.toHaveProperty('metadata');
        }
      }
    })().catch(error => responseErrors.push(String(error))));
  });
  page.on('requestfailed', request => {
    const read = historyReads.get(request);
    if (!read) return;
    const failure = request.failure()?.errorText;
    if (failure === 'net::ERR_ABORTED') read.cancelled = true;
    else responseErrors.push(`${read.path}: ${failure}`);
  });
  const api = async (path, owner, body) => {
    const response = await page.evaluate(async ({ path, owner, body }) => {
      const token = (await (await fetch('/api/gateway/auth/local-credential')).json()).data.token;
      const response = await fetch(path, { method: body === undefined ? 'GET' : 'POST',
        headers: { 'X-Local-Token': token, 'Content-Type': 'application/json', ...(owner ? {
          'X-Backyard-Workspace-Id': owner.workspace_id, 'X-Backyard-Target-Gateway-Id': owner.gateway_id,
        } : {}) }, body: body === undefined ? undefined : JSON.stringify(body) });
      const payload = await response.json(), header = response.headers.get('X-Request-ID');
      if (!response.ok || !payload.request_id || payload.request_id !== header) throw new Error(JSON.stringify({ path, status: response.status, payload }));
      return { data: payload.data, receipt: { path, targetOwner: owner, status: response.status, requestId: payload.request_id, header } };
    }, { path, owner, body });
    result.apiReceipts.push(response.receipt);
    return response.data;
  };
  await page.goto(base, { waitUntil: 'domcontentloaded' });
  await expect(page.getByTestId('workspace-navigation-root-drop-target')).toBeVisible({ timeout: 30_000 });
  const health = await api('/api/gateway/health'), targets = await api('/api/gateway/workspaces');
  const owner = targets.active_workspace;
  expect(owner).toEqual({ gateway_id: health.gateway_id, workspace_id: expect.any(String) });
  expect(targets.items).toContainEqual(expect.objectContaining(owner));
  expect((await api('/api/v1/workspace', owner)).workspace_id).toBe(owner.workspace_id);
  result.owner = owner;
  const resourceUri = (session, thread) => `backyard://${owner.gateway_id}/workspace/${owner.workspace_id}/resources/session/${session}/threads/${thread}`;
  const threadSelector = (session, thread) => `section.backyard-thread[data-workspace-id="${owner.workspace_id}"][data-session-id="${session}"][data-thread-id="${thread}"]`;
  const command = (id, ...args) => page.evaluate(({ id, args }) => globalThis.workbench.commands.executeCommand(id, ...args), { id, args });
  const quick = page.locator('.quick-input-widget'), input = quick.locator('input').first();
  result.phase = 'empty-thread';
  const empty = await api('/api/v1/sessions', owner, { title: '没有记录的大纲' });
  const emptyThread = (await api(`/api/v1/sessions/${empty.session_id}/main-thread`, owner)).thread_id;
  // 不传编辑器选项，让原命令沿 IOpenerService 解析规范资源 URI。
  await command('_workbench.open', resourceUri(empty.session_id, emptyThread));
  await expect(page.locator(threadSelector(empty.session_id, emptyThread)).locator('textarea')).toBeEnabled({ timeout: 30_000 });
  await command('workbench.action.quickOpen', '@');
  await expect.poll(() => result.history.some(read => read.path.endsWith(`/threads/${emptyThread}/history`)
    && read.body.include?.join(',') === 'input_preview' && read.receipt?.status === 200)).toBe(true);
  await expect(quick.getByRole('option')).toHaveText(['无匹配项']);
  await page.keyboard.press('Escape');
  result.emptyThreadOutline = true;
  const session = await api('/api/v1/sessions', owner, { title: '大纲分页验收' });
  const main = (await api(`/api/v1/sessions/${session.session_id}/main-thread`, owner)).thread_id;
  const interactions = JSON.parse(process.env.BACKYARD_OUTLINE_INTERACTIONS);
  const send = async (thread, content) => {
    const started = performance.now();
    await testControl({ action: 'plan_model', session_id: session.session_id, thread_id: thread, interactions: [interactions.shift()] });
    const accepted = await api(`/api/v1/sessions/${session.session_id}/threads/${thread}/messages`, owner,
      { operation_id: newOperationId(), message: { content }, run: {} });
    await expect.poll(async () => {
      const job = await api(`/api/v1/jobs/${accepted.job_id}`, owner);
      if (['failed', 'cancelled', 'timed_out', 'execution_lost'].includes(job.status)) throw new Error(JSON.stringify(job));
      return job.status;
    // TODO：独立量化长历史执行准备的增长成本；这不是大纲交互的等待期限。
    }, { timeout: 60_000 }).toBe('completed');
    result.executions.push({ thread, turn: accepted.turn_id, job: accepted.job_id, elapsedMs: performance.now() - started });
    return accepted;
  };
  await send(main, '共同起点😀 $(warning)');
  const source = await api(`/api/v1/sessions/${session.session_id}/fork-source-point`, owner);
  const fork = await api(`/api/v1/sessions/${session.session_id}/fork-context`, owner, {
    idempotency_key: 'thread-outline-child', source_uri: source.source_uri, source_view_id: source.source_view_id,
    source_view_revision: source.source_view_revision, anchor_item_id: source.anchor_item_id,
    target_container_uri: source.child_container_uri, mode: 'view_prefix_fork', creation_kind: 'new_child_thread',
  });
  const child = fork.thread_id;
  result.phase = 'generate-product-history';
  const longMessage = 'child 大纲消息 06 请检查这份报告中的链接，确认长地址可以在预览内换行。https://example.org/' + 'report-'.repeat(14);
  for (let index = 1; index <= 22; index++) await send(child, index === 6 ? longMessage : `child 大纲消息 ${String(index).padStart(2, '0')}`);
  await send(main, '仅 main 可见的后续消息');
  const uri = resourceUri(session.session_id, child);
  await command('_workbench.open', uri);
  const groups = page.locator('.editor-group-container');
  const firstPane = groups.first().locator(threadSelector(session.session_id, child));
  await expect(firstPane.locator('textarea')).toBeEnabled({ timeout: 30_000 });
  await expect(firstPane).toContainText('child 大纲消息 22');
  await command('workbench.action.splitEditorRight');
  await expect(groups).toHaveCount(2);
  const secondPane = groups.nth(1).locator(threadSelector(session.session_id, child));
  await expect(secondPane.locator('textarea')).toBeEnabled({ timeout: 30_000 });
  await expect(secondPane).toContainText('child 大纲消息 22');
  const viewport = pane => pane.locator('[data-virtuoso-scroller]');
  const position = pane => viewport(pane).evaluate(element => {
    const anchor = [...element.querySelectorAll('[data-turn-id]')].find(item => item.getBoundingClientRect().bottom > element.getBoundingClientRect().top);
    return { top: element.scrollTop, bottomGap: element.scrollHeight - element.clientHeight - element.scrollTop, anchor: anchor?.dataset.turnId,
      offset: anchor ? element.getBoundingClientRect().top - anchor.getBoundingClientRect().top : 0 };
  });
  // 使用真实滚轮建立原生编辑器位置，稍后切换标签验证 memento 恢复。
  await viewport(secondPane).hover();
  await expect.poll(async () => {
    const current = await position(secondPane);
    return current.top > 100 && Math.abs(current.bottomGap) < 2;
  }).toBe(true);
  const originalFirst = await position(firstPane);
  await expect(async () => {
    if ((await position(secondPane)).bottomGap <= 100) await page.mouse.wheel(0, -420);
    await expect.poll(async () => (await position(secondPane)).bottomGap, { timeout: 1000 }).toBeGreaterThan(100);
  }).toPass({ timeout: 8000 });
  // 滚轮先改变 scrollTop，虚拟列表随后才挂载新窗口中的轮次。
  await expect.poll(async () => (await position(secondPane)).anchor).toBeTruthy();
  const originalSecond = await position(secondPane);
  result.phase = 'outline-page-preview';
  const before = result.history.length, writes = result.viewWrites.length;
  await command('workbench.action.quickOpen', '@');
  await expect(quick).toContainText('已载入 20 轮，更早历史未载入');
  await expect(quick).not.toContainText('共同起点');
  await expect(quick).not.toContainText('仅 main 可见');
  const outlineReads = () => result.history.slice(before).filter(read => read.body.include?.join(',') === 'input_preview');
  expect(outlineReads()).toHaveLength(1);
  await input.fill('@共同起点');
  await expect(quick).toContainText('加载更早轮次');
  const historyPattern = `**/threads/${child}/history`;
  const invalidCursor = async route => {
    const body = route.request().postDataJSON();
    await route.continue({ postData: JSON.stringify(body.direction === 'before' ? { ...body, cursor: 'invalid-outline-cursor' } : body) });
  };
  await page.route(historyPattern, invalidCursor);
  try {
    await quick.getByRole('option', { name: /加载更早轮次/ }).click();
    await expect(quick).toContainText('历史读取失败');
    await expect(quick).not.toContainText('本次历史已覆盖');
  } finally { await page.unroute(historyPattern, invalidCursor); }
  await quick.getByRole('option', { name: /加载更早轮次/ }).click();
  // 重读时覆盖文案仍是旧页；等待原加载状态结束后，才能明确请求下一页。
  await expect(quick.getByRole('option', { name: /加载更早轮次/ })).toContainText('加载更早轮次');
  await expect(quick).toContainText('已载入 20 轮，更早历史未载入');
  await quick.getByRole('option', { name: /加载更早轮次/ }).click();
  await expect(quick).toBeVisible();
  await expect(quick).toContainText('共同起点');
  await expect(quick).toContainText('已载入 23 轮，本次历史已覆盖');
  expect(outlineReads()).toHaveLength(4);
  expect(outlineReads().map(read => read.body.direction)).toEqual(['tail', 'before', 'tail', 'before']);
  expect(outlineReads()[3].body.cursor).toBeTruthy();
  result.coverageAndExplicitPage = true;
  await page.keyboard.press('ArrowDown');
  await expect(secondPane.locator('article.chat-turn[data-turn-id]').filter({ hasText: '共同起点😀 $(warning)' })).toBeInViewport();
  const preview = await position(secondPane);
  expect(preview.anchor).not.toBe(originalSecond.anchor);
  expect((await position(firstPane)).anchor).toBe(originalFirst.anchor);
  expect(result.viewWrites.length).toBe(writes);
  await page.keyboard.press('Escape');
  await expect(quick).not.toBeVisible();
  await expect.poll(async () => (await position(secondPane)).anchor).toBe(originalSecond.anchor);
  await expect.poll(async () => Math.abs((await position(secondPane)).offset - originalSecond.offset)).toBeLessThan(2);
  expect((await position(firstPane)).anchor).toBe(originalFirst.anchor);
  result.phase = 'outline-layout';
  await command('outline.focus');
  const row = page.locator('.backyard-outline-row').filter({ hasText: 'child 大纲消息 06' });
  await expect(row).toHaveCount(1);
  const hover = page.locator('.backyard-outline-hover:visible');
  const checkPreview = async () => {
    await row.hover();
    await expect(hover.locator('div').last()).toHaveText(longMessage);
    const inset = await row.evaluate(el => el.firstElementChild.getBoundingClientRect().left - el.closest('.monaco-list-row').getBoundingClientRect().left);
    expect(inset).toBe(8);
    const [heading, body] = await hover.locator('div').evaluateAll(nodes => nodes.map(node => node.getBoundingClientRect().toJSON()));
    expect(body.top).toBeGreaterThanOrEqual(heading.bottom);
    expect(body.left).toBe(heading.left);
    expect(body.width).toBeGreaterThan(240);
    expect(await hover.evaluate(el => el.scrollWidth <= el.clientWidth)).toBe(true);
    return { inset, heading, body };
  };
  if (contrastPort) {
    for (const [theme, scheme] of [['Light Modern', 'vs'], ['Dark Modern', 'vs-dark']]) {
      const select = command('workbench.action.selectTheme');
      await input.fill(theme);
      await quick.locator('.monaco-list-row').filter({ hasText: theme }).first().click();
      await select;
      await expect(page.locator('.monaco-workbench').first()).toHaveClass(new RegExp(`(?:^| )${scheme}(?: |$)`));
      result.previewLayout = await checkPreview();
      await page.screenshot({ path: join(dirname(output), `outline-${scheme}.png`) });
      const { stdout, stderr } = await promisify(execFile)('bun', ['run', 'check:theme-contrast', '--', page.url(),
        '--cdp', `http://127.0.0.1:${contrastPort}`, '--selector', '.backyard-outline-hover, .backyard-outline-row'], { timeout: 25000 });
      await writeFile(join(dirname(output), `outline-${scheme}.log`), stdout + stderr);
    }
  } else result.previewLayout = await checkPreview();
  await page.mouse.move(0, 0);
  await expect(hover).toBeHidden();
  result.phase = 'restore-editor';
  await command('workbench.action.files.newUntitledFile');
  await expect(secondPane).not.toBeVisible();
  await command('_workbench.open', uri);
  await expect(secondPane.locator('textarea')).toBeEnabled();
  await expect.poll(async () => (await position(secondPane)).anchor).toBe(originalSecond.anchor);
  await expect.poll(async () => Math.abs((await position(secondPane)).offset - originalSecond.offset)).toBeLessThan(2);
  result.previewNotPersisted = true;
  result.previewRestored = result.groupsIsolated = true;

  result.phase = 'accept-unmounted-turn';
  await command('workbench.action.quickOpen', '@child 大纲消息 05');
  const match = quick.getByRole('option', { name: /child 大纲消息 05/ });
  await expect(match).toHaveCount(1);
  await page.keyboard.press('Enter');
  await expect(quick).not.toBeVisible();
  await expect(secondPane.getByRole('status').filter({ hasText: '已定位指定轮次' })).toHaveText('已定位指定轮次');
  await expect.poll(async () => viewport(secondPane).evaluate(element => [...element.querySelectorAll('[data-turn-id]')].some(item => {
    const bounds = item.getBoundingClientRect(), view = element.getBoundingClientRect();
    return item.textContent.includes('child 大纲消息 05') && bounds.bottom > view.top && bounds.top < view.bottom;
  }))).toBe(true);
  expect((await position(firstPane)).anchor).toBe(originalFirst.anchor);
  result.unloadedTurnAccepted = true;
  result.phase = 'outline-context-menu';
  await command('outline.focus');
  const beforeMenu = await position(secondPane);
  await row.click({ button: 'right' });
  const menu = page.locator('.backyard-chat-item-menu:visible').first();
  await expect(menu).toContainText('跳转到最终回复');
  await expect(menu).toContainText('复制输入内容');
  await expect(menu).toContainText('从此处分支');
  expect((await position(secondPane)).anchor).toBe(beforeMenu.anchor);
  await page.keyboard.press('Escape');
  await row.click();
  await expect(row).toHaveClass(/reading/);
  await expect(secondPane.locator('article.chat-turn').filter({ hasText: 'child 大纲消息 06' })).toBeInViewport();
  await page.keyboard.press('Shift+F10');
  await expect(menu).toContainText('在侧边打开');
  // Workbench 菜单在打开 100 ms 后才绑定 mouseup，避免触发右键释放时误选。
  await menu.getByText('跳转到最终回复', { exact: true }).click({ delay: 120 });
  await expect(secondPane.getByText(/已完成第 6 次执行/).first()).toBeInViewport();
  await page.context().grantPermissions(['clipboard-read', 'clipboard-write'], { origin: new URL(base).origin });
  await row.click({ button: 'right' });
  await menu.getByText('复制输入内容', { exact: true }).click({ delay: 120 });
  await expect.poll(() => page.evaluate(() => navigator.clipboard.readText())).toBe(longMessage);
  for (const [label, mode] of [['本轮开始前', 'before'], ['包含本轮最终回复', 'inclusive']]) {
    await row.click({ button: 'right' });
    await menu.getByText('从此处分支', { exact: true }).hover();
    const preflight = page.waitForResponse(response => new URL(response.url()).pathname.endsWith('/fork-source-point'), { timeout: 10000 });
    await page.getByRole('menuitem', { name: label, exact: true }).click({ delay: 120 });
    const response = await preflight;
    expect(response.ok()).toBe(true);
    expect((await response.json()).data.resource_anchor_mode).toBe(mode);
    const dialog = page.getByRole('dialog', { name: '创建上下文分支' });
    await expect(dialog.getByRole('button', { name: '创建分支', exact: true })).toBeEnabled();
    await dialog.getByRole('button', { name: '取消', exact: true }).click();
    await expect(dialog).not.toBeVisible();
  }
  result.outlineMenu = true;
  result.phase = 'outline-live-turn';
  await command('outline.focus');
  const readsAtRest = outlineReads().length;
  const live = await send(child, '正在阅读历史时收到新消息');
  await expect.poll(() => outlineReads().at(-1)?.latestTurn, { timeout: 15000 }).toBe(live.turn_id);
  await command('outline.focus');
  await page.keyboard.press('End');
  await expect(page.locator('.backyard-outline-row').filter({ hasText: '正在阅读历史时收到新消息' })).toHaveCount(1, { timeout: 15000 });
  expect(outlineReads().length - readsAtRest).toBeLessThanOrEqual(3);
  result.liveOutline = true;
  result.phase = 'narrow-outline';
  await page.keyboard.press('Home');
  await command('workbench.action.decreaseViewSize');
  await command('workbench.action.decreaseViewSize');
  await expect.poll(() => row.evaluate(el => el.clientWidth)).toBeLessThan(210);
  result.narrowLayout = await checkPreview();
  await page.screenshot({ path: join(dirname(output), 'outline-narrow.png') });
  result.noBusinessSearch = result.searches.length === 0;
  await expect.poll(() => responseReads.length + result.history.filter(read => read.cancelled).length).toBe(historyReads.size);
  await Promise.all(responseReads);
  expect(responseErrors).toEqual([]);
  for (const read of result.workspaceRequests) expect(read.targetOwner).toEqual(owner);
  result.preciseChildHistory = result.history.slice(before).every(read => read.path.includes(`/threads/${child}/history`)
    && read.targetOwner.gateway_id === owner.gateway_id && read.targetOwner.workspace_id === owner.workspace_id
    && (read.cancelled || read.receipt?.requestId && read.receipt.requestId === read.receipt.header));
  result.threads = { sessionId: session.session_id, main, child };
  result.resourceUri = uri;

  result.phase = 'complete';
} catch (error) {
  failure = error;
  result.error = String(error.stack ?? error);
  if (page) {
    result.quickInput = await page.locator('.quick-input-widget').ariaSnapshot().catch(() => '浮层已关闭');
    result.threadSnapshots = await page.locator('section.backyard-thread').evaluateAll(panes => panes.map(pane => ({
      thread: pane.dataset.threadId, text: pane.textContent.slice(-2500),
    })));
    await page.screenshot({ path: screenshot }).catch(error => { result.screenshotError = String(error); });
  }
} finally {
  try { await writeFile(output, JSON.stringify(result, null, 2)); }
  catch (error) { failure = failure ? new AggregateError([failure, error], '大纲验收与结果保存均失败') : error; }
  try { await run.close(); }
  catch (error) { failure = failure ? new AggregateError([failure, error], '大纲验收与清理均失败') : error; }
}
if (failure) throw failure;
