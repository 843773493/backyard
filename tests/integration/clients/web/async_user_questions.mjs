import { execFileSync } from 'node:child_process';
import { writeFile } from 'node:fs/promises';
import { join } from 'node:path';
import { chromium } from 'playwright';
import { expect } from 'playwright/test';
import { planChatCalls, testControl } from '../../../support/e2e_control/browser_client.mjs';
import { observeRealtime } from '../../../support/workbench/realtime.mjs';

const artifacts = process.env.BACKYARD_BROWSER_ARTIFACT_ROOT;
if (!artifacts) throw new Error('必须设置浏览器产物目录');
const stopSessionCdpPort = process.env.BACKYARD_BROWSER_STOP_SESSION_CDP_PORT;
const questionsCdpPort = process.env.BACKYARD_BROWSER_QUESTIONS_CDP_PORT;
const cdpPort = stopSessionCdpPort ?? questionsCdpPort;
const result = { phase: 'bootstrap', pageErrors: [], receipts: [], reads: [], boundary: '真实 Workbench/Gateway/Backend；仅上游模型使用精确回放与响应 barrier' };
const browser = await chromium.launch({ executablePath: process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH,
  headless: true, args: ['--no-sandbox', '--disable-dev-shm-usage',
    ...(cdpPort ? [`--remote-debugging-port=${cdpPort}`] : [])] });
