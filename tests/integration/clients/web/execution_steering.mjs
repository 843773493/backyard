import { readFile, writeFile } from 'node:fs/promises';
import { execFileSync } from 'node:child_process';
import { dirname, join } from 'node:path';
import { chromium } from 'playwright';
import { expect } from 'playwright/test';
import { TestRunContext } from '../../../harness/js/run-context.mjs';
import { planChatCalls, testControl } from '../../../support/e2e_control/browser_client.mjs';
import { observeRealtime } from '../../../support/workbench/realtime.mjs';

const required = name => { if (!process.env[name]) throw new Error(`缺少 ${name}`); return process.env[name]; };
const run = TestRunContext.fromTestFile('tests/integration/clients/web/test_execution_steering.py');
const waitForRestoredEditors = page => page.waitForFunction(() =>
  performance.getEntriesByName('code/didRestoreEditors', 'mark').length > 0, undefined, { timeout: 30_000 });
const modelRequest = async callId => {
  const path = join(dirname(required('BACKYARD_BROWSER_RESULT_PATH')), 'model-stream', `${callId}.json`);
  const { identity, request } = JSON.parse(await readFile(path, 'utf8'));
  expect(identity.model_call_id).toBe(callId);
  return request;
};
const result = { phase: 'initialize', pageErrors: [], receipts: [], handoffs: [], httpRequests: [],
  boundary: '正式Workbench、真实Gateway和工作区；仅模型HTTP transport使用仓库精确回放，不拦截业务响应' };
