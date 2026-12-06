import { writeFile } from 'node:fs/promises';
import { chromium } from 'playwright';
import { expect } from 'playwright/test';
import { TestRunContext } from '../../../harness/js/run-context.mjs';
import { planChatCalls, testControl } from '../../../support/e2e_control/browser_client.mjs';
import { observeRealtime } from '../../../support/workbench/realtime.mjs';
import { confirmContentCategories } from './quick_access/default_interactions.mjs';

const required = name => { if (!process.env[name]) throw new Error(`缺少 ${name}`); return process.env[name]; };
const run = TestRunContext.fromTestFile('tests/integration/clients/web/test_execution_steering.py');
const result = { phase: 'initialize', pageErrors: [], receipts: [], handoffs: [], httpRequests: [],
  boundary: '正式Workbench、真实Gateway和工作区；仅模型HTTP transport使用仓库精确回放，不拦截业务响应' };
let failure, page;
try {
  const browser = await chromium.launch({ executablePath: required('PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH'),
    headless: true, args: ['--no-sandbox', '--disable-dev-shm-usage'] });
  run.addCleanup('steer-browser', () => browser.close());
  const contexts = await Promise.all([browser.newContext(), browser.newContext()]);
  const pages = await Promise.all(contexts.map(context => context.newPage()));
  const controlEvents = [], goalEvents = [];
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
      if (pathname.startsWith('/api/')) result.httpRequests.push({ phase: result.phase, path: pathname, method: request.method() });
    });
    await target.goto(required('BOXTEAM_BROWSER_BASE_URL'), { waitUntil: 'domcontentloaded' });
    await expect(target.locator('.native-session-navigation')).toBeVisible({ timeout: 30_000 });
  }
  const api = async (path, body, method = body === undefined ? 'GET' : 'POST') => {
    const started = performance.now();
    const response = await page.evaluate(async ({ path, body, owner, method }) => {
      const token = (await (await fetch('/api/gateway/auth/local-credential')).json()).data.token;
      const response = await fetch(path, { method,
        headers: { 'Content-Type': 'application/json', 'X-Local-Token': token,
          ...(owner ? { 'X-BoxTeam-Target-Gateway-Id': owner.gateway_id, 'X-BoxTeam-Workspace-Id': owner.workspace_id } : {}) },
        ...(body === undefined ? {} : { body: JSON.stringify(body) }) });
      const raw = await response.text(), envelope = JSON.parse(raw), requestId = response.headers.get('X-Request-ID');
      if (!response.ok || envelope.code !== 0 || !requestId || requestId !== envelope.request_id)
        throw new Error(JSON.stringify({ path, status: response.status, envelope, requestId }));
      return { data: envelope.data, receipt: { path, requestId, status: response.status,
        bytes: new TextEncoder().encode(raw).byteLength } };
    }, { path, body, owner: result.owner, method });
    result.receipts.push({ ...response.receipt, elapsedMs: performance.now() - started });
    return response.data;
  };
  const measureWarmReceipts = async (path, operationId) => {
    const samples = [];
    for (let index = 0; index < 20; index++) {
      const receipt = await api(path);
      expect(receipt.operation_id).toBe(operationId);
      expect(receipt.status).toBe('applied');
      samples.push(result.receipts.at(-1));
    }
    const times = samples.map(item => item.elapsedMs).sort((a, b) => a - b);
    result.warmReceipts = { samples, p50: times[9], p95: times[18], max: times[19] };
    expect(Math.max(...samples.map(item => item.bytes))).toBeLessThanOrEqual(512 * 1024);
    expect(result.warmReceipts.p95).toBeLessThanOrEqual(500);
    expect(result.warmReceipts.max).toBeLessThanOrEqual(1500);
  };
  await api('/api/gateway/health');
  result.owner = (await api('/api/gateway/workspaces')).active_workspace;
  await api('/api/v1/workspace');
  const session = await api('/api/v1/sessions', { title: '双端补充原执行' });
  const thread = session.thread_id;
  const goalControl = process.env.BOXTEAM_STEERING_SCENARIO === 'goal-control';
  const uri = `boxteam://${result.owner.gateway_id}/workspace/${result.owner.workspace_id}/resources/session/${session.session_id}/threads/${thread}`;
  for (const target of pages) {
    const workspace = target.getByTestId(`workspace-node-${JSON.stringify([result.owner.gateway_id, result.owner.workspace_id])}`);
    await expect(workspace).toBeVisible({ timeout: 30_000 });
    if (goalControl) {
      await workspace.locator('..').locator(`button[data-session-id="${session.session_id}"]`).dblclick({ timeout: 30_000 });
    } else {
      await target.evaluate(uri => globalThis.workbench.commands.executeCommand('_workbench.open', uri), uri);
    }
  }
  const section = target => target.locator(`section.boxteam-thread[data-session-id="${session.session_id}"][data-thread-id="${thread}"]`);
  const composer = target => section(target).locator('[data-testid="composer-input"]');
  const turnFor = (target, receipt) => section(target).locator(`.chat-turn[data-turn-id="${receipt.turn_id}"]`);
  const steerBubble = (target, receipt) => turnFor(target, receipt)
    .locator(`.chat-turn-activity .chat-user-bubble[data-chat-item-id="${receipt.item_id}"]`);
  const processHeader = (target, receipt) => turnFor(target, receipt)
    .locator('.chat-turn-activity .chat-thinking-toggle').first();
  const openProcess = async (target, receipt) => {
    const header = processHeader(target, receipt);
    await expect(header).toHaveAttribute('aria-expanded', /^(true|false)$/, { timeout: 30_000 });
    if (await header.getAttribute('aria-expanded') === 'false') await header.click();
    await expect(steerBubble(target, receipt)).toBeVisible({ timeout: 30_000 });
  };
  for (const target of pages) await expect(composer(target)).toBeEnabled({ timeout: 30_000 });
  if (goalControl) {
    await (async () => {
      const goalPath = `/api/v1/sessions/${session.session_id}/goal`;
      const control = `/api/v1/jobs/control?session_id=${session.session_id}&thread_id=${thread}`;
      const [original, followup] = await planChatCalls(session.session_id, thread,
        [{ label: 'goal-before-steer', text: '等待用户的补充' },
          { label: 'goal-controlled', text: '显式控制不会中断这一轮' }],
        'big-pickle', required('BOXTEAM_STEER_MODEL_ENDPOINT') + '/chat/completions');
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
      const send = section(page).getByTestId('composer-send');
      const queuedResponse = page.waitForResponse(response => response.request().method() === 'POST' && response.url().endsWith('/messages'));
      await composer(page).fill('这条普通消息应排队');
      const queueStarted = performance.now();
      await send.click();
      const queued = (await (await queuedResponse).json()).data;
      result.handoffs.push({ scenario: 'queue-admission', elapsedMs: performance.now() - queueStarted });
      expect(queued.status).toBe('queued');
      expect(queued.job_id).not.toBe(active.job_id);
      const queuedRow = section(page).locator('.chat-pending-composer-item').filter({ hasText: '这条普通消息应排队' });
      await queuedRow.getByRole('button', { name: /^投递时机：/ }).click();
      await page.getByRole('menuitem', { name: '撤回排队消息', exact: true }).click();
      await expect(queuedRow).toHaveCount(0);

      const supplement = '把检查范围缩到本工作区';
      await composer(page).fill(supplement);
      await send.click({ button: 'right' });
      const steerResponse = page.waitForResponse(response => response.request().method() === 'POST' && response.url().endsWith('/steer'));
      const steerStarted = performance.now();
      await page.getByRole('menuitem', { name: '补充当前执行', exact: true }).click();
      const steerHttp = await steerResponse;
      expect(steerHttp.status()).toBe(200);
      const steer = (await steerHttp.json()).data;
      expect(steer.execution_id).toBe(active.execution_id);
      expect(steer.job_id).toBe(active.job_id);
      const receiptPath = new URL(steerHttp.url()).pathname + '/' + steer.operation_id;
      await testControl({ action: 'acknowledged', operation_id: followup, phase: 'model.response_frame/1' });
      expect((await api(receiptPath)).status).toBe('applied');
      result.handoffs.push({ scenario: 'steer-to-applied-and-next-model-frame', elapsedMs: performance.now() - steerStarted });

      result.phase = 'goal-explicit-write';
      const writeGoalInComposer = async (command, method) => {
        await composer(page).fill(command);
        const accepted = page.waitForResponse(response => response.request().method() === method
          && new URL(response.url()).pathname === goalPath);
        const started = performance.now();
        await section(page).locator('[data-testid="composer-send"]').click();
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
      const marker = turnFor(page, active).getByRole('button', { name: /Goal 推进指令/ });
      await marker.click();
      const goals = marker.locator('..').locator('.chat-context-heading').filter({ hasText: /Goal/ });
      await expect(goals).toHaveText([
        /^\d+\. Goal 推进指令$/,
        /^\d+\. Goal 控制规则$/,
        /^\d+\. Goal 状态快照$/,
      ]);
      result.goalExplicitControl = { active, queued, steer, paused, cleared, contextLabels: await goals.allTextContents(),
        observed: goalEvents.filter(event => event.client === 1) };
      result.phase = 'warm-receipts';
      await measureWarmReceipts(receiptPath, steer.operation_id);
    })();
  } else {
  await composer(pages[1]).fill('观察端独立草稿');
  const finalText = '第一补充完成\n' + Array.from({ length: 80 }, (_, index) => `阅读锚点 ${index}\n\n`).join('');
  const calls = await planChatCalls(session.session_id, thread,
    [{ label: 'old-first', reasoning: '补充之前的模型思考', text: '旧响应尚未结束' }, { label: 'new-first', text: finalText },
      { label: 'old-offline', text: '第二次旧响应' }, { label: 'new-offline', text: '离线补充完成' },
      { label: 'late-steer', text: '原轮已经结束' }, { label: 'new-turn', text: '按用户确认单独发送' },
      { label: 'old-goal', text: '旧目标响应' },
      { label: 'goal-tool', calls: [{ id: 'call_browser_goal', name: 'manage_task', arguments: { kind: 'goal', action: 'complete' } }] },
      { label: 'new-goal', text: '目标补充完成' },
      { label: 'pending-tool', calls: [{ id: 'call_browser_read', name: 'read_file', arguments: { path: 'README.md' } }] },
      { label: 'forward-pending', text: '未应用的补充已在新轮收到' }],
    'big-pickle', required('BOXTEAM_STEER_MODEL_ENDPOINT') + '/chat/completions');
  for (const operation_id of [calls[0], calls[2], calls[4], calls[6]]) {
    await testControl({ action: 'arm', operation_id, phase: 'model.response_frame/1' });
    run.addCleanup(`release-${operation_id}`, () => testControl({ action: 'release', operation_id, phase: 'model.response_frame/1' }));
  }
  const openSupplement = async text => {
    await composer(page).fill(text);
    await section(page).locator('[data-testid="composer-send"]').click({ button: 'right' });
    const action = page.getByRole('menuitem', { name: '补充当前执行', exact: true });
    await expect(action).toBeEnabled({ timeout: 15_000 });
    return action;
  };
  const steerResponse = response => response.request().method() === 'POST' && response.url().endsWith('/steer');
  const uploadInputAttachment = async name => {
    const transfer = page.waitForResponse(response => {
      const request = response.request();
      return request.method() === 'GET' && new URL(response.url()).pathname.startsWith('/api/v1/workspace/files/transfers/op_')
        && Boolean(request.headers()['x-boxteam-attachment-result-key']);
    });
    await section(page).locator('input.composer-file-input').setInputFiles({ name, mimeType: 'text/plain', buffer: Buffer.from(name) });
    const response = await transfer;
    expect(response.status()).toBe(200);
    const receipt = (await response.json()).data;
    expect(receipt.state).toBe('committed');
    await expect(section(page).locator('.composer-attachment').filter({ hasText: name }).getByRole('progressbar')).toHaveCount(0);
    return receipt.result.file_id;
  };
  const submitSupplement = async (text, attachmentId) => {
    const action = await openSupplement(text);
    const accepted = page.waitForResponse(steerResponse);
    const started = performance.now();
    await action.click();
    const response = await accepted;
    expect(response.status()).toBe(200);
    if (attachmentId) expect(response.request().postDataJSON().message.attachments.map(item => item.file_id)).toEqual([attachmentId]);
    const envelope = await response.json();
    expect(response.headers()['x-request-id']).toBe(envelope.request_id);
    result.receipts.push({ path: new URL(response.url()).pathname, requestId: envelope.request_id,
      status: response.status(), data: envelope.data });
    await expect(composer(page)).toHaveValue('');
    return started;
  };
  result.phase = 'live-handoff';
  await composer(page).fill('原始请求一');
  await section(page).locator('[data-testid="composer-send"]').click();
  await testControl({ action: 'acknowledged', operation_id: calls[0], phase: 'model.response_frame/1' });
  const queuedAttachment = await uploadInputAttachment('排队附件.txt');
  const queuedResponse = page.waitForResponse(response => response.request().method() === 'POST' && response.url().endsWith('/messages'));
  await composer(page).fill('附件排队期间保持原执行');
  await section(page).locator('[data-testid="composer-send"]').click();
  const queued = await queuedResponse;
  expect(queued.ok()).toBe(true);
  expect(queued.request().postDataJSON().message.attachments.map(item => item.file_id)).toEqual([queuedAttachment]);
  const queuedRow = section(page).locator('.chat-pending-composer-item').filter({ hasText: '附件排队期间保持原执行' });
  await expect(queuedRow).toBeVisible();
  await queuedRow.getByRole('button', { name: /^投递时机：/ }).click();
  await page.getByRole('menuitem', { name: '撤回排队消息', exact: true }).click();
  await expect(queuedRow).toHaveCount(0);
  const steerAttachment = await uploadInputAttachment('补充输入附件.txt');
  const firstStarted = await submitSupplement('第一条补充输入', steerAttachment);
  const first = result.receipts.at(-1).data;
  expect(first.after_model_call_id).toBeTruthy();
  for (const target of pages) {
    await expect(section(target)).toContainText('第一补充完成', { timeout: 30_000 });
    await expect(section(target).getByRole('button', { name: '暂停推进', exact: true })).toBeHidden({ timeout: 30_000 });
    await openProcess(target, first);
    const bubble = steerBubble(target, first);
    await expect(bubble).toContainText('第一条补充输入');
    await expect(bubble).toContainText('补充输入附件.txt');
    await expect(bubble.getByRole('status')).toHaveText('补充输入：已加入请求');
    const header = processHeader(target, first);
    expect(JSON.parse(await header.getAttribute('data-transcript-members')))
      .toContainEqual({ source_ref: { kind: 'item', id: first.item_id }, slot: 'body' });
  }
  result.inputAttachments = { queued: queuedAttachment, steer: steerAttachment };
  result.handoffs.push({ scenario: 'live', elapsedMs: performance.now() - firstStarted });
  await expect(composer(pages[1])).toHaveValue('观察端独立草稿');
  const scroller = section(pages[1]).locator('[data-virtuoso-scroller]');
  await scroller.hover();
  await pages[1].mouse.wheel(0, -10000);
  await expect.poll(() => scroller.evaluate(element => element.scrollTop)).toBeLessThan(5);
  result.phase = 'offline-handoff';
  await composer(page).fill('原始请求二');
  await section(page).locator('[data-testid="composer-send"]').click();
  await testControl({ action: 'acknowledged', operation_id: calls[2], phase: 'model.response_frame/1' });
  await expect(section(pages[1]).getByRole('button', { name: '暂停推进', exact: true })).toBeVisible({ timeout: 20_000 });
  await contexts[1].setOffline(true);
  const offlineStarted = await submitSupplement('离线期间迅速应用的输入');
  const offline = result.receipts.at(-1).data;
  await expect(section(page)).toContainText('离线补充完成', { timeout: 30_000 });
  result.phase = 'recovery-reconnect';
  await contexts[1].setOffline(false);
  await expect(section(pages[1]).getByRole('button', { name: '暂停推进', exact: true })).toBeHidden({ timeout: 30_000 });
  await expect(composer(pages[1])).toHaveValue('观察端独立草稿');
  expect(await scroller.evaluate(element => element.scrollTop)).toBeLessThan(5);
  // 回看窗口不物化页外正文；先核阅读位置，再由用户入口跳回最新检查新输入。
  await section(pages[1]).getByRole('button', { name: '跳到最新消息', exact: true }).click();
  await openProcess(pages[1], offline);
  result.handoffs.push({ scenario: 'offline-reconnect', elapsedMs: performance.now() - offlineStarted });
  await contexts[0].close();
  page = pages[1];
  result.phase = 'recovery-observer';
  await pages[1].reload({ waitUntil: 'domcontentloaded' });
  await expect(composer(pages[1])).toHaveValue('观察端独立草稿', { timeout: 30_000 });
  const latest = section(pages[1]).getByRole('button', { name: '跳到最新消息', exact: true });
  if (await latest.isVisible()) await latest.click();
  await openProcess(pages[1], offline);
  await processHeader(page, offline).click();
  await expect(steerBubble(page, offline)).toHaveCount(0);
  await page.evaluate(query => globalThis.workbench.commands.executeCommand('workbench.action.quickOpen', 'content ' + query),
    '离线期间迅速应用的输入');
  const quick = page.locator('.quick-input-widget');
  await quick.locator('[data-quick-input-id="content-category-message"]').click();
  await confirmContentCategories(quick, ['message']);
  await quick.getByText('离线期间迅速应用的输入', { exact: false }).last().click();
  await expect(steerBubble(page, offline).locator('mark')).toHaveText('离线期间迅速应用的输入');
  await section(page).getByRole('button', { name: '关闭定位原文', exact: true }).click();
  result.phase = 'expired-target';
  await composer(page).fill('将要结束的独立任务');
  await section(page).locator('[data-testid="composer-send"]').click();
  await testControl({ action: 'acknowledged', operation_id: calls[4], phase: 'model.response_frame/1' });
  let receiveSteer, releaseSteer;
  const steerInFlight = new Promise(resolve => { receiveSteer = resolve; });
  const permitSteer = new Promise(resolve => { releaseSteer = resolve; });
  await page.route('**/steer', async route => {
    receiveSteer(route.request().postDataJSON());
    await permitSteer;
    await route.continue();
  }, { times: 1 });
  const rejected = page.waitForResponse(steerResponse);
  await (await openSupplement('结束后等待我明确确认')).click();
  const original = await steerInFlight;
  try {
    await testControl({ action: 'release', operation_id: calls[4], phase: 'model.response_frame/1' });
    await expect(section(page)).toContainText('原轮已经结束', { timeout: 30_000 });
    await expect(section(page).getByRole('button', { name: '暂停推进', exact: true })).toBeHidden({ timeout: 30_000 });
  } finally { releaseSteer(); }
  const conflict = await rejected;
  expect(conflict.status()).toBe(409);
  const conflictBody = await conflict.json();
  expect(conflictBody.detail).toMatchObject({ code: 'steer_target_expired', reason: 'ended' });
  result.receipts.push({ path: new URL(conflict.url()).pathname, status: conflict.status(),
    requestId: conflict.headers()['x-request-id'] });
  const forward = section(page).getByRole('button', { name: '发送为新一轮', exact: true });
  await expect(section(page)).toContainText('上一轮已结束');
  await expect(forward).toBeEnabled();
  const acceptedForward = page.waitForResponse(response => response.request().method() === 'POST' && response.url().endsWith('/messages'));
  await forward.click();
  const acceptedNew = await acceptedForward;
  expect(acceptedNew.status()).toBe(200);
  expect(acceptedNew.request().postDataJSON().operation_id).toBe(`forward-steer:${original.operation_id}`);
  await expect(section(page)).toContainText('按用户确认单独发送', { timeout: 30_000 });
  await expect(section(page).locator('.chat-user-bubble').filter({ hasText: '结束后等待我明确确认' })).toHaveCount(1);
  await expect(forward).toBeHidden();
  result.phase = 'goal-turn';
  await page.setViewportSize({ width: 685, height: 884 });
  const goalPath = `/api/v1/sessions/${session.session_id}/goal`;
  const previousGoal = await api(goalPath);
  await api(goalPath, { objective: '独立目标，继续前等待我的补充', operation_id: 'goal-browser-steer',
    expected_control_revision: previousGoal.control_revision }, 'PUT');
  await testControl({ action: 'acknowledged', operation_id: calls[6], phase: 'model.response_frame/1' });
  const goalTurn = section(page).locator('.chat-turn[data-turn-id]').last();
  await expect(goalTurn.locator('.chat-activity-duration')).toBeVisible({ timeout: 12_000 });
  const goalTurnId = await goalTurn.getAttribute('data-turn-id');
  expect(goalTurnId).toBeTruthy();
  const goalStarted = await submitSupplement('请完成独立目标');
  const goalSteer = result.receipts.at(-1);
  await expect(goalTurn).toContainText('目标补充完成', { timeout: 30_000 });
  expect(await goalTurn.getAttribute('data-turn-id')).toBe(goalTurnId);
  expect(goalSteer.data.turn_id).toBe(goalTurnId);
  expect((await api(goalPath)).goal.status).toBe('complete');
  result.handoffs.push({ scenario: 'goal', elapsedMs: performance.now() - goalStarted });
  result.phase = 'recovery-goal';
  await page.reload({ waitUntil: 'domcontentloaded' });
  await expect(section(page).locator(`.chat-turn[data-turn-id="${goalTurnId}"]`)).toContainText('目标补充完成', { timeout: 30_000 });
  result.phase = 'unapplied-handoff';
  const toolBarrier = { operation_id: `${calls[9]}:tool-call:call_browser_read`, phase: 'canonical.tool_result.before_commit' };
  await testControl({ action: 'arm', ...toolBarrier });
  run.addCleanup('release-pending-tool', () => testControl({ action: 'release', ...toolBarrier }));
  await composer(page).fill('读取文件后等待补充');
  await section(page).locator('[data-testid="composer-send"]').click();
  await testControl({ action: 'acknowledged', ...toolBarrier });
  const pendingStarted = await submitSupplement('这条补充要另开一轮');
  const pending = result.receipts.at(-1);
  expect(pending.data.status).toBe('pending');
  await expect(steerBubble(page, pending.data).getByRole('status')).toHaveText('补充输入：等待整批工具完成');
  await expect(turnFor(page, pending.data).locator('.chat-turn-activity .chat-thinking-body > *').first())
    .toHaveClass('chat-activity-group');
  const controlPath = `/api/v1/jobs/control?session_id=${session.session_id}&thread_id=${thread}`;
  try {
    await api(controlPath, { action: 'pause', expected_execution_id: pending.data.execution_id });
    await expect(forward).toBeEnabled();
  } finally { await testControl({ action: 'release', ...toolBarrier }); }
  const independentDraft = '这是另一份未发送草稿';
  await composer(page).fill(independentDraft);
  await api(controlPath, { action: 'interrupt', expected_execution_id: pending.data.execution_id });
  result.phase = 'recovery-unapplied';
  await page.reload({ waitUntil: 'domcontentloaded' });
  await expect(forward).toBeEnabled({ timeout: 30_000 });
  await expect(composer(page)).toHaveValue(independentDraft);
  expect((await api(`${pending.path}/${pending.data.operation_id}`)).status).toBe('not_applied');
  // 刷新会恢复独立阅读位置，等恢复完成后再按正常入口回到最新一轮。
  await page.waitForLoadState('networkidle');
  if (await latest.isVisible()) await latest.click();
  await openProcess(page, pending.data);
  await expect(steerBubble(page, pending.data).getByRole('status')).toHaveText('补充输入：未应用');
  result.phase = 'unapplied-forward';
  const forwardedPending = page.waitForResponse(response => response.request().method() === 'POST' && response.url().endsWith('/messages'));
  await forward.click();
  const acceptedPending = await forwardedPending;
  expect(acceptedPending.status()).toBe(200);
  expect(acceptedPending.request().postDataJSON().operation_id).toBe(`forward-steer:${pending.data.operation_id}`);
  await expect(section(page)).toContainText('未应用的补充已在新轮收到', { timeout: 30_000 });
  await expect(composer(page)).toHaveValue(independentDraft);
  await expect(forward).toBeHidden();
  // 最终文本可能先于执行终态到达。结算与对应补读属于这次发送。
  await expect(section(page).getByRole('button', { name: '暂停推进', exact: true })).toBeHidden({ timeout: 30_000 });
  result.handoffs.push({ scenario: 'unapplied-forward', elapsedMs: performance.now() - pendingStarted });
  await page.waitForLoadState('networkidle');
  result.phase = 'idle';
  await new Promise(resolve => setTimeout(resolve, 3_200));
  expect(result.httpRequests.filter(request => request.phase === 'idle')).toEqual([]);
  result.phase = 'warm-receipts';
  await measureWarmReceipts(`${goalSteer.path}/${goalSteer.data.operation_id}`, goalSteer.data.operation_id);

  result.phase = 'thread-scope';
  const control = `/api/v1/jobs/control?session_id=${session.session_id}&thread_id=${thread}`;
  const sessionRoot = `/api/v1/sessions/${session.session_id}`;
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
  await childPage.goto(required('BOXTEAM_BROWSER_BASE_URL'), { waitUntil: 'domcontentloaded' });
  await expect(childPage.getByTestId(`workspace-node-${JSON.stringify([result.owner.gateway_id, result.owner.workspace_id])}`))
    .toBeVisible({ timeout: 30_000 });
  await childPage.evaluate(uri => globalThis.workbench.commands.executeCommand('_workbench.open', uri),
    uri.replace(/[^/]+$/, child.thread_id));
  const childPane = childPage.locator(`section.boxteam-thread[data-session-id="${session.session_id}"][data-thread-id="${child.thread_id}"]`);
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
  if (page && !page.isClosed()) await page.screenshot({ path: required('BOXTEAM_BROWSER_SCREENSHOT_PATH'), fullPage: true }).catch(error => { result.screenshotError = String(error); });
} finally {
  try { await run.close(); } catch (error) { failure = failure ? new AggregateError([failure, error]) : error; }
  await writeFile(required('BOXTEAM_BROWSER_RESULT_PATH'), JSON.stringify(result, null, 2));
}
if (failure) throw failure;
