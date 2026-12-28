import { execFile } from 'node:child_process';
import { mkdir, mkdtemp, readFile, writeFile } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { promisify } from 'node:util';
import { chromium } from 'playwright';
import { expect } from 'playwright/test';
import { planChatCalls, testControl } from '../../../support/e2e_control/browser_client.mjs';

const baseURL = process.env.BACKYARD_BROWSER_BASE_URL;
const artifacts = process.env.BACKYARD_BROWSER_ARTIFACT_ROOT;
const profile = await mkdtemp(join(tmpdir(), 'composer-status-'));
const firstContext = await chromium.launchPersistentContext(profile, {
  executablePath: process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH, viewport: { width: 1280, height: 900 },
  headless: true, args: ['--no-sandbox', '--disable-dev-shm-usage', '--remote-debugging-port=0'],
});
const browser = firstContext.browser();
const result = { phase: 'bootstrap', pageErrors: [], requests: [], wsBytes: { a: 0, b: 0 }, wsPhases: {},
  noticeFrames: [], noticeScopes: [], noticeReleases: [], warm: [] };
const a = firstContext.pages()[0];
const b = await browser.newPage({ viewport: { width: 810, height: 900 }, hasTouch: true });
if (process.env.BACKYARD_STREAM_RECOVERY === '1') await a.addInitScript(() => {
  const BrowserSocket = window.WebSocket;
  window.WebSocket = class extends BrowserSocket {
    constructor(...args) {
      super(...args);
      if (new URL(this.url).pathname === '/api/gateway/realtime') window.observedRealtimeSocket = this;
    }
  };
});
await b.addInitScript(() => {
  const BrowserSocket = window.WebSocket;
  window.WebSocket = class extends BrowserSocket {
    constructor(...args) {
      super(...args);
      if (new URL(this.url).pathname !== '/api/gateway/realtime') return;
      window.observedRealtimeSocket = this;
      this.addEventListener('message', event => {
        const hold = window.heldNoticeFrames;
        if (!hold) return;
        const frame = JSON.parse(event.data);
        if (frame.event !== 'notice_state' || !hold.noticeIds.every(id => frame.data.covered_ids.includes(id))
            || frame.data.covered_ids.length <= hold.noticeIds.length) return;
        event.stopImmediatePropagation();
        hold.frames.push(event.data);
      });
    }
  };
});
const observers = [];
if (process.env.BACKYARD_STREAM_RECOVERY === '1') {
  const { observeRealtime } = await import('../../../support/workbench/realtime.mjs');
  for (const page of [a, b]) {
    const wire = observeRealtime(page);
    observers.push(() => ({
      sockets: new Set(wire.active.values()).size,
      subscriptions: [...wire.active.keys()].filter(request => request.path.includes('/transcript/events')).length,
    }));
  }
}
const transcript = { a: [], b: [] };
const transcriptSubscriptions = { a: [], b: [] };
for (const [name, page] of [['a', a], ['b', b]]) {
  let connectionCount = 0;
  page.on('pageerror', error => result.pageErrors.push(String(error)));
  page.on('request', request => {
    const path = new URL(request.url()).pathname;
    if (path.startsWith('/api/')) result.requests.push({
      phase: result.phase, name, method: request.method(), path,
      ...(request.method() === 'POST' && path.endsWith('/history') ? { range: request.postDataJSON() } : {}),
    });
  });
  page.on('websocket', socket => {
    if (!socket.url().endsWith('/api/gateway/realtime')) return;
    const connection = ++connectionCount;
    const subscriptions = new Set(), transcripts = new Set();
    socket.on('framesent', ({ payload }) => {
      const frame = JSON.parse(payload);
      if (frame.type === 'subscribe' && frame.path?.endsWith('/status-notices/events')) {
        subscriptions.add(frame.subscription_id);
        const ids = JSON.parse(frame.body).notice_ids;
        result.noticeScopes.push({ phase: result.phase, name, connection, id: frame.subscription_id, size: ids.length, ids });
      }
      if (frame.type === 'unsubscribe' && subscriptions.has(frame.subscription_id)) {
        result.noticeReleases.push({ phase: result.phase, name, connection, id: frame.subscription_id });
      }
      if (frame.type === 'subscribe' && frame.path?.includes('/transcript/events')) {
        transcripts.add(frame.subscription_id);
        transcriptSubscriptions[name].push(frame.path);
      }
    });
    socket.on('framereceived', ({ payload }) => {
      const bytes = Buffer.byteLength(payload);
      result.wsBytes[name] += bytes;
      const traffic = result.wsPhases[result.phase] ??= { frames: 0, bytes: 0 };
      traffic.frames++;
      traffic.bytes += bytes;
      const frame = JSON.parse(payload);
      if (transcripts.has(frame.subscription_id) && process.env.BACKYARD_STREAM_RECOVERY === '1'
        && ['block.delta', 'stream.snapshot', 'transcript.snapshot_reference'].includes(frame.event)) {
        transcript[name].push({ event: frame.event });
      }
      if (transcripts.has(frame.subscription_id) && ['stream.opened', 'stream.completed', 'transcript.history_version'].includes(frame.event)) {
        transcript[name].push({ event: frame.event, data: frame.data });
      }
      if (subscriptions.has(frame.subscription_id)) result.noticeFrames.push({ phase: result.phase, name, bytes,
        event: frame.event, revision: frame.data?.revision, acknowledged: frame.data?.acknowledged_ids });
    });
  });
}
async function api(path, init = {}) {
  return a.evaluate(async ({ path, init }) => {
    const token = globalThis.composerStatusTestToken ??= (await (await fetch('/api/gateway/auth/local-credential')).json()).data.token;
    const start = performance.now();
    const response = await fetch(path, { ...init, headers: { 'Content-Type': 'application/json', 'X-Local-Token': token, ...init.headers } });
    const body = await response.json(), requestId = response.headers.get('X-Request-ID');
    if (!response.ok || body.code !== 0 || !requestId || requestId !== body.request_id) throw new Error(JSON.stringify({ path, status: response.status, body }));
    return { data: body.data, requestId, milliseconds: performance.now() - start };
  }, { path, init });
}
try {
  await Promise.all([a, b].map(page => page.goto(baseURL, { waitUntil: 'domcontentloaded' })));
  await Promise.all([a, b].map(page => expect(page.locator('.native-session-navigation')).toBeVisible({ timeout: 30_000 })));
  const owner = (await api('/api/gateway/workspaces')).data.active_workspace;
  const headers = { 'X-Backyard-Target-Gateway-Id': owner.gateway_id, 'X-Backyard-Workspace-Id': owner.workspace_id };
  const session = (await api('/api/v1/sessions', { method: 'POST', headers, body: JSON.stringify({ title: '双端确认 Composer 提示' }) })).data;
  const sessionBase = `/api/v1/sessions/${session.session_id}`;
  const { thread_id: threadId } = (await api(`${sessionBase}/main-thread`, { headers })).data;
  const noticePath = `${sessionBase}/threads/${threadId}/status-notices`;
  const uri = `backyard://${owner.gateway_id}/workspace/${owner.workspace_id}/resources/session/${session.session_id}/threads/${threadId}`;
  const surface = page => page.locator(`section.backyard-thread[data-session-id="${session.session_id}"][data-thread-id="${threadId}"]`);
  const composer = page => surface(page).getByTestId('composer-input');
  const summary = page => surface(page).locator('[data-status-section="system"]');
  const details = page => surface(page).locator('[data-status-panel="system"]');
  const sawConfirmation = (phase, name, ids) => result.noticeFrames.some(frame =>
    frame.phase === phase && frame.name === name && frame.event === 'notice_state' &&
    ids.every(id => frame.acknowledged.includes(id)));
  const open = async page => {
    await page.bringToFront();
    await expect(page.locator(`.native-session-navigation button[data-session-id="${session.session_id}"]`)).toBeVisible({ timeout: 30_000 });
    const start = performance.now();
    await page.evaluate(target => globalThis.workbench.commands.executeCommand('_workbench.open', target), uri);
    await expect(composer(page)).toBeEnabled({ timeout: 25_000 });
    return performance.now() - start;
  };
  result.openMilliseconds = [await open(b), await open(a)];
  const post = async name => {
    await a.bringToFront();
    await composer(a).fill(name);
    const send = surface(a).getByTestId('composer-send');
    await expect(send).toBeEnabled({ timeout: 25_000 });
    await expect(send).toHaveAccessibleName('发送消息', { timeout: 25_000 });
    const accepted = a.waitForResponse(response => response.request().method() === 'POST'
      && new URL(response.url()).pathname === `${sessionBase}/threads/${threadId}/messages`, { timeout: 12_000 });
    await composer(a).press('Enter');
    const response = await accepted;
    expect(response.ok(), await response.text()).toBe(true);
    return (await response.json()).data;
  };
  const send = async (name, calls, reply) => {
    await planChatCalls(session.session_id, threadId, [
      ...(calls.length ? [{ label: name, calls }] : []),
      { label: `${name}-completed`, text: reply },
    ], 'browser-chat-tool-loop-stub', process.env.BACKYARD_BROWSER_MODEL_ENDPOINT);
    const accepted = await post(name);
    await expect(surface(a).getByText(reply, { exact: true })).toBeVisible({ timeout: 30_000 });
    await expect.poll(() => transcript.a.some(frame => frame.event === 'stream.completed'
      && frame.data.job_id === accepted.job_id), { timeout: 25_000 }).toBe(true);
  };
  const fail = async (name, count) => {
    const calls = Array.from({ length: count }, (_, i) => ({
      id: `${name}-${i}`, name: 'task', arguments: { description: '验证子 Agent 失败状态', agent_id: 'missing-test-agent' },
    }));
    await send(name, calls, `已处理调用 ${name}。`);
    await Promise.all([a, b].map(page => expect(summary(page)).toHaveText(`提示 ${count}`, { timeout: 30_000 })));
  };
  const checkContrast = async (target, selector) => {
    // 对比度脚本按完整 URL 选页。另一端打开同一地址，但不会看到本地错误。
    await a.evaluate(() => history.replaceState(history.state, '', '#composer-status-contrast'));
    const [debugPort] = (await readFile(join(profile, 'DevToolsActivePort'), 'utf8')).split('\n');
    await a.waitForFunction(() => performance.getEntriesByName('code/didHandleExtensionPoint/themes', 'mark').length > 0);
    for (const [name, scheme] of [['Dark Modern', 'vs-dark'], ['Light Modern', 'vs']]) {
      const selecting = a.evaluate(() => globalThis.workbench.commands.executeCommand('workbench.action.selectTheme'));
      const picker = a.locator('.quick-input-widget input');
      await expect(picker).toBeVisible();
      await picker.fill(name);
      await a.locator('.quick-input-list .monaco-list-row').filter({ hasText: name }).first().click();
      await selecting;
      await expect(a.locator('.monaco-workbench').first()).toHaveClass(new RegExp(`(?:^| )${scheme}(?: |$)`));
      result.themes ??= {};
      result.themes[scheme] = await target.evaluate(node => ({
        foreground: getComputedStyle(node).color,
        background: getComputedStyle(node.closest('.thread-status') ?? node).backgroundColor,
      }));
      const { stdout, stderr } = await promisify(execFile)('bun', ['run', 'check:theme-contrast', '--', a.url(),
        '--cdp', `http://127.0.0.1:${debugPort}`, '--selector', selector], { timeout: 25_000 });
      await writeFile(join(artifacts, `contrast-${scheme}.log`), stdout + stderr);
      expect(stdout + stderr).not.toContain('[低对比度]');
      await a.screenshot({ path: join(artifacts, `status-${scheme}.png`) });
    }
  };
  if (process.env.BACKYARD_STREAM_RECOVERY === '1') {
    const { checkStreamingTextRecovery } = await import('./streaming_text_recovery.mjs');
    await checkStreamingTextRecovery({ a, b, result, session, threadId, headers, post, surface, api,
      transcript, transcriptSubscriptions, checkContrast, open, observers });
  } else if (process.env.BACKYARD_MESSAGE_STREAM_RETIREMENT_TEST !== '1') {
    result.phase = 'local-composer-feedback';
    const command = '/unknown-command 参数';
    const reason = '未知指令：/unknown-command';
    await composer(a).fill(command);
    await expect(surface(a).getByTestId('composer-send')).toBeEnabled();
    await expect(surface(a).locator('[data-status-section="availability"]')).toHaveCount(0);
    await composer(a).press('Enter');
    await expect(summary(a)).toHaveText('提示 1');
    await expect(summary(a)).toHaveAttribute('aria-expanded', 'false');
    await expect(composer(a)).toBeFocused();
    await expect(surface(a).getByText(reason, { exact: true })).not.toBeVisible();
    await expect(summary(b)).toHaveCount(0);
    await summary(a).press('Enter');
    await expect(details(a).getByText(reason, { exact: true })).toBeVisible();
    await mkdir(artifacts, { recursive: true });
    if (process.env.BACKYARD_COMPOSER_STATUS_CONTRAST === '1') {
      await checkContrast(summary(a), '.backyard-react-surface >> .thread-status-region');
    }
    await details(a).getByRole('button', { name: '关闭提示' }).click();
    await expect(summary(a)).toHaveCount(0);
    await expect(composer(a)).toHaveValue(command);

    result.phase = 'single';
    const singleReply = '已处理调用 single-notice。';
    const readyPhase = 'model.response_ready';
    const [, singleCall] = await planChatCalls(session.session_id, threadId, [
      { label: 'single-notice', calls: [{ id: 'single-notice-0', name: 'task',
        arguments: { description: '验证子 Agent 失败状态', agent_id: 'missing-test-agent' } }] },
      { label: 'single-notice-completed', text: singleReply },
    ], 'browser-chat-tool-loop-stub', process.env.BACKYARD_BROWSER_MODEL_ENDPOINT);
    await testControl({ action: 'arm', operation_id: singleCall, phase: readyPhase });
    let singleRun;
    let activityURL;
    const releasePage = Promise.withResolvers();
    try {
      singleRun = await post('single-notice');
      await testControl({ action: 'acknowledged', operation_id: singleCall, phase: readyPhase });
      await Promise.all([a, b].map(page => expect(summary(page)).toHaveText('提示 1', { timeout: 30_000 })));
      await summary(a).press('Enter');
      const activityPage = url => url.pathname === `${noticePath}/activities`
        && url.searchParams.get('turn_id') === singleRun.turn_id;
      await a.route(activityPage, async route => {
        activityURL = route.request().url();
        await releasePage.promise;
        await route.continue();
      }, { times: 1 });
      result.phase = 'single-history-handoff';
    } finally {
      await testControl({ action: 'release', operation_id: singleCall, phase: readyPhase });
    }
    try {
      await expect(surface(a).getByText(singleReply, { exact: true })).toBeVisible({ timeout: 30_000 });
      await expect.poll(() => activityURL, { timeout: 15_000 }).toBeTruthy();
      await expect(summary(a)).toHaveText('提示 1');
      await expect(details(a).getByText('子 Agent 执行 · 处理失败')).toBeVisible();
      result.activityHandoff = { pathname: new URL(activityURL).pathname, retained: true };
    } finally { releasePage.resolve(); }
    result.phase = 'single';
    await expect(details(a).getByText('子 Agent 执行 · 处理失败')).toBeVisible();
    await a.screenshot({ path: join(artifacts, 'status-notice.png') });
    await expect(surface(a).locator('.thread-status-announcement')).toHaveText('提示 1');

    // 写入真实 Workspace，丢弃回执，让客户端通过同一观察和精确补读收敛。
    const lost = a.waitForEvent('requestfailed', request => request.method() === 'PUT' && request.url().endsWith('/status-notices/acknowledged'));
    await a.route(`**${noticePath}/acknowledged`, async route => {
      const response = await route.fetch();
      const body = await response.json();
      result.singleReceipt = body;
      await route.abort('failed');
    }, { times: 1 });
    const singleStart = performance.now();
    await details(a).getByRole('button', { name: '关闭提示' }).click();
    await expect(summary(a)).toHaveCount(0);
    await expect(composer(a)).toBeFocused();
    result.singleLocalMilliseconds = performance.now() - singleStart;
    await lost;
    await expect(summary(b)).toHaveCount(0);
    result.singleRemoteMilliseconds = performance.now() - singleStart;
    expect(result.singleReceipt.data.acknowledged_ids).toHaveLength(1);

    result.phase = 'reload';
    const bootstrapPath = `${sessionBase}/bootstrap`;
    const bootstrapRoute = url => url.pathname === bootstrapPath && url.searchParams.get('thread_id') === threadId;
    let resumeBootstrap;
    const bootstrapGate = new Promise(resolve => { resumeBootstrap = resolve; });
    await b.route(bootstrapRoute, async route => {
      await bootstrapGate;
      await route.continue();
    }, { times: 1 });
    await b.reload({ waitUntil: 'domcontentloaded' });
    try {
      await expect(surface(b).locator('.native-thread-cached-history')).toBeVisible({ timeout: 20_000 });
      await expect(surface(b).getByTestId('thread-status')).toHaveCount(1);
      await expect(surface(b).locator('[data-status-section="availability"]')).toBeVisible();
      await expect(summary(b)).toHaveCount(0);
      result.cacheWithoutNotice = true;
    } finally {
      resumeBootstrap();
    }
    const opened = performance.now();
    await expect(composer(b)).toBeEnabled({ timeout: 25_000 });
    await expect(surface(b).locator('.native-thread-cached-history')).toHaveCount(0);
    result.warmOpenMilliseconds = performance.now() - opened;
    await expect.poll(() => sawConfirmation('reload', 'b', result.singleReceipt.data.acknowledged_ids)).toBe(true);
    await expect(summary(b)).toHaveCount(0);
    result.phase = 'extend-history';
    for (let i = 1; i <= 8; i++) {
      const paragraphs = Array.from({ length: 8 }, (_, index) => `第 ${index + 1} 段用于检查阅读位置和分页。`);
      await send(`历史回合 ${i}`, [], [`历史回复 ${i}：`, ...paragraphs].join('\n\n'));
    }
    result.completedTurns = 9;
    result.phase = 'bulk';
    await fail('bulk-notices', 2);
    result.completedTurns++;
    result.phase = 'older-history';
    await a.reload({ waitUntil: 'domcontentloaded' });
    await expect(composer(a)).toBeEnabled({ timeout: 25_000 });
    await expect(summary(a)).toHaveText('提示 2');
    const scroller = surface(a).locator('.chat-virtual-list');
    await scroller.hover();
    const beforePage = a.waitForResponse(response => response.request().method() === 'POST'
      && new URL(response.url()).pathname === `${sessionBase}/threads/${threadId}/history`
      && response.request().postDataJSON()?.direction === 'before', { timeout: 15_000 });
    await a.mouse.wheel(0, -3000);
    const older = await beforePage;
    expect(older.ok()).toBe(true);
    const olderPage = (await older.json()).data;
    result.olderPage = { items: olderPage.items.length, requestId: older.headers()['x-request-id'] };
    expect(result.olderPage.items).toBeGreaterThan(0);
    await expect(summary(a)).toHaveText('提示 2');
    await expect.poll(() => scroller.evaluate(node => node.scrollHeight - node.clientHeight - node.scrollTop)).toBeGreaterThan(80);
    result.phase = 'bulk';
    await b.bringToFront();
    await summary(b).tap();
    const menuButton = surface(b).locator('[data-status-menu="system"]');
    await menuButton.tap();
    const clear = b.getByRole('menuitem', { name: '清空本页共享提示', exact: true });
    await expect(clear).toBeVisible();
    const bulk = b.waitForResponse(response => response.request().method() === 'PUT' && response.url().endsWith('/status-notices/acknowledged'));
    await clear.press('Enter');
    const bulkResponse = await bulk;
    expect(bulkResponse.ok()).toBe(true);
    result.bulkReceipt = await bulkResponse.json();
    expect(result.bulkReceipt.data.acknowledged_ids).toHaveLength(2);
    await Promise.all([a, b].map(page => expect(summary(page)).toHaveCount(0)));
    result.bulkReaderBottomGap = await scroller.evaluate(node => node.scrollHeight - node.clientHeight - node.scrollTop);
    expect(result.bulkReaderBottomGap).toBeGreaterThan(80);
    await surface(a).locator('.chat-jump-to-latest').click();

    result.phase = 'concurrent';
    await fail('old-failure', 1);
    await summary(b).tap();
    let allowWrite;
    const writeGate = new Promise(resolve => { allowWrite = resolve; });
    let parked;
    const parkedWrite = new Promise(resolve => { parked = resolve; });
    await b.route(`**${noticePath}/acknowledged`, async route => {
      parked();
      await writeGate;
      await route.continue();
    }, { times: 1 });
    await details(b).getByRole('button', { name: '关闭提示' }).tap();
    await parkedWrite;
    let mutation;
    try {
      await fail('new-failure', 1);
        mutation = b.waitForResponse(response => response.request().method() === 'PUT'
          && new URL(response.url()).pathname === `${noticePath}/acknowledged`);
    } finally {
      allowWrite();
    }
    const oldAcknowledgement = await mutation;
    expect(oldAcknowledgement.ok()).toBe(true);
    expect((await oldAcknowledgement.json()).data.acknowledged_ids).toHaveLength(1);
    await Promise.all([a, b].map(page => expect(summary(page)).toHaveText('提示 1')));

    result.phase = 'restart';
    await testControl({ action: 'process', name: 'chat_backend', operation: 'restart' });
    let activityRequestUrl;
    const releaseActivity = Promise.withResolvers();
    await a.route(url => url.pathname === `${noticePath}/activities`, async route => {
      activityRequestUrl = route.request().url();
      await releaseActivity.promise;
      await route.continue();
    }, { times: 1 });
    try {
      await a.reload({ waitUntil: 'domcontentloaded' });
      await expect(surface(a).locator('#attachButton')).toBeEnabled({ timeout: 25_000 });
      await expect.poll(() => activityRequestUrl, { timeout: 15_000 }).toBeTruthy();
      const firstActivity = new URL(activityRequestUrl);
      expect(firstActivity.searchParams.get('turn_id')).toBeTruthy();
      await expect(summary(a)).toHaveCount(0);
      result.composerAvailableWhileReadingActivity = true;
    } finally { releaseActivity.resolve(); }
    const body = JSON.stringify({ notice_ids: result.bulkReceipt.data.covered_ids });
    const read = () => api(`${noticePath}/state`, { method: 'POST', headers, body });
    expect((await read()).data.acknowledged_ids).toEqual(result.bulkReceipt.data.acknowledged_ids);
    await expect(summary(a)).toHaveText('提示 1');
    result.phase = 'warm-api';
    for (let i = 0; i < 20; i++) {
      const sample = await read();
      expect(sample.data.acknowledged_ids).toEqual(result.bulkReceipt.data.acknowledged_ids);
      result.warm.push({ requestId: sample.requestId, milliseconds: sample.milliseconds });
    }
    const times = result.warm.map(sample => sample.milliseconds).sort((x, y) => x - y);
    result.p95 = times[18]; result.max = times.at(-1);
    // 两端完成重连后记录无活动窗口。
    await expect(composer(b)).toBeEnabled({ timeout: 25_000 });
    result.phase = 'idle';
    const at = result.requests.length;
    await new Promise(resolve => setTimeout(resolve, 1500));
    result.idleRequests = result.requests.slice(at);

    result.phase = 'scope';
    const unauthenticated = await fetch(`${baseURL}${noticePath}/state`, {
      method: 'POST', headers: { ...headers, 'Content-Type': 'application/json' }, body,
    });
    expect([401, 403]).toContain(unauthenticated.status);
    const independent = (await api('/api/v1/sessions', {
      method: 'POST', headers, body: JSON.stringify({ title: '独立确认范围' }),
    })).data;
    const independentBase = `/api/v1/sessions/${independent.session_id}`;
    const independentThread = (await api(`${independentBase}/main-thread`, { headers })).data.thread_id;
    const foreign = await api(`${independentBase}/threads/${independentThread}/status-notices/acknowledged`, { method: 'PUT', headers, body });
    expect(foreign.data.acknowledged_ids).toEqual([]);
    expect(foreign.data.rejected_ids).toEqual(result.bulkReceipt.data.acknowledged_ids);
    result.scopeCheck = { unauthenticated: unauthenticated.status, foreignRequestId: foreign.requestId };

    result.phase = 'historical-failure';
    await a.bringToFront();
    if (await summary(a).getAttribute('aria-expanded') !== 'true') await summary(a).press('Enter');
    await details(a).getByRole('button', { name: '关闭提示' }).click();
    await Promise.all([a, b].map(page => expect(summary(page)).toHaveCount(0)));
    const failureMessage = 'historical-provider-bad-request';
    await testControl({ action: 'plan_model', session_id: session.session_id, thread_id: threadId, interactions: [{
      request: { method: 'POST', url: process.env.BACKYARD_BROWSER_MODEL_ENDPOINT,
        match: { model: 'browser-chat-tool-loop-stub', stream: true } },
      response: { status: 200, headers: { 'content-type': 'text/event-stream' }, frames: [
        { kind: 'data', encoding: 'json', payload: { error: { message: failureMessage, type: 'invalid_request_error' } } },
        { kind: 'done', encoding: 'text', payload: '[DONE]' },
      ] },
    }] });
    const failedRun = await post('查看同一次执行的历史失败');
    const failureLink = root => root.locator(`.chat-virtual-item[data-turn-id="${failedRun.turn_id}"]`)
      .getByRole('button', { name: '在系统提示中查看原因', exact: true });
    const failureDetails = page => details(page).locator('.thread-system-notice').filter({ hasText: '本轮执行失败' });
    await Promise.all([a, b].map(page => expect(failureLink(surface(page))).toBeVisible({ timeout: 30_000 })));
    await Promise.all([a, b].map(page => expect(summary(page)).toHaveText('提示 1')));
    await b.bringToFront();
    await failureLink(surface(b)).press('Enter');
    await expect(failureDetails(b)).toHaveCount(1);
    await expect(failureDetails(b).getByRole('button', { name: '关闭提示' })).toBeVisible();
    const failureSummary = await failureDetails(b).locator('p').first().textContent();
    expect(failureSummary).toBeTruthy();
    await a.bringToFront();
    if (await summary(a).getAttribute('aria-expanded') !== 'true') await summary(a).press('Enter');
    await failureDetails(a).getByRole('button', { name: '关闭提示' }).click();
    await expect(failureDetails(b)).toBeVisible();
    await expect(failureDetails(b).getByRole('button', { name: '关闭提示' })).toHaveCount(0);
    await b.bringToFront();
    await failureDetails(b).locator('summary').press('Escape');
    await expect(details(b)).not.toBeVisible();
    await failureLink(surface(b)).press('Enter');
    await expect(failureDetails(b)).toBeVisible();

    // 实时失败先于历史快照提交。只读原缓存，确认本次失败已可离线读取再重载。
    const historyKey = JSON.stringify([owner.gateway_id, 'thread-history', owner.workspace_id, session.session_id, threadId]);
    await expect.poll(() => b.evaluate(({ historyKey, turnId }) => new Promise((resolve, reject) => {
      const open = indexedDB.open('backyard-browser-views');
      open.onupgradeneeded = () => open.transaction.abort();
      open.onerror = () => reject(open.error);
      open.onsuccess = () => {
        const db = open.result;
        const transaction = db.transaction('views', 'readonly');
        const read = transaction.objectStore('views').get(historyKey);
        transaction.oncomplete = () => {
          db.close();
          resolve(read.result?.timeline.turnsById[turnId]?.status);
        };
        transaction.onabort = () => {
          db.close();
          reject(transaction.error);
        };
      };
    }), { historyKey, turnId: failedRun.turn_id }), { timeout: 15_000 }).toBe('failed');

    const delayedBootstrap = Promise.withResolvers();
    await b.route(bootstrapRoute, async route => {
      await delayedBootstrap.promise;
      await route.continue();
    }, { times: 1 });
    await b.reload({ waitUntil: 'domcontentloaded' });
    try {
      const cache = surface(b).locator('.native-thread-cached-history');
      await expect(cache).toBeVisible({ timeout: 20_000 });
      await expect(summary(b)).toHaveCount(0);
      await failureLink(cache).press('Enter');
      await expect(failureDetails(b)).toBeVisible();
      await expect(failureDetails(b).locator('p').first()).toHaveText(failureSummary);
      await expect(failureDetails(b).getByRole('button', { name: '关闭提示' })).toHaveCount(0);
    } finally {
      delayedBootstrap.resolve();
    }
    await expect(composer(b)).toBeEnabled({ timeout: 25_000 });
    await expect(surface(b).locator('.native-thread-cached-history')).toHaveCount(0);
    await expect(failureDetails(b)).toBeVisible();
    result.historicalFailure = { jobId: failedRun.job_id, turnId: failedRun.turn_id, failureSummary,
      retainedAcrossConfirmationAndBootstrap: true };

    result.phase = 'candidate-first';
    const candidateReply = '三条活动都已结算。';
    const candidatePlan = ['candidate-A', 'candidate-B', 'candidate-C'].map(label => ({
      label, calls: [{ id: label, name: 'task', arguments: { description: label, agent_id: 'missing-test-agent' } }],
    }));
    const [, nextCandidate, thirdCandidate, endCandidate] = await planChatCalls(session.session_id, threadId,
      [...candidatePlan, { label: 'candidate-completed', text: candidateReply }],
      'browser-chat-tool-loop-stub', process.env.BACKYARD_BROWSER_MODEL_ENDPOINT);
    await testControl({ action: 'arm', operation_id: nextCandidate, phase: readyPhase });
    await testControl({ action: 'arm', operation_id: thirdCandidate, phase: readyPhase });
    await testControl({ action: 'arm', operation_id: endCandidate, phase: readyPhase });
    let activeScope;
    let replacementScope;
    try {
      await post('同一轮接管活动提示');
      await testControl({ action: 'acknowledged', operation_id: nextCandidate, phase: readyPhase });
      await expect(summary(b)).toHaveText('提示 1', { timeout: 30_000 });
      activeScope = result.noticeScopes.findLast(scope => scope.name === 'b' && scope.phase === 'candidate-first'
        && scope.ids.every(id => id.startsWith('activity:')));
      expect(activeScope?.ids).toHaveLength(1);
      if (await summary(b).getAttribute('aria-expanded') !== 'true') await summary(b).tap();
      await expect(details(b).getByText('子 Agent 执行 · 处理失败')).toHaveCount(1);
      await b.evaluate(noticeIds => { window.heldNoticeFrames = { noticeIds, frames: [] }; }, activeScope.ids);
      result.phase = 'candidate-awaiting-baseline';
      await testControl({ action: 'release', operation_id: nextCandidate, phase: readyPhase });
      await testControl({ action: 'acknowledged', operation_id: thirdCandidate, phase: readyPhase });
      await expect.poll(() => b.evaluate(() => window.heldNoticeFrames.frames.length)).toBeGreaterThan(0);
      replacementScope = result.noticeScopes.findLast(scope => scope.name === 'b' && scope.phase === result.phase
        && scope.connection === activeScope.connection && activeScope.ids.every(id => scope.ids.includes(id))
        && scope.size > activeScope.size);
      expect(replacementScope?.size).toBe(2);
      const released = () => result.noticeReleases.find(release => release.name === 'b'
        && release.connection === activeScope.connection && release.id === activeScope.id);
      expect(released()).toBeUndefined();
      await expect(summary(a)).toHaveText('提示 2');
      await expect(summary(b)).toHaveText('提示 1');
      await expect(details(b).getByText('子 Agent 执行 · 处理失败')).toHaveCount(1);
      result.phase = 'candidate-adopt-baseline';
      result.heldCandidateFrames = await b.evaluate(() => {
        const frames = window.heldNoticeFrames.frames;
        window.heldNoticeFrames = undefined;
        for (const data of frames) window.observedRealtimeSocket.dispatchEvent(new MessageEvent('message', { data }));
        return frames.length;
      });
      await expect(summary(b)).toHaveText('提示 2');
      await expect(details(b).getByText('子 Agent 执行 · 处理失败')).toHaveCount(2);
      await expect.poll(() => released()?.phase).toBe('candidate-adopt-baseline');
      result.candidateHandoff = { connection: activeScope.connection, oldSubscription: activeScope.id, newSubscription: replacementScope.id,
        requestsWhileWaiting: result.requests.filter(request => request.name === 'b' && request.phase === 'candidate-awaiting-baseline') };
      expect(result.candidateHandoff.requestsWhileWaiting.filter(request => request.path.startsWith(noticePath))).toEqual([]);
      result.phase = 'notice-menu-scope';
      await surface(b).locator('[data-status-menu="system"]').tap();
      await expect(clear).toBeVisible();
      await testControl({ action: 'release', operation_id: thirdCandidate, phase: readyPhase });
      await testControl({ action: 'acknowledged', operation_id: endCandidate, phase: readyPhase });
      await Promise.all([a, b].map(page => expect(summary(page)).toHaveText('提示 3')));
      const scopedMutation = b.waitForResponse(response => response.request().method() === 'PUT'
        && new URL(response.url()).pathname === `${noticePath}/acknowledged`);
      await clear.press('Enter');
      const scopedReceipt = await scopedMutation;
      expect(scopedReceipt.ok()).toBe(true);
      expect(scopedReceipt.request().postDataJSON().notice_ids.sort()).toEqual([...replacementScope.ids].sort());
      expect((await scopedReceipt.json()).data.acknowledged_ids.sort()).toEqual([...replacementScope.ids].sort());
      await Promise.all([a, b].map(page => expect(summary(page)).toHaveText('提示 1')));
      result.menuScope = { confirmed: replacementScope.ids, requestId: scopedReceipt.headers()['x-request-id'] };
    } finally {
      await testControl({ action: 'release', operation_id: nextCandidate, phase: readyPhase });
      await testControl({ action: 'release', operation_id: thirdCandidate, phase: readyPhase });
      await testControl({ action: 'release', operation_id: endCandidate, phase: readyPhase });
    }
    await expect(surface(a).getByText(candidateReply, { exact: true })).toBeVisible({ timeout: 30_000 });

    result.phase = 'bounded-notice-pages';
    const failures = Array.from({ length: 3 }, (_, batch) => ({
      label: `notice-page-batch-${batch}`,
      calls: Array.from({ length: 43 }, (_, index) => ({
        id: `notice-page-${batch}-${index}`, name: 'task',
        arguments: { description: '生成持久提示分页样本', agent_id: 'missing-test-agent' },
      })),
    }));
    const endpoint = process.env.BACKYARD_BROWSER_MODEL_ENDPOINT;
    const failureBatch = (await planChatCalls(session.session_id, threadId, failures,
      'browser-chat-tool-loop-stub', endpoint)).at(-1);
    await testControl({ action: 'arm', operation_id: failureBatch, phase: readyPhase });
    const activityPath = `${noticePath}/activities`;
    let historyPage;
    try {
      const pagingRun = await post('验证多页活动和主执行提示独立结算');
      // 先执行并持久化前两批共 86 条真实工具失败，才会到达末批。
      await testControl({ action: 'acknowledged', operation_id: failureBatch, phase: readyPhase, timeout: 75 });
      // 末批已分配精确调用身份。放行前为下一次实际调用登记失败。
      await testControl({ action: 'plan_model', session_id: session.session_id, thread_id: threadId, interactions: [{
        request: { method: 'POST', url: endpoint, match: { model: 'browser-chat-tool-loop-stub', stream: true } },
        response: { status: 200, headers: { 'content-type': 'text/event-stream' }, frames: [
          { kind: 'data', encoding: 'json', payload: { error: { message: 'notice-page-execution-failed' } } },
          { kind: 'done', encoding: 'text', payload: '[DONE]' },
        ] },
      }] });
      historyPage = a.waitForResponse(response => {
        const url = new URL(response.url());
        return url.pathname === activityPath && url.searchParams.get('turn_id') === pagingRun.turn_id;
      }, { timeout: 90_000 });
    } finally {
      await testControl({ action: 'release', operation_id: failureBatch, phase: readyPhase });
    }
    const firstPage = await historyPage;
    const firstActivities = (await firstPage.json()).data;
    expect(firstActivities.items).toHaveLength(64);
    await expect(summary(a)).toHaveText('提示 65');
    if (await summary(a).getAttribute('aria-expanded') !== 'true') await summary(a).click();
    const nextNoticePage = details(a).getByRole('button', { name: '更多提示', exact: true });
    const previousNoticePage = details(a).getByRole('button', { name: '上一页提示', exact: true });
    const pageReads = [];
    a.on('request', request => {
      const url = new URL(request.url());
      if (url.pathname === activityPath) pageReads.push(url.search);
    });
    await a.route(url => url.pathname === activityPath && url.searchParams.get('after') === firstActivities.next_after,
      route => route.fulfill({ status: 503, json: { detail: '活动续读测试故障' } }), { times: 1 });
    await nextNoticePage.click();
    const pageErrorLabel = '1 项异常';
    await surface(a).getByRole('button', { name: pageErrorLabel, exact: true }).click();
    const pageError = a.getByRole('dialog', { name: pageErrorLabel, exact: true });
    await expect(pageError.getByText('活动续读测试故障', { exact: true })).toBeVisible();
    await expect(summary(a)).toHaveText('提示 65');
    const readAdjacent = async (button, direction) => {
      const reading = a.waitForResponse(response => {
        const url = new URL(response.url());
        return url.pathname === activityPath && url.searchParams.has(direction);
      });
      await button.click();
      const response = await reading;
      expect(response.ok()).toBe(true);
      expect(response.headers()['x-request-id']).toBeTruthy();
      return (await response.json()).data;
    };
    const second = await readAdjacent(pageError.getByRole('button', { name: '重试', exact: true }), 'after');
    const secondIds = second.items.map(item => item.notice_id);
    expect(secondIds).toHaveLength(64);
    expect(secondIds.filter(id => firstActivities.items.some(item => item.notice_id === id))).toEqual([]);
    await expect(summary(a)).toHaveText('提示 65');
    const secondScope = result.noticeScopes.findLast(scope => scope.name === 'a' && scope.ids.includes(secondIds[0]));
    expect(secondScope?.ids).toHaveLength(64);
    const third = await readAdjacent(nextNoticePage, 'after');
    expect(third.items).toHaveLength(1);
    await expect(summary(a)).toHaveText('提示 2');
    await expect(details(a).getByText('本轮执行失败', { exact: true })).toBeVisible();
    await expect.poll(() => result.noticeReleases.some(release => release.name === 'a'
      && release.connection === secondScope.connection && release.id === secondScope.id)).toBe(true);
    const confirmed = await api(`${noticePath}/acknowledged`, {
      method: 'PUT', headers, body: JSON.stringify({ notice_ids: secondIds }),
    });
    expect(confirmed.data.acknowledged_ids).toHaveLength(64);
    await previousNoticePage.click();
    await expect(summary(a)).toHaveText('提示 1');
    await expect(nextNoticePage).toBeEnabled();
    const firstAgain = await readAdjacent(previousNoticePage, 'before');
    expect(firstAgain.items).toEqual(firstActivities.items);
    await expect(summary(a)).toHaveText('提示 65');
    const readsBeforeCachedReturn = pageReads.length;
    await nextNoticePage.click();
    await expect(summary(a)).toHaveText('提示 1');
    expect(pageReads).toHaveLength(readsBeforeCachedReturn);
    expect(pageReads[0]).toBe(pageReads[1]);
    result.activityPaging = { sizes: [firstActivities.items.length, second.items.length, third.items.length],
      resumedAfterError: true, firstPageRefetched: true, pageReads, confirmationRequestId: confirmed.requestId };

  } else {
    result.phase = 'retirement-history';
    const history = Array.from({ length: 32 }, (_, index) => `回收验收的阅读锚点 ${index + 1}`).join('\n\n');
    await planChatCalls(session.session_id, threadId, [{ label: 'retirement-history', text: history }],
      'browser-chat-tool-loop-stub', process.env.BACKYARD_BROWSER_MODEL_ENDPOINT);
    const seed = await post('准备一条可滚动的历史');
    await expect(surface(b).getByText('回收验收的阅读锚点 32', { exact: true })).toBeVisible({ timeout: 30_000 });
    await expect.poll(() => transcript.a.some(frame => frame.event === 'stream.completed' && frame.data.job_id === seed.job_id)).toBe(true);
    result.phase = 'retirement-offline';
    const reply = '离线期间提交，回收后从历史补读。';
    const readyPhase = 'model.response_ready';
    const [, pendingCall] = await planChatCalls(session.session_id, threadId, [
      { label: 'retirement-failure', calls: [{ id: 'retirement-tool', name: 'task',
        arguments: { description: '生成一条待确认失败', agent_id: 'missing-test-agent' } }] },
      { label: 'retirement-reply', text: reply },
    ], 'browser-chat-tool-loop-stub', process.env.BACKYARD_BROWSER_MODEL_ENDPOINT);
    await testControl({ action: 'arm', operation_id: pendingCall, phase: readyPhase });
    let retiringRun;
    let oldStream;
    const oldFrames = () => transcript.b.find(frame =>
      frame.event === 'stream.opened' && frame.data.job_id === retiringRun?.job_id)?.data;
    const bScroller = surface(b).locator('.chat-virtual-list');
    const readingAnchor = () => bScroller.evaluate(node => {
      const viewport = node.getBoundingClientRect();
      const turns = [...node.querySelectorAll('.chat-turn[data-turn-id]')];
      const turn = turns.find(item => item.getBoundingClientRect().bottom > viewport.top + 40);
      return turn && { id: turn.dataset.turnId, y: turn.getBoundingClientRect().top - viewport.top };
    });
    let anchor;
    try {
      retiringRun = await post('断网期间完成并回收的消息');
      await testControl({ action: 'acknowledged', operation_id: pendingCall, phase: readyPhase });
      await expect.poll(() => oldFrames()?.turn_stream_id).toBeTruthy();
      oldStream = oldFrames();
      await b.bringToFront();
      await bScroller.hover();
      await b.mouse.wheel(0, -650);
      await expect(surface(b).locator('.chat-jump-to-latest')).toBeVisible();
      anchor = await readingAnchor();
      expect(anchor?.id).toBeTruthy();
      await b.context().setOffline(true);
      await b.evaluate(() => window.observedRealtimeSocket.close());
      const disconnected = await b.evaluate(async () => {
        try { await fetch('/api/gateway/health'); return false; }
        catch { return true; }
      });
      expect(disconnected).toBe(true);
    } finally {
      await testControl({ action: 'release', operation_id: pendingCall, phase: readyPhase });
    }
    await a.bringToFront();
    await expect(surface(a).getByText(reply, { exact: true })).toHaveCount(1, { timeout: 30_000 });
    await expect.poll(() => transcript.a.some(frame => frame.event === 'stream.completed' && frame.data.job_id === retiringRun.job_id)).toBe(true);
    const eventsBase = `${sessionBase}/turns/${retiringRun.turn_id}/message-stream`;
    const selector = new URLSearchParams({ turn_stream_id: oldStream.turn_stream_id, execution_id: oldStream.execution_id, thread_id: threadId });
    const lookup = (suffix, query = selector) => a.evaluate(async ({ path, headers }) => {
      const response = await fetch(path, { headers: { ...headers, 'X-Local-Token': globalThis.composerStatusTestToken } });
      return { status: response.status, body: await response.json() };
    }, { path: `${eventsBase}${suffix}?${query}`, headers });
    expect((await lookup('/events')).status).toBe(200);
    await expect(summary(a)).toHaveText('提示 1');
    const activityPath = `${noticePath}/activities?${new URLSearchParams({
      turn_id: retiringRun.turn_id, execution_id: oldStream.execution_id,
    })}`;
    const [activity] = (await api(activityPath, { headers })).data.items;
    expect(activity.notice_id).toContain(oldStream.turn_stream_id);

    const control = (method = 'GET', query = '') => fetch(
      `${process.env.BACKYARD_BROWSER_BACKEND_URL}/api/internal/test-message-stream-retirement${query}`,
      { method, headers: { 'X-Backyard-Workspace-Id': owner.workspace_id, 'X-Local-Token': 'local-dev-token' } },
    );
    result.phase = 'retirement-reconnect';
    const sweep = control('POST', `?turn_stream_id=${oldStream.turn_stream_id}`).then(response => response.json());
    const evidence = result.retirement = { warm: [], expired: [], oldStream: oldStream.turn_stream_id };
    const successorReply = '清理旧过程期间，新请求已经正常执行。';
    try {
      await expect.poll(async () => (await (await control()).json()).retiring, { timeout: 8_000 }).toBe(true);
      for (const path of ['/events', '/snapshot', '']) {
        const receipt = await lookup(path);
        expect(receipt.status).toBe(410);
        expect(receipt.body.detail.code).toBe('message_stream_expired');
        expect(receipt.body.detail.turn_stream_id).toBe(oldStream.turn_stream_id);
        evidence.expired.push(receipt);
      }
      const foreign = new URLSearchParams(selector);
      foreign.set('execution_id', 'wrong-execution');
      expect((await lookup('/snapshot', foreign)).status).toBe(404);
      const unauthorized = await fetch(`${baseURL}${eventsBase}/events?${selector}`, { headers });
      expect([401, 403]).toContain(unauthorized.status);

      const start = performance.now();
      const recovery = b.waitForResponse(response => response.request().method() === 'POST'
        && new URL(response.url()).pathname === `${sessionBase}/threads/${threadId}/history`);
      await b.context().setOffline(false);
      await b.bringToFront();
      const recovered = await recovery;
      expect(recovered.ok()).toBe(true);
      expect(await recovered.finished()).toBeNull();
      await expect(composer(b)).toBeEditable();
      evidence.reconnectMilliseconds = performance.now() - start;
      const restored = await readingAnchor();
      expect(restored.id).toBe(anchor.id);
      evidence.anchorDriftPixels = Math.abs(restored.y - anchor.y);
      expect(evidence.anchorDriftPixels).toBeLessThanOrEqual(2);
      evidence.subscriptions = transcriptSubscriptions.b.slice(-2);
      expect(evidence.subscriptions.some(path => path.includes(oldStream.turn_stream_id))).toBe(true);
      evidence.recoveryRequests = result.requests.filter(entry => entry.name === 'b' && entry.phase === 'retirement-reconnect');
      expect(evidence.recoveryRequests.some(entry => entry.path.endsWith('/history') && entry.range)).toBe(true);
      expect(evidence.recoveryRequests.some(entry => /\/(bootstrap|message-stream)(\/|$)/.test(entry.path))).toBe(false);
      await surface(b).locator('.chat-jump-to-latest').click();
      await expect(surface(b).getByText(reply, { exact: true })).toBeVisible();
      await expect(surface(b).getByText(reply, { exact: true })).toHaveCount(1);
      await expect(summary(b)).toHaveText('提示 1');
      for (let i = 0; i < 20; i++) {
        const sample = await api(`${noticePath}/state`, { method: 'POST', headers,
          body: JSON.stringify({ notice_ids: [activity.notice_id] }) });
        expect(sample.data.acknowledged_ids).toEqual([]);
        evidence.warm.push(sample);
      }
      const warmTimes = evidence.warm.map(sample => sample.milliseconds).sort((x, y) => x - y);
      evidence.warmP95 = warmTimes[18]; evidence.warmMax = warmTimes.at(-1);
      await summary(b).tap();
      await details(b).getByRole('button', { name: '关闭提示' }).tap();
      await Promise.all([a, b].map(page => expect(summary(page)).toHaveCount(0)));
      await planChatCalls(session.session_id, threadId, [{ label: 'successor-during-retirement', text: successorReply }],
        'browser-chat-tool-loop-stub', process.env.BACKYARD_BROWSER_MODEL_ENDPOINT);
      const successor = await post('清理期间开始下一轮');
      const successorFrame = () => transcript.b.find(frame => frame.event === 'stream.opened' && frame.data.job_id === successor.job_id);
      await expect.poll(() => successorFrame()?.data.turn_stream_id).toBeTruthy();
      evidence.successorStream = successorFrame().data.turn_stream_id;
      expect(evidence.successorStream).not.toBe(oldStream.turn_stream_id);
      expect((await (await control()).json()).retiring).toBe(true);
    } finally {
      await control('PUT');
      evidence.batch = await sweep;
    }
    expect((await api(activityPath, { headers })).data.items).toEqual([activity]);
    await expect(surface(b).getByText(successorReply, { exact: true })).toBeVisible({ timeout: 30_000 });
    result.phase = 'retirement-restart';
    await testControl({ action: 'process', name: 'chat_backend', operation: 'restart' });
    expect((await lookup('/events')).status).toBe(410);
    await b.reload({ waitUntil: 'domcontentloaded' });
    await expect(composer(b)).toBeEnabled();
    await expect(summary(b)).toHaveCount(0);
    await send('回收后的下一回合', [], '保留历史，后继流继续交付。');
    await expect(surface(b).getByText('保留历史，后继流继续交付。', { exact: true })).toBeVisible();
  }
  result.phase = 'complete';
} catch (error) {
  result.error = String(error.stack ?? error);
  result.visibleAlerts = await Promise.all([a, b].map(page => page.locator('[role="alert"], [data-status-section]').allTextContents()));
  await Promise.all([a, b].map((page, index) => page.screenshot({ path: join(artifacts, `failure-${index}.png`) })));
  throw error;
} finally {
  await writeFile(process.env.BACKYARD_BROWSER_RESULT_PATH, JSON.stringify(result, null, 2));
  await firstContext.close();
}