const page = await browser.newPage({ viewport: { width: 1280, height: 900 } });
const realtime = observeRealtime(page);
page.on('pageerror', error => result.pageErrors.push(String(error)));
page.on('request', request => { if (request.method() === 'GET' && /\/questions$/.test(new URL(request.url()).pathname)) result.reads.push(request.url()); });
let gate;
async function runScenario() {
  await page.goto(process.env.BACKYARD_BROWSER_BASE_URL, { waitUntil: 'domcontentloaded' });
  await expect(page.locator('.native-session-navigation')).toBeVisible({ timeout: 30_000 });
  const apiRoot = process.env.BACKYARD_BROWSER_BASE_URL;
  const credential = await page.request.get(apiRoot + '/api/gateway/auth/local-credential');
  expect(credential.ok()).toBe(true);
  const { data: { token } } = await credential.json();
  const api = async (path, init = {}) => {
    const response = await page.request.fetch(apiRoot + path, {
      method: init.method, data: init.body,
      headers: { 'Content-Type': 'application/json', 'X-Local-Token': token, ...init.headers },
    });
    const body = await response.json(), header = response.headers()['x-request-id'];
    if (!response.ok() || body.code !== 0 || !body.request_id || body.request_id !== header) {
      throw new Error(JSON.stringify({ path, status: response.status(), body }));
    }
    result.receipts.push({ path, status: response.status(), requestId: body.request_id, header });
    return body.data;
  };
  const health = await api('/api/gateway/health'), workspaces = await api('/api/gateway/workspaces');
  const owner = workspaces.active_workspace;
  expect(owner.gateway_id).toBe(health.gateway_id);
  const headers = { 'X-Backyard-Target-Gateway-Id': owner.gateway_id, 'X-Backyard-Workspace-Id': owner.workspace_id };
  expect((await api('/api/v1/workspace', { headers })).workspace_id).toBe(owner.workspace_id);
  const session = await api('/api/v1/sessions', { method: 'POST', headers, body: JSON.stringify({ title: '异步留言与用户消息顺序' }) });
  const thread = await api(`/api/v1/sessions/${session.session_id}/main-thread`, { headers });
  const base = `/api/v1/sessions/${session.session_id}`, questions = `${base}/threads/${thread.thread_id}/questions`;
  result.owner = { ...owner, session_id: session.session_id, thread_id: thread.thread_id };
  const sessionButton = target => target.locator(`.native-session-navigation button[data-session-id="${session.session_id}"]`);
  const sessionTab = target => target.locator('.tabs-container').getByRole('tab', { name: /异步留言与用户消息顺序/ });
  const tabDot = target => sessionTab(target).locator('.session-status-unread');
  const sidebarDot = target => sessionButton(target).locator('..').locator('.session-status-icon.session-status-unread');
  await sessionButton(page).click({ timeout: 30_000 });
  const surface = page.locator(`section.backyard-thread[data-session-id="${session.session_id}"][data-thread-id="${thread.thread_id}"]`);
  const composer = surface.locator('[data-testid="composer-input"]');
  await expect(composer).toBeEnabled({ timeout: 30_000 });
  const send = async (text, queued = false) => {
    await expect(composer).toBeEnabled({ timeout: 30_000 });
    await composer.fill(text);
    await expect(composer).toHaveValue(text);
    const button = surface.getByTestId('composer-send');
    await expect(button).toBeEnabled();
    await page.bringToFront();
    let action;
    if (queued) {
      await button.press('Shift+F10');
      const queue = page.getByRole('menuitem', { name: '排队', exact: true });
      await expect(queue).toBeVisible();
      await expect(queue).toBeEnabled();
      action = () => queue.press('Enter');
    } else {
      await expect(button).toHaveAttribute('aria-label', '发送消息');
      action = () => composer.press('Enter');
    }
    const [response] = await Promise.all([
      page.waitForResponse(response => response.request().method() === 'POST'
        && new URL(response.url()).pathname.endsWith(`/threads/${thread.thread_id}/messages`)),
      action(),
    ]);
    expect(response.ok()).toBe(true);
    const body = await response.json();
    result.receipts.push({ path: new URL(response.url()).pathname, body });
    return body.data;
  };
  if (stopSessionCdpPort) {
    result.phase = 'idle-session-stop';
    const stop = page.getByRole('menuitem', { name: '停止会话', exact: true });
    const primaryAction = surface.getByTestId('composer-send');
    const showExecutionMenu = async () => {
      await page.bringToFront();
      await expect(primaryAction).toHaveAttribute('aria-haspopup', 'menu');
      // 文本为空时主发送动作禁用，右键菜单仍能发起会话停止。
      await primaryAction.click({ button: 'right', force: true });
      await expect(stop).toBeEnabled();
    };
    const stopSession = async () => {
      await showExecutionMenu();
      // 原生菜单用自身的当前项派发按键，不能直接把 Enter 发给未选中的 DOM 行。
      for (let step = 0; step < 5 && !await stop.evaluate(node => node === node.ownerDocument.activeElement); step++) {
        await page.keyboard.press('ArrowDown');
      }
      await expect(stop).toBeFocused();
      const [response] = await Promise.all([
        page.waitForResponse(response => response.request().method() === 'POST'
          && new URL(response.url()).pathname === '/api/v1/jobs/control'),
        page.keyboard.press('Enter'),
      ]);
      expect(response.ok(), await response.text()).toBe(true);
      return response;
    };
    const initialTheme = await page.locator('.monaco-workbench.vs-dark').isVisible() ? 'vs-dark' : 'vs';
    for (const theme of [initialTheme, initialTheme === 'vs-dark' ? 'vs' : 'vs-dark']) {
      if (theme !== initialTheme) {
        await page.evaluate(() => globalThis.workbench.commands.executeCommand('workbench.action.toggleLightDarkThemes'));
      }
      await expect(page.locator(`.monaco-workbench.${theme}`)).toBeVisible();
      await showExecutionMenu();
      await stop.hover();
      const tooltip = page.locator('.monaco-hover').filter({ hasText: '释放对共享资源的使用' });
      await expect(tooltip).toBeVisible();
      await expect(tooltip).toContainText('保留已排队的用户消息');
      const scan = execFileSync('bun', ['run', 'check:theme-contrast', '--', page.url(), '--cdp',
        `http://127.0.0.1:${stopSessionCdpPort}`, '--selector', '.monaco-hover'], {
        encoding: 'utf8', timeout: 25000,
      });
      await writeFile(join(artifacts, `stop-session-contrast-${theme}.log`), scan);
      expect(scan).toMatch(/已判定 [1-9]\d* 项，警告 0 项/);
      await page.keyboard.press('Escape');
      if (await stop.isVisible()) await page.keyboard.press('Escape');
      await expect(stop).toBeHidden();
    }
    const stopResponse = await stopSession();
    expect(stopResponse.request().postDataJSON()).toEqual({ action: 'stop', expected_execution_id: null });
    result.idleSessionStop = { requestId: stopResponse.headers()['x-request-id'] };

    result.phase = 'stop-with-queued-input';
    const [heldStop] = await planChatCalls(session.session_id, thread.thread_id, [
      { label: 'stop-with-queued-input', text: '该执行应被停止。' },
    ], 'browser-chat-tool-loop-stub', process.env.BACKYARD_BROWSER_MODEL_ENDPOINT);
    gate = heldStop;
    await testControl({ action: 'arm', operation_id: gate, phase: 'model.response_ready' });
    await send('停止会话时应结束此执行');
    await testControl({ action: 'acknowledged', operation_id: gate, phase: 'model.response_ready' });
    const queued = await send('停止后保留这条排队消息', true);
    expect(queued.disposition).toBe('queued');
    const stoppedWithQueue = await stopSession();
    expect(stoppedWithQueue.request().postDataJSON()).toMatchObject({ action: 'stop', expected_execution_id: expect.any(String) });
    const pending = await api(`${base}/pending-requests?thread_id=${thread.thread_id}`, { headers });
    expect(pending.requests).toMatchObject([{ message_id: queued.message_id, content: '停止后保留这条排队消息' }]);
    result.preservedPendingStop = { requestId: stoppedWithQueue.headers()['x-request-id'], messageId: queued.message_id };
    result.phase = 'complete';
    return;
  }
  // 第二个独立工作台只观察工作区。仅模拟页面退到后台和用户点击系统横幅。
  let observer;
  if (questionsCdpPort) {
    result.phase = 'notification-preferences';
    observer = await browser.newPage({ viewport: { width: 1152, height: 800 }, hasTouch: true });
    observer.on('pageerror', error => result.pageErrors.push(String(error)));
    await observer.context().grantPermissions(['notifications'], { origin: new URL(apiRoot).origin });
    await observer.addInitScript(() => {
      globalThis.alertsReceived = [];
      globalThis.Notification = new Proxy(Notification, {
        construct(target, args) {
          const alert = new target(...args);
          globalThis.alertsReceived.push(alert);
          return alert;
        },
      });
    });
    await observer.goto(apiRoot + '/?notification-test', { waitUntil: 'domcontentloaded' });
    await expect(sessionButton(observer)).toBeVisible({ timeout: 30_000 });
    await expect(sessionTab(observer)).toHaveCount(0);
    await observer.evaluate(async () => { await globalThis.workbench.commands.executeCommand('workbench.action.openSettings'); });
    const settings = observer.locator('.settings-editor.backyard-settings:visible');
    await settings.locator('.settings-toc-container').getByText('通知', { exact: true }).click();
    const replies = settings.getByRole('checkbox', { name: '显示新回复通知' });
    const messages = settings.getByRole('checkbox', { name: '显示 Agent 留言通知' });
    const sound = settings.getByRole('checkbox', { name: '播放通知声音' });
    for (const checkbox of [replies, messages, sound]) await expect(checkbox).toBeChecked();
    await replies.click();
    await expect(replies).not.toBeChecked();
    await messages.click();
    await expect(sound).toBeDisabled();
    await messages.click();
    await expect(sound).toBeEnabled();
    await sound.click();
    await expect(sound).not.toBeChecked();
    const initial = await observer.locator('.monaco-workbench.vs-dark').isVisible() ? 'vs-dark' : 'vs';
    for (const theme of [initial, initial === 'vs-dark' ? 'vs' : 'vs-dark']) {
      if (theme !== initial) await observer.evaluate(() => globalThis.workbench.commands.executeCommand('workbench.action.toggleLightDarkThemes'));
      await expect(observer.locator(`.monaco-workbench.${theme}`)).toBeVisible();
      await expect(messages).toBeVisible();
      await settings.locator('.settings-form-content').screenshot({ path: join(artifacts, `notification-${theme}.png`) });
      const scan = execFileSync('bun', ['run', 'check:theme-contrast', '--', observer.url(), '--cdp',
        `http://127.0.0.1:${questionsCdpPort}`, '--selector', '.settings-management-body > .backyard-react-surface >> .settings-form-content'], { encoding: 'utf8', timeout: 25000 });
      await writeFile(join(artifacts, `notification-contrast-${theme}.log`), scan);
      expect(scan).toMatch(/已判定 [1-9]\d* 项，警告 0 项/);
    }
    await observer.evaluate(() => globalThis.workbench.commands.executeCommand('workbench.action.closeModalEditor'));
    await observer.evaluate(() => {
      Object.defineProperty(document, 'visibilityState', { configurable: true, value: 'hidden' });
      document.dispatchEvent(new Event('visibilitychange'));
    });
  }
  await planChatCalls(session.session_id, thread.thread_id, [
    { label: 'questions', calls: [{ id: 'q1', name: 'ask_user_async', arguments: { markdown: '**部署环境**\n\n请确认测试或生产环境。' } },
      { id: 'q2', name: 'ask_user_async', arguments: { markdown: '**日志保留**\n\n请确认保留周期。' } },
      { id: 'q3', name: 'ask_user_async', arguments: { markdown: '**维护窗口**\n\n请确认开始时间。' } }] },
    { label: 'continue', text: '我已留下问题，继续独立工作。' },
  ], 'browser-chat-tool-loop-stub', process.env.BACKYARD_BROWSER_MODEL_ENDPOINT);
  result.phase = 'ask';
  await send('继续工作，有问题请留言');
  const trigger = surface.locator('[data-status-section="questions"]');
  await expect(trigger).toHaveText('留言 3', { timeout: 30_000 });
  await expect(tabDot(page)).toBeVisible();
  await expect(sidebarDot(page)).toBeVisible();
  await expect(sessionTab(page)).toHaveAccessibleName(/留言 3/);
  await expect.poll(() => [...realtime.active.keys()].filter(request => request.path === questions + '/events').length).toBe(1);
  await sessionTab(page).click();
  await expect(tabDot(page)).toBeVisible();
  await expect(trigger).toHaveAttribute('aria-expanded', 'false');
  result.collapsedBodyReads = result.reads.length;
  expect(result.collapsedBodyReads).toBe(0);
  if (observer) {
    result.phase = 'notification-click';
    await expect.poll(() => observer.evaluate(() => globalThis.alertsReceived.length)).toBe(1);
    await expect(sessionTab(observer)).toHaveCount(0);
    result.alerts = await observer.evaluate(() => globalThis.alertsReceived.map(({ title, body, silent }) => ({ title, body, silent })));
    expect(result.alerts).toEqual([{ title: 'Agent 有新留言', body: session.title, silent: true }]);
    await observer.bringToFront();
    await observer.evaluate(() => {
      delete document.visibilityState;
      document.dispatchEvent(new Event('visibilitychange'));
      globalThis.alertsReceived[0].dispatchEvent(new Event('click'));
    });
    await expect(sessionTab(observer)).toHaveAccessibleName(/留言 3/, { timeout: 30_000 });
    const opened = observer.locator(`section.backyard-thread[data-session-id="${session.session_id}"][data-thread-id="${thread.thread_id}"]`);
    const questionButton = opened.locator('[data-status-section="questions"]');
    try {
      await expect(questionButton).toHaveAttribute('aria-expanded', 'true', { timeout: 20_000 });
      await expect(opened.locator('.composer-question')).toHaveCount(3, { timeout: 10_000 });
      await expect(opened.locator('.composer-question-actions').first()).toHaveCSS('opacity', '1');
      await expect(opened.locator('.composer-question-meta time').first()).toHaveCSS('opacity', '1');
    } finally {
      await observer.screenshot({ path: join(artifacts, 'notification-open.png') });
    }
    await questionButton.click();
    await expect(questionButton).toHaveAttribute('aria-expanded', 'false');
    await expect.poll(() => observer.evaluate(() => globalThis.alertsReceived.length)).toBe(1);
    await observer.context().close();
    await page.bringToFront();
  }
  await trigger.click();
  await expect(surface.locator('.composer-question')).toHaveCount(3);
  await expect(surface.locator('.composer-question strong')).toHaveCount(3);
  const question = surface.locator('.composer-question').filter({ hasText: '请确认测试或生产环境。' });
  await expect(question.locator('.chat-markdown')).toHaveCSS('user-select', 'text');
  await expect(question.locator('.chat-markdown')).not.toContainText('部署环境');
  await expect(question.locator('.composer-question-heading strong')).toHaveText('部署环境');
  const timestamp = question.locator('.composer-question-meta time');
  const actions = question.locator('.composer-question-actions');
  await expect(timestamp).toHaveText(/^\d{2}:\d{2}$/);
  await expect(timestamp).toHaveCSS('opacity', '1');
  await expect(actions).toHaveCSS('opacity', '0');
  const title = await question.locator('strong').boundingBox();
  const time = await timestamp.boundingBox();
  const row = await question.boundingBox();
  expect(Math.abs(row.x + row.width - time.x - time.width)).toBeLessThan(1);
  expect(Math.abs(title.y + title.height / 2 - time.y - time.height / 2)).toBeLessThan(2);
  await question.hover();
  await expect(actions).toHaveCSS('opacity', '1');
  await expect(timestamp).toHaveCSS('opacity', '0');
  const buttons = await actions.boundingBox();
  expect(Math.abs(buttons.x + buttons.width - time.x - time.width)).toBeLessThan(1);
  expect(await question.locator('strong').boundingBox()).toEqual(title);
  expect(await question.boundingBox()).toEqual(row);
  await surface.locator('.composer-questions').screenshot({ path: join(artifacts, 'questions-compact.png') });
  await composer.hover();
  await expect(timestamp).toHaveCSS('opacity', '1');
  await expect(actions).toHaveCSS('opacity', '0');
  await question.focus();
  await expect(actions).toHaveCSS('opacity', '1');
  await expect(timestamp).toHaveCSS('opacity', '0');
  await page.context().grantPermissions(['clipboard-read', 'clipboard-write']);
  await question.getByRole('button', { name: '复制', exact: true }).press('Enter');
  await expect.poll(() => page.evaluate(() => navigator.clipboard.readText())).toBe('**部署环境**\n\n请确认测试或生产环境。');
  await expect(tabDot(page)).toBeVisible();
  await page.screenshot({ path: join(artifacts, 'questions.png') });
  await question.locator('strong').hover();
  const hover = page.locator('.monaco-hover:visible').filter({ hasText: '发送时间' });
  await expect(hover).toContainText('部署环境');
  await expect(hover).toContainText(await timestamp.getAttribute('aria-label'));
  await composer.fill('已有草稿');
  await question.click({ button: 'right' });
  const quoteAction = page.getByRole('menuitem', { name: '引用到输入框', exact: true });
  await expect(quoteAction).toBeEnabled();
  await expect(page.getByRole('menuitem', { name: '删除这条留言', exact: true })).toBeEnabled();
  // Workbench 菜单的鼠标释放监听在打开 100ms 后启用，避免误触。
  await quoteAction.click({ delay: 120 });
  await expect(quoteAction).toBeHidden();
  await expect(composer).toHaveValue('已有草稿\n> **部署环境**\n> \n> 请确认测试或生产环境。\n\n');
  await expect(composer).toBeFocused();
  await composer.fill('');
  await page.evaluate(() => navigator.clipboard.writeText(''));
  await question.press('Shift+F10');
  await expect(quoteAction).toBeFocused();
  await page.keyboard.press('ArrowDown');
  await expect(page.getByRole('menuitem', { name: '复制留言', exact: true })).toBeFocused();
  await page.keyboard.press('Enter');
  await expect(composer).toHaveValue('');
  await expect.poll(() => page.evaluate(() => navigator.clipboard.readText())).toBe('**部署环境**\n\n请确认测试或生产环境。');
  if (questionsCdpPort) {
    const initialTheme = await page.locator('.monaco-workbench.vs-dark').isVisible() ? 'vs-dark' : 'vs';
    const toggleTheme = () => page.evaluate(() => globalThis.workbench.commands.executeCommand('workbench.action.toggleLightDarkThemes'));
    for (const theme of [initialTheme, initialTheme === 'vs-dark' ? 'vs' : 'vs-dark']) {
      if (theme !== initialTheme) await toggleTheme();
      await expect(page.locator(`.monaco-workbench.${theme}`)).toBeVisible();
      const scan = execFileSync('bun', ['run', 'check:theme-contrast', '--', page.url(), '--cdp',
        `http://127.0.0.1:${questionsCdpPort}`, '--selector', '.backyard-thread > .backyard-react-surface >> .composer-question'], {
        encoding: 'utf8', timeout: 25000,
      });
      await writeFile(join(artifacts, `questions-contrast-${theme}.log`), scan);
      await question.click({ button: 'right' });
      await quoteAction.hover();
      await page.screenshot({ path: join(artifacts, `questions-menu-${theme}.png`), animations: 'disabled' });
      const menuScan = execFileSync('bun', ['run', 'check:theme-contrast', '--', page.url(), '--cdp',
        `http://127.0.0.1:${questionsCdpPort}`, '--selector', '.backyard-chat-item-menu .monaco-menu'], { encoding: 'utf8', timeout: 25000 });
      await writeFile(join(artifacts, `questions-menu-contrast-${theme}.log`), menuScan);
      for (const report of [scan, menuScan]) expect(report).toMatch(/已判定 [1-9]\d* 项，警告 0 项/);
      await page.keyboard.press('Escape');
      await expect(quoteAction).toBeHidden();
    }
    await toggleTheme();
  }
  await page.reload({ waitUntil: 'domcontentloaded' });
  await expect(trigger).toHaveText('留言 3', { timeout: 30_000 });
  await expect(tabDot(page)).toBeVisible();
  await expect(trigger).toHaveAttribute('aria-expanded', 'false');
  await trigger.click();
  await expect(surface.locator('.composer-question')).toHaveCount(3);
  await surface.locator('.composer-question').first().hover();
  await surface.locator('.composer-question').first().getByRole('button', { name: '删除这条留言' }).click();
  await expect(surface.locator('.composer-question')).toHaveCount(2);
  await expect(sessionTab(page)).toHaveAccessibleName(/留言 2/);
  result.questionsAfterDelete = (await api(questions, { headers })).count;
  await trigger.click();
  result.phase = 'queue';
  const planned = await planChatCalls(session.session_id, thread.thread_id, [
    { label: 'holding', text: '当前执行完成。' }, { label: 'b', text: 'B处理完成。' }, { label: 'a', text: 'A处理完成。' },
    { label: 'claimed', text: '已领取的消息处理完成。' },
  ], 'browser-chat-tool-loop-stub', process.env.BACKYARD_BROWSER_MODEL_ENDPOINT);
  gate = planned[0];
  await testControl({ action: 'arm', operation_id: gate, phase: 'model.response_ready' });
  await send('先完成当前执行');
  await testControl({ action: 'acknowledged', operation_id: gate, phase: 'model.response_ready' });
  await expect(tabDot(page)).toBeVisible();
  const rows = surface.locator('.chat-pending-composer-item');
  const status = surface.locator('.thread-status');
  const queueTrigger = status.locator('button[data-status-section=queue]');
  const withdrawAll = page.getByRole('menuitem', { name: '撤回全部排队消息', exact: true });
  const queuePath = `${base}/pending-requests`;
  const pendingRow = id => rows.and(surface.locator(`[data-message-id="${id}"]`));
  const order = async () => (await api(`${queuePath}?thread_id=${thread.thread_id}`, { headers })).requests.map(item => item.content);
  const reorder = async action => {
    const [response] = await Promise.all([page.waitForResponse(response => response.request().method() === 'PUT'
      && new URL(response.url()).pathname === `${base}/threads/${thread.thread_id}/pending-requests/order`), action()]);
    expect(response.ok(), await response.text()).toBe(true);
  };
  const firstWithdrawal = await send('批量撤回一', true);
  await expect(queueTrigger).toHaveAttribute('aria-expanded', 'true');
  await queueTrigger.click();
  const secondWithdrawal = await send('批量撤回二', true);
  await expect(rows).toHaveCount(2);
  await expect(queueTrigger).toHaveAttribute('aria-expanded', 'true');
  await queueTrigger.click();
  const statusRow = status.locator('.thread-status-row');
  const overflow = statusRow.getByRole('button', { name: '更多线程状态', exact: true });
  const announcement = ['留言 2', '队列 2'];
  const announcementSections = status.getByRole('status').locator(':scope > span');
  await expect(announcementSections).toHaveText(announcement);
  // 只约束状态栏实际可用宽度，继续使用生产 ResizeObserver 和 Workbench 菜单。
  await statusRow.evaluate(row => { row.style.maxWidth = '86px'; });
  await expect(statusRow.getByRole('button')).toHaveCount(1);
  await expect(status.getByRole('status')).toHaveAttribute('aria-atomic', 'false');
  await expect(announcementSections).toHaveText(announcement);
  await overflow.press('Enter');
  const openQueue = page.getByRole('menuitemcheckbox', { name: '队列 2', exact: true });
  await expect(openQueue).toBeVisible();
  await page.keyboard.press('ArrowDown');
  await expect(openQueue).toBeFocused();
  await page.keyboard.press('Enter');
  const queueDetails = status.locator('[data-status-panel="queue"]');
  await expect(queueDetails).toBeVisible();
  await expect(overflow).toBeFocused();
  await expect(overflow).toHaveAttribute('aria-describedby', /.+/);
  await page.keyboard.press('Escape');
  await expect(overflow).not.toHaveAttribute('aria-describedby', /.+/);
  await expect(queueDetails).toBeVisible();
  await page.keyboard.press('Escape');
  await expect(queueDetails).not.toBeVisible();
  await statusRow.evaluate(row => { row.style.removeProperty('max-width'); });
  await expect(statusRow.locator('button[data-status-section]:focus')).toBeVisible();
  result.narrowStatus = { width: 86, announcement, focusRestored: true };
  await expect(queueTrigger).toHaveAttribute('aria-expanded', 'false');
  await queueTrigger.click();
  const batchArrived = Promise.withResolvers();
  const releaseBatch = Promise.withResolvers();
  const batchPath = `${base}/threads/${thread.thread_id}/pending-requests/withdraw`;
  const isBatch = request => request.method() === 'POST' && new URL(request.url()).pathname === batchPath;
  await page.route(url => url.pathname === batchPath, async route => {
    batchArrived.resolve(route.request().postDataJSON());
    await releaseBatch.promise;
    await route.continue();
  });
  const batchResponse = page.waitForResponse(response => isBatch(response.request()));
  void batchResponse.catch(() => {});
  let acceptedA;
  try {
    await status.locator('[data-status-menu="queue"]').press('Enter');
    await expect(withdrawAll).toBeVisible();
    await Promise.all([page.waitForRequest(isBatch), withdrawAll.press('Enter')]);
    const selection = await batchArrived.promise;
    expect(selection.message_ids).toEqual([firstWithdrawal.message_id, secondWithdrawal.message_id]);
    await expect(rows).toHaveCount(0);
    acceptedA = await send('A 普通消息', true);
    await expect(rows.first()).toContainText('A 普通消息');
  } finally {
    releaseBatch.resolve();
  }
  const committed = await batchResponse;
  expect(committed.ok()).toBe(true);
  const receipt = await committed.json();
  expect(receipt.data.outcomes).toEqual({ [firstWithdrawal.message_id]: 'withdrawn', [secondWithdrawal.message_id]: 'withdrawn' });
  expect(receipt.data.snapshot.requests.map(row => row.message_id)).toEqual([acceptedA.message_id]);
  result.batchWithdrawal = { requestId: receipt.request_id, concurrentMessageId: acceptedA.message_id };
  await expect.poll(order).toEqual(['A 普通消息']);
  await expect(rows).toHaveCount(1);
  await expect(queueTrigger).toHaveAttribute('aria-expanded', 'true');
  await expect(rows.first().locator('.chat-pending-drag-handle')).toHaveCount(0);
  await status.screenshot({ path: join(artifacts, 'queue-single.png') });
  const acceptedB = await send('B 用户回答', true);
  await expect(rows).toHaveCount(2);
  await reorder(() => rows.nth(1).locator('.chat-pending-drag-handle').press('Alt+ArrowUp'));
  await expect(rows.nth(0)).toContainText('B 用户回答');
  await expect.poll(order).toEqual(['B 用户回答', 'A 普通消息']);
  await reorder(() => rows.nth(1).locator('.chat-pending-drag-handle').dragTo(rows.nth(0)));
  await expect.poll(order).toEqual(['A 普通消息', 'B 用户回答']);
  await reorder(() => rows.nth(1).locator('.chat-pending-drag-handle').press('Alt+ArrowUp'));
  await expect.poll(order).toEqual(['B 用户回答', 'A 普通消息']);
  result.order = await order();
  await page.screenshot({ path: join(artifacts, 'queue.png') });
  const disposable = '撤回这条用来验证窄布局的长消息'.repeat(6);
  const acceptedDisposable = await send(disposable, true);
  const disposableRow = pendingRow(acceptedDisposable.message_id);
  const queuedSteer = disposableRow.getByRole('button', { name: '引导', exact: true });
  await page.setViewportSize({ width: 390, height: 700 });
  await expect(queuedSteer).toBeVisible();
  await expect(queuedSteer.locator('.chat-pending-compact-label')).toBeHidden();
  await queuedSteer.focus();
  await expect(queuedSteer).toBeFocused();
  await expect(disposableRow.getByRole('button', { name: '撤回排队消息', exact: true })).toBeVisible();
  await page.screenshot({ path: join(artifacts, 'queue-narrow.png') });
  await queueTrigger.click({ button: 'right' });
  await expect(queueTrigger).toHaveAttribute('aria-expanded', 'true');
  await expect(withdrawAll).toBeVisible();
  await withdrawAll.press('Escape');
  const withdrawPath = `${base}/threads/${thread.thread_id}/pending-requests/withdraw`;
  const isWithdrawal = (request, messageId) => request.method() === 'POST'
    && new URL(request.url()).pathname === withdrawPath
    && request.postDataJSON()?.message_ids?.[0] === messageId;
  const [withdrawn] = await Promise.all([page.waitForResponse(response => isWithdrawal(response.request(), acceptedDisposable.message_id)),
  disposableRow.getByRole('button', { name: '撤回排队消息', exact: true }).click()]);
  expect(withdrawn.ok(), await withdrawn.text()).toBe(true);
  expect((await withdrawn.json()).data.outcomes).toEqual({ [acceptedDisposable.message_id]: 'withdrawn' });
  await expect(rows).toHaveCount(2);
  await expect.poll(order).toEqual(['B 用户回答', 'A 普通消息']);
  const acceptedClaimed = await send('执行领取与撤回竞争', true);
  // 先让前序消息完成领取，只在最后一条即将被领取时发起竞争。
  const predecessor = planned[2];
  await testControl({ action: 'arm', operation_id: predecessor, phase: 'model.response_ready' });
  await testControl({ action: 'release', operation_id: gate, phase: 'model.response_ready' });
  gate = predecessor;
  await testControl({ action: 'acknowledged', operation_id: gate, phase: 'model.response_ready' });
  await expect.poll(order).toEqual(['执行领取与撤回竞争']);
  await page.setViewportSize({ width: 1280, height: 900 });
  const enteredWithdraw = Promise.withResolvers();
  const releaseWithdraw = Promise.withResolvers();
  await page.route(url => url.pathname === withdrawPath, async route => {
    if (!isWithdrawal(route.request(), acceptedClaimed.message_id)) return route.fallback();
    enteredWithdraw.resolve();
    await releaseWithdraw.promise;
    await route.continue();
  });
  const withdrawalResponse = page.waitForResponse(response => isWithdrawal(response.request(), acceptedClaimed.message_id),
    { timeout: 50_000 });
  void withdrawalResponse.catch(() => {});
  // 暂扣真实撤回请求，先让原执行 owner 领取，检查发起端已隐藏且不会把领取误报为撤回。
  try {
    await pendingRow(acceptedClaimed.message_id).getByRole('button', { name: '撤回排队消息', exact: true }).click();
    await Promise.race([enteredWithdraw.promise, withdrawalResponse]);
    await expect(rows).toHaveCount(0);
    await testControl({ action: 'release', operation_id: gate, phase: 'model.response_ready' }); gate = undefined;
    await expect.poll(order).toEqual([]);
  } finally { releaseWithdraw.resolve(); }
  const rejectedWithdrawal = await withdrawalResponse;
  expect(rejectedWithdrawal.status()).toBe(200);
  const { outcomes } = (await rejectedWithdrawal.json()).data;
  expect(outcomes).toEqual({ [acceptedClaimed.message_id]: 'claimed' });
  result.claimedWithdrawal = { outcomes, requestId: rejectedWithdrawal.headers()['x-request-id'] };
  await expect(surface.locator('.chat-stream-shell')).toContainText('已领取的消息处理完成。', { timeout: 40_000 });
  expect([acceptedA, acceptedB, acceptedClaimed].map(accepted => accepted.disposition)).toEqual(['queued', 'queued', 'queued']);
  const history = await api(`${base}/threads/${thread.thread_id}/history`, {
    method: 'POST', headers, body: JSON.stringify({ direction: 'tail', turns: 8, include: ['user'] }),
  });
  const queuedMessageIds = new Set([acceptedA.message_id, acceptedB.message_id, acceptedClaimed.message_id]);
  result.consumedOrder = history.items.sort((left, right) => left.ordinal - right.ordinal)
    .flatMap(turn => turn.user_messages.filter(message => queuedMessageIds.has(message.message_id)).map(message => message.content));
  expect(result.consumedOrder).toEqual(['B 用户回答', 'A 普通消息', '执行领取与撤回竞争']);
  await expect(rows).toHaveCount(0);
  await expect(queueTrigger).toHaveText('队列');
  if (await queueTrigger.getAttribute('aria-expanded') === 'false') await queueTrigger.click();
  const queueFeedback = status.getByRole('button', { name: '1 项异常', exact: true });
  await queueFeedback.click();
  const failureDetails = page.getByRole('dialog', { name: '1 项异常', exact: true });
  await expect(failureDetails).toContainText('撤回队列失败');
  await failureDetails.getByRole('button', { name: '关闭', exact: true }).click();
  expect((await api(questions, { headers })).count).toBe(2);
  await queueTrigger.click();
  await page.setViewportSize({ width: 300, height: 700 });
  const statusOverflow = status.locator('[data-status-menu=""]');
  await expect(statusOverflow).toBeVisible();
  await statusOverflow.focus();
  await expect(statusOverflow).toBeFocused();
  await page.setViewportSize({ width: 1280, height: 900 });
  await expect(statusOverflow).toHaveCount(0);
  await expect(status.locator('button[data-status-section="questions"]')).toBeFocused();
  await page.setViewportSize({ width: 720, height: 600 });
  await trigger.click();
  await expect(surface.locator('.composer-question')).toHaveCount(2);
  await expect.poll(() => surface.locator('.composer-question').evaluateAll(rows =>
    rows.every(row => row.scrollWidth <= row.clientWidth))).toBe(true);
  await page.screenshot({ path: join(artifacts, 'questions-narrow.png') });
  const openBulkDelete = async () => {
    await status.locator('[data-status-menu="questions"]').press('Enter');
    await page.getByRole('menuitem', { name: '删除全部留言', exact: true }).press('Enter');
    return page.getByRole('dialog', { name: '删除全部留言', exact: true });
  };
  await (await openBulkDelete()).getByRole('button', { name: '取消', exact: true }).click();
  await expect(surface.locator('.composer-question')).toHaveCount(2);
  const other = await browser.newPage();
  await other.goto(apiRoot, { waitUntil: 'domcontentloaded' });
  await sessionButton(other).click({ timeout: 30_000 });
  await expect(tabDot(other)).toBeVisible();
  await page.bringToFront();
  const dialog = await openBulkDelete();
  const cleared = page.waitForResponse(response => response.request().method() === 'DELETE'
    && new URL(response.url()).pathname === questions);
  await dialog.getByRole('button', { name: '删除全部留言', exact: true }).click();
  expect((await cleared).ok()).toBe(true);
  await expect(trigger).toHaveCount(0);
  await expect(tabDot(page)).toHaveCount(0);
  await expect(sidebarDot(page)).toHaveCount(0);
  await expect(tabDot(other)).toHaveCount(0);
  await expect(sidebarDot(other)).toHaveCount(0);
  await other.context().close();
  // 留言入口消失时，焦点回到同一状态栏中仍可用的撤回反馈。
  await expect(queueTrigger).toBeFocused();
  result.questionsAfterClear = (await api(questions, { headers })).count;
  result.phase = 'complete';
}

try {
  await runScenario();
} catch (error) {
  result.error = String(error.stack ?? error);
  await page.screenshot({ path: join(artifacts, 'failure.png') }).catch(() => {});
  throw error;
} finally {
  if (gate) await testControl({ action: 'release', operation_id: gate, phase: 'model.response_ready' });
  await writeFile(process.env.BACKYARD_BROWSER_RESULT_PATH, JSON.stringify(result, null, 2));
  await browser.close();
}