let failure, page, inspectedPage;
try {
  const transcript = process.env.BACKYARD_STEERING_SCENARIO === 'transcript';
  const cdpPort = transcript ? required('BACKYARD_STEERING_CDP_PORT') : undefined;
  const browser = await chromium.launch({ executablePath: required('PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH'),
    headless: true, args: ['--no-sandbox', '--disable-dev-shm-usage',
      ...(cdpPort ? [`--remote-debugging-port=${cdpPort}`] : [])] });
  run.addCleanup('steer-browser', () => browser.close());
  const contexts = await Promise.all([0, 1].map(() => browser.newContext(transcript
    ? { viewport: { width: 1400, height: 990 } } : {})));
  const pages = await Promise.all(contexts.map(context => context.newPage()));
  const controlEvents = [], goalEvents = [];
  const pendingBusiness = new Set();
  page = pages[0];
  function observeControl(target, index) {
    const monitor = observeRealtime(target, { data(request, frame) {
      if (new URL(request.url).pathname.endsWith('/jobs/control/events') && frame.type === 'event' && frame.event === 'control') {
        controlEvents.push({ client: index, thread: frame.data.thread_id, state: frame.data.state });
      }
      if (frame.type === 'event' && ['goal_updated', 'goal_cleared'].includes(frame.data?.type)) {
        goalEvents.push({ client: index, type: frame.data.type, sessionId: frame.data.session_id,
          goal: frame.data.raw?.payload?.goal });
      }
    } });
    run.addCleanup(`steer-control-observer-${index}`, monitor.dispose);
  }
  for (const [index, target] of pages.entries()) {
    observeControl(target, index);
    target.on('pageerror', error => result.pageErrors.push(String(error)));
    target.on('request', request => {
      const { pathname } = new URL(request.url());
      if (!pathname.startsWith('/api/')) return;
      pendingBusiness.add(request);
      result.httpRequests.push({ phase: result.phase, client: index, path: pathname, method: request.method() });
    });
    for (const event of ['requestfinished', 'requestfailed'])
      target.on(event, request => pendingBusiness.delete(request));
    await target.goto(required('BACKYARD_BROWSER_BASE_URL'), { waitUntil: 'domcontentloaded' });
    await expect(target.locator('.native-session-navigation')).toBeVisible({ timeout: 30_000 });
  }
  const credentials = new WeakMap();
  const api = async (path, body, method = body === undefined ? 'GET' : 'POST') => {
    if (!credentials.has(page)) credentials.set(page, await page.evaluate(async () =>
      (await (await fetch('/api/gateway/auth/local-credential')).json()).data.token));
    const started = performance.now();
    const response = await page.evaluate(async ({ path, body, owner, method, token }) => {
      const response = await fetch(path, { method,
        headers: { 'Content-Type': 'application/json', 'X-Local-Token': token,
          ...(owner ? { 'X-Backyard-Target-Gateway-Id': owner.gateway_id, 'X-Backyard-Workspace-Id': owner.workspace_id } : {}) },
        ...(body === undefined ? {} : { body: JSON.stringify(body) }) });
      const raw = await response.text(), envelope = JSON.parse(raw), requestId = response.headers.get('X-Request-ID');
      if (!response.ok || envelope.code !== 0 || !requestId || requestId !== envelope.request_id)
        throw new Error(JSON.stringify({ path, status: response.status, envelope, requestId }));
      return { data: envelope.data, receipt: { path, requestId, status: response.status,
        bytes: new TextEncoder().encode(raw).byteLength } };
    }, { path, body, owner: result.owner, method, token: credentials.get(page) });
    result.receipts.push({ ...response.receipt, elapsedMs: performance.now() - started });
    return response.data;
  };
  const measureWarmReceipts = async (path, validate) => {
    const samples = [];
    validate(await api(path));
    const first = result.receipts.at(-1);
    for (let index = 0; index < 20; index++) {
      validate(await api(path));
      samples.push(result.receipts.at(-1));
    }
    const times = samples.map(item => item.elapsedMs).sort((a, b) => a - b);
    result.warmReceipts = { first, samples, p50: times[9], p95: times[18], max: times[19] };
    expect(Math.max(...samples.map(item => item.bytes))).toBeLessThanOrEqual(512 * 1024);
    expect(result.warmReceipts.p95).toBeLessThanOrEqual(500);
    expect(result.warmReceipts.max).toBeLessThanOrEqual(1500);
  };
  await api('/api/gateway/health');
  result.owner = (await api('/api/gateway/workspaces')).active_workspace;
  await api('/api/v1/workspace');
  const session = await api('/api/v1/sessions', { title: '双端补充原执行' });
  const thread = session.thread_id;
  const goalControl = process.env.BACKYARD_STEERING_SCENARIO === 'goal-control';
  const sessionRoot = `/api/v1/sessions/${session.session_id}`;
  const threadRoot = `${sessionRoot}/threads/${thread}`;
  const control = `/api/v1/jobs/control?session_id=${session.session_id}&thread_id=${thread}`;
  const queuedSnapshot = () => api(`${sessionRoot}/pending-requests?thread_id=${thread}`);
  const operationPath = receipt => `${threadRoot}/message-submissions/${receipt.operation_id}`;
  const responseAt = path => response => response.request().method() === 'POST' && new URL(response.url()).pathname === path;
  const messageResponse = responseAt(`${threadRoot}/messages`);
  const phase = operation_id => ({ operation_id, phase: 'model.response_frame/1' });
  const hold = async operation_id => {
    await testControl({ action: 'arm', ...phase(operation_id) });
    run.addCleanup(`release-${operation_id}`, () => testControl({ action: 'release', ...phase(operation_id) }));
  };
  const waitFrame = operation_id => testControl({ action: 'acknowledged', ...phase(operation_id) });
  const releaseFrame = operation_id => testControl({ action: 'release', ...phase(operation_id) });
  const uri = `backyard://${result.owner.gateway_id}/workspace/${result.owner.workspace_id}/resources/session/${session.session_id}/threads/${thread}`;
  const section = target => target.locator(`section.backyard-thread[data-session-id="${session.session_id}"][data-thread-id="${thread}"]`);
  const composer = target => section(target).locator('[data-testid="composer-input"]');
  const turnFor = (target, receipt) => section(target).locator(`.chat-turn[data-turn-id="${receipt.turn_id}"]`);
  const steerBubble = (target, receipt) => turnFor(target, receipt)
    .locator(`.chat-turn-activity .chat-user-bubble[data-chat-item-id="${receipt.item_id}"]`);
  const processHeader = (target, receipt) => turnFor(target, receipt)
    .locator('.chat-turn-activity .chat-thinking-toggle').first();
  const openProcess = async (target, receipt) => {
    const header = processHeader(target, receipt);
    // 断线恢复中最终正文可以先于历史活动页出现，必须等该真实 Item 进入折叠行坐标。
    inspectedPage = target;
    await expect(header).toHaveAttribute('data-transcript-members', new RegExp(receipt.item_id), { timeout: 30_000 });
    if (await header.getAttribute('aria-expanded') === 'false') await header.click();
    await expect(header).toHaveAttribute('aria-expanded', 'true');
    await expect(steerBubble(target, receipt)).toBeVisible({ timeout: 30_000 });
    inspectedPage = undefined;
  };
  for (const [index, target] of pages.entries()) {
    result.phase = `open-thread-client-${index + 1}`;
    inspectedPage = target;
    // 导航树可能先于原生编辑器恢复可用，恢复后再发起本场景的打开动作。
    await waitForRestoredEditors(target);
    const workspace = target.getByTestId(`workspace-node-${JSON.stringify([result.owner.gateway_id, result.owner.workspace_id])}`);
    await workspace.locator('..').locator(`button[data-session-id="${session.session_id}"]`).dblclick({ timeout: 30_000 });
    await expect(composer(target)).toBeEnabled({ timeout: 30_000 });
    await expect.poll(() => controlEvents.some(item => item.client === index && item.thread === thread))
      .toBe(true);
  }
  inspectedPage = undefined;
  if (transcript) {
    const [first, followup] = await planChatCalls(session.session_id, thread, [
      { label: 'inspect-batch', reasoning: '先同时查看项目说明和工作区配置。', calls: [
        { id: 'read-doc', name: 'read_file', arguments: { path: 'README.md' } },
        { id: 'read-config', name: 'read_file', arguments: { path: 'package.json', max_lines: 3 } },
      ] },
      { label: 'after-supplement', reasoning: '已收到补充，只总结 README 中的启动步骤。', text: '先安装依赖，再启动开发服务。' },
      { label: 'boundary-root', text: '验证时先确认服务健康，再打开工作台。' },
    ], 'big-pickle', required('BACKYARD_STEER_MODEL_ENDPOINT') + '/chat/completions');
    const barrier = { operation_id: first + ':tool-call:read-doc', phase: 'canonical.tool_result.before_commit' };
    await testControl({ action: 'arm', ...barrier });
    run.addCleanup('release-transcript-batch', () => testControl({ action: 'release', ...barrier }));
    await hold(followup);
    const send = async (text, key) => {
      await composer(page).fill(text);
      const response = page.waitForResponse(messageResponse);
      await composer(page).press(key);
      const accepted = await response;
      expect(accepted.ok()).toBe(true);
      return (await accepted.json()).data;
    };
    const original = '请检查项目说明和工作区配置。';
    const inTurn = '补充：只总结 README 中的启动步骤。';
    const atBoundary = '下一步，请说明怎样验证服务已启动。';
    result.phase = 'transcript-active-batch';
    const root = await send(original, 'Enter');
    await testControl({ action: 'acknowledged', ...barrier });
    const queued = await send(inTurn, 'Control+Enter');
    expect(queued).toMatchObject({ delivery: 'supplement', disposition: 'queued', turn_id: null });
    await expect(turnFor(page, root)).not.toContainText(inTurn);
    await testControl({ action: 'release', ...barrier });
    await waitFrame(followup);
    const applied = (await api(operationPath(queued))).accepted;
    expect(applied).toMatchObject({ disposition: 'applied', turn_id: root.turn_id, execution_id: root.execution_id });
    const supplementItem = { ...applied, item_id: `item-${applied.message_id}` };
    await openProcess(page, supplementItem);
    const assertOrder = async target => {
      const turn = turnFor(target, root);
      const tool = turn.locator('.chat-activity-group').first();
      const bubble = steerBubble(target, supplementItem);
      await expect(tool).toBeVisible();
      await expect(bubble).toContainText(inTurn);
      await expect(bubble.locator('.chat-supplement-receipt')).toHaveCount(0);
      expect(await tool.evaluate((item, id) => {
        const input = item.closest('.chat-turn').querySelector(`[data-chat-item-id="${id}"]`);
        return Boolean(input && item.compareDocumentPosition(input) & Node.DOCUMENT_POSITION_FOLLOWING);
      }, supplementItem.item_id)).toBe(true);
    };
    await assertOrder(page);
    const wire = (await modelRequest(followup)).messages;
    const inputIndex = wire.findIndex(message => message.role === 'user' && JSON.stringify(message.content).includes(inTurn));
    expect(wire.slice(0, inputIndex).filter(message => message.role === 'tool').map(message => message.tool_call_id).sort())
      .toEqual(['read-config', 'read-doc']);
    const boundary = await send(atBoundary, 'Control+Enter');
    expect(boundary).toMatchObject({ disposition: 'queued', turn_id: null });
    await releaseFrame(followup);
    result.phase = 'transcript-new-turn';
    await expect.poll(async () => (await api(operationPath(boundary))).accepted.disposition).toBe('opened');
    const opened = (await api(operationPath(boundary))).accepted;
    expect(opened.turn_id).not.toBe(root.turn_id);
    expect(opened.execution_id).not.toBe(root.execution_id);
    // opened 是受理回执；新一轮还要准备模型请求并完成，等待实际终态再截图。
    await expect.poll(async () => (await api(control)).state, { timeout: 30_000 }).toBe('idle');
    const { items: history } = await api(`${threadRoot}/history`, { turns: 2, include: ['user'] });
    const recorded = history.find(turn => turn.turn_id === root.turn_id).user_messages;
    const recordedSupplement = recorded.find(message => message.message_id === applied.message_id);
    expect(recordedSupplement).toMatchObject({
      supplement_item_id: supplementItem.item_id, supplement_model_call_id: followup,
    });
    expect(recordedSupplement.steer ?? null).toBeNull();
    const recordedRoot = history.find(turn => turn.turn_id === opened.turn_id).user_messages;
    expect(recordedRoot).toHaveLength(1);
    expect(recordedRoot[0].message_id).toBe(opened.message_id);
    expect(recordedRoot[0].supplement_item_id ?? null).toBeNull();
    result.transcript = { root, applied, opened, recordedSupplement, recordedRoot };
    const newRoot = target => turnFor(target, opened).locator('.chat-user-bubble').filter({ hasText: atBoundary });
    for (const target of pages) {
      await expect(turnFor(target, opened)).toContainText('验证时先确认服务健康，再打开工作台。');
      await expect(newRoot(target)).toBeVisible();
      await expect(newRoot(target).locator('xpath=ancestor::*[contains(@class,"chat-turn-activity")]')).toHaveCount(0);
      await openProcess(target, supplementItem);
      await assertOrder(target);
      const answer = turnFor(target, root).locator('.chat-response-bubble').filter({ hasText: '先安装依赖，再启动开发服务。' });
      await expect(answer).toBeVisible();
      expect(await answer.evaluate((item, id) => {
        const input = item.closest('.chat-turn').querySelector(`[data-chat-item-id="${id}"]`);
        return Boolean(input && input.compareDocumentPosition(item) & Node.DOCUMENT_POSITION_FOLLOWING);
      }, supplementItem.item_id)).toBe(true);
      await processHeader(target, root).click();
      await expect(steerBubble(target, supplementItem)).toHaveCount(0);
      await expect(newRoot(target)).toBeVisible();
    }
    await contexts[1].close();
    await page.bringToFront();
    const artifact = name => join(dirname(required('BACKYARD_BROWSER_RESULT_PATH')), name);
    const selectTheme = async (name, scheme) => {
      await page.waitForFunction(() => performance.getEntriesByName('code/didHandleExtensionPoint/themes', 'mark').length > 0);
      const selected = page.evaluate(() => globalThis.workbench.commands.executeCommand('workbench.action.selectTheme'));
      await page.locator('.quick-input-widget input').fill(name);
      await page.locator('.quick-input-list .monaco-list-row').filter({ hasText: name }).first().click();
      await selected;
      await expect(page.locator('.monaco-workbench')).toHaveClass(new RegExp(`(?:^| )${scheme}(?: |$)`));
    };
    await selectTheme('Dark Modern', 'vs-dark');
    await newRoot(page).scrollIntoViewIfNeeded();
    await page.screenshot({ path: artifact('transcript-collapsed.png') });
    await openProcess(page, supplementItem);
    await steerBubble(page, supplementItem).scrollIntoViewIfNeeded();
    await page.screenshot({ path: artifact('transcript-expanded.png') });
    const contrast = theme => writeFile(artifact(`contrast-${theme}.log`), execFileSync('bun', [
      'run', 'check:theme-contrast', '--', page.url(), '--cdp', `http://127.0.0.1:${cdpPort}`,
      '--selector', '.backyard-react-surface >> .chat-turn-activity',
    ], { timeout: 45_000, encoding: 'utf8' }));
    await contrast('dark');
    await selectTheme('Light Modern', 'vs');
    await contrast('light');
    await page.setViewportSize({ width: 800, height: 990 });
    await assertOrder(page);
    await steerBubble(page, supplementItem).scrollIntoViewIfNeeded();
    await expect(steerBubble(page, supplementItem)).toBeInViewport();
    await page.screenshot({ path: artifact('transcript-expanded-light-narrow.png') });
  } else if (goalControl) {
    await (async () => {
      result.phase = 'composer-defaults';
      const goalPath = `/api/v1/sessions/${session.session_id}/goal`;
      const send = section(page).getByTestId('composer-send');
      const primaryBox = () => send.evaluate(button => {
        const { x, width, height } = button.getBoundingClientRect();
        return { x, width, height };
      });
      const openDefaults = async (target, hover = false, trigger = section(target).getByTestId('composer-send')) => {
        await target.bringToFront();
        await expect(trigger).toHaveAttribute('aria-haspopup', 'menu');
        if (hover) {
          // 空草稿的主动作仍禁用，但它的原生右键菜单可用。
          await trigger.click({ button: 'right', force: true });
        } else {
          await trigger.focus();
          await expect(trigger).toBeFocused();
          await target.keyboard.press('Shift+F10');
        }
        const root = target.getByRole('menu', { name: '执行控制', exact: true });
        const entry = root.getByRole('menuitem', { name: '默认设置', exact: true });
        if (hover) await entry.hover();
        else await entry.press('ArrowRight');
        const submenu = root.locator('.monaco-submenu').getByRole('menu');
        await expect(submenu).toBeVisible();
        await expect(root).toBeVisible();
        return submenu;
      };
      const defaultChoice = (menu, name) => menu.getByRole('menuitemcheckbox').filter({ hasText: `主按钮：${name}` });
      const enterChoice = (menu, name) => menu.getByRole('menuitemcheckbox').filter({ hasText: `Enter：${name}` });
      const deliveryChoice = (menu, name) => menu.getByRole('menuitemcheckbox').filter({ hasText: `排队：${name}` });
      const originalViewport = page.viewportSize();
      await page.setViewportSize({ width: 800, height: originalViewport.height });
      await expect(send).toBeVisible();
      const narrowBox = await send.boundingBox();
      let defaults = await openDefaults(page);
      await expect(defaultChoice(defaults, '暂停')).toBeFocused();
      await expect(enterChoice(defaults, '排队')).toHaveAttribute('aria-checked', 'true');
      expect(await send.boundingBox()).toEqual(narrowBox);
      // 原生菜单短暂屏蔽抬键，避免打开菜单的那次点击误触选项。
      await defaultChoice(defaults, '打断').click({ delay: 120 });
      await expect(defaults).toBeHidden();
      await page.setViewportSize(originalViewport);
      await expect(send).toHaveCount(1);
      defaults = await openDefaults(page, true);
      await expect(defaultChoice(defaults, '打断')).toHaveAttribute('aria-checked', 'true');
      const preferenceHint = page.getByRole('tooltip').filter({ hasText: /前端用户偏好.*所有工作区和会话/ });
      await expect(preferenceHint).toBeVisible();
      const lastChoiceBox = await enterChoice(defaults, '补充执行').boundingBox();
      expect((await preferenceHint.boundingBox()).y).toBeGreaterThanOrEqual(lastChoiceBox.y + lastChoiceBox.height);
      await enterChoice(defaults, '补充执行').click({ delay: 120 });
      const separate = await openDefaults(pages[1]);
      await expect(defaultChoice(separate, '暂停')).toHaveAttribute('aria-checked', 'true');
      await expect(enterChoice(separate, '排队')).toHaveAttribute('aria-checked', 'true');
      await pages[1].keyboard.press('ArrowLeft');
      await expect(separate).toBeHidden();
      await expect(pages[1].getByRole('menu', { name: '执行控制', exact: true })).toBeVisible();
      await pages[1].keyboard.press('Escape');
      const nextSession = await api('/api/v1/sessions', { title: '复用前端默认设置' });
      const openSession = id => page.locator(`button[data-session-id="${id}"]`).dblclick({ timeout: 30_000 });
      await openSession(nextSession.session_id);
      // 空历史可以先出现；归档准入确认后才会挂载可交互的 Composer。
      const nextPane = page.locator(`section.backyard-thread[data-session-id="${nextSession.session_id}"]`);
      await expect(nextPane.getByText('该会话暂无历史消息', { exact: true })).toBeVisible();
      const nextComposer = nextPane.getByTestId('composer-input');
      await expect(nextComposer).toBeVisible({ timeout: 30_000 });
      await expect(nextComposer).toBeEnabled();
      const nextSend = nextPane.getByTestId('composer-send');
      await expect(nextSend).toBeVisible();
      defaults = await openDefaults(page, false, nextSend);
      await expect(defaultChoice(defaults, '打断')).toHaveAttribute('aria-checked', 'true');
      await expect(enterChoice(defaults, '补充执行')).toHaveAttribute('aria-checked', 'true');
      await page.keyboard.press('ArrowLeft');
      await expect(defaults).toBeHidden();
      await page.keyboard.press('Escape');
      await expect(page.getByRole('menu', { name: '执行控制', exact: true })).toBeHidden();
      await page.reload({ waitUntil: 'domcontentloaded' });
      // 偏好由前端 Profile 持久化，与重载时恢复哪个编辑器无关。
      await waitForRestoredEditors(page);
      await openSession(session.session_id);
      await expect(composer(page)).toBeEnabled({ timeout: 30_000 });
      defaults = await openDefaults(page, true);
      await expect(defaultChoice(defaults, '打断')).toHaveAttribute('aria-checked', 'true');
      await expect(enterChoice(defaults, '补充执行')).toHaveAttribute('aria-checked', 'true');
      await defaultChoice(defaults, '暂停').click({ delay: 120 });
      await expect(defaults).toBeHidden();
      defaults = await openDefaults(page, true);
      await expect(defaultChoice(defaults, '暂停')).toHaveAttribute('aria-checked', 'true');
      await enterChoice(defaults, '排队').click({ delay: 120 });
      await expect(defaults).toBeHidden();
      defaults = await openDefaults(page, true);
      await expect(deliveryChoice(defaults, '执行结束后')).toHaveAttribute('aria-checked', 'true');
      await deliveryChoice(defaults, '等待当前执行被打断后投递').click({ delay: 120 });
      await expect(defaults).toBeHidden();
      defaults = await openDefaults(page, true);
      await expect(deliveryChoice(defaults, '等待当前执行被打断后投递')).toHaveAttribute('aria-checked', 'true');
      await deliveryChoice(defaults, '执行结束后').click({ delay: 120 });
      await expect(defaults).toBeHidden();
      const idleBox = await primaryBox();
      const [original, followup] = await planChatCalls(session.session_id, thread,
        [{ label: 'goal-before-steer', calls: [{ id: 'call_goal_read', name: 'read_file', arguments: { path: 'README.md' } }] },
          { label: 'goal-controlled', text: '显式控制不会中断这一轮' }],
        'big-pickle', required('BACKYARD_STEER_MODEL_ENDPOINT') + '/chat/completions');
      for (const operation_id of [original, followup]) {
        await testControl({ action: 'arm', operation_id, phase: 'model.response_frame/1' });
        run.addCleanup(`release-${operation_id}`, () => testControl({ action: 'release', operation_id, phase: 'model.response_frame/1' }));
      }
      result.phase = 'goal-explicit-control';
      const beforeControl = await api(goalPath);
      const explicit = await api(goalPath, { objective: '由用户显式暂停和清除的目标', replace: true,
        operation_id: 'goal-explicit-control', expected_control_revision: beforeControl.control_revision }, 'PUT');
      await testControl({ action: 'acknowledged', operation_id: original, phase: 'model.response_frame/1' });
      const active = await api(control);
      expect(active.execution_id).toBeTruthy();
      await expect(send).toHaveAttribute('aria-label', '暂停');
      expect(await primaryBox()).toEqual(idleBox);
      await send.hover();
      await expect(page.getByRole('tooltip').filter({ hasText: '当前步骤结束后暂停当前 Thread' })).toBeVisible();
      await expect(composer(page)).toHaveValue('');
      defaults = await openDefaults(page, true);
      await defaultChoice(defaults, '打断').click({ delay: 120 });
      await expect(send).toHaveAttribute('aria-label', '打断');
      expect((await api(control)).execution_id).toBe(active.execution_id);
      defaults = await openDefaults(page, true);
      await expect(defaultChoice(defaults, '打断')).toHaveAttribute('aria-checked', 'true');
      await defaultChoice(defaults, '暂停').click({ delay: 120 });
      await expect(send).toHaveAttribute('aria-label', '暂停');
      const queuedResponse = page.waitForResponse(response => response.request().method() === 'POST' && response.url().endsWith('/messages'));
      await composer(page).fill('这条普通消息应排队');
      const queueStarted = performance.now();
      await composer(page).press('Enter');
      const queuedHttp = await queuedResponse;
      expect(queuedHttp.request().postDataJSON().run.queue_dispatch_policy).toBe('after_execution');
      const queued = (await queuedHttp.json()).data;
      result.handoffs.push({ scenario: 'queue-admission', elapsedMs: performance.now() - queueStarted });
      expect(queued).toMatchObject({ disposition: 'queued', job_id: null, turn_id: null });
      const queuedRow = section(page).locator('.chat-pending-composer-item').filter({ hasText: '这条普通消息应排队' });
      await section(page).locator('[data-status-section="queue"]').click();
      await queuedRow.getByRole('button', { name: '撤回排队消息', exact: true }).click();
      await expect(queuedRow).toHaveCount(0);

      const supplement = '把检查范围缩到本工作区';
      await composer(page).fill(supplement);
      await send.click({ button: 'right' });
      const steerResponse = page.waitForResponse(messageResponse);
      const steerStarted = performance.now();
      const steerAction = page.getByRole('menuitem', { name: '补充执行', exact: true });
      await expect(steerAction).toHaveAttribute('aria-description', /不打断当前执行/);
      await expect(page.getByRole('menuitem', { name: '清空输入', exact: true })).toHaveCount(0);
      await expect(page.getByRole('menuitem', { name: '仅在打断后发送', exact: true })).toHaveCount(0);
      await page.keyboard.press('Escape');
      defaults = await openDefaults(page, true);
      await enterChoice(defaults, '补充执行').click({ delay: 120 });
      await expect(section(page).locator('.composer-hint')).toContainText('Enter 补充执行');
      await expect(composer(page)).toHaveValue(supplement);
      defaults = await openDefaults(page, true);
      await expect(enterChoice(defaults, '补充执行')).toHaveAttribute('aria-checked', 'true');
      await page.keyboard.press('ArrowLeft');
      await page.keyboard.press('Escape');
      await composer(page).press('Enter');
      const steerHttp = await steerResponse;
      expect(steerHttp.status()).toBe(200);
      const steer = (await steerHttp.json()).data;
      expect(steer).toMatchObject({ disposition: 'queued', delivery: 'supplement', job_id: null });
      const receiptPath = operationPath(steer);
      expect((await api(control)).execution_id).toBe(active.execution_id);
      await releaseFrame(original);
      await waitFrame(followup);
      const settledSteer = (await api(receiptPath)).accepted;
      expect(settledSteer).toMatchObject({ disposition: 'applied', execution_id: active.execution_id, job_id: null });
      result.handoffs.push({ scenario: 'steer-to-applied-and-next-model-frame', elapsedMs: performance.now() - steerStarted });

      result.phase = 'goal-explicit-write';
      const writeGoalInComposer = async (command, method) => {
        await composer(page).fill(command);
        const accepted = page.waitForResponse(response => response.request().method() === method
          && new URL(response.url()).pathname === goalPath);
        const started = performance.now();
        await composer(page).press('Enter');
        const response = await accepted;
        const envelope = await response.json();
        result.handoffs.push({ scenario: command, requestId: envelope.request_id, elapsedMs: performance.now() - started });
        expect(response.status()).toBe(200);
        expect(response.headers()['x-request-id']).toBe(envelope.request_id);
        return envelope.data;
      };
      const paused = await writeGoalInComposer('/goal pause', 'PUT');
      expect(paused.goal).toMatchObject({ goal_id: explicit.goal.goal_id, status: 'paused' });
      await expect.poll(() => goalEvents.some(event => event.client === 1 && event.goal?.goal_id === explicit.goal.goal_id
        && event.goal?.status === 'paused')).toBe(true);
      const cleared = await writeGoalInComposer('/goal clear', 'DELETE');
      expect(cleared.status).toBe('applied');
      await expect.poll(() => goalEvents.some(event => event.client === 1 && event.type === 'goal_cleared'
        && event.sessionId === session.session_id)).toBe(true);
      expect((await api(goalPath)).goal).toBeNull();
      expect((await api(control)).execution_id).toBe(active.execution_id);
      expect(result.httpRequests.filter(request => request.phase === result.phase && request.method === 'POST'
        && request.path.endsWith('/messages'))).toEqual([]);
      await testControl({ action: 'release', operation_id: followup, phase: 'model.response_frame/1' });
      await expect(section(page)).toContainText('显式控制不会中断这一轮', { timeout: 30_000 });
      await expect.poll(async () => (await api(control)).state).toBe('idle');
      const turn = turnFor(page, active);
      const { items } = await api(`${threadRoot}/history`, { direction: 'tail' });
      const notices = items.find(item => item.turn_id === active.turn_id).response_items;
      const policy = notices.find(item => item.context_source_id === 'instruction:persistent-tasks');
      const state = notices.find(item => item.context_source_id === 'persistent-task:goal-control'
        && item.context_model_call_id === policy.context_model_call_id);
      expect(policy.context_anchor).toBe('before_user_message');
      expect(state.context_anchor).toBe('before_model_call');
      const marker = notice => turn.locator(`[data-context-marker~="${notice.id}"]`);
      const root = marker(policy);
      await root.locator('.chat-context-marker').click();
      const goals = root.locator('.chat-source-name').filter({ hasText: /持久任务说明|Goal 推进指令/ });
      await expect(goals).toHaveText(['持久任务说明', 'Goal 推进指令']);
      const stateMarker = marker(state);
      if (!await stateMarker.isVisible()) {
        const process = processHeader(page, active);
        await expect(process).toHaveAttribute('aria-expanded', 'false');
        await process.click();
      }
      await stateMarker.locator('.chat-context-marker').click();
      await expect(stateMarker.getByText('Goal 状态快照', { exact: true })).toBeVisible();
      const outbound = (await modelRequest(original)).messages;
      const withPolicy = outbound.filter(message => String(message.content).includes('instruction:persistent-tasks'));
      expect(withPolicy).toHaveLength(1);
      expect(withPolicy[0].role).toBe('system');
      result.goalExplicitControl = { active, queued, steer, paused, cleared, contextLabels: await goals.allTextContents(),
        observed: goalEvents.filter(event => event.client === 1) };
      result.phase = 'warm-receipts';
      await measureWarmReceipts(receiptPath, ({ accepted }) => {
        expect(accepted.revision).toBeGreaterThanOrEqual(settledSteer.revision);
        expect(accepted).toEqual({ ...settledSteer, revision: accepted.revision });
      });
      result.phase = 'composer-resume';
      expect((await api(control, { action: 'pause', expected_execution_id: null })).state).toBe('paused');
      await composer(page).fill('继续执行时保留草稿');
      await expect(send).toHaveAttribute('aria-label', '继续');
      expect(await primaryBox()).toEqual(idleBox);
      await send.click({ button: 'right' });
      const resumedMenu = page.getByRole('menu', { name: '执行控制', exact: true });
      await expect(resumedMenu).toBeVisible();
      await page.keyboard.press('Escape');
      await expect(resumedMenu).toBeHidden();
      const resumed = page.waitForResponse(response => response.request().method() === 'POST'
        && new URL(response.url()).pathname === '/api/v1/jobs/control');
      await send.click();
      expect((await (await resumed).json()).data.state).toBe('idle');
      await expect(composer(page)).toHaveValue('继续执行时保留草稿');

      result.phase = 'goal-natural-language';
      const [beforeBatch, pauseCall] = await planChatCalls(session.session_id, thread, [
        { label: 'goal-batch', calls: ['goal-read-1', 'goal-read-2'].map(id =>
          ({ id, name: 'read_file', arguments: { path: 'README.md' } })) },
        { label: 'goal-pause-tool', calls: [
          { id: 'goal-pause-from-supplement', name: 'manage_task', arguments: { kind: 'goal', action: 'pause' } },
        ] },
        { label: 'goal-paused-final', text: '目标已根据补充要求暂停' },
      ], 'big-pickle', required('BACKYARD_STEER_MODEL_ENDPOINT') + '/chat/completions');
      const batchBarrier = { operation_id: beforeBatch + ':tool-call:goal-read-2', phase: 'canonical.tool_result.before_commit' };
      await testControl({ action: 'arm', ...batchBarrier });
      run.addCleanup('release-goal-batch', () => testControl({ action: 'release', ...batchBarrier }));
      await hold(pauseCall);
      const nextGoal = await api(goalPath, { objective: '继续检查文件，等我确认后再停止', replace: true,
        operation_id: 'goal-natural-language-control',
        expected_control_revision: (await api(goalPath)).control_revision }, 'PUT');
      await testControl({ action: 'acknowledged', ...batchBarrier });
      const running = await api(control);
      const natural = '先暂停当前目标，不用继续检查文件。';
      await composer(page).fill(natural);
      const naturalResponse = page.waitForResponse(messageResponse);
      await composer(page).press('Control+Enter');
      const waiting = (await (await naturalResponse).json()).data;
      expect(waiting).toMatchObject({ delivery: 'supplement', disposition: 'queued', job_id: null });
      expect((await api(goalPath)).goal.status).toBe('active');
      expect((await api(control)).execution_id).toBe(running.execution_id);
      await testControl({ action: 'release', ...batchBarrier });
      await waitFrame(pauseCall);
      const applied = (await api(operationPath(waiting))).accepted;
      expect(applied).toMatchObject({ disposition: 'applied', execution_id: running.execution_id, job_id: null });
      expect((await api(goalPath)).goal.status).toBe('active');
      await releaseFrame(pauseCall);
      await expect.poll(async () => (await api(goalPath)).goal.status).toBe('paused');
      await expect.poll(() => goalEvents.some(event => event.client === 1
        && event.goal?.goal_id === nextGoal.goal.goal_id && event.goal.status === 'paused')).toBe(true);
      await expect(section(page)).toContainText('目标已根据补充要求暂停');
      const withSupplement = (await modelRequest(pauseCall)).messages;
      expect(withSupplement.filter(message => message.role === 'user' && JSON.stringify(message.content).includes(natural)))
        .toHaveLength(1);
      expect(withSupplement.filter(message => message.role === 'tool').map(message => message.tool_call_id).slice(-2).sort())
        .toEqual(['goal-read-1', 'goal-read-2']);
      expect(result.httpRequests.filter(request => request.phase === result.phase && request.method === 'PUT'
        && request.path === goalPath)).toHaveLength(1); // 只有起步的 Goal 写入，不是 Composer 代为暂停。
      result.goalNaturalControl = { waiting, applied, observed: goalEvents.filter(event => event.goal?.goal_id === nextGoal.goal.goal_id) };
    })();
  } else {
  const [a, b, e, , , original] = await planChatCalls(session.session_id, thread, [
    { label: 'a-active', text: '当前执行 A 自然结束' },
    { label: 'b-batch', text: 'B 首次请求及补充完成' },
    { label: 'e-barrier', text: 'E 及其补充完成' },
    { label: 'deferred-supplement', text: '没有安全点的补充另开一轮' },
    { label: 'idle-supplement', text: '空闲补充开启新轮' },
    { label: 'exact-original', text: '应被精确协作取消的流' },
    { label: 'exact-followup', text: '精确协作已应用' },
  ], 'big-pickle', required('BACKYARD_STEER_MODEL_ENDPOINT') + '/chat/completions');
  for (const id of [a, b, e, original]) await hold(id);
  const send = async (text, key = 'Enter', delivery = 'after_execution') => {
    await composer(page).fill(text);
    const accepted = page.waitForResponse(messageResponse);
    const started = performance.now();
    await composer(page).press(key);
    const response = await accepted;
    const envelope = await response.json();
    expect(response.status(), JSON.stringify(envelope)).toBe(200);
    expect(response.request().postDataJSON().run.queue_dispatch_policy).toBe(delivery);
    expect(response.headers()['x-request-id']).toBe(envelope.request_id);
    result.handoffs.push({ scenario: text, elapsedMs: performance.now() - started, requestId: envelope.request_id,
      bytes: (await response.body()).length, data: envelope.data });
    await expect(composer(page)).toHaveValue('');
    return envelope.data;
  };
  const row = (target, message) => section(target).locator(`.chat-pending-composer-item[data-message-id="${message.message_id}"]`);
  const waitDisposition = async (message, disposition) => {
    await expect.poll(async () => (await api(operationPath(message))).accepted?.disposition).toBe(disposition);
    return (await api(operationPath(message))).accepted;
  };
  const supplement = text => send(text, 'Control+Enter', 'supplement');
  result.phase = 'queue-active-A';
  await composer(pages[1]).fill('观察端独立草稿');
  const rootA = await send('A 当前执行');
  await waitFrame(a);
  const queuedB = await send('B 下轮主输入');
  expect(queuedB).toMatchObject({ disposition: 'queued', job_id: null, execution_id: null, turn_id: null });
  for (const target of [page, pages[1]]) await section(target).locator('[data-status-section="queue"]').click();
  await expect(row(pages[1], queuedB)).toBeVisible();
  const attached = page.waitForResponse(response =>
    response.request().method() === 'GET' && new URL(response.url()).pathname.startsWith('/api/v1/workspace/files/transfers/op_')
      && Boolean(response.request().headers()['x-backyard-attachment-result-key']));
  await section(page).locator('input.composer-file-input').setInputFiles({
    name: '补充附件.txt', mimeType: 'text/plain', buffer: Buffer.from('attachment-C'),
  });
  expect((await attached).ok()).toBe(true);
  await expect(section(page).locator('.composer-attachment').getByRole('progressbar')).toHaveCount(0);
  const queuedC = await supplement('C 第一个补充');
  const queuedD = await send('D 第二个补充');
  const queuedE = await send('E 普通项阻挡');
  const queuedF = await supplement('F E 之后的补充');
  const queuedH = await supplement('H 撤回的补充');
  for (const message of [queuedC, queuedD, queuedE, queuedF, queuedH])
    expect(message).toMatchObject({ disposition: 'queued', job_id: null, turn_id: null });

  // 观察端编辑同一条队列记录，保持原受理身份。
  await row(pages[1], queuedD).getByRole('button', { name: /^投递时机：/ }).click();
  await pages[1].getByRole('menuitemradio', { name: '补充执行', exact: true }).click();
  await expect(row(page, queuedD).getByRole('button', { name: /补充执行/ })).toBeVisible();
  const handleD = row(page, queuedD).getByRole('button', { name: /拖拽排序/ }).first();
  await handleD.press('Alt+ArrowUp');
  await expect.poll(async () => (await queuedSnapshot()).requests.slice(0, 3).map(item => item.message_id))
    .toEqual([queuedB.message_id, queuedD.message_id, queuedC.message_id]);
  await handleD.press('Alt+ArrowDown');
  await expect.poll(async () => (await queuedSnapshot()).requests.slice(0, 3).map(item => item.message_id))
    .toEqual([queuedB.message_id, queuedC.message_id, queuedD.message_id]);
  await row(page, queuedH).getByRole('button', { name: '撤回排队消息', exact: true }).click();
  await waitDisposition(queuedH, 'withdrawn');

  const assertNoKeyboardPost = async () => {
    const before = result.httpRequests.filter(request => request.method === 'POST' && request.path === `${threadRoot}/messages`).length;
    await composer(page).press('Control+Enter');
    await composer(page).fill('键盘编辑');
    await composer(page).press('Shift+Enter');
    await expect(composer(page)).toHaveValue(/\n/);
    await composer(page).dispatchEvent('keydown', { key: 'Enter', isComposing: true, ctrlKey: true, bubbles: true });
    expect(result.httpRequests.filter(request => request.method === 'POST' && request.path === `${threadRoot}/messages`).length).toBe(before);
    await composer(page).fill('');
  };
  await assertNoKeyboardPost();
  expect((await api(control)).execution_id).toBe(rootA.execution_id);
  await contexts[1].setOffline(true);
  await releaseFrame(a);

  result.phase = 'first-request-B';
  await waitFrame(b);
  const openedB = await waitDisposition(queuedB, 'opened');
  const appliedC = await waitDisposition(queuedC, 'applied');
  const appliedD = await waitDisposition(queuedD, 'applied');
  expect(appliedC).toMatchObject({ execution_id: openedB.execution_id, turn_id: openedB.turn_id, job_id: null, assembly_id: appliedD.assembly_id });
  expect(appliedD).toMatchObject({ delivery: 'supplement', execution_id: openedB.execution_id, job_id: null });
  const waiting = await queuedSnapshot();
  expect(waiting.requests.map(item => item.message_id)).toEqual([queuedE.message_id, queuedF.message_id]);
  expect((await api(operationPath(queuedF))).accepted.disposition).toBe('queued');
  await measureWarmReceipts(`${sessionRoot}/pending-requests?thread_id=${thread}`, snapshot => {
    expect(snapshot.requests.map(item => item.message_id)).toEqual([queuedE.message_id, queuedF.message_id]);
  });
  await releaseFrame(b);

  result.phase = 'next-boundary-E';
  await waitFrame(e);
  const openedE = await waitDisposition(queuedE, 'opened');
  expect((await waitDisposition(queuedF, 'applied')).execution_id).toBe(openedE.execution_id);
  const deferred = await supplement('前轮只剩最终响应的补充');
  expect(deferred).toMatchObject({ disposition: 'queued', job_id: null });
  await releaseFrame(e);
  const openedDeferred = await waitDisposition(deferred, 'opened');
  expect(openedDeferred.execution_id).not.toBe(openedE.execution_id);
  await expect(section(page)).toContainText('没有安全点的补充另开一轮');
  await expect.poll(async () => (await api(control)).state).toBe('idle');
  expect(new Set([rootA.job_id, openedB.job_id, openedE.job_id, openedDeferred.job_id]).size).toBe(4);
  await contexts[1].setOffline(false);
  for (const target of pages) {
    const c = { ...appliedC, item_id: `item-${appliedC.message_id}` };
    await expect(turnFor(target, c)).toContainText('B 首次请求及补充完成', { timeout: 30_000 });
    await openProcess(target, c);
    await expect(steerBubble(target, c)).toContainText('C 第一个补充');
    await expect(steerBubble(target, c)).toContainText('补充附件.txt');
    await expect(steerBubble(target, c).locator('.chat-supplement-receipt')).toHaveCount(0);
    await expect(steerBubble(target, c).getByRole('status')).toHaveCount(0);
    await expect(steerBubble(target, { ...appliedD, item_id: `item-${appliedD.message_id}` })).toContainText('D 第二个补充');
  }
  await expect(composer(pages[1])).toHaveValue('观察端独立草稿');
  const history = await api(`${threadRoot}/history`, { turns: 8, include: ['user'] });
  result.history = history;
  // 业务 LLM 日志展示原执行消息，只有 transport 证据能证明最终上游输入。
  result.firstRequestB = await modelRequest(b);
  const inputNames = ['B 下轮主输入', 'C 第一个补充', 'D 第二个补充'];
  const wire = result.firstRequestB.messages;
  expect(wire.filter(entry => entry.role === 'user').flatMap(entry =>
    inputNames.filter(name => JSON.stringify(entry.content).includes(name)))).toEqual(inputNames);
  for (const entry of wire.filter(entry => entry.role === 'user')) {
    expect(inputNames.filter(name => JSON.stringify(entry.content).includes(name)).length).toBeLessThanOrEqual(1);
  }
  expect(JSON.stringify(wire)).not.toContain('F E 之后的补充');
  expect(JSON.stringify(wire.find(entry => JSON.stringify(entry.content).includes('C 第一个补充'))))
    .toContain('补充附件.txt');

  result.phase = 'idle-shortcut';
  const openedIdle = await waitDisposition(await supplement('空闲补充'), 'opened');
  expect(openedIdle.job_id).toBeTruthy();
  await expect(section(page)).toContainText('空闲补充开启新轮');
  await expect.poll(async () => (await api(control)).state).toBe('idle');

  result.phase = 'precise-collaboration';
  const peer = await api('/api/v1/sessions', { title: '精确协作来源' });
  const threadAddress = (sessionId, threadId) => ({ gateway_id: result.owner.gateway_id,
    workspace_id: result.owner.workspace_id, session_id: sessionId, thread_id: threadId });
  const source = threadAddress(peer.session_id, peer.thread_id), target = threadAddress(session.session_id, thread);
  const relay = (operation, body) => api('/api/gateway/federation/relay', {
    operation, target, body: { source, target, ...body },
  });
  const preciseRoot = await send('精确协作原始执行');
  await waitFrame(original);
  const requestSteer = content => relay('thread_steer', {
    communication_id: 'comm_' + crypto.randomUUID().replaceAll('-', ''), request_id: crypto.randomUUID(),
    payload: { content, kind: 'result' },
    directed: { mode: 'steer', execution_id: preciseRoot.execution_id, source_execution_id: 'cross-session-steer-proof' },
  });
  const exact = await requestSteer('精确协作补充');
  for (const page of pages) {
    await expect(turnFor(page, preciseRoot)).toContainText('精确协作已应用', { timeout: 30_000 });
    await expect(turnFor(page, preciseRoot)).not.toContainText('应被精确协作取消的流');
  }
  const preciseReceipt = await relay('thread_activity', { communication_id: exact.communication_id });
  expect(preciseReceipt).toMatchObject({ steer_state: 'applied', job_id: preciseRoot.job_id });
  result.preciseCollaboration = { accepted: exact, applied: preciseReceipt };
  await expect.poll(async () => (await api(control)).state).toBe('idle');
  // 真实失败必须来自原精确准入；不能把过期目标改绑成下一轮。
  await expect(requestSteer('过期协作不得改绑')).rejects.toThrow('directed_target_ineligible');
  // 只等待终态后的业务补读结束；扩展、静态资源和长连接不定义业务空闲。
  await expect.poll(() => [...pendingBusiness].map(request =>
    `${request.method()} ${new URL(request.url()).pathname}`)).toEqual([]);
  result.phase = 'idle';
  await new Promise(resolve => setTimeout(resolve, 3_200));
  expect(result.httpRequests.filter(request => request.phase === 'idle')).toEqual([]);

  result.phase = 'thread-scope';
  const point = await api(`${sessionRoot}/fork-source-point`);
  const child = await api(`${sessionRoot}/fork-context`, {
    idempotency_key: 'execution-control-other-thread', source_uri: point.source_uri,
    source_view_id: point.source_view_id, source_view_revision: point.source_view_revision,
    anchor_item_id: point.anchor_item_id, target_container_uri: point.child_container_uri,
    mode: 'view_prefix_fork', creation_kind: 'new_child_thread',
  });
  const childContext = await browser.newContext();
  const childPage = await childContext.newPage();
  observeControl(childPage, 2);
  await childPage.goto(required('BACKYARD_BROWSER_BASE_URL'), { waitUntil: 'domcontentloaded' });
  await waitForRestoredEditors(childPage);
  await expect(childPage.getByTestId(`workspace-node-${JSON.stringify([result.owner.gateway_id, result.owner.workspace_id])}`))
    .toBeVisible({ timeout: 30_000 });
  await childPage.evaluate(uri => globalThis.workbench.commands.executeCommand('_workbench.open', uri),
    uri.replace(/[^/]+$/, child.thread_id));
  const childPane = childPage.locator(`section.backyard-thread[data-session-id="${session.session_id}"][data-thread-id="${child.thread_id}"]`);
  await expect(childPane.getByTestId('composer-input')).toBeEditable();
  await expect.poll(() => controlEvents.some(item => item.client === 2 && item.thread === child.thread_id && item.state === 'idle')).toBe(true);
  const start = controlEvents.length;
  expect((await api(control, { action: 'pause', expected_execution_id: null })).state).toBe('paused');
  await expect.poll(() => controlEvents.slice(start).some(item => item.client === 1 && item.thread === thread && item.state === 'paused')).toBe(true);
  await childContext.close();
  expect((await api(control, { action: 'resume', expected_execution_id: null })).state).toBe('idle');
  await expect.poll(() => controlEvents.slice(start).some(item => item.client === 1 && item.thread === thread && item.state === 'idle')).toBe(true);
  expect(controlEvents.slice(start).filter(item => item.thread === child.thread_id)).toEqual([]);
  result.threadScope = { main: thread, child: child.thread_id, events: controlEvents.slice(start) };

  }
  result.phase = 'complete';
} catch (error) {
  failure = error;
  result.error = String(error);
  const failedPage = inspectedPage ?? page;
  if (failedPage && !failedPage.isClosed()) await failedPage.screenshot({ path: required('BACKYARD_BROWSER_SCREENSHOT_PATH'), fullPage: true }).catch(error => { result.screenshotError = String(error); });
} finally {
  try { await run.close(); } catch (error) { failure = failure ? new AggregateError([failure, error]) : error; }
  await writeFile(required('BACKYARD_BROWSER_RESULT_PATH'), JSON.stringify(result, null, 2));
}
if (failure) throw failure;
