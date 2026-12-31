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
  boundary: '正式 Workbench、真实 Gateway 和工作区。模型 HTTP 使用精确回放。触屏转移场景在真实 Gateway 提交后仅丢浏览器回执。' };
let failure, page, inspectedPage;
try {
  const transcript = process.env.BACKYARD_STEERING_SCENARIO === 'transcript';
  const cdpPort = process.env.BACKYARD_STEERING_SCENARIO === 'goal-control'
    ? undefined : required('BACKYARD_STEERING_CDP_PORT');
  const browser = await chromium.launch({ executablePath: required('PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH'),
    headless: true, args: ['--no-sandbox', '--disable-dev-shm-usage',
      ...(cdpPort ? [`--remote-debugging-port=${cdpPort}`] : [])] });
  run.addCleanup('steer-browser', () => browser.close());
  const contexts = await Promise.all([0, 1].map(index => browser.newContext(transcript
    ? { viewport: { width: 1400, height: 990 } }
    : { hasTouch: index === 1 && process.env.BACKYARD_STEERING_SCENARIO === 'steering' })));
  if (process.env.BACKYARD_STEERING_SCENARIO === 'recoverable-steering') {
    await contexts[1].addInitScript(() => localStorage.setItem('vscode.nls.locale', 'en'));
  }
  const pages = await Promise.all(contexts.map(context => context.newPage()));
  const controlEvents = [], goalEvents = [];
  const pendingEvents = [];
  const pendingBusiness = new Set();
  let peerSocket, connectPeer = Promise.resolve();
  const queuePagination = process.env.BACKYARD_STEERING_SCENARIO === 'queue-pagination';
  const historyTurns = { 'queue-history-short': 2, 'queue-history-long': 24 }[process.env.BACKYARD_STEERING_SCENARIO];
  let dropQueueFrame, droppedQueueFrame, peerClosedForFrame;
  if (queuePagination || historyTurns || process.env.BACKYARD_STEERING_SCENARIO === 'mixed-queue') {
    await pages[1].routeWebSocket('**/api/gateway/realtime', async route => {
      await connectPeer;
      const server = route.connectToServer();
      if (historyTurns) server.onMessage(payload => {
        const frame = JSON.parse(payload);
        if (dropQueueFrame && frame.type === 'event' && frame.event === 'pending'
          && frame.data.thread_id === dropQueueFrame.thread && frame.data.requests[0]?.message_id === dropQueueFrame.first) {
          dropQueueFrame = undefined;
          droppedQueueFrame = { revision: frame.data.thread_revision, bytes: Buffer.byteLength(payload), at: performance.now() };
          result.phase = 'queue-history-reconnect';
          peerClosedForFrame = route.close({ code: 1012 });
          return;
        }
        route.send(payload);
      });
      peerSocket = route;
    });
  }
  page = pages[0];
  function observeControl(target, index) {
    const monitor = observeRealtime(target, {
      subscribe(request) {
        if (!process.env.BACKYARD_STEERING_SCENARIO.endsWith('-overlap')) return;
        const path = new URL(request.url).pathname;
        (result.subscriptions ??= []).push({ client: index, path, phase: result.phase });
      },
      data(request, frame, bytes) {
      if (new URL(request.url).pathname.endsWith('/jobs/control/events') && frame.type === 'event' && frame.event === 'control') {
        controlEvents.push({ at: performance.timeOrigin + performance.now(), phase: result.phase, client: index,
          thread: frame.data.thread_id, state: frame.data.state, bytes });
      }
      if (new URL(request.url).pathname.endsWith('/jobs/control/events') && frame.type === 'event' && frame.event === 'pending') {
        pendingEvents.push({ phase: result.phase, client: index, thread: frame.data.thread_id, revision: frame.data.thread_revision, bytes });
      }
      if (frame.type === 'event' && ['goal_updated', 'goal_cleared'].includes(frame.data?.type)) {
        goalEvents.push({ client: index, type: frame.data.type, sessionId: frame.data.session_id,
          goal: frame.data.raw?.payload?.goal });
      }
    } });
    run.addCleanup(`steer-control-observer-${index}`, monitor.dispose);
  }
  const openTimes = [];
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
  const session = await api('/api/v1/sessions', { title: '双端 Thread 引导' });
  const thread = session.thread_id;
  const goalControl = process.env.BACKYARD_STEERING_SCENARIO === 'goal-control';
  const sessionRoot = `/api/v1/sessions/${session.session_id}`;
  const threadRoot = `${sessionRoot}/threads/${thread}`;
  const control = `/api/v1/jobs/control?session_id=${session.session_id}&thread_id=${thread}`;
  const queuedSnapshot = () => api(`${sessionRoot}/pending-requests?thread_id=${thread}`);
  const operationPath = receipt => `${threadRoot}/message-submissions/${receipt.operation_id}`;
  const responseAt = (path, method = 'POST') => response =>
    response.request().method() === method && new URL(response.url()).pathname === path;
  const messageResponse = responseAt(`${threadRoot}/messages`);
  const phase = operation_id => ({ operation_id, phase: 'model.response_frame/1' });
  const hold = async operation_id => {
    await testControl({ action: 'arm', ...phase(operation_id) });
    run.addCleanup(`release-${operation_id}`, () => testControl({ action: 'release', ...phase(operation_id) }));
  };
  const waitFrame = operation_id => testControl({ action: 'acknowledged', ...phase(operation_id) });
  const releaseFrame = operation_id => testControl({ action: 'release', ...phase(operation_id) });
  const holdToolResult = async (call, tool) => {
    const barrier = { operation_id: call + ':tool-call:' + tool, phase: 'canonical.tool_result.before_commit' };
    const release = () => testControl({ action: 'release', ...barrier });
    await testControl({ action: 'arm', ...barrier });
    run.addCleanup('release-' + barrier.operation_id, release);
    return { wait: () => testControl({ action: 'acknowledged', ...barrier }), release };
  };
  const uri = `backyard://${result.owner.gateway_id}/workspace/${result.owner.workspace_id}/resources/session/${session.session_id}/threads/${thread}`;
  const section = target => target.locator(`section.backyard-thread[data-session-id="${session.session_id}"][data-thread-id="${thread}"]`);
  const composer = target => section(target).locator('[data-testid="composer-input"]');
  let historyPending;
  if (historyTurns) {
    result.phase = 'queue-history-fixture';
    const send = content => api(`${threadRoot}/messages`, { operation_id: crypto.randomUUID(),
      message: { content }, run: { delivery: 'after_execution' } });
    await planChatCalls(session.session_id, thread, Array.from({ length: historyTurns }, (_, i) => ({
      label: `history-${i + 1}`, text: `历史回复 ${i + 1}。`,
    })), 'fixture-chat', required('BACKYARD_STEER_MODEL_ENDPOINT') + '/chat/completions');
    for (let index = 1; index <= historyTurns; index++) {
      const accepted = await send(`历史问题 ${index}。`);
      const jobPath = `/api/v1/jobs/${accepted.job_id}`;
      expect(accepted.job_id).toBeTruthy();
      await expect.poll(async () => (await api(jobPath)).status, { timeout: 15_000 }).toBe('completed');
      await expect.poll(async () => (await api(control)).state).toBe('idle');
    }
    await api(control, { action: 'pause', operation_id: crypto.randomUUID().replaceAll('-', '') });
    historyPending = [await send('待发消息一。'), await send('待发消息二。')];
    expect(historyPending.map(entry => entry.job_id)).toEqual([null, null]);
  }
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
    const entry = workspace.locator('..').locator(`button[data-session-id="${session.session_id}"]`);
    await expect(entry).toBeVisible();
    const opening = performance.now();
    await target.evaluate(value => globalThis.workbench.commands.executeCommand('_workbench.open', value), uri);
    await expect(composer(target)).toBeEnabled({ timeout: 30_000 });
    openTimes.push(performance.now() - opening);
    await expect.poll(() => controlEvents.some(item => item.client === index && item.thread === thread))
      .toBe(true);
  }
  inspectedPage = undefined;
    const artifact = name => join(dirname(required('BACKYARD_BROWSER_RESULT_PATH')), name);
    const selectTheme = async (name, scheme) => {
      await page.waitForFunction(() => performance.getEntriesByName('code/didHandleExtensionPoint/themes', 'mark').length > 0);
      const selected = page.evaluate(() => globalThis.workbench.commands.executeCommand('workbench.action.selectTheme'));
      await page.locator('.quick-input-widget input').fill(name);
      await page.locator('.quick-input-list .monaco-list-row').filter({ hasText: name }).first().click();
      await selected;
      await expect(page.locator('.monaco-workbench')).toHaveClass(new RegExp(`(?:^| )${scheme}(?: |$)`));
    };
  const checkControlContrast = async (scenario, selector) => {
    for (const [name, scheme] of [['Dark Modern', 'vs-dark'], ['Light Modern', 'vs']]) {
      await selectTheme(name, scheme);
      await writeFile(artifact(`${scenario}-contrast-${scheme}.log`), execFileSync('bun', [
        'run', 'check:theme-contrast', '--', page.url(), '--cdp', `http://127.0.0.1:${cdpPort}`,
        '--selector', selector,
      ], { timeout: 25_000, encoding: 'utf8' }));
    }
  };
  const chooseInterrupt = async send => {
    await send.click({ button: 'right' });
    const menu = page.getByRole('menu', { name: '执行控制', exact: true });
    await menu.getByRole('menuitem', { name: '默认设置', exact: true }).hover();
    await menu.getByRole('menuitemcheckbox').filter({ hasText: '主按钮：打断' }).click({ delay: 120 });
    await expect(send).toHaveAttribute('aria-label', '打断');
  };
  if (process.env.BACKYARD_STEERING_SCENARIO.startsWith('control-')) {
    const { measureControls } = await import('./control_timing.mjs');
    await measureControls({ result, api, pages, section, session, threadRoot, control, responseAt, modelRequest,
      chooseInterrupt, controlEvents, run, turnFor, checkControlContrast, artifact, endpoint: required('BACKYARD_STEER_MODEL_ENDPOINT') });
    if (process.env.BACKYARD_STEERING_SCENARIO.endsWith('-overlap')) {
      await expect.poll(() => pendingBusiness.size).toBe(0);
      result.phase = 'overlap-idle';
      await new Promise(resolve => setTimeout(resolve, 3200));
      expect(result.httpRequests.filter(request => request.phase === 'overlap-idle')).toEqual([]);
      for (const client of [0, 1]) {
        const control = result.subscriptions.filter(entry => entry.client === client && entry.path.endsWith('/jobs/control/events'));
        const opens = client === 1 && result.controlMeasurement.action === 'pause' ? 2 : 1;
        expect(control).toHaveLength(opens);
        expect(result.subscriptions.filter(entry => entry.client === client && entry.path.includes('/transcript/'))).toHaveLength(opens);
      }
    }
    if (process.env.BACKYARD_STEERING_SCENARIO === 'control-interrupt-diagnostics') {
      result.phase = 'control-contrast';
      await contexts[1].close();
      await page.bringToFront();
      await checkControlContrast('control-interrupt', '.backyard-react-surface >> .chat-turn-activity, .composer-actions');
    }
  } else if (transcript) {
    const [first, followup] = await planChatCalls(session.session_id, thread, [
      { label: 'inspect-batch', reasoning: '先同时查看项目说明和工作区配置。', calls: [
        { id: 'read-doc', name: 'read_file', arguments: { path: 'README.md' } },
        { id: 'read-config', name: 'read_file', arguments: { path: 'package.json', max_lines: 3 } },
      ] },
      { label: 'after-steering', reasoning: '已收到引导，只总结 README 中的启动步骤。', text: '先安装依赖，再启动开发服务。' },
      { label: 'boundary-root', text: '验证时先确认服务健康，再打开工作台。' },
    ], 'fixture-chat', required('BACKYARD_STEER_MODEL_ENDPOINT') + '/chat/completions');
    const batch = await holdToolResult(first, 'read-doc');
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
    await batch.wait();
    const queued = await send(inTurn, 'Control+Enter');
    expect(queued).toMatchObject({ delivery: 'start_or_steer_turn', disposition: 'pending_steering', turn_id: null });
    await expect(turnFor(page, root)).not.toContainText(inTurn);
    await batch.release();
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
    await releaseFrame(followup);
    await expect.poll(async () => (await api(control)).state, { timeout: 30_000 }).toBe('idle');
    const boundary = await send(atBoundary, 'Control+Enter');
    result.phase = 'transcript-new-turn';
    await expect.poll(async () => (await api(operationPath(boundary))).accepted.disposition).toBe('opened');
    const opened = (await api(operationPath(boundary))).accepted;
    expect(opened.turn_id).not.toBe(root.turn_id);
    expect(opened.execution_id).not.toBe(root.execution_id);
    // opened 是受理回执；新一轮还要准备模型请求并完成，等待实际终态再截图。
    await expect.poll(async () => (await api(control)).state, { timeout: 30_000 }).toBe('idle');
    const { items: history } = await api(`${threadRoot}/history`, { turns: 2, include: ['user'] });
    const recorded = history.find(turn => turn.turn_id === root.turn_id).user_messages;
    const recordedSteering = recorded.find(message => message.message_id === applied.message_id);
    expect(recordedSteering).toMatchObject({
      supplement_item_id: supplementItem.item_id, supplement_model_call_id: followup,
    });
    expect(recordedSteering.steer ?? null).toBeNull();
    const recordedRoot = history.find(turn => turn.turn_id === opened.turn_id).user_messages;
    expect(recordedRoot).toHaveLength(1);
    expect(recordedRoot[0].message_id).toBe(opened.message_id);
    expect(recordedRoot[0].supplement_item_id ?? null).toBeNull();
    result.transcript = { root, applied, opened, recordedSteering, recordedRoot };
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
  } else if (process.env.BACKYARD_STEERING_SCENARIO === 'recoverable-steering') {
    result.phase = 'steering-stop-and-recover';
    const text = '只总结 README 里的启动步骤。';
    const discardText = '不用继续查看其他配置。';
    const [first, next] = await planChatCalls(session.session_id, thread, [
      { label: 'tool-before-stop', calls: [{ id: 'read-doc', name: 'read_file', arguments: { path: 'README.md' } }] },
      { label: 'recovered-input', text: '已收到重新发送的消息。' },
    ], 'fixture-chat', required('BACKYARD_STEER_MODEL_ENDPOINT') + '/chat/completions');
    const batch = await holdToolResult(first, 'read-doc');
    const send = (content, delivery) => api(`${threadRoot}/messages`, {
      operation_id: crypto.randomUUID(), message: { content }, run: { delivery },
    });
    await send('先读取项目说明。', 'after_execution');
    await batch.wait();
    const recover = await send(text, 'start_or_steer_turn');
    const discard = await send(discardText, 'start_or_steer_turn');
    expect([recover.disposition, discard.disposition]).toEqual(['pending_steering', 'pending_steering']);
    const active = await api(control);
    const stopping = api(control, { action: 'interrupt', operation_id: crypto.randomUUID().replaceAll('-', '') });
    try {
      await expect.poll(async () => (await api(`/api/v1/jobs/${active.job_id}`)).status).toBe('cancelling');
    } finally {
      await batch.release();
      await stopping;
    }
    await expect.poll(async () => (await api(operationPath(recover))).accepted.disposition).toBe('not_applied');
    const stopped = await queuedSnapshot();
    expect(stopped.requests).toEqual([]);
    expect(stopped.recoverable_inputs.map(item => item.operation_id)).toEqual([discard.operation_id, recover.operation_id]);
    const trigger = target => section(target).locator('[data-status-section="queue"]');
    const panel = target => section(target).locator('[data-status-panel="queue"]');
    const list = target => panel(target).getByRole('list');
    const row = (target, message) => list(target).getByRole('listitem').filter({ hasText: message });
    const status = (target, message) => row(target, message).locator('.chat-pending-state-label');
    const queueName = target => target === page ? '队列' : 'Queue';
    const notUsed = target => target === page ? '未生效' : 'Not used';
    for (const target of pages) {
      await expect(trigger(target)).toHaveAccessibleName(queueName(target));
      await trigger(target).click();
      await expect(list(target).getByRole('listitem')).toHaveCount(2);
      await expect(status(target, text)).toHaveText(notUsed(target));
      await expect(status(target, discardText)).toHaveText(notUsed(target));
    }
    await page.screenshot({ path: artifact('recoverable-steering-only.png') });
    await expect.poll(async () => (await api(control)).state).toBe('idle');
    const recoveryPause = await api(control, { action: 'pause', operation_id: crypto.randomUUID().replaceAll('-', '') });
    const queued = [
      await send('列出本地开发所需的依赖。', 'after_execution'),
      await send('再说明如何运行测试。', 'after_execution'),
    ];
    expect(queued.map(item => item.disposition)).toEqual(['queued', 'queued']);
    for (const target of pages) {
      await expect(trigger(target)).toHaveAccessibleName(`${queueName(target)} 2`);
      await expect(list(target)).toHaveCount(1);
      const queuedStatus = target === page ? '已排队' : 'Queued';
      await expect(list(target).locator(':scope > [role="listitem"] .chat-pending-state-label'))
        .toHaveText([queuedStatus, queuedStatus, notUsed(target), notUsed(target)]);
      await expect(panel(target).getByRole('heading')).toHaveCount(0);
    }
    await page.evaluate(() => {
      const url = new URL(location.href);
      url.searchParams.set('theme-contrast-probe', 'recoverable-steering');
      history.replaceState(history.state, '', url);
    });
    for (const [name, scheme, theme] of [['Dark Modern', 'vs-dark', 'dark'], ['Light Modern', 'vs', 'light']]) {
      await selectTheme(name, scheme);
      await expect(status(page, text)).toBeVisible();
      await writeFile(artifact(`recoverable-steering-contrast-${scheme}.log`), execFileSync('bun', [
        'run', 'check:theme-contrast', '--', page.url(), '--cdp', `http://127.0.0.1:${cdpPort}`,
        '--selector', '.backyard-react-surface >> [data-status-panel="queue"], [data-status-section="queue"]',
      ], { timeout: 25_000, encoding: 'utf8' }));
      await page.screenshot({ path: artifact(`recoverable-steering-${theme}.png`) });
    }
    await page.setViewportSize({ width: 650, height: 900 });
    await expect(status(page, text)).toBeVisible();
    await page.screenshot({ path: artifact('recoverable-steering-light-narrow.png') });
    await pages[1].setViewportSize({ width: 650, height: 900 });
    await expect(status(pages[1], text)).toBeVisible();
    await pages[1].screenshot({ path: artifact('recoverable-steering-en-narrow.png') });
    const recoverAction = row(page, text).getByRole('button', { name: '取回', exact: true });
    const moreAction = row(page, discardText).getByRole('button', { name: '更多操作', exact: true });
    await expect(recoverAction).toHaveText('');
    await expect(moreAction).toHaveText('');
    for (const [action, hint] of [
      [status(page, text), '打断时，模型还没收到引导。'],
      [moreAction, '更多操作'],
      [recoverAction, '取回后可重新引导。'],
    ]) {
      await action.hover();
      await expect(page.getByRole('tooltip').filter({ hasText: hint })).toBeVisible();
    }
    await page.screenshot({ path: artifact('recoverable-steering-hover.png') });
    await page.setViewportSize({ width: 1280, height: 900 });
    const messageIds = queued.map(item => item.message_id);
    const withdrawn = await api(`${threadRoot}/pending-requests/withdraw`, { message_ids: messageIds });
    expect(withdrawn.outcomes).toEqual(Object.fromEntries(messageIds.map(id => [id, 'withdrawn'])));
    await api(control, { action: 'resume', expected_execution_id: null, expected_pause_id: recoveryPause.pause_id });
    for (const target of pages) await expect(trigger(target)).toHaveAccessibleName(queueName(target));
    await moreAction.click();
    const discardAction = page.getByRole('menuitem', { name: '丢弃', exact: true });
    await expect(discardAction).toBeVisible();
    await page.screenshot({ path: artifact('recoverable-steering-menu.png') });
    await discardAction.click();
    await expect(row(pages[1], discardText)).toHaveCount(0);
    await expect(row(pages[1], text)).toBeVisible();
    await recoverAction.click();
    await expect(composer(page)).toHaveValue(text);
    await expect(trigger(pages[1])).toHaveCount(0);
    await expect(composer(pages[1])).toHaveValue('');
    const submitted = page.waitForResponse(messageResponse);
    await composer(page).press('Control+Enter');
    const resent = (await (await submitted).json()).data;
    expect(resent.delivery).toBe('start_or_steer_turn');
    expect(resent.operation_id).not.toBe(recover.operation_id);
    await expect(section(pages[1])).toContainText('已收到重新发送的消息。');
    expect((await modelRequest(next)).messages.at(-1).content).toContain(text);
    for (const original of [recover, discard]) {
      expect((await api(operationPath(original))).accepted.disposition).toBe('not_applied');
    }
    result.recoverableSteering = { stopped, resent };
  } else if (['thread-pause', 'thread-interrupt'].includes(process.env.BACKYARD_STEERING_SCENARIO)) {
    const interrupt = process.env.BACKYARD_STEERING_SCENARIO === 'thread-interrupt';
    result.phase = 'thread-control-across-executions';
    const [firstCall, nextCall, laterCall] = await planChatCalls(session.session_id, thread, [
      { label: 'pause-before-handoff', text: '第一轮完成。' },
      { label: 'pause-after-handoff', text: '下一轮完成。' },
      interrupt ? { label: 'execution-after-interrupt', text: '打断后的执行正常完成。' }
        : { label: 'execution-after-pause', text: '继续后才运行排队消息。' },
    ], 'fixture-chat', required('BACKYARD_STEER_MODEL_ENDPOINT') + '/chat/completions');
    await hold(firstCall);
    await hold(nextCall);
    await hold(laterCall);
    const send = section(page).getByTestId('composer-send');
    const submit = content => api(`${threadRoot}/messages`, {
      operation_id: crypto.randomUUID().replaceAll('-', ''), message: { content },
      run: { mode: 'single_agent', agent_id: 'default', delivery: 'after_execution' },
    });
    await submit('先运行正在查看的执行。');
    await waitFrame(firstCall);
    const shown = await api(control);
    expect(shown.execution_id).toBeTruthy();
    await expect(send).toHaveAttribute('aria-label', '暂停');
    if (interrupt) await chooseInterrupt(send);
    const controlRoute = url => url.pathname === '/api/v1/jobs/control' && url.searchParams.get('thread_id') === thread;
    const intercepted = Promise.withResolvers();
    await page.route(controlRoute, pending => {
      if (pending.request().method() !== 'POST') return pending.fallback();
      intercepted.resolve(pending);
    });
    await send.click();
    const route = await intercepted.promise;
    const command = route.request().postDataJSON();
    expect(command).toEqual({ action: interrupt ? 'interrupt' : 'pause', operation_id: expect.stringMatching(/^[0-9a-f]{32}$/) });
    const queued = await submit('后继执行已经排队。');
    expect(queued.disposition).toBe('queued');
    await releaseFrame(firstCall);
    await waitFrame(nextCall);
    const next = await api(control);
    expect(next.execution_id).toBeTruthy();
    expect(next.execution_id).not.toEqual(shown.execution_id);
    let http;
    if (interrupt) {
      // 只丢浏览器回执。真实 Gateway 已处理这次操作，和 C 竞争的重试复用同一身份。
      http = await route.fetch();
      const refresh = page.waitForResponse(responseAt('/api/v1/jobs/control', 'GET'));
      await route.abort('failed');
      expect((await refresh).ok()).toBe(true);
    } else {
      const response = page.waitForResponse(responseAt('/api/v1/jobs/control'));
      await route.continue();
      http = await response;
    }
    const receipt = await http.json();
    expect(http.status()).toBe(200);
    expect(receipt.request_id).toEqual(http.headers()['x-request-id']);
    await page.unroute(controlRoute);
    if (interrupt) {
      expect(receipt.data.interrupt_receipt).toEqual({ operation_id: command.operation_id, execution_id: next.execution_id });
      const job = () => api(`/api/v1/jobs/${next.job_id}`);
      await expect.poll(async () => (await job()).status).toBe('cancelled');
      const idleCommand = { action: 'interrupt', operation_id: crypto.randomUUID().replaceAll('-', '') };
      expect((await api(control, idleCommand)).interrupt_receipt.execution_id).toBeNull();
      await submit('打断后的新执行。');
      await waitFrame(laterCall);
      const later = await api(control);
      expect(later.execution_id).toBeTruthy();
      expect([shown.execution_id, next.execution_id]).not.toContain(later.execution_id);
      const reminders = JSON.stringify((await modelRequest(laterCall)).messages).split('主动取消。').length - 1;
      expect(reminders).toBe(1);
      expect(await api(control, command)).toMatchObject({ execution_id: later.execution_id, interrupt_receipt: receipt.data.interrupt_receipt });
      expect(await api(control, idleCommand)).toMatchObject({ execution_id: later.execution_id, interrupt_receipt: { execution_id: null } });
      await releaseFrame(nextCall);
      await expect.poll(async () => (await api(control)).execution_id).toBe(later.execution_id);
      await releaseFrame(laterCall);
      await Promise.all(pages.map(target => expect(section(target)).toContainText('打断后的执行正常完成。')));
      await expect.poll(async () => (await api(control)).state).toBe('idle');
      expect((await api(`/api/v1/jobs/${later.job_id}`)).status).toBe('completed');
      const observations = await testControl({ action: 'events' });
      expect(observations.filter(item => item.phase === 'control.cancelled')
        .map(item => [item.operation_id, item.details.execution])).toEqual([[command.operation_id, next.execution_id]]);
      expect(observations.filter(item => item.phase === 'model.request_received')
        .map(item => item.operation_id)).toEqual([firstCall, nextCall, laterCall]);
      result.interruptSuccessor = { execution: later.execution_id, reminders, droppedReceipt: receipt.request_id };
    } else {
      expect(receipt.data).toMatchObject({ execution_id: next.execution_id, advancement_paused: true });
      const remoteSend = section(pages[1]).getByTestId('composer-send');
      expect(receipt.data).toMatchObject({ state: 'pausing', model_in_flight: true, tools_in_flight: 0 });
      for (const client of pages) {
        await expect(section(client)).toContainText('正在暂停，等待模型响应结束');
        await expect(section(client).getByTestId('composer-send')).toHaveAttribute('aria-label', '继续');
      }
      await remoteSend.press('Enter');
      await expect.poll(async () => (await api(control)).state).toBe('running');
      await expect(send).toHaveAttribute('aria-label', '暂停');
      await send.click();
      await expect(section(pages[1])).toContainText('正在暂停，等待模型响应结束');
      const currentPause = await api(control);
      expect(currentPause.pause_id).not.toBe(receipt.data.pause_id);
      await checkControlContrast('thread-pausing', '.backyard-react-surface >> .composer .thread-status-row, .composer-actions');
      const following = await submit('暂停后继续排队。');
      expect(following.disposition).toBe('queued');
      await releaseFrame(nextCall);
      await expect(remoteSend).toHaveAttribute('aria-label', '继续', { timeout: 30_000 });
      await expect.poll(async () => (await api(control)).state).toBe('paused');
      const paused = await api(control);
      expect(paused.advancement_paused).toBe(true);
      const receiptPath = `${threadRoot}/message-submissions/${following.operation_id}`;
      expect((await api(receiptPath)).accepted).toMatchObject({ disposition: 'queued', execution_id: null });
      await checkControlContrast('thread-pause', '.backyard-react-surface >> .composer-actions');
      expect(paused.pause_id).toBe(currentPause.pause_id);
      // 当前执行可以在主题切换期间自然结束，暂停门仍是同一份。
      const beforeResume = await api(control);
      expect(beforeResume.pause_id).toBe(paused.pause_id);
      const resumed = pages[1].waitForResponse(responseAt('/api/v1/jobs/control'));
      await remoteSend.click();
      const resume = await resumed;
      expect(resume.request().postDataJSON()).toEqual({
        action: 'resume', expected_execution_id: beforeResume.execution_id, expected_pause_id: paused.pause_id,
      });
      expect(resume.status()).toBe(200);
      await waitFrame(laterCall);
      expect(await api(control, command)).toMatchObject({ advancement_paused: false });
      await releaseFrame(laterCall);
      await expect(section(page)).toContainText('继续后才运行排队消息。');
      await expect.poll(async () => (await api(control)).state).toBe('idle');
      const idle = await api(control, { action: 'pause', operation_id: crypto.randomUUID().replaceAll('-', '') });
      expect(idle).toMatchObject({ execution_id: null, advancement_paused: true });
    }
    result.threadControl = { operation_id: command.operation_id, request_id: receipt.request_id,
      shown_execution_id: shown.execution_id, selected_execution_id: next.execution_id };
  } else if (process.env.BACKYARD_STEERING_SCENARIO === 'task-mailbox') {
    result.phase = 'task-mailbox';
    await page.evaluate(() => globalThis.workbench.commands.executeCommand('backyard.persistentTasks.focus'));
    const panel = page.locator('.native-workspace-persistent-tasks');
    await panel.getByRole('button', { name: '新建任务' }).click();
    await panel.getByRole('button', { name: '自定义', exact: true }).click();
    const editor = panel.locator('.persistent-task-editor');
    const action = editor.getByLabel('动作', { exact: true });
    const contentMode = editor.getByLabel('内容模式');
    await expect(action).toHaveValue('queue');
    expect(await action.locator('option').evaluateAll(options => options.map(option => option.value)))
      .toEqual(['queue', 'start_or_steer_turn', 'mailbox', 'context_only']);
    await editor.getByRole('textbox', { name: '任务名称' }).fill('任务邮箱联调');
    await editor.getByRole('textbox', { name: '提示内容' }).fill('这条事件只通过邮箱收件。');
    await editor.getByRole('textbox', { name: '任务执行线程链接' }).fill(uri);
    await expect(contentMode).toBeVisible();
    await contentMode.selectOption('state');
    await expect(action.locator('option[value=mailbox]')).toHaveAttribute('disabled', '');
    await contentMode.selectOption('event');
    await action.selectOption('mailbox');
    await expect(contentMode.locator('option[value=state]')).toHaveAttribute('disabled', '');
    await editor.getByLabel('结束策略').selectOption('after_delivery');
    await page.evaluate(() => {
      const url = new URL(location.href);
      url.searchParams.set('theme-contrast-probe', 'task-mailbox');
      history.replaceState(history.state, '', url);
    });
    for (const [theme, name, scheme] of [['dark', 'Dark Modern', 'vs-dark'], ['light', 'Light Modern', 'vs']]) {
      await selectTheme(name, scheme);
      await writeFile(artifact(`task-mailbox-contrast-${theme}.log`), execFileSync('bun', [
        'run', 'check:theme-contrast', '--', page.url(), '--cdp', `http://127.0.0.1:${cdpPort}`, '--selector',
        '.backyard-react-surface >> .native-workspace-persistent-tasks .persistent-task-editor',
      ], { timeout: 30_000, encoding: 'utf8' }));
      await page.screenshot({ path: artifact(`task-mailbox-${theme}.png`) });
    }
    await page.setViewportSize({ width: 720, height: 900 });
    await expect(action).toBeVisible();
    await action.focus();
    await expect(action).toBeFocused();
    await page.screenshot({ path: artifact('task-mailbox-narrow.png') });
    const taskRoot = '/api/v1/persistent-tasks';
    const saved = page.waitForResponse(responseAt(taskRoot));
    await editor.getByRole('button', { name: '保存任务' }).click();
    const createdResponse = await saved;
    expect(createdResponse.ok()).toBe(true);
    const { data: task } = await createdResponse.json();
    expect(task.configuration.action.delivery_mode).toBe('mailbox');
    const checks = `${taskRoot}/${task.task_id}/checks`;
    const checked = page.waitForResponse(responseAt(checks));
    await page.getByRole('button', { name: '立即检查并按条件执行' }).click();
    const runResponse = await checked;
    expect(runResponse.ok()).toBe(true);
    const { data: check } = await runResponse.json();
    await expect(page.getByText('已交付到 Thread 邮箱', { exact: true })).toBeVisible();
    const runPath = `${taskRoot}/${task.task_id}/runs/${check.run_id}`;
    const opened = page.waitForResponse(responseAt(runPath, 'GET'));
    await panel.getByRole('button', { name: '查看运行详情' }).click();
    const runDetail = await opened;
    expect(runDetail.ok()).toBe(true);
    const { data: { run: receipt, input_receipt: inputReceipt } } = await runDetail.json();
    expect(receipt.delivery).toMatchObject({ state: 'mailbox_received', mailbox_message_id: check.run_id, job_id: null });
    expect(inputReceipt).toBeNull();
    const detail = panel.getByRole('region', { name: `运行详情 ${check.run_id}` });
    await expect(detail.getByText('已交付到 Thread 邮箱')).toBeVisible();
    await expect(detail.getByText(/请求派发：|工作执行：/)).toHaveCount(0);
    expect((await queuedSnapshot()).requests).toEqual([]);
    expect((await api(control)).state).toBe('idle');
    result.taskMailbox = { task_id: task.task_id, run_id: check.run_id, delivery: receipt.delivery };
  } else if (process.env.BACKYARD_STEERING_SCENARIO === 'task-model-edit') {
    result.phase = 'task-model-edit';
    const taskName = '由模型创建的定时任务';
    const taskRoot = '/api/v1/persistent-tasks';
    const configuration = {
      name: taskName, trigger: { type_id: 'builtin.interval', version: '1', interval_seconds: 3600, timezone: 'UTC' },
      condition: { type_id: 'builtin.always', version: '1' },
      context: { type_id: 'builtin.literal', version: '1', content: '按时检查工作区。', mode: 'event' },
      action: { type_id: 'builtin.runtime_source', version: '1', target_uri: uri, delivery_mode: 'queue' },
      policies: { completion: 'continuous', misfire: 'skip', match_mode: 'each_match' },
    };
    const tool = (id, args) => ({ id, name: 'manage_task', arguments: { kind: 'persistent_task', ...args } });
    const callOptions = ['fixture-chat', required('BACKYARD_STEER_MODEL_ENDPOINT') + '/chat/completions'];
    const send = async content => {
      const accepted = await api(`${threadRoot}/messages`, { operation_id: crypto.randomUUID(),
        message: { content }, run: { delivery: 'after_execution' } });
      expect(accepted.job_id).toBeTruthy();
      await expect.poll(async () => (await api(`/api/v1/jobs/${accepted.job_id}`)).status, { timeout: 30_000 }).toBe('completed');
    };
    await planChatCalls(session.session_id, thread, [
      { label: 'task-create', calls: [tool('create-model-task', { action: 'create', configuration })] },
      { label: 'task-created', text: '定时任务已创建。' },
    ], ...callOptions);
    await send('创建一个每小时检查工作区的任务。');
    await expect(section(page)).toContainText('定时任务已创建。');
    await page.evaluate(() => globalThis.workbench.commands.executeCommand('backyard.persistentTasks.focus'));
    const panel = page.locator('.native-workspace-persistent-tasks');
    await panel.getByRole('button', { name: taskName, exact: true }).click();
    const { items } = await api(taskRoot);
    const original = items.find(item => item.configuration?.name === taskName);
    expect(original.configuration.action.delivery_mode).toBe('queue');
    const task = `${taskRoot}/${original.task_id}`;
    await panel.getByRole('button', { name: '编辑任务' }).click();
    const editor = panel.locator('.persistent-task-editor');
    await expect(editor.getByLabel('触发方式')).toHaveValue('builtin.interval');
    await expect(editor.getByLabel('间隔（秒）')).toHaveValue('3600');
    await editor.getByLabel('启用附加条件').check();
    await editor.getByLabel('程序', { exact: true }).fill('node');
    await editor.getByLabel('动作', { exact: true }).selectOption('start_or_steer_turn');
    const saved = page.waitForResponse(responseAt(task, 'PUT'));
    await editor.getByRole('button', { name: '保存任务' }).click();
    const response = await saved;
    expect(response.ok()).toBe(true);
    const updated = await api(task);
    expect(updated.task_id).toBe(original.task_id);
    expect(updated.configuration.trigger).toEqual(original.configuration.trigger);
    expect(updated.next_run_at).toBe(original.next_run_at);
    expect(updated.configuration.condition).toMatchObject({ type_id: 'builtin.script', script: { command: ['node'] } });
    expect(updated.configuration.action.delivery_mode).toBe('start_or_steer_turn');
    await panel.getByRole('button', { name: '编辑任务' }).click();
    await expect(editor.getByLabel('动作', { exact: true })).toHaveValue('start_or_steer_turn');
    await expect(editor.getByLabel('程序', { exact: true })).toHaveValue('node');
    const advanced = editor.locator('details').filter({ hasText: '高级配置' });
    if (await advanced.getAttribute('open') === null) await advanced.locator('summary').click();
    await expect(editor.getByLabel('内存上限（MiB）')).toHaveValue(String(updated.configuration.condition.script.memory_limit_mb));
    await editor.getByRole('button', { name: '取消编辑' }).click();
    const [, read] = await planChatCalls(session.session_id, thread, [
      { label: 'task-read', calls: [tool('read-model-task', { action: 'get', task_id: updated.task_id })] },
      { label: 'task-confirmed', text: '已读取任务的最新设置。' },
    ], ...callOptions);
    await send('读取刚才的任务设置。');
    await expect(section(page)).toContainText('已读取任务的最新设置。');
    const toolResult = (await modelRequest(read)).messages.find(message => message.tool_call_id === 'read-model-task');
    expect(toolResult?.content).toContain('start_or_steer_turn');
    expect(toolResult?.content).toContain('builtin.script');
    result.taskModelEdit = { task_id: updated.task_id, initialRevision: original.revision,
      revision: updated.revision, requestId: response.headers()['x-request-id'], trigger: updated.configuration.trigger };
  } else if (historyTurns) {
    const queueRows = target => section(target).locator('.chat-pending-composer-item');
    const ids = target => queueRows(target).evaluateAll(rows => rows.map(row => row.dataset.messageId));
    const original = historyPending.map(entry => entry.message_id);
    const reordered = [...original].reverse();
    result.phase = 'queue-history-observe';
    for (const target of pages) {
      await section(target).locator('[data-status-section="queue"]').click();
      await expect.poll(() => ids(target)).toEqual(original);
      await expect(section(target)).toContainText(`历史回复 ${historyTurns}。`);
    }
    await expect.poll(() => pendingBusiness.size).toBe(0);
    const disconnected = peerSocket;
    dropQueueFrame = { thread, first: reordered[0] };
    const orderResponse = page.waitForResponse(responseAt(`${threadRoot}/pending-requests/order`, 'PUT'));
    await queueRows(page).nth(1).locator('.chat-pending-drag-handle').press('Alt+ArrowUp');
    const order = await orderResponse;
    expect(order.ok()).toBe(true);
    const { data: ordered } = await order.json();
    await expect.poll(() => ids(page)).toEqual(reordered);
    await expect.poll(() => droppedQueueFrame?.revision).toBe(ordered.thread_revision);
    await peerClosedForFrame;
    await expect.poll(() => ids(pages[1])).toEqual(reordered);
    const recoveryMs = performance.now() - droppedQueueFrame.at;
    expect(peerSocket).not.toBe(disconnected);
    const reads = result.httpRequests.filter(entry => entry.phase === result.phase && entry.client === 1);
    expect(reads.filter(entry => entry.path.endsWith('/history'))).toEqual([]);
    expect(reads.filter(entry => entry.path.endsWith('/pending-requests')).length).toBeLessThanOrEqual(1);
    const frames = pendingEvents.filter(entry => entry.phase === result.phase && entry.client === 1 && entry.thread === thread);
    expect(frames.some(frame => frame.revision === ordered.thread_revision)).toBe(true);
    expect(Math.max(...frames.map(frame => frame.bytes))).toBeLessThanOrEqual(512 * 1024);
    result.phase = 'queue-history-warm-open';
    await page.evaluate(() => globalThis.workbench.commands.executeCommand('workbench.action.closeActiveEditor'));
    await expect(composer(page)).toHaveCount(0);
    const entry = page.locator(`.native-session-navigation button[data-session-id="${session.session_id}"]`);
    await expect(entry).toBeVisible();
    // 可输入早于历史终态装载，活动提醒首读属于本次打开。
    const warmActivity = page.waitForResponse(responseAt(`${threadRoot}/status-notices/activities`, 'GET'));
    const opening = performance.now();
    await entry.dblclick();
    await expect(composer(page)).toBeEnabled({ timeout: 5_000 });
    const warmMs = performance.now() - opening;
    await expect(section(page)).toContainText(`历史回复 ${historyTurns}。`);
    expect((await warmActivity).ok()).toBe(true);
    await expect.poll(() => pendingBusiness.size).toBe(0);
    const warmReads = result.httpRequests.filter(entry => entry.phase === result.phase);
    result.queueHistory = { historyTurns, original, reordered, coldMs: openTimes, warmMs, recoveryMs, reads, frames,
      warmReads, droppedQueueFrame, requestId: order.headers()['x-request-id'] };
    expect(Math.max(...openTimes)).toBeLessThanOrEqual(3000);
    expect(warmMs).toBeLessThanOrEqual(2000);
    result.phase = 'queue-history-idle';
    await new Promise(resolve => setTimeout(resolve, 2200));
    expect(result.httpRequests.filter(request => request.phase === result.phase)).toEqual([]);
  } else if (queuePagination) {
    result.phase = 'queue-pagination';
    await api(control, { action: 'pause', operation_id: crypto.randomUUID().replaceAll('-', '') });
    const acceptedIds = [];
    for (let index = 0; index < 35; index++) {
      const input = await api(`${threadRoot}/messages`, { operation_id: crypto.randomUUID(),
        message: { content: `待发第 ${index + 1} 条` }, run: { delivery: 'after_execution' } });
      expect(input.job_id).toBeNull();
      acceptedIds.push(input.message_id);
    }
    const queueTrigger = target => section(target).locator('[data-status-section="queue"]');
    const rows = target => section(target).locator('.chat-pending-composer-item');
    const ids = target => rows(target).evaluateAll(items => items.map(item => item.dataset.messageId));
    const loadMore = target => section(target).getByRole('button', { name: '加载更多排队消息', exact: true });
    for (const target of pages) {
      await expect(queueTrigger(target)).toHaveAttribute('aria-expanded', 'false');
      await queueTrigger(target).click();
      await expect.poll(() => ids(target)).toEqual(acceptedIds.slice(0, 32));
      await loadMore(target).click();
      await expect.poll(() => ids(target)).toEqual(acceptedIds);
    }
    result.phase = 'queue-pagination-reconnect';
    let releasePeer;
    connectPeer = new Promise(resolve => { releasePeer = resolve; });
    run.addCleanup('release-paginated-queue-peer', () => releasePeer());
    const disconnected = peerSocket;
    await disconnected.close({ code: 1012 });
    const reordered = page.waitForResponse(responseAt(`${threadRoot}/pending-requests/order`, 'PUT'));
    await rows(page).nth(32).locator('.chat-pending-drag-handle').press('Alt+ArrowUp');
    const response = await reordered;
    expect(response.ok()).toBe(true);
    const expected = [...acceptedIds];
    [expected[31], expected[32]] = [expected[32], expected[31]];
    const reconnectAt = performance.now();
    releasePeer();
    await expect.poll(() => ids(pages[1])).toEqual(expected.slice(0, 32));
    const recoveryMs = performance.now() - reconnectAt;
    expect(peerSocket).not.toBe(disconnected);
    const recoveryReads = result.httpRequests.filter(entry =>
      entry.phase === 'queue-pagination-reconnect' && entry.client === 1 && entry.method === 'GET');
    expect(recoveryReads.filter(entry => entry.path.endsWith('/history'))).toEqual([]);
    expect(recoveryReads.filter(entry => entry.path.endsWith('/pending-requests')).length).toBeLessThanOrEqual(1);
    const recoveredFrames = controlEvents.filter(entry =>
      entry.phase === 'queue-pagination-reconnect' && entry.client === 1 && entry.thread === thread);
    expect(recoveredFrames.length).toBeGreaterThan(0);
    expect(Math.max(...recoveredFrames.map(entry => entry.bytes))).toBeLessThanOrEqual(512 * 1024);
    result.phase = 'queue-pagination-continued';
    for (const target of pages) {
      await expect.poll(() => ids(target)).toEqual(expected.slice(0, 32));
      await loadMore(target).click();
      await expect.poll(() => ids(target)).toEqual(expected);
      await expect(loadMore(target)).toHaveCount(0);
    }
    result.queuePagination = { total: expected.length, before: acceptedIds, after: expected,
      requestId: response.headers()['x-request-id'], recoveryMs, recoveryReads,
      recoveryFrameBytes: recoveredFrames.map(entry => entry.bytes) };
    for (const [theme, name, scheme] of [['dark', 'Dark Modern', 'vs-dark'], ['light', 'Light Modern', 'vs']]) {
      await selectTheme(name, scheme);
      await expect(rows(page)).toHaveCount(35);
      await writeFile(artifact(`queue-pagination-contrast-${theme}.log`), execFileSync('bun', [
        'run', 'check:theme-contrast', '--', page.url(), '--cdp', `http://127.0.0.1:${cdpPort}`,
        '--selector', '.backyard-react-surface >> .chat-pending-composer-item',
      ], { timeout: 30_000, encoding: 'utf8' }));
    }
    result.phase = 'queue-pagination-warm-open';
    await page.evaluate(() => globalThis.workbench.commands.executeCommand('workbench.action.closeActiveEditor'));
    await expect(composer(page)).toHaveCount(0);
    const entry = page.locator(`.native-session-navigation button[data-session-id="${session.session_id}"]`);
    await expect(entry).toBeVisible();
    const reopening = performance.now();
    await entry.dblclick();
    await expect(composer(page)).toBeEnabled({ timeout: 5_000 });
    const warmMs = performance.now() - reopening;
    result.queuePagination.open = { coldMs: openTimes, warmMs };
    expect(Math.max(...openTimes)).toBeLessThanOrEqual(3000);
    expect(warmMs).toBeLessThanOrEqual(2000);
  } else if (process.env.BACKYARD_STEERING_SCENARIO === 'mixed-queue') {
    result.phase = 'mixed-queue';
    const [active, final, user] = await planChatCalls(session.session_id, thread, [
      { label: 'held', calls: [{ id: 'hold-queue', name: 'read_file', arguments: { path: 'README.md' } }] },
      { label: 'finished', text: '当前模型请求完成。' },
      { label: 'user-next', text: '处理排队用户输入。' },
    ], 'fixture-chat', required('BACKYARD_STEER_MODEL_ENDPOINT') + '/chat/completions');
    const activeTool = await holdToolResult(active, 'hold-queue');
    await hold(user);
    const submit = content => api(`${threadRoot}/messages`, {
      operation_id: crypto.randomUUID(), message: { content }, run: { delivery: 'after_execution' },
    });
    const opened = await submit('暂时保留这一轮的执行槽');
    await activeTool.wait();
    const tasks = '/api/v1/persistent-tasks';
    const taskText = '只在状态栏预览的排队任务';
    const task = await api(tasks, {
      enabled: true, idempotency_key: 'mixed-queue-task',
      configuration: {
        name: '混合队列任务', trigger: { type_id: 'builtin.manual', version: '1' },
        condition: { type_id: 'builtin.always', version: '1' },
        context: { type_id: 'builtin.literal', version: '1', content: taskText, mode: 'event' },
        action: { type_id: 'builtin.runtime_source', version: '1', target_uri: uri, delivery_mode: 'queue' },
        policies: { completion: 'continuous', misfire: 'skip', match_mode: 'each_match' },
      },
    });
    await api(`${tasks}/${task.task_id}/checks`, {
      expected_revision: task.revision, idempotency_key: 'mixed-queue-check', check_only: false,
    });
    const trigger = target => section(target).locator('[data-status-section="queue"]');
    await expect.poll(async () => (await queuedSnapshot()).requests.map(item => item.task_trigger)).toEqual(['persistent_task']);
    for (const target of pages) await expect(trigger(target)).toHaveCount(0);
    const received = page.waitForResponse(messageResponse);
    await composer(page).fill('状态栏中的用户队列消息');
    await composer(page).press('Enter');
    const firstUser = (await (await received).json()).data;
    expect(firstUser.disposition).toBe('queued');
    await expect(trigger(page)).toHaveAttribute('aria-expanded', 'true');
    await expect(trigger(pages[1])).toHaveAttribute('aria-expanded', 'false');
    await trigger(pages[1]).click();
    const snapshot = await queuedSnapshot();
    const source = snapshot.requests.find(item => item.task_trigger === 'persistent_task');
    expect(snapshot.requests).toHaveLength(2);
    expect(source).toMatchObject({ job_id: null, reorderable: true, withdrawable: true, editable: false, steerable: true });
    expect(snapshot.requests.find(item => item.message_id === firstUser.message_id))
      .toMatchObject({ withdrawable: true, editable: true, steerable: true });
    expect((await api(control)).execution_id).toBe(opened.execution_id);
    for (const target of pages) {
      const rows = section(target).locator('.chat-pending-composer-item');
      await expect(rows).toHaveCount(2);
      expect(await rows.evaluateAll(items => items.map(item => item.dataset.messageId)))
        .toEqual(snapshot.requests.map(item => item.message_id));
      const internal = section(target).locator(`.chat-pending-composer-item[data-message-id="${source.message_id}"]`);
      await expect(internal).toContainText(source.content || '持久任务触发');
      await expect(internal.locator('.chat-pending-drag-handle')).toHaveCount(1);
      await expect(section(target).locator('.chat-turn').filter({ hasText: taskText })).toHaveCount(0);
    }
    await page.evaluate(() => {
      const url = new URL(location.href);
      url.searchParams.set('theme-contrast-probe', 'mixed-queue');
      history.replaceState(history.state, '', url);
    });
    for (const [theme, name, scheme] of [['dark', 'Dark Modern', 'vs-dark'], ['light', 'Light Modern', 'vs']]) {
      await selectTheme(name, scheme);
      await expect(section(page).locator('.chat-pending-composer-item')).toHaveCount(2);
      await writeFile(artifact(`mixed-queue-contrast-${theme}.log`), execFileSync('bun', [
        'run', 'check:theme-contrast', '--', page.url(), '--cdp', `http://127.0.0.1:${cdpPort}`,
        '--selector', '.backyard-react-surface >> .chat-pending-composer-item',
      ], { timeout: 30_000, encoding: 'utf8' }));
    }
    await page.setViewportSize({ width: 650, height: 900 });
    await expect(section(page).locator('.chat-pending-composer-item')).toHaveCount(2);
    await page.screenshot({ path: artifact('mixed-queue-light-narrow.png') });
    await page.setViewportSize({ width: 1280, height: 900 });
    const removed = await submit('打开菜单前的第二条用户消息');
    const visibleQueueIds = target => section(target).locator('.chat-pending-composer-item')
      .evaluateAll(items => items.map(item => item.dataset.messageId));
    for (const target of pages)
      await expect.poll(() => visibleQueueIds(target)).toEqual([firstUser.message_id, removed.message_id, source.message_id]);

    result.phase = 'mixed-queue-reconnect';
    let reconnect;
    connectPeer = new Promise(resolve => { reconnect = resolve; });
    run.addCleanup('release-mixed-queue-peer', () => reconnect());
    const oldPeerSocket = peerSocket;
    const startedAt = performance.now();
    await oldPeerSocket.close({ code: 1012 });
    const secondInput = section(page).locator(`.chat-pending-composer-item[data-message-id="${removed.message_id}"]`);
    const reordered = page.waitForResponse(responseAt(`${threadRoot}/pending-requests/order`, 'PUT'));
    await secondInput.locator('.chat-pending-drag-handle').press('Alt+ArrowUp');
    const orderResponse = await reordered;
    expect(orderResponse.ok()).toBe(true);
    const reorderedSnapshot = (await orderResponse.json()).data;
    const expectedOrder = [removed.message_id, firstUser.message_id, source.message_id];
    expect(reorderedSnapshot.requests.map(item => item.message_id)).toEqual(expectedOrder);
    await expect.poll(() => visibleQueueIds(page)).toEqual(expectedOrder);
    const reconnectAt = performance.now();
    reconnect();
    await expect.poll(() => visibleQueueIds(pages[1])).toEqual(expectedOrder);
    expect(peerSocket).not.toBe(oldPeerSocket);
    const peerReads = result.httpRequests.filter(item =>
      item.phase === 'mixed-queue-reconnect' && item.client === 1 && item.method === 'GET');
    expect(peerReads.filter(item => item.path.endsWith('/history'))).toEqual([]);
    expect(peerReads.filter(item => item.path.endsWith('/pending-requests')).length).toBeLessThanOrEqual(1);
    result.mixedQueueRecovery = { order: expectedOrder, requestId: orderResponse.headers()['x-request-id'],
      disconnectedMs: reconnectAt - startedAt, recoveryMs: performance.now() - reconnectAt, peerReads };

    result.phase = 'mixed-queue-steer';
    const steeringPath = `${threadRoot}/pending-requests/${removed.message_id}/steer`;
    const steered = pages[1].waitForResponse(responseAt(steeringPath));
    await section(pages[1]).locator(`.chat-pending-composer-item[data-message-id="${removed.message_id}"]`)
      .getByRole('button', { name: '引导', exact: true }).click();
    const steeringResponse = await steered;
    expect(steeringResponse.ok()).toBe(true);
    const steeringReceipt = (await steeringResponse.json()).data;
    expect(steeringReceipt).toMatchObject({ message_id: removed.message_id, operation_id: removed.operation_id,
      disposition: 'pending_steering', job_id: null });
    for (const target of pages)
      await expect(section(target).locator(`.chat-pending-composer-item[data-message-id="${removed.message_id}"]`)
        .getByLabel('引导待采用')).toBeVisible();
    result.mixedQueueSteering = { ...steeringReceipt, requestId: steeringResponse.headers()['x-request-id'] };

    result.phase = 'mixed-queue-withdrawal';
    await trigger(page).click({ button: 'right' });
    const batch = page.getByRole('menuitem', { name: '撤回全部排队消息', exact: true });
    await expect(batch).toBeVisible();
    const arrival = '另一个窗口在菜单打开后发送的消息';
    await composer(pages[1]).fill(arrival);
    await composer(pages[1]).press('Enter');
    await expect.poll(async () => (await queuedSnapshot()).requests.length).toBe(4);
    await batch.click();
    await expect.poll(async () => (await queuedSnapshot()).requests.map(item => item.content))
      .toEqual([arrival]);
    for (const messageId of expectedOrder)
      await expect(section(pages[1]).locator(`.chat-pending-composer-item[data-message-id="${messageId}"]`)).toHaveCount(0);
    await contexts[1].close();
    await activeTool.release();
    await waitFrame(user);
    expect((await modelRequest(final)).messages.some(message => message.role === 'tool')).toBe(true);
    expect((await modelRequest(user)).messages.at(-1).content).toBe(arrival);
    await releaseFrame(user);
    await expect(trigger(page)).toHaveCount(0);
    result.mixedQueue = snapshot.requests.map(({ message_id, task_trigger, position }) => ({ message_id, task_trigger, position }));
    result.mixedQueueWithdrawal = { removed: [firstUser.message_id, removed.message_id, source.message_id], keptBody: arrival };
  } else if (process.env.BACKYARD_STEERING_SCENARIO === 'waiting-attachments') {
    result.phase = 'waiting-attachments';
    const [current, plain, attached] = await planChatCalls(session.session_id, thread, [
      { label: 'current', text: '本轮已完成。' },
      { label: 'plain', text: '先处理已被后端接收的普通消息。' },
      { label: 'attached', text: '已收到这份附件。' },
    ], 'fixture-chat', required('BACKYARD_STEER_MODEL_ENDPOINT') + '/chat/completions');
    await hold(current);
    await hold(attached);
    await api(`${threadRoot}/messages`, {
      operation_id: crypto.randomUUID(), message: { content: '保留当前执行槽' }, run: { delivery: 'after_execution' },
    });
    await waitFrame(current);
    let releaseUpload, reachedCompletion;
    const completing = new Promise(resolve => { reachedCompletion = resolve; });
    const finishUpload = new Promise(resolve => { releaseUpload = resolve; });
    run.addCleanup('release-attachment-upload', () => releaseUpload());
    const uploadURL = /\/workspace\/files\/transfers\/op_[^/]+\/complete$/;
    const failFirstUpload = async route => {
      reachedCompletion();
      await finishUpload;
      await route.abort();
    };
    await page.route(uploadURL, failFirstUpload);
    const authoritativeText = '上传期间先入队的普通消息';
    const attachmentText = '等待上传的本机消息';
    await section(page).locator('input.composer-file-input').setInputFiles({
      name: '等候上传.txt', mimeType: 'text/plain', buffer: Buffer.from('attachment-waiting-body'),
    });
    await completing;
    await composer(page).fill(attachmentText);
    await composer(page).press('Control+Enter');
    await expect(composer(page)).toHaveValue(attachmentText);
    expect((await queuedSnapshot()).requests).toEqual([]);
    await composer(page).press('Enter');
    const localRow = section(page).getByRole('listitem').filter({ hasText: attachmentText });
    await expect(localRow).toBeVisible();
    await expect(composer(page)).toHaveValue('');
    const operationId = await localRow.getAttribute('data-operation-id');
    expect(operationId).toMatch(/^op_/);
    expect((await queuedSnapshot()).requests).toEqual([]);
    await expect(section(pages[1]).getByText(attachmentText, { exact: true })).toHaveCount(0);
    const localQueue = section(page).locator('[data-status-section="queue"]');
    const queueStatus = section(page).locator('.thread-status');
    await expect(localQueue).toHaveAttribute('aria-label', '队列 1');
    await expect(localRow).toContainText('等待附件上传');
    await queueStatus.screenshot({ path: artifact('queue-attachment.png') });

    const plainResponse = page.waitForResponse(messageResponse);
    await composer(page).fill(authoritativeText);
    await composer(page).press('Enter');
    expect((await (await plainResponse).json()).data.disposition).toBe('queued');
    await expect(section(page).locator('.chat-pending-composer-item')).toHaveCount(2);
    await expect(section(page).locator('.chat-pending-composer-item').first()).toContainText(authoritativeText);
    await expect(localQueue).toHaveAttribute('aria-label', '队列 2');
    await queueStatus.screenshot({ path: artifact('queue-with-attachment.png') });
    const otherQueue = section(pages[1]).locator('[data-status-section="queue"]');
    await expect(otherQueue).toHaveAttribute('aria-label', '队列 1');
    await expect(otherQueue).toHaveAttribute('aria-expanded', 'false');
    await otherQueue.click();
    await expect(section(pages[1]).locator('.chat-pending-composer-item')).toHaveCount(1);
    for (const [theme, name, scheme] of [['dark', 'Dark Modern', 'vs-dark'], ['light', 'Light Modern', 'vs']]) {
      await selectTheme(name, scheme);
      await expect(localRow).toBeVisible();
      await writeFile(artifact(`waiting-attachments-contrast-${theme}.log`), execFileSync('bun', [
        'run', 'check:theme-contrast', '--', page.url(), '--cdp', `http://127.0.0.1:${cdpPort}`, '--selector',
        '.backyard-react-surface >> .thread-status',
      ], { timeout: 30_000, encoding: 'utf8' }));
    }
    const messageURL = new RegExp(`${threadRoot}/messages$`);
    const unconfirmedText = '提交结果待确认的本机消息';
    const overtakingText = '后发但先入队的普通消息';
    const earlierRequest = Promise.withResolvers();
    run.addCleanup('放行暂缓送达的普通消息', () => earlierRequest.resolve());
    const delayEarlier = async route => {
      if (route.request().postDataJSON().message.content === unconfirmedText) await earlierRequest.promise;
      await route.continue();
    };
    await page.route(messageURL, delayEarlier);
    await composer(page).fill(unconfirmedText);
    await composer(page).press('Enter');
    const unconfirmedRow = section(page).getByRole('listitem').filter({ hasText: unconfirmedText });
    await expect(unconfirmedRow).toBeVisible();
    await expect(localQueue).toHaveAttribute('aria-label', '队列 3');
    const queueList = queueStatus.locator('[data-status-panel="queue"] [role="list"]');
    const rows = queueList.getByRole('listitem');
    const dragHandles = queueList.locator('button[draggable="true"]');
    const boundary = queueList.locator('[data-message-id] + .composer-submission-row');
    await expect(rows).toHaveText([/上传期间先入队/, /等待上传的本机/, /提交结果待确认/]);
    await expect(boundary).toContainText(attachmentText);
    await expect(boundary).toHaveCSS('box-shadow', /0px 2px 0px 0px/);
    await expect(dragHandles).toHaveCount(0);
    await expect(otherQueue).toHaveAttribute('aria-label', '队列 1');
    await queueStatus.screenshot({ path: artifact('queue-all-states.png') });
    await page.setViewportSize({ width: 650, height: 850 });
    await page.screenshot({ path: artifact('waiting-attachments-light-narrow.png') });

    const overtakingResponse = page.waitForResponse(messageResponse);
    await composer(page).fill(overtakingText);
    await composer(page).press('Enter');
    const overtaking = (await (await overtakingResponse).json()).data;
    expect(overtaking.disposition).toBe('queued');
    expect((await queuedSnapshot()).requests.map(item => item.content)).toEqual([authoritativeText, overtakingText]);
    await expect(rows).toHaveText([/上传期间先入队/, /后发但先入队/, /等待上传的本机/, /提交结果待确认/]);
    await expect(dragHandles).toHaveCount(2);
    const unconfirmedId = await unconfirmedRow.getAttribute('data-operation-id');
    await queueList.evaluate((list, id) => {
      const row = list.querySelector(`[data-operation-id="${id}"]`);
      const status = list.closest('.thread-status');
      const trigger = status.querySelector('[data-status-section="queue"]');
      const heights = row => [status.offsetHeight, trigger.offsetHeight, row.offsetHeight];
      const before = heights(row);
      globalThis.queueHandoff = new Promise(resolve => {
        const observer = new MutationObserver(() => {
          const accepted = list.querySelector(`[data-operation-id="${id}"][data-message-id]`);
          if (!accepted) return;
          observer.disconnect();
          const movements = accepted.getAnimations().flatMap(animation => animation.effect.getKeyframes().map(frame => frame.transform));
          resolve({ before, after: heights(accepted), movements });
        });
        observer.observe(list, { childList: true, subtree: true });
      });
    }, unconfirmedId);
    const earlierResponse = page.waitForResponse(messageResponse);
    earlierRequest.resolve();
    const earlier = (await (await earlierResponse).json()).data;
    expect(earlier.disposition).toBe('queued');
    await expect(rows).toHaveText([/上传期间先入队/, /后发但先入队/, /提交结果待确认/, /等待上传的本机/]);
    const handoff = await page.evaluate(() => globalThis.queueHandoff);
    expect(handoff.after).toEqual(handoff.before);
    expect(handoff.movements).toEqual([`translateY(${handoff.before[2]}px)`, 'translateY(0px)']);
    await expect(dragHandles).toHaveCount(3);
    await expect(boundary).toContainText(attachmentText);
    await page.unroute(messageURL, delayEarlier);
    const earlierRow = queueList.locator(`[data-message-id="${earlier.message_id}"]`);
    await earlierRow.locator('button[draggable="true"]').dragTo(localRow);
    expect((await queuedSnapshot()).requests.map(item => item.content))
      .toEqual([authoritativeText, overtakingText, unconfirmedText]);
    await earlierRow.locator('button[draggable="true"]').dragTo(rows.first());
    await expect.poll(async () => (await queuedSnapshot()).requests.map(item => item.content))
      .toEqual([unconfirmedText, authoritativeText, overtakingText]);
    await earlierRow.locator('button[draggable="true"]').dragTo(queueList.locator(`[data-message-id="${overtaking.message_id}"]`));
    await expect.poll(async () => (await queuedSnapshot()).requests.map(item => item.content))
      .toEqual([authoritativeText, overtakingText, unconfirmedText]);
    await api(`${threadRoot}/pending-requests/withdraw`, { message_ids: [overtaking.message_id, earlier.message_id] });
    await expect(rows).toHaveText([/上传期间先入队/, /等待上传的本机/]);

    let submissionRequests = 0;
    let finishSubmission;
    const submission = new Promise(resolve => { finishSubmission = resolve; });
    await page.route(messageURL, async route => {
      const request = route.request().postDataJSON();
      if (request.operation_id !== operationId) { await route.continue(); return; }
      submissionRequests += 1;
      const response = await route.fetch();
      finishSubmission({ request, response: await response.json() });
      await route.abort();
    });
    releaseUpload();
    const retryUpload = localRow.getByRole('button', { name: '重新上传附件', exact: true });
    await expect(retryUpload).toBeVisible({ timeout: 20_000 });
    await page.unroute(uploadURL, failFirstUpload);
    await retryUpload.click();
    const { request, response } = await submission;
    expect(response.data.disposition).toBe('queued');
    expect(request.message.attachments).toHaveLength(1);
    expect(request.message.attachments[0].directory_uri).toMatch(/^backyard:/);
    expect(request.message.attachments[0].data_url).toBeUndefined();
    await expect(section(pages[1]).locator('.chat-pending-composer-item')).toHaveCount(2);
    const snapshot = await queuedSnapshot();
    expect(snapshot.requests.map(item => item.content)).toEqual([authoritativeText, attachmentText]);
    await expect.poll(async () => (await api(operationPath({ operation_id: operationId }))).accepted.disposition).toBe('queued');
    await expect(section(page).locator(`.chat-pending-composer-item[data-message-id="${response.data.message_id}"]`)).toHaveCount(1);
    await expect(boundary).toHaveCount(0);
    expect(submissionRequests).toBe(1);
    await page.unroute(messageURL);
    await releaseFrame(current);
    await waitFrame(attached);
    expect((await modelRequest(plain)).messages.at(-1).content).toContain(authoritativeText);
    await releaseFrame(attached);
    result.waitingAttachments = { operationId, submissionRequests, retriedUpload: true, lostBrowserResponse: true, handoff,
      attachment: request.message.attachments[0],
      order: snapshot.requests.map(item => item.message_id) };
  } else if (process.env.BACKYARD_STEERING_SCENARIO === 'waiting-attachments-recovery') {
    result.phase = 'waiting-attachments-recovery';
    let reachedCompletion, abortUpload;
    const completing = new Promise(resolve => { reachedCompletion = resolve; });
    const finish = new Promise(resolve => { abortUpload = resolve; });
    run.addCleanup('abort-waiting-attachment-upload', () => abortUpload());
    await page.route(/\/workspace\/files\/transfers\/op_[^/]+\/complete$/, async route => {
      reachedCompletion();
      await finish;
      await route.abort();
    }, { times: 1 });
    const text = '刷新后保留的附件等待消息';
    const rowFor = operationId => section(page).locator(`.composer-submission-row[data-operation-id="${operationId}"]`);
    await section(page).locator('input.composer-file-input').setInputFiles({
      name: '刷新时缺少.txt', mimeType: 'text/plain', buffer: Buffer.from('local-attachment-source'),
    });
    await completing;
    await composer(page).fill(text);
    await composer(page).press('Enter');
    const first = section(page).locator('.composer-submission-row').filter({ hasText: text });
    await expect(first).toBeVisible();
    const original = await first.getAttribute('data-operation-id');
    abortUpload();
    await expect(first.getByRole('button', { name: '重新上传附件', exact: true })).toBeVisible();
    // 只注入本机源文件已丢失。等待身份、回执、草稿和服务端传输保持真实。
    await page.evaluate(operationId => new Promise((resolve, reject) => {
      const open = indexedDB.open('backyard-browser-views');
      open.onerror = () => reject(open.error);
      open.onsuccess = () => {
        const db = open.result;
        const transaction = db.transaction('views', 'readwrite');
        let changed = false;
        const scan = transaction.objectStore('views').openCursor();
        scan.onsuccess = () => {
          const cursor = scan.result;
          if (!cursor) return;
          const entry = typeof cursor.key === 'string' && cursor.key.startsWith('composer-inputs:')
            && cursor.value.entries.find(item => item.operationId === operationId);
          if (entry) {
            delete entry.attachments[0].transfer.source;
            cursor.update(cursor.value);
            changed = true;
          } else cursor.continue();
        };
        transaction.onabort = () => { db.close(); reject(transaction.error); };
        transaction.oncomplete = () => {
          db.close();
          if (changed) resolve();
          else reject(new Error('原附件等待项不存在'));
        };
      };
    }), original);
    await page.reload({ waitUntil: 'domcontentloaded' });
    await waitForRestoredEditors(page);
    await page.locator(`button[data-session-id="${session.session_id}"]`).dblclick({ timeout: 30_000 });
    await expect(composer(page)).toBeEnabled({ timeout: 30_000 });
    const details = section(page).locator('[data-status-section="queue"]');
    await expect(details).toBeVisible();
    if (await details.getAttribute('aria-expanded') === 'false') await details.click();
    const restored = rowFor(original);
    await expect(restored).toContainText('取回消息后重新选择缺失的文件');
    await expect(restored.getByRole('button', { name: '重新上传附件', exact: true })).toHaveCount(0);
    await restored.getByRole('button', { name: '编辑消息', exact: true }).click();
    await expect(composer(page)).toHaveValue(text);
    await expect(restored).toHaveCount(0);
    await composer(page).press('Enter');
    const waitingAgain = section(page).locator('.composer-submission-row').filter({ hasText: text });
    await expect(waitingAgain).toBeVisible();
    const withdrawn = await waitingAgain.getAttribute('data-operation-id');
    expect(withdrawn).not.toBe(original);
    await waitingAgain.getByRole('button', { name: '撤回排队消息', exact: true }).click();
    await expect(waitingAgain).toHaveCount(0);
    expect((await queuedSnapshot()).requests).toEqual([]);
    for (const operation_id of [original, withdrawn]) {
      expect(await api(operationPath({ operation_id }))).toMatchObject({ status: 'unknown', accepted: null });
    }
    result.waitingAttachmentsRecovery = { original, withdrawn, reloadedMissingFile: true };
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
      const lastChoiceBox = await enterChoice(defaults, '引导').boundingBox();
      expect((await preferenceHint.boundingBox()).y).toBeGreaterThanOrEqual(lastChoiceBox.y + lastChoiceBox.height);
      await enterChoice(defaults, '引导').click({ delay: 120 });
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
      await expect(enterChoice(defaults, '引导')).toHaveAttribute('aria-checked', 'true');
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
      await expect(enterChoice(defaults, '引导')).toHaveAttribute('aria-checked', 'true');
      await defaultChoice(defaults, '暂停').click({ delay: 120 });
      await expect(defaults).toBeHidden();
      defaults = await openDefaults(page, true);
      await expect(defaultChoice(defaults, '暂停')).toHaveAttribute('aria-checked', 'true');
      await enterChoice(defaults, '排队').click({ delay: 120 });
      await expect(defaults).toBeHidden();
      const idleBox = await primaryBox();
      const [original, followup] = await planChatCalls(session.session_id, thread,
        [{ label: 'goal-before-steer', reasoning: '先检查工作区。', text: '这段不会进入替换请求。' },
          { label: 'goal-controlled', text: '显式控制不会中断这一轮' }],
        'fixture-chat', required('BACKYARD_STEER_MODEL_ENDPOINT') + '/chat/completions');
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
      expect(queuedHttp.request().postDataJSON().run.delivery).toBe('after_execution');
      const queued = (await queuedHttp.json()).data;
      result.handoffs.push({ scenario: 'queue-admission', elapsedMs: performance.now() - queueStarted });
      expect(queued).toMatchObject({ disposition: 'queued', job_id: null, turn_id: null });
      const queuedRow = section(page).locator('.chat-pending-composer-item').filter({ hasText: '这条普通消息应排队' });
      await expect(queuedRow).toBeVisible();
      await queuedRow.getByRole('button', { name: '撤回排队消息', exact: true }).click();
      await expect(queuedRow).toHaveCount(0);

      const steeringText = '把检查范围缩到本工作区';
      await composer(page).fill(steeringText);
      await expect(section(page).locator('.composer-actions').getByRole('button', { name: '引导', exact: true })).toHaveCount(0);
      const steerResponse = page.waitForResponse(messageResponse);
      const steerStarted = performance.now();
      await composer(page).press('Control+Enter');
      const steerHttp = await steerResponse;
      expect(steerHttp.status()).toBe(200);
      const steer = (await steerHttp.json()).data;
      expect(steer.delivery).toBe('start_or_steer_turn');
      const receiptPath = operationPath(steer);
      expect((await api(control)).execution_id).toBe(active.execution_id);
      await waitFrame(followup);
      const replacementWire = JSON.stringify((await modelRequest(followup)).messages);
      expect(replacementWire).toContain(steeringText);
      expect(replacementWire).not.toContain('先检查工作区。');
      await releaseFrame(original);
      const settledSteer = (await api(receiptPath)).accepted;
      expect(settledSteer).toMatchObject({ disposition: 'applied', execution_id: active.execution_id, job_id: active.job_id });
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
      const completedSteer = (await api(receiptPath)).accepted;
      expect(completedSteer).toMatchObject({ assembly_id: settledSteer.assembly_id, execution_outcome: 'completed' });
      await measureWarmReceipts(receiptPath, ({ accepted }) => {
        expect(accepted.revision).toBeGreaterThanOrEqual(completedSteer.revision);
        expect(accepted).toEqual({ ...completedSteer, revision: accepted.revision });
      });
      result.phase = 'composer-resume';
      expect((await api(control, { action: 'pause', operation_id: crypto.randomUUID().replaceAll("-", "") })).state).toBe('paused');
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
          { id: 'goal-pause-from-steering', name: 'manage_task', arguments: { kind: 'goal', action: 'pause' } },
        ] },
        { label: 'goal-paused-final', text: '目标已根据补充要求暂停' },
      ], 'fixture-chat', required('BACKYARD_STEER_MODEL_ENDPOINT') + '/chat/completions');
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
      expect(waiting).toMatchObject({ delivery: 'start_or_steer_turn', disposition: 'pending_steering', job_id: null });
      expect((await api(goalPath)).goal.status).toBe('active');
      expect((await api(control)).execution_id).toBe(running.execution_id);
      await testControl({ action: 'release', ...batchBarrier });
      await waitFrame(pauseCall);
      const applied = (await api(operationPath(waiting))).accepted;
      expect(applied).toMatchObject({ disposition: 'applied', execution_id: running.execution_id, job_id: running.job_id });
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
  const [first, next, ordinary] = await planChatCalls(session.session_id, thread, [
    { label: 'active', calls: [{ id: 'read-doc', name: 'read_file', arguments: { path: 'README.md' } }] },
    { label: 'after-guidance', text: '引导已经采用。' },
    { label: 'ordinary', text: '普通消息另开一轮。' },
  ], 'fixture-chat', required('BACKYARD_STEER_MODEL_ENDPOINT') + '/chat/completions');
  const currentBatch = await holdToolResult(first, 'read-doc');
  for (const id of [next, ordinary]) await hold(id);
  const send = async (text, key = 'Enter', delivery = 'after_execution') => {
    await composer(page).fill(text);
    const accepted = page.waitForResponse(messageResponse);
    const started = performance.now();
    await composer(page).press(key);
    const response = await accepted;
    const envelope = await response.json();
    expect(response.status(), JSON.stringify(envelope)).toBe(200);
    expect(response.request().postDataJSON().run.delivery).toBe(delivery);
    expect(response.headers()['x-request-id']).toBe(envelope.request_id);
    result.handoffs.push({ scenario: text, elapsedMs: performance.now() - started, requestId: envelope.request_id,
      bytes: (await response.body()).length, data: envelope.data });
    return envelope.data;
  };
  const row = (target, message) => section(target).locator(`.chat-pending-composer-item[data-message-id="${message.message_id}"]`);
  const waitDisposition = async (message, disposition) => {
    await expect.poll(async () => (await api(operationPath(message))).accepted?.disposition).toBe(disposition);
    return (await api(operationPath(message))).accepted;
  };
  const queueTrigger = target => section(target).locator('[data-status-section="queue"]');
  result.phase = 'active';
  await composer(pages[1]).fill('观察端独立草稿');
  const root = await send('A 当前执行');
  await currentBatch.wait();
  const normal = await send('B 普通发送');
  const attachment = page.waitForResponse(response => response.request().method() === 'GET'
    && new URL(response.url()).pathname.startsWith('/api/v1/workspace/files/transfers/op_')
    && Boolean(response.request().headers()['x-backyard-attachment-result-key']));
  await section(page).locator('input.composer-file-input').setInputFiles({
    name: '引导附件.txt', mimeType: 'text/plain', buffer: Buffer.from('attachment-C'),
  });
  expect((await attachment).ok()).toBe(true);
  await expect(section(page).locator('.composer-attachment').getByRole('progressbar')).toHaveCount(0);
  const transfer = await send('C 队列行引导');
  if (await queueTrigger(pages[1]).getAttribute('aria-expanded') === 'false') await queueTrigger(pages[1]).click();
  if (await queueTrigger(page).getAttribute('aria-expanded') === 'false') await queueTrigger(page).click();
  await composer(page).fill('主题验证时保留的草稿');
  await page.evaluate(() => {
    const url = new URL(location.href);
    url.searchParams.set('theme-contrast-probe', 'steering');
    history.replaceState(history.state, '', url);
  });
  const selector = '.backyard-react-surface >> .composer-actions, .chat-pending-direction-button';
  for (const [theme, name, scheme] of [['dark', 'Dark Modern', 'vs-dark'], ['light', 'Light Modern', 'vs']]) {
    await selectTheme(name, scheme);
    await expect(row(page, transfer).getByRole('button', { name: '引导', exact: true })).toBeVisible();
    await writeFile(artifact(`steering-contrast-${theme}.log`), execFileSync('bun', [
      'run', 'check:theme-contrast', '--', page.url(), '--cdp', `http://127.0.0.1:${cdpPort}`, '--selector', selector,
    ], { timeout: 30_000, encoding: 'utf8' }));
  }
  await page.setViewportSize({ width: 640, height: 900 });
  await expect(row(page, transfer).getByRole('button', { name: '引导', exact: true })).toBeVisible();
  await page.screenshot({ path: artifact('steering-light-narrow.png') });
  await page.setViewportSize({ width: 1280, height: 900 });
  const route = `${threadRoot}/pending-requests/${transfer.message_id}/steer`;
  let lostAction;
  await pages[1].route(url => url.pathname === route, async intercepted => {
    const request = intercepted.request();
    const committed = await intercepted.fetch();
    lostAction = { status: committed.status(), requestId: committed.headers()['x-request-id'],
      operationId: request.postDataJSON().operation_id };
    await intercepted.abort('failed');
  }, { times: 1 });
  const actionRequest = pages[1].waitForResponse(responseAt(route));
  const actionStarted = performance.now();
  await row(pages[1], transfer).getByRole('button', { name: '引导', exact: true }).tap();
  const actionResponse = await actionRequest;
  const action = (await actionResponse.json()).data;
  expect(actionResponse.status()).toBe(200);
  expect(lostAction).toMatchObject({ status: 200, operationId: actionResponse.request().postDataJSON().operation_id });
  expect(action).toMatchObject({ operation_id: transfer.operation_id, message_id: transfer.message_id, disposition: 'pending_steering' });
  result.handoffs.push({ scenario: '队列行引导', elapsedMs: performance.now() - actionStarted,
    requestId: actionResponse.headers()['x-request-id'], lostAction, data: action });
  await expect(row(page, transfer)).toContainText('引导待采用');
  const draft = await send('D 草稿引导', 'Control+Enter', 'start_or_steer_turn');
  expect(draft.disposition).toBe('pending_steering');
  expect((await api(control)).execution_id).toBe(root.execution_id);
  await measureWarmReceipts(`${sessionRoot}/pending-requests?thread_id=${thread}`, snapshot => {
    expect(snapshot.requests.filter(item => item.pending_steering).map(item => item.message_id))
      .toEqual([action.message_id, draft.message_id]);
  });

  result.phase = 'warm-write-samples';
  const measurements = { send: [], draft: [], row: [] };
  for (let index = 0; index < 20; index++) {
    const last = () => result.receipts.at(-1);
    const staged = [];
    for (const [name, delivery] of [['send', 'after_execution'], ['draft', 'start_or_steer_turn']]) {
      const receipt = await api(`${threadRoot}/messages`, {
        operation_id: `steering-benchmark-${name}-${index}`,
        message: { content: `测量输入 ${name} ${index}` }, run: { delivery },
      });
      expect(receipt.disposition).toBe(name === 'send' ? 'queued' : 'pending_steering');
      staged.push(receipt.message_id);
      measurements[name].push(last());
    }
    const snapshot = await queuedSnapshot();
    const transferred = await api(`${threadRoot}/pending-requests/${staged[0]}/steer`, {
      operation_id: `steering-benchmark-row-${index}`, expected_thread_revision: snapshot.thread_revision,
    });
    expect(transferred).toMatchObject({ message_id: staged[0], disposition: 'pending_steering' });
    measurements.row.push(last());
    const withdrawn = await api(`${threadRoot}/pending-requests/withdraw`, { message_ids: staged });
    expect(withdrawn.outcomes).toEqual(Object.fromEntries(staged.map(id => [id, 'withdrawn'])));
  }
  result.warmWrites = Object.fromEntries(Object.entries(measurements).map(([name, samples]) => {
    const sorted = samples.map(sample => sample.elapsedMs).sort((a, b) => a - b);
    return [name, { samples, p95: sorted[18], max: sorted.at(-1) }];
  }));
  result.phase = 'same-turn-boundary';
  await contexts[1].setOffline(true);
  await currentBatch.release();
  await waitFrame(next);
  const applied = await waitDisposition(transfer, 'applied');
  expect(applied).toMatchObject({ turn_id: root.turn_id, execution_id: root.execution_id });
  expect(await waitDisposition(draft, 'applied')).toMatchObject({ assembly_id: applied.assembly_id });
  expect((await api(operationPath(normal))).accepted.disposition).toBe('queued');
  const wire = (await modelRequest(next)).messages;
  const names = ['A 当前执行', 'B 普通发送', 'C 队列行引导', 'D 草稿引导'];
  expect(wire.filter(message => message.role === 'user').flatMap(message =>
    names.filter(name => JSON.stringify(message.content).includes(name)))).toEqual([names[0], names[2], names[3]]);
  expect(wire.some(message => message.role === 'tool')).toBe(true);
  await releaseFrame(next);
  await waitFrame(ordinary);
  const opened = await waitDisposition(normal, 'opened');
  expect(opened.turn_id).not.toBe(root.turn_id);
  await releaseFrame(ordinary);
  await expect.poll(async () => (await api(control)).state, { timeout: 30_000 }).toBe('idle');
  await contexts[1].setOffline(false);
  const input = { ...applied, item_id: `item-${applied.message_id}` };
  for (const target of pages) {
    // 先等重连端补齐已完成的下一轮，再操作上一轮的历史折叠标题。
    await expect(turnFor(target, opened)).toContainText('普通消息另开一轮。', { timeout: 30_000 });
    await expect(turnFor(target, root)).toContainText('引导已经采用。', { timeout: 30_000 });
    await openProcess(target, input);
    await expect(steerBubble(target, input)).toContainText('引导附件.txt');
  }
  await expect(composer(pages[1])).toHaveValue('观察端独立草稿');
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
  const observedPause = await api(control, { action: 'pause', operation_id: crypto.randomUUID().replaceAll("-", "") });
  expect(observedPause.state).toBe('paused');
  await expect.poll(() => controlEvents.slice(start).some(item => item.client === 1 && item.thread === thread && item.state === 'paused')).toBe(true);
  await childContext.close();
  expect((await api(control, { action: 'resume', expected_execution_id: null, expected_pause_id: observedPause.pause_id })).state).toBe('idle');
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
