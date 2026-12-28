import { execFile } from 'node:child_process';
import { appendFile, mkdtemp, readFile, writeFile } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { promisify } from 'node:util';
import { chromium } from 'playwright';
import { expect } from 'playwright/test';
import { planChatCalls, testControl } from '../../../../support/e2e_control/browser_client.mjs';
import { observeRealtime } from '../../../../support/workbench/realtime.mjs';

const artifacts = process.env.BACKYARD_BROWSER_ARTIFACT_ROOT;
if (!artifacts) throw new Error('必须设置浏览器产物目录');
const result = { phase: 'bootstrap', pageErrors: [], receipts: [], reads: [], opened: [], copied: [],
  timings: [], historyReads: [], streamFrames: [],
  boundary: '真实 Workbench/Gateway/Backend；模型使用既有 model_stream 精确回放和上游响应屏障' };
const profile = await mkdtemp(join(tmpdir(), 'context-markers-'));
const context = await chromium.launchPersistentContext(profile, {
  executablePath: process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH,
  headless: true, args: ['--no-sandbox', '--disable-dev-shm-usage', '--remote-debugging-port=0'],
  viewport: { width: 1440, height: 1000 }, permissions: ['clipboard-read', 'clipboard-write'],
});
await context.tracing.start({ screenshots: true, snapshots: false, sources: false });
const [page] = context.pages();
page.on('pageerror', error => result.pageErrors.push(String(error)));
page.on('request', request => {
  const path = new URL(request.url()).pathname;
  if (path.endsWith('/items/inspect')) result.reads.push(request.postDataJSON());
  if (path.endsWith('/history')) result.historyReads.push({ at: Date.now(), selection: request.postDataJSON() });
});
page.on('websocket', socket => {
  if (!new URL(socket.url()).pathname.endsWith('/realtime')) return;
  socket.on('framereceived', ({ payload }) => {
    if (typeof payload !== 'string' || !/"(model\.started|transcript\.history_version|transcript\.context_notices|stream\.opened|stream\.snapshot)"/.test(payload)) return;
    const frame = JSON.parse(payload);
    result.streamFrames.push({ event: frame.event, id: frame.id, seq: frame.data?.event_seq, at: Date.now(), turnId: frame.data?.turn_id,
      streamId: frame.data?.turn_stream_id ?? frame.data?.active_turn_stream_id, modelCallId: frame.data?.model_call_id });
  });
});
const gates = new Map();
try {
  await page.goto(process.env.BACKYARD_BROWSER_BASE_URL, { waitUntil: 'domcontentloaded' });
  await expect(page.locator('.native-session-navigation')).toBeVisible({ timeout: 30_000 });
  const command = (id, ...args) => page.evaluate(({ id, args }) => globalThis.workbench.commands.executeCommand(id, ...args), { id, args });
  // 欢迎页取决于工作台设置；用原生命令统一清理初始编辑器。
  await command('workbench.action.closeAllEditors');
  const api = async (path, init = {}) => {
    const receipt = await page.evaluate(async ({ path, init }) => {
      const token = (await (await fetch('/api/gateway/auth/local-credential')).json()).data.token;
      const response = await fetch(path, { ...init, headers: { 'Content-Type': 'application/json', 'X-Local-Token': token, ...init.headers } });
      const body = await response.json(), header = response.headers.get('X-Request-ID');
      if (!response.ok || body.code !== 0 || !body.request_id || body.request_id !== header) throw new Error(JSON.stringify({ path, status: response.status, body }));
      return { data: body.data, path, requestId: body.request_id, header };
    }, { path, init });
    result.receipts.push({ path, requestId: receipt.requestId, header: receipt.header });
    return receipt.data;
  };
  const health = await api('/api/gateway/health'), workspaces = await api('/api/gateway/workspaces');
  const owner = workspaces.active_workspace;
  expect(owner.gateway_id).toBe(health.gateway_id);
  const headers = { 'X-Backyard-Target-Gateway-Id': owner.gateway_id, 'X-Backyard-Workspace-Id': owner.workspace_id };
  expect((await api('/api/v1/workspace', { headers })).workspace_id).toBe(owner.workspace_id);
  result.phase = 'create-session';
  const session = await api('/api/v1/sessions', { method: 'POST', headers, body: JSON.stringify({ title: '上下文标记' }) });
  expect(session.initial_thread_selection.agent_id).toBeTruthy();
  result.owner = { ...owner, session_id: session.session_id, thread_id: session.thread_id };
  const base = `/api/v1/sessions/${session.session_id}`, threadBase = `${base}/threads/${session.thread_id}`;
  const uri = `backyard://${owner.gateway_id}/workspace/${owner.workspace_id}/resources/session/${session.session_id}/threads/${session.thread_id}`;
  const surface = () => page.locator(`section.backyard-thread[data-session-id="${session.session_id}"][data-thread-id="${session.thread_id}"]`);
  await command('_workbench.open', uri);
  await expect(surface()).toBeVisible({ timeout: 30_000 });
  const send = async text => {
    const composer = surface().locator('[data-testid="composer-input"]');
    await expect(composer).toBeEnabled({ timeout: 30_000 });
    await composer.fill(text);
    const receipt = page.waitForResponse(response => response.request().method() === 'POST' && new URL(response.url()).pathname === `${threadBase}/messages`);
    await surface().locator('[data-testid="composer-send"]').click();
    const response = await receipt;
    expect(response.ok()).toBe(true);
    return (await response.json()).data;
  };
  const history = (selection = { direction: 'tail' }) => api(`${threadBase}/history`, {
    method: 'POST', headers, body: JSON.stringify(selection),
  });
  const acceptMenu = async name => {
    const target = page.getByRole('menuitem', { name, exact: true });
    await expect(target).toBeVisible();
    await target.focus();
    // 用原 ActionBar 的导航更新其 focusedItem；只聚焦 DOM 不会更新已聚焦菜单的内部索引。
    await page.keyboard.press('Home');
    const count = await page.getByRole('menuitem').count();
    for (let index = 0; index < count && !await target.evaluate(element => element.matches(':focus')); index++) {
      await page.keyboard.press('ArrowDown');
    }
    await expect(target).toBeFocused();
    await page.keyboard.press('Enter');
  };
  const markers = data => data.items.flatMap(turn => turn.response_items.filter(part => part.kind === 'context_notice')
    .map(part => ({ ...part, turn_id: turn.turn_id })));
  const markerElement = part => surface().locator(`[data-context-marker~="${part.id}"]`);
  const beforeUser = async part => {
    const marker = markerElement(part);
    await expect(marker).toBeVisible({ timeout: 3000 });
    expect(await marker.evaluate(element => {
      const turn = element.closest('.chat-turn');
      const user = turn.querySelector('.chat-user-row');
      return !!user && !!(element.compareDocumentPosition(user) & Node.DOCUMENT_POSITION_FOLLOWING);
    })).toBe(true);
  };
  const afterUser = async part => {
    const marker = markerElement(part);
    await expect(marker).toBeVisible({ timeout: 3000 });
    expect(await marker.evaluate(element => {
      const turn = element.closest('.chat-turn');
      const user = turn.querySelector('.chat-user-row');
      const response = turn.querySelector('.chat-turn-activity');
      const follows = (left, right) => left && right
        && Boolean(left.compareDocumentPosition(right) & Node.DOCUMENT_POSITION_FOLLOWING);
      return follows(user, element) && !response?.contains(element) && (!response || follows(element, response));
    })).toBe(true);
  };
  const markerLatency = async (part, budget) => {
    await beforeUser(part);
    // canonical 来源时间可能属于旧执行；派发起点由 Python 在原 model_calls 冷读核对。
    result.timings.push({ metric: 'call-created-to-marker-visible-upper-bound',
      modelCallId: part.context_model_call_id, visibleAtUnixMs: Date.now(), budgetMs: budget });
  };
  const verifyOrder = async (initial, reminder, firstTurnId, secondTurnId) => {
    await beforeUser(initial);
    expect(await markerElement(initial).evaluate(element => {
      const transcript = element.closest('.chat-transcript');
      return transcript.querySelector('.chat-context-notice, .chat-user-row, .chat-assistant-row') === element;
    })).toBe(true);
    if (!reminder) return;
    await beforeUser(reminder);
    expect(await markerElement(reminder).evaluate((element, ids) => {
      const turn = element.closest('.chat-turn'), transcript = element.closest('.chat-transcript');
      const previous = transcript.querySelector(`[data-turn-id="${ids.first}"] .chat-assistant-row`);
      const user = turn.querySelector('.chat-user-row'), answer = turn.querySelector('.chat-assistant-row');
      const before = (left, right) => !!left && !!right && !!(left.compareDocumentPosition(right) & Node.DOCUMENT_POSITION_FOLLOWING);
      return turn.dataset.turnId === ids.second && before(previous, element) && before(element, user) && before(user, answer);
    }, { first: firstTurnId, second: secondTurnId })).toBe(true);
  };
  const viewSource = async (part, all, directName) => {
    const marker = markerElement(part), before = result.reads.length;
    await marker.locator('.chat-context-marker').hover();
    await marker.locator('.chat-context-marker').click({ button: 'right' });
    await expect(page.getByRole('menuitem', { name: '查看上下文内容', exact: true })).toBeVisible();
    expect(result.reads).toHaveLength(before);
    await page.keyboard.press('Escape');
    await expect(page.getByRole('menuitem', { name: '查看上下文内容', exact: true })).toBeHidden();
    expect(result.reads).toHaveLength(before);
    await marker.locator('.chat-context-marker').focus();
    await page.keyboard.press('Shift+F10');
    const contentStarted = performance.now();
    if (directName) {
      await page.keyboard.press('Escape');
      await marker.locator('.chat-context-marker').click();
      const source = marker.getByRole('button', { name: directName });
      await expect(source).toBeVisible();
      expect(result.reads).toHaveLength(before);
      await source.click();
    } else {
      // 键盘接受沿真实 ActionBar，不靠固定 sleep。
      await acceptMenu('查看上下文内容');
      const group = all.filter(value => value.context_model_call_id === part.context_model_call_id
        && value.context_anchor === part.context_anchor && value.context_before_item_id === part.context_before_item_id);
      if (group.length > 1) {
        const quick = page.locator('.quick-input-widget');
        await expect(quick).toBeVisible();
        expect(result.reads).toHaveLength(before);
        await quick.locator('.monaco-list-row').nth(group.findIndex(value => value.id === part.id)).click();
      }
    }
    const editor = page.locator('.editor-group-container.active .editor-instance .monaco-editor').filter({ visible: true });
    await expect(editor).toBeVisible({ timeout: 3000 });
    await expect(editor.locator('.view-lines')).not.toBeEmpty();
    result.timings.push({ metric: 'accepted-source-to-editor-visible', elapsedMs: performance.now() - contentStarted });
    expect(performance.now() - contentStarted).toBeLessThanOrEqual(3000);
    await expect(editor.getByRole('textbox')).toHaveAttribute('aria-autocomplete', 'none');
    await editor.getByRole('textbox').focus();
    await page.keyboard.press('ControlOrMeta+A'); await page.keyboard.press('ControlOrMeta+C');
    const text = await page.evaluate(() => navigator.clipboard.readText());
    expect(text.length).toBeGreaterThan(0);
    expect(result.reads).toHaveLength(before + 1);
    expect(result.reads.at(-1)).toEqual({ operation: 'content', content_ref: part.context_content_ref });
    result.opened.push({ reference: part.context_content_ref, text });
    await command('workbench.action.closeActiveEditor');
    await expect(surface()).toBeVisible();
  };
  const planned = await planChatCalls(session.session_id, session.thread_id, [
    { label: 'marker-tool', calls: [{ id: 'marker-read', name: 'read_file', arguments: { path: 'README.md' } }] },
    { label: 'marker-first', text: '首轮等待中断。' }, { label: 'marker-second', text: '续发已完成。' },
    { label: 'marker-task', text: '这条任务输出在派发后被打断。' },
  ], 'browser-chat-tool-loop-stub', process.env.BACKYARD_BROWSER_MODEL_ENDPOINT);
  const arm = async (id, phase = 'model.response_ready') => {
    gates.set(`${id}:${phase}`, { operation_id: id, phase });
    await testControl({ action: 'arm', operation_id: id, phase });
  };
  const release = async (id, phase = 'model.response_ready') => {
    await testControl({ action: 'release', operation_id: id, phase });
    gates.delete(`${id}:${phase}`);
  };
  await arm(planned[0]); await arm(planned[1]);
  result.phase = 'first-dispatch';
  const first = await send('U1：检查初始上下文后停止');
  await testControl({ action: 'acknowledged', operation_id: planned[0], phase: 'model.response_ready' });
  const firstPage = await history(), initial = markers(firstPage);
  result.initial = initial;
  expect(initial.map(part => part.context_source_id)).toEqual(expect.arrayContaining([
    'instruction:agent-instructions', 'mcp-tool-guidance:v1', 'agents:workspace', 'instruction:persistent-tasks',
  ]));
  expect(initial.every(part => part.turn_id === first.turn_id)).toBe(true);
  expect(initial.every(part => part.context_anchor === 'before_user_message')).toBe(true);
  await markerLatency(initial[0], 3000);
  for (const source of ['instruction:persistent-tasks', 'mcp-tool-guidance:v1', 'agents:workspace']) {
    expect(initial.find(part => part.context_source_id === source).context_source_tracking_at_seal).toBe('tracked');
  }
  const taskPolicy = initial.find(part => part.context_source_id === 'instruction:persistent-tasks');
  await beforeUser(taskPolicy);
  const initialMarker = markerElement(taskPolicy);
  await initialMarker.locator('.chat-context-marker').click();
  for (const name of ['持久任务说明', '扩展工具目录', '工作区指令']) {
    const row = initialMarker.locator('.chat-context-source').filter({ hasText: name });
    await expect(row.locator('.chat-source-detail')).toHaveText('CSM 跟踪');
  }
  await initialMarker.locator('.chat-context-marker').click();
  await verifyOrder(initial[0]);
  expect(result.reads).toHaveLength(0);
  await page.screenshot({ path: join(artifacts, '01-first-running.png') });
  await viewSource(initial.find(part => part.context_source_id === 'instruction:agent-instructions'), initial, /^Agent 指令/);
  // 复制与查看复用原动作 owner；选择来源、取消均不读正文，接受后只读所选一份。
  const copiedSource = initial.find(part => part.context_source_id === 'instruction:agent-instructions');
  const beforeCopy = result.reads.length;
  await markerElement(copiedSource).locator('.chat-context-marker').click({ button: 'right' });
  await acceptMenu('复制原文');
  const sourcePicker = page.locator('.quick-input-widget');
  await expect(sourcePicker).toBeVisible();
  await expect(sourcePicker.locator('.monaco-list-row').nth(initial.indexOf(copiedSource))).toContainText('Agent 指令');
  await expect(sourcePicker).not.toContainText(/sha256|source-full:|instruction:/);
  expect(result.reads).toHaveLength(beforeCopy);
  await page.keyboard.press('Escape');
  expect(result.reads).toHaveLength(beforeCopy);
  await markerElement(copiedSource).locator('.chat-context-marker').click({ button: 'right' });
  await acceptMenu('复制原文');
  await expect(page.locator('.quick-input-widget')).toBeVisible();
  expect(result.reads).toHaveLength(beforeCopy);
  await page.evaluate(() => navigator.clipboard.writeText('等待上下文复制'));
  await page.locator('.quick-input-widget .monaco-list-row').nth(initial.indexOf(copiedSource)).click();
  await expect.poll(() => page.evaluate(() => navigator.clipboard.readText())).not.toBe('等待上下文复制');
  expect(result.reads).toHaveLength(beforeCopy + 1);
  expect(result.reads.at(-1)).toEqual({ operation: 'content', content_ref: copiedSource.context_content_ref });
  result.copied.push({ reference: copiedSource.context_content_ref, text: await page.evaluate(() => navigator.clipboard.readText()) });
  await release(planned[0]);
  await testControl({ action: 'acknowledged', operation_id: planned[1], phase: 'model.response_ready' });
  result.toolResultIds = (await history()).items.flatMap(turn => turn.response_items.filter(part => part.kind === 'tool_result').map(part => part.source.item_id));
  expect(result.toolResultIds.length).toBeGreaterThan(0);
  result.phase = 'interrupt';
  await surface().locator('#interruptButton').click({ button: 'right' });
  const [interrupted] = await Promise.all([
    page.waitForResponse(response => {
      const url = new URL(response.url());
      return response.request().method() === 'POST' && url.pathname === '/api/v1/jobs/control'
        && url.searchParams.get('thread_id') === session.thread_id && response.request().postDataJSON()?.action === 'interrupt';
    }),
    acceptMenu(/^(打断|Interrupt)$/),
  ]);
  expect(interrupted.ok()).toBe(true);
  await expect.poll(async () => (await api(`/api/v1/jobs/${first.job_id}`, { headers })).status,
    { timeout: 30_000 }).toBe('cancelled');
  await release(planned[1]);
  await arm(planned[2]);
  await arm(planned[2], 'model.before_dispatch');
  await page.setViewportSize({ width: 1440, height: 600 });
  await appendFile(process.env.BACKYARD_BROWSER_MARKER_AGENTS_PATH, '\nCONTEXT_MARKER_AGENTS_UPDATE：用户输入后的实际来源增量。\n');
  result.phase = 'second-dispatch';
  const second = await send('U2：继续并查看这次恢复提示');
  await testControl({ action: 'acknowledged', operation_id: planned[2], phase: 'model.before_dispatch' });
  const secondTurn = surface().locator(`[data-turn-id="${second.turn_id}"]`);
  const bubble = secondTurn.locator('.chat-user-bubble');
  await expect(bubble).toBeInViewport();
  await expect(secondTurn.locator('[data-context-marker]')).toHaveCount(0);
  // 等发送/队列态的布局稳定，再逐帧观察派发导致的唯一一次前插。
  await bubble.evaluate(async element => {
    const scroller = element.closest('.chat-transcript');
    const frame = () => new Promise(resolve => requestAnimationFrame(resolve));
    for (let stable = 0, previous, attempts = 0; stable < 4; attempts++) {
      if (attempts > 120) throw new Error('发送后的用户气泡未稳定');
      await frame();
      const top = element.getBoundingClientRect().top;
      stable = top === previous ? stable + 1 : 0;
      previous = top;
    }
    const turn = element.closest('.chat-turn');
    const sample = () => ({ top: element.getBoundingClientRect().top, connected: element.isConnected,
      scrollTop: scroller.scrollTop, maxScroll: scroller.scrollHeight - scroller.clientHeight,
      turnHeight: turn.getBoundingClientRect().height, leading: !!turn.querySelector('[data-context-marker]') });
    const baseline = sample();
    const probe = { element, baseline, frames: [] };
    if (baseline.maxScroll < 24) throw new Error('视口无足够滚动空间，不能证明前插补偿');
    globalThis.markerInsertProbe = probe;
    const measure = () => {
      if (globalThis.markerInsertProbe !== probe || probe.frames.length >= 600) return;
      probe.frames.push(sample());
      requestAnimationFrame(measure);
    };
    requestAnimationFrame(measure);
  });
  const historyReadCount = result.historyReads.length;
  await release(planned[2], 'model.before_dispatch');
  await testControl({ action: 'acknowledged', operation_id: planned[2], phase: 'model.response_ready' });
  await expect(secondTurn.locator('.chat-context-notice').first()).toBeVisible();
  const liveFrames = result.streamFrames.filter(frame => frame.turnId === second.turn_id);
  const noticesFrame = liveFrames.findIndex(frame => frame.event === 'transcript.context_notices' && frame.streamId === liveFrames.find(item => item.modelCallId === planned[2])?.streamId);
  expect(noticesFrame).toBeGreaterThanOrEqual(0);
  expect(liveFrames[noticesFrame + 1]).toMatchObject({ event: 'model.started', seq: liveFrames[noticesFrame].seq, modelCallId: planned[2] });
  result.insertionViewport = await bubble.evaluate(async element => {
    for (let index = 0; index < 8; index++) await new Promise(resolve => requestAnimationFrame(resolve));
    const probe = globalThis.markerInsertProbe;
    delete globalThis.markerInsertProbe;
    const changes = probe.frames.filter((frame, index) =>
      JSON.stringify(frame) !== JSON.stringify(probe.frames[index - 1] ?? probe.baseline));
    return { sameBubble: probe.element === element, baseline: probe.baseline, changes,
      samples: probe.frames.length, connected: probe.frames.every(frame => frame.connected),
      maxDelta: Math.max(...probe.frames.map(frame => Math.abs(frame.top - probe.baseline.top))) };
  });
  expect(result.insertionViewport).toMatchObject({ sameBubble: true, connected: true });
  expect(result.insertionViewport.maxDelta).toBeLessThanOrEqual(2);
  expect(result.historyReads.slice(historyReadCount).filter(({ selection }) =>
    selection?.turn_ids?.includes(second.turn_id) && selection?.include?.includes('metadata'))).toHaveLength(0);
  const live = markers(await history());
  const reminders = live.filter(part => part.context_kind === 'checkpoint_reminder');
  expect(reminders.length).toBeGreaterThan(0);
  expect(reminders.every(part => part.turn_id === second.turn_id && part.context_anchor === 'before_user_message')).toBe(true);
  expect(live.filter(part => part.turn_id === first.turn_id).map(part => part.id)).toEqual(initial.map(part => part.id));
  await markerLatency(reminders[0], 2000);
  await verifyOrder(initial[0], reminders[0], first.turn_id, second.turn_id);
  const updated = live.find(part => part.turn_id === second.turn_id && part.context_source_id === 'agents:workspace');
  expect(updated?.context_anchor).toBe('before_model_call');
  expect(updated.context_model_call_id).toBe(reminders[0].context_model_call_id);
  expect(updated.context_call_order).toBe(reminders[0].context_call_order);
  expect(updated.context_plan_ordinal).toBeGreaterThan(reminders[0].context_plan_ordinal);
  await afterUser(updated);
  await page.setViewportSize({ width: 1440, height: 1000 });
  result.updated = updated;
  await page.screenshot({ path: join(artifacts, '02-second-running.png') });
  await viewSource(reminders[0], live);
  const joiningPage = await context.newPage();
  const joiningFrames = result.joiningFrames = [];
  const joiningObservation = observeRealtime(joiningPage, { data: (subscription, frame) => {
    if (new URL(subscription.url).pathname !== `${threadBase}/transcript/events` || frame.type !== 'event') return;
    const { turn_id: turnId, event_seq: seq } = frame.data;
    if (turnId === second.turn_id) joiningFrames.push({ event: frame.event, seq });
  } });
  try {
    await joiningPage.goto(process.env.BACKYARD_BROWSER_BASE_URL, { waitUntil: 'domcontentloaded' });
    await expect(joiningPage.locator(`.native-session-navigation button[data-session-id="${session.session_id}"]`))
      .toBeVisible({ timeout: 30_000 });
    await joiningPage.evaluate(uri => globalThis.workbench.commands.executeCommand('_workbench.open', uri), uri);
    await expect.poll(() => joiningFrames.find(frame => frame.event !== 'transcript.context_notices')?.event,
      { timeout: 10_000 }).toBe('stream.snapshot');
    const snapshot = joiningFrames.find(frame => frame.event === 'stream.snapshot');
    expect(joiningFrames[0]).toEqual({ event: 'transcript.context_notices', seq: snapshot.seq });
    await expect(joiningPage.locator(`[data-context-marker~="${updated.id}"]`)).toBeVisible();
    await release(planned[2]);
    await expect(joiningPage.getByText('续发已完成。', { exact: true })).toHaveCount(1);
    await expect.poll(() => joiningFrames.some(frame => frame.event === 'stream.completed')).toBe(true);
    const bodyFrames = joiningFrames.filter(frame => frame.event !== 'transcript.context_notices');
    expect(bodyFrames.map(frame => frame.seq)).toEqual(bodyFrames.map((_, index) => snapshot.seq + index));
  } finally {
    joiningObservation.dispose();
    await joiningPage.close();
  }
  await expect.poll(async () => (await api(`/api/v1/jobs/${second.job_id}`, { headers })).status,
    { timeout: 30_000 }).toBe('completed');
  const frozen = markers(await history());
  const settledUpdate = frozen.find(part => part.id === updated.id);
  expect(settledUpdate.context_anchor_ordinal).toBe(updated.context_anchor_ordinal);
  expect(settledUpdate.context_call_order).toBe(updated.context_call_order);
  const finalPage = await history();
  expect(finalPage.items.flatMap(turn => turn.response_items.filter(part => part.kind === 'tool_result').map(part => part.source.item_id)))
    .toEqual(result.toolResultIds);
  const verifyHistory = async label => {
    const reads = result.reads.length;
    await expect(surface()).toBeVisible({ timeout: 30_000 });
    await verifyOrder(initial[0], reminders[0], first.turn_id, second.turn_id);
    await afterUser(updated);
    expect(markers(await history())).toEqual(frozen);
    expect(result.reads).toHaveLength(reads);
    await page.screenshot({ path: join(artifacts, `${label}.png`) });
  };
  result.phase = 'refresh';
  await page.reload({ waitUntil: 'domcontentloaded' }); await verifyHistory('03-refreshed');
  result.phase = 'reopen';
  await command('workbench.action.closeActiveEditor');
  await command('_workbench.open', uri); await verifyHistory('04-reopened');
  await viewSource(reminders[0], frozen);
  // 普通 Item 仍能选择原 Markdown 打开方式；取消格式选择不传正文，接受后仅下载一次。
  const beforeItem = result.reads.length;
  const user = surface().locator(`[data-turn-id="${first.turn_id}"] .chat-user-bubble`);
  const openItemMenu = async () => {
    await user.click({ button: 'right' });
    await acceptMenu('打开内容…');
    await expect(page.locator('.quick-input-widget')).toBeVisible();
  };
  await openItemMenu();
  expect(result.reads.slice(beforeItem).map(read => read.operation)).toEqual(['content_metadata']);
  await page.keyboard.press('Escape');
  await openItemMenu();
  await page.locator('.quick-input-widget').getByText('Markdown 源文', { exact: true }).click();
  const ordinaryEditor = page.locator('.editor-group-container.active .editor-instance .monaco-editor').filter({ visible: true });
  await expect(ordinaryEditor.locator('.view-lines')).toContainText('U1：检查初始上下文后停止');
  expect(result.reads.slice(beforeItem).filter(read => read.operation === 'content')).toHaveLength(1);
  expect(result.reads.slice(beforeItem).map(read => read.operation)).toEqual(['content_metadata', 'content_metadata', 'content']);
  expect(result.reads.slice(beforeItem).filter(read => read.content_ref)).toHaveLength(0);
  result.ordinaryItemReads = result.reads.slice(beforeItem);
  await command('workbench.action.closeActiveEditor');
  // 只延迟尚未打开过的来源响应；正文仍由真实 Backend 生成，不替换业务结果。
  const cancelledSource = initial.find(part => part.context_source_id === 'agents:workspace');
  let releaseRead, requestArrived;
  const held = new Promise(resolve => { releaseRead = resolve; });
  const arrived = new Promise(resolve => { requestArrived = resolve; });
  const inspectionPattern = `**${threadBase}/items/inspect`;
  const holdRead = async route => {
    const payload = route.request().postDataJSON();
    if (payload.operation !== 'content' || JSON.stringify(payload.content_ref) !== JSON.stringify(cancelledSource.context_content_ref)) {
      await route.continue(); return;
    }
    const response = await route.fetch();
    requestArrived(route.request());
    await held;
    await route.fulfill({ response });
  };
  await page.route(inspectionPattern, holdRead);
  try {
    await markerElement(cancelledSource).locator('.chat-context-marker').click({ button: 'right' });
    await acceptMenu('查看上下文内容');
    const group = initial.filter(part => part.context_model_call_id === cancelledSource.context_model_call_id
      && part.context_anchor === cancelledSource.context_anchor && part.context_before_item_id === cancelledSource.context_before_item_id);
    await page.locator('.quick-input-widget .monaco-list-row').nth(group.findIndex(part => part.id === cancelledSource.id)).click();
    const request = await arrived;
    const failed = page.waitForEvent('requestfailed', { predicate: value => value === request, timeout: 3000 });
    await command('workbench.action.closeActiveEditor');
    releaseRead();
    await failed;
    result.closedRead = { reference: cancelledSource.context_content_ref, failure: request.failure() };
    await expect(surface()).toBeVisible();
  } finally {
    releaseRead();
    await page.unroute(inspectionPattern, holdRead);
  }
  result.phase = 'narrow-theme-menu';
  const readsBeforeTheme = result.reads.length;
  const dark = () => page.locator('.monaco-workbench').evaluate(element => element.classList.contains('vs-dark'));
  const originalDark = await dark();
  await page.setViewportSize({ width: 720, height: 900 });
  await command('workbench.action.toggleLightDarkThemes');
  await expect.poll(dark).toBe(!originalDark);
  const narrowMarker = markerElement(cancelledSource).locator('.chat-context-marker');
  await expect(narrowMarker).toBeVisible();
  await narrowMarker.scrollIntoViewIfNeeded();
  await narrowMarker.focus();
  await expect(narrowMarker).toBeFocused();
  await page.keyboard.press('Shift+F10');
  await expect(page.getByRole('menuitem', { name: '查看上下文内容', exact: true })).toBeVisible();
  await page.keyboard.press('Escape');
  if (await narrowMarker.getAttribute('aria-expanded') === 'false') await narrowMarker.click();
  await expect(page.getByRole('tooltip').filter({ hasText: /上下文来源/ })).toBeHidden();
  const narrowSources = markerElement(cancelledSource).getByRole('region', { name: '上下文来源', exact: true });
  await expect(narrowSources.getByRole('button', { name: /^Agent 指令/ })).toBeVisible();
  await expect(narrowSources).not.toContainText(/sha256|source-full:|instruction:/);
  expect(await narrowSources.evaluate(element => element.scrollWidth === element.clientWidth)).toBe(true);
  expect(result.reads).toHaveLength(readsBeforeTheme);
  result.narrowThemeMenu = { width: 720, dark: await dark(), extraContentReads: 0 };
  const [cdpPort] = (await readFile(join(profile, 'DevToolsActivePort'), 'utf8')).split('\n');
  const checkSourceContrast = async () => {
    await expect(narrowSources).toBeVisible();
    const theme = await dark() ? 'dark' : 'light';
    await page.screenshot({ path: join(artifacts, `05-narrow-${theme}.png`) });
    const { stdout, stderr } = await promisify(execFile)('bun', [
      'run', 'check:theme-contrast', '--', page.url(), '--cdp', `http://127.0.0.1:${cdpPort}`,
      '--selector', '.backyard-react-surface >> .chat-context-source',
    ], { timeout: 25_000 });
    await writeFile(join(artifacts, `context-sources-contrast-${theme}.log`), stdout + stderr);
  };
  await checkSourceContrast();
  await command('workbench.action.toggleLightDarkThemes');
  await expect.poll(dark).toBe(originalDark);
  await checkSourceContrast();
  await page.setViewportSize({ width: 1440, height: 1000 });
  result.phase = 'task-root';
  const taskText = '只有明确查看才读取的工作台任务正文';
  const tasks = '/api/v1/persistent-tasks';
  const post = (path, payload) => api(path, { method: 'POST', headers, body: JSON.stringify(payload) });
  const task = await post(tasks, {
    enabled: true, idempotency_key: 'marker-task-definition',
    configuration: {
      name: '任务输入标记', trigger: { type_id: 'builtin.manual', version: '1' },
      condition: { type_id: 'builtin.always', version: '1' },
      context: { type_id: 'builtin.literal', version: '1', content: taskText, mode: 'event' },
      action: { type_id: 'builtin.runtime_source', version: '1', target_uri: uri,
        delivery_mode: 'queue' },
      policies: { completion: 'continuous', misfire: 'skip', match_mode: 'each_match' },
    },
  });
  const readsBeforeTask = result.reads.length;
  await arm(planned[3]);
  const run = await post(`${tasks}/${task.task_id}/checks`, {
    expected_revision: task.revision, idempotency_key: 'marker-task-check', check_only: false,
  });
  await testControl({ action: 'acknowledged', operation_id: planned[3], phase: 'model.response_ready' });
  const runPath = `${tasks}/${task.task_id}/runs/${run.run_id}`;
  await expect.poll(async () => (await api(runPath, { headers })).run.phase).toBe('delivered');
  const { run: delivered, input_receipt: active, consumption } = await api(runPath, { headers });
  expect(delivered.delivery.state).toBe('accepted');
  expect(active.message_id).toBeTruthy();
  expect(active.job_id).toBeTruthy();
  expect(consumption.model_call_id).toBe(active.model_call_id);
  const liveTaskPage = await history({ direction: 'tail', turns: 1 });
  const taskMarkersIn = historyPage => markers(historyPage).filter(part => part.source.item_id === `item-${active.message_id}`);
  const taskMarkers = taskMarkersIn(liveTaskPage);
  expect(taskMarkers).toHaveLength(1);
  const [taskMarker] = taskMarkers;
  expect(taskMarker.context_kind).toBe('persistent_task');
  expect(taskMarker.context_content_ref).toEqual({ kind: 'item', item_id: taskMarker.source.item_id });
  const taskTurn = surface().locator(`[data-turn-id="${taskMarker.turn_id}"]`);
  expect(JSON.stringify(liveTaskPage)).not.toContain(taskText);
  expect(taskMarker.context_before_item_id).toBe(taskMarker.source.item_id);
  await expect(markerElement(taskMarker)).toBeVisible();
  await expect(taskTurn.locator('.chat-user-row')).toHaveCount(0);
  await expect(taskTurn.getByText('持久任务触发', { exact: true })).toBeVisible();
  expect(result.reads).toHaveLength(readsBeforeTask);
  await post(`/api/v1/jobs/control?session_id=${session.session_id}&thread_id=${session.thread_id}`, {
    action: 'interrupt', operation_id: crypto.randomUUID().replaceAll('-', ''),
  });
  await expect.poll(async () => (await api(`/api/v1/jobs/${active.job_id}`, { headers })).status).toBe('cancelled');
  await release(planned[3]);
  const checkTaskPage = async () => {
    const tail = await history({ direction: 'tail', turns: 1 });
    expect(taskMarkersIn(tail)).toEqual(taskMarkers);
    expect(tail.items[0].user_messages).toEqual([]);
    expect(tail.items[0].response_items.some(part => part.content?.includes('任务输出在派发后被打断'))).toBe(false);
    expect(tail.before_cursor).toBeTruthy();
    const older = await history({ direction: 'before', cursor: tail.before_cursor, turns: 1 });
    expect(older.items.map(turn => turn.turn_id)).toEqual([second.turn_id]);
    expect(taskMarkersIn(older)).toEqual([]);
    await expect(markerElement(taskMarker)).toHaveCount(1);
    await expect(markerElement(taskMarker)).toBeVisible();
    await expect(taskTurn.locator('.chat-user-row')).toHaveCount(0);
    expect(result.reads).toHaveLength(readsBeforeTask);
  };
  await page.reload({ waitUntil: 'domcontentloaded' });
  await checkTaskPage();
  await command('workbench.action.closeActiveEditor');
  await command('_workbench.open', uri);
  await checkTaskPage();
  await viewSource(taskMarker, markers(await history()));
  expect(result.opened.at(-1).text).toContain(taskText);
  result.taskMarker = taskMarker;
  await page.screenshot({ path: join(artifacts, '06-task-root-reopened.png') });
  const samples = [];
  for (let index = 0; index < 20; index++) {
    const started = performance.now();
    const data = await api(`${threadBase}/items/inspect`, { method: 'POST', headers,
      body: JSON.stringify({ operation: 'content', content_ref: copiedSource.context_content_ref }) });
    const elapsedMs = performance.now() - started;
    expect(data.contents[0].content).toBe(result.copied[0].text);
    samples.push({ elapsedMs, bytes: Buffer.byteLength(JSON.stringify(data)), requestId: result.receipts.at(-1).requestId });
  }
  const sorted = samples.map(sample => sample.elapsedMs).sort((a, b) => a - b);
  const percentile = fraction => {
    const position = fraction * (sorted.length - 1), lower = Math.floor(position);
    return sorted[lower] + (sorted[Math.ceil(position)] - sorted[lower]) * (position - lower);
  };
  result.apiPerformance = { samples, p50Ms: percentile(0.5), p95Ms: percentile(0.95), maxMs: sorted.at(-1) };
  expect(result.apiPerformance.p95Ms).toBeLessThanOrEqual(500);
  expect(result.apiPerformance.maxMs).toBeLessThanOrEqual(1500);
  result.phase = 'warm-composer-open';
  const composer = surface().getByTestId('composer-input');
  const openSamples = [];
  for (let index = 0; index < 20; index++) {
    await command('workbench.action.closeAllEditors');
    await expect(surface()).toHaveCount(0);
    const requestIds = [];
    const observe = response => {
      if (new URL(response.url()).pathname.startsWith(threadBase + '/')) {
        const requestId = response.headers()['x-request-id'];
        if (requestId) requestIds.push(requestId);
      }
    };
    page.on('response', observe);
    const started = performance.now();
    try {
      await command('_workbench.open', uri);
      await expect(composer).toBeEditable({ timeout: 2000 });
      openSamples.push({ elapsedMs: performance.now() - started, requestIds });
    } finally {
      page.off('response', observe);
      result.composerOpenSamples = openSamples;
    }
  }
  const openTimes = openSamples.map(sample => sample.elapsedMs).sort((a, b) => a - b);
  result.composerOpenPerformance = { count: openTimes.length, p95Ms: openTimes[18], maxMs: openTimes.at(-1) };
  expect(result.composerOpenPerformance.maxMs).toBeLessThanOrEqual(2000);
  result.markers = frozen;
  result.phase = 'complete';
} catch (error) {
  result.error = String(error?.stack ?? error);
  await page.screenshot({ path: join(artifacts, 'failure.png') });
  throw error;
} finally {
  for (const gate of gates.values()) await testControl({ action: 'release', ...gate });
  await writeFile(process.env.BACKYARD_BROWSER_RESULT_PATH, JSON.stringify(result, null, 2));
  await context.tracing.stop({ path: join(artifacts, 'browser-trace.zip') });
  await context.close();
}
