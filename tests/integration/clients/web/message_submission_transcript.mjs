import { spawnSync } from 'node:child_process';
import { rename, writeFile } from 'node:fs/promises';
import { join } from 'node:path';
import { chromium } from 'playwright';
import { expect } from 'playwright/test';
import { TestRunContext } from '../../../harness/js/run-context.mjs';
import { planChatCalls, testControl } from '../../../support/e2e_control/browser_client.mjs';
import { observeRealtime } from '../../../support/workbench/realtime.mjs';

const artifact = name => join(process.env.BACKYARD_BROWSER_ARTIFACT_ROOT, name);
const cdpPort = process.env.BACKYARD_BROWSER_CDP_PORT;
const run = TestRunContext.fromTestFile('tests/integration/clients/web/test_message_submission_transcript.py');
const result = { phase: 'initialize', pageErrors: [], cases: [], boundary: '真实 Workbench、Gateway、工作区；模型 HTTP 回放；仅延迟真实请求或原始响应' };
let page, failure;
try {
  const browser = await chromium.launch({ executablePath: process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH,
    args: ['--no-sandbox', '--disable-dev-shm-usage', `--remote-debugging-port=${cdpPort}`] });
  run.addCleanup('Chromium', () => browser.close());
  const viewport = { width: 1280, height: 860 };
  const context = await browser.newContext({ viewport, recordVideo: { dir: artifact('recording'), size: viewport } });
  run.addCleanup('录屏', async () => {
    await context.close();
    if (page) await rename(await page.video().path(), artifact('message-submission-transcript.webm'));
  });
  page = await context.newPage();
  page.on('pageerror', error => result.pageErrors.push(String(error)));
  const controls = new Map(), pending = new Map();
  const observations = observeRealtime(page, { data(request, frame) {
    if (!new URL(request.url).pathname.endsWith('/jobs/control/events')) return;
    if (frame.event === 'control') controls.set(frame.data.thread_id, frame.data);
    if (frame.event === 'pending') pending.set(frame.data.thread_id, frame.data);
  } });
  run.addCleanup('观察', observations.dispose);
  await page.goto(process.env.BACKYARD_BROWSER_BASE_URL, { waitUntil: 'domcontentloaded' });
  await expect(page.locator('.native-session-navigation')).toBeVisible({ timeout: 30_000 });
  const command = (id, ...args) => page.evaluate(({ id, args }) => globalThis.workbench.commands.executeCommand(id, ...args), { id, args });
  await command('workbench.action.closeAllEditors');
  const api = (path, body, headers = {}) => page.evaluate(async ({ path, body, headers }) => {
    const token = (await (await fetch('/api/gateway/auth/local-credential')).json()).data.token;
    const response = await fetch(path, {
      method: body === undefined ? 'GET' : 'POST',
      headers: { 'Content-Type': 'application/json', 'X-Local-Token': token, ...headers },
      body: body === undefined ? undefined : JSON.stringify(body),
    });
    const envelope = await response.json();
    if (!response.ok || envelope.code !== 0) throw new Error(JSON.stringify({ path, status: response.status, envelope }));
    return envelope.data;
  }, { path, body, headers });
  const { active_workspace: owner } = await api('/api/gateway/workspaces');
  const headers = { 'X-Backyard-Target-Gateway-Id': owner.gateway_id, 'X-Backyard-Workspace-Id': owner.workspace_id };
  const selectTheme = async (name, scheme) => {
    await page.waitForFunction(() => performance.getEntriesByName('code/didHandleExtensionPoint/themes', 'mark').length > 0);
    const selected = command('workbench.action.selectTheme');
    await page.locator('.quick-input-widget input').fill(name);
    await page.locator('.quick-input-list .monaco-list-row').filter({ hasText: name }).first().click();
    await selected;
    await expect(page.locator('.monaco-workbench')).toHaveClass(new RegExp(`(?:^| )${scheme}(?: |$)`));
  };
  const sample = (surface, message) => surface.evaluate((host, text) => {
    const root = host.shadowRoot;
    if (!root) throw new Error('Thread 缺少实际渲染的 ShadowRoot');
    const state = { frames: [], phase: 'sending' };
    globalThis.transcriptSample = state;
    let first;
    const measure = () => {
      if (globalThis.transcriptSample !== state || state.done) return;
      const matches = [...root.querySelectorAll('.chat-transcript .chat-user-bubble')]
        .filter(node => node.querySelector('.chat-user-text')?.textContent === text);
      const bubble = matches[0];
      first ??= bubble;
      const box = bubble?.getBoundingClientRect();
      const bounds = bubble?.closest('.chat-transcript')?.getBoundingClientRect();
      const queue = root.querySelector('[data-status-section="queue"]');
      state.frames.push({ phase: state.phase, count: matches.length, sameNode: bubble === first,
        queueLabel: queue?.getAttribute('aria-label') ?? null,
        queueStates: queue ? [...root.querySelectorAll('[data-status-panel="queue"] .chat-pending-state-label')]
          .map(node => node.textContent) : [],
        composerShowsMessage: root.querySelector('[data-testid="composer-input"]')?.value === text,
        visible: Boolean(box && bounds && box.bottom > bounds.top && box.top < bounds.bottom) });
      requestAnimationFrame(measure);
    };
    requestAnimationFrame(measure);
  }, message);
  const ticks = count => page.evaluate(async count => {
    for (let i = 0; i < count; i++) await new Promise(resolve => requestAnimationFrame(resolve));
  }, count);
  const holdHealthySend = () => page.evaluate(() => new Promise(resolve => {
    const until = performance.now() + 750;
    const frame = now => now >= until ? resolve() : requestAnimationFrame(frame);
    requestAnimationFrame(frame);
  }));
  const phase = name => page.evaluate(name => { globalThis.transcriptSample.phase = name; }, name);
  const checkContrast = async (selector, filename) => {
    const contrast = spawnSync('bun', ['run', 'check:theme-contrast', '--', page.url(), '--cdp',
      `http://127.0.0.1:${cdpPort}`, '--selector', selector], {
      encoding: 'utf8', timeout: 18_000, stdio: ['ignore', 'pipe', 'pipe'],
    });
    await writeFile(artifact(filename), contrast.stdout + contrast.stderr);
    expect(contrast.status).toBe(0);
  };
  for (const [order, theme, scheme] of [
    ['message-first', 'Dark Modern', 'vs-dark'],
    ['receipt-first', 'Light Modern', 'vs'],
    ['attachment-first', 'Light Modern', 'vs'],
  ]) {
    result.phase = order;
    await selectTheme(theme, scheme);
    if (order === 'receipt-first') await page.setViewportSize({ width: 840, height: 860 });
    const title = `消息受理 · ${order}`;
    const session = await api('/api/v1/sessions', { title }, headers);
    const id = session.thread_id, base = `/api/v1/sessions/${session.session_id}/threads/${id}`;
    const [model] = await planChatCalls(session.session_id, id, [
      { label: 'first', text: '首轮已完成。' }, { label: 'next', text: '第二条已完成。' },
    ], 'browser-chat-tool-loop-stub', process.env.BACKYARD_BROWSER_MODEL_ENDPOINT);
    await testControl({ action: 'arm', operation_id: model, phase: 'model.response_ready' });
    run.addCleanup(`model-${order}`, () => testControl({ action: 'release', operation_id: model, phase: 'model.response_ready' }));
    const resource = `backyard://${owner.gateway_id}/workspace/${owner.workspace_id}/resources/session/${session.session_id}/threads/${id}`;
    const threadSurface = target => target.locator(`.backyard-thread[data-thread-id="${id}"]`);
    const peer = order === 'message-first' ? await browser.newPage({ viewport }) : undefined;
    const peerSurface = peer && threadSurface(peer);
    if (peer) {
      run.addCleanup('第二个 Chromium 上下文', () => peer.context().close());
      await peer.goto(new URL('#message-submission-observer', process.env.BACKYARD_BROWSER_BASE_URL).href, { waitUntil: 'domcontentloaded' });
      const peerRow = peer.locator('.native-session-navigation').getByText(title, { exact: true });
      await expect(peerRow).toBeVisible({ timeout: 30_000 });
      await peerRow.dblclick();
      await expect(peerSurface.getByTestId('composer-input')).toBeEnabled({ timeout: 30_000 });
      await expect(peerSurface.locator('.chat-stream-shell')).toHaveAttribute('aria-busy', 'false');
    }
    await command('_workbench.open', resource);
    const surface = threadSurface(page);
    const composer = surface.getByTestId('composer-input');
    await expect(composer).toBeEnabled({ timeout: 30_000 });
    await expect.poll(() => controls.get(id)?.state === 'idle' && pending.get(id)?.requests?.length === 0).toBe(true);
    await expect(surface.locator('.chat-stream-shell')).toHaveAttribute('aria-busy', 'false');
    const withAttachment = order === 'attachment-first';
    const artifactSuffix = withAttachment ? order : scheme;
    const message = withAttachment ? '请检查首条带附件的消息。' : '请检查第一条消息是否连续显示。';
    const queued = '这是运行中的第二条，先排队。';
    const bubble = surface.locator('.chat-user-bubble').filter({ hasText: message });
    const queue = surface.locator('[data-status-section="queue"]');
    const holdRequest = Promise.withResolvers(), holdReceipt = Promise.withResolvers(),
      holdHistory = Promise.withResolvers();
    run.addCleanup(`HTTP-${order}`, () => {
      holdRequest.resolve(); holdReceipt.resolve(); holdHistory.resolve();
    });
    let outgoingOperation;
    await page.route(`**${base}/messages`, async route => {
      outgoingOperation = route.request().postDataJSON().operation_id;
      await holdRequest.promise;
      if (order !== 'message-first') return route.continue();
      const response = await route.fetch();
      await holdReceipt.promise;
      await route.fulfill({ response });
    }, { times: 1 });
    if (order === 'receipt-first') await page.route(`**${base}/history`, async route => {
      await holdHistory.promise;
      await route.continue();
    });
    const finishUpload = Promise.withResolvers();
    if (withAttachment) {
      const reachedUpload = Promise.withResolvers();
      run.addCleanup('首条附件上传', () => finishUpload.resolve());
      await page.route(/\/workspace\/files\/transfers\/op_[^/]+\/complete$/, async route => {
        reachedUpload.resolve();
        await finishUpload.promise;
        await route.continue();
      }, { times: 1 });
      await surface.locator('input.composer-file-input').setInputFiles({
        name: '首条附件.txt', mimeType: 'text/plain', buffer: Buffer.from('隔离测试附件'),
      });
      await reachedUpload.promise;
    }
    await composer.fill(message);
    await sample(surface.locator('.backyard-react-surface'), message);
    if (peerSurface) await sample(peerSurface.locator('.backyard-react-surface'), message);
    const waitForSubmission = () => page.waitForRequest(request => request.method() === 'POST'
      && new URL(request.url()).pathname === `${base}/messages`, { timeout: 15_000 });
    let reached = withAttachment ? undefined : waitForSubmission();
    await surface.getByTestId('composer-send').click();
    let waitingOperation;
    if (withAttachment) {
      await expect(queue).toHaveAttribute('aria-label', '队列 1');
      await expect(queue).toHaveAttribute('aria-expanded', 'true');
      const row = surface.getByRole('listitem').filter({ hasText: message });
      await expect(row).toBeVisible();
      await expect(row).toContainText('等待附件上传');
      waitingOperation = await row.getAttribute('data-operation-id');
      await ticks(12);
      expect(outgoingOperation).toBeUndefined();
      expect(pending.get(id).requests).toEqual([]);
      await checkContrast('.backyard-react-surface >> [data-status-panel="queue"]', 'contrast-waiting-first-attachment.log');
      reached = waitForSubmission();
      finishUpload.resolve();
    }
    const submitted = (await reached).postDataJSON();
    const operation = submitted.operation_id;
    expect(operation).toMatch(/^op_/);
    if (withAttachment) {
      expect(operation).toBe(waitingOperation);
      expect(submitted.message.attachments).toHaveLength(1);
      expect(submitted.message.attachments[0].directory_uri).toMatch(/^backyard:/);
    }
    await expect(composer).toHaveValue('');
    await expect(queue).toHaveCount(0);
    await ticks(12);
    await expect(bubble).toHaveCount(0);
    await page.screenshot({ path: artifact(`sending-${artifactSuffix}.png`) });
    const nextDraft = '等待时开始写的下一条';
    if (order === 'receipt-first') await composer.fill(nextDraft);
    // 正常发送仍在进行。跨过旧的 500 ms 阈值，再交付真实请求。
    await holdHealthySend();
    await phase('request-released');
    const responsePromise = page.waitForResponse(response => response.request().method() === 'POST'
      && new URL(response.url()).pathname === `${base}/messages`);
    holdRequest.resolve();
    if (order === 'message-first') {
      await expect(bubble).toHaveAttribute('data-chat-item-id', /^msg_/, { timeout: 15_000 });
      await expect(composer).toHaveValue('');
      await ticks(12);
      holdReceipt.resolve();
    }
    const receipt = (await (await responsePromise).json()).data;
    expect(receipt.operation_id).toBe(operation);
    expect(receipt.disposition).toBe('opened');
    await phase('receipt-delivered');
    if (order === 'receipt-first') {
      await ticks(12);
      await expect(bubble).toHaveCount(0);
      await expect(composer).toHaveValue(nextDraft);
      holdHistory.resolve();
    }
    await expect(bubble).toHaveAttribute('data-chat-item-id', receipt.message_id);
    await expect(queue).toHaveCount(0);
    await checkContrast('.backyard-react-surface >> .chat-user-bubble', `contrast-${artifactSuffix}.log`);
    await page.screenshot({ path: artifact(`confirmed-${artifactSuffix}.png`) });
    await ticks(12);
    const readFrames = target => target.evaluate(() => {
      globalThis.transcriptSample.done = true;
      return globalThis.transcriptSample.frames;
    });
    const frames = await readFrames(page);
    const firstFrame = frames.findIndex(frame => frame.count > 0);
    expect(firstFrame).toBeGreaterThanOrEqual(0);
    const painted = frames.slice(firstFrame);
    result.cases.push({ order, receipt, frames });
    expect(frames.filter(frame => frame.phase === 'sending' && frame.count > 0)).toEqual([]);
    const queueLabels = [...new Set(frames.flatMap(frame => frame.queueLabel === null ? [] : [frame.queueLabel]))];
    expect(queueLabels).toEqual(withAttachment ? ['队列 1'] : []);
    if (withAttachment) {
      // 数字相同，因此也逐帧核对条目状态，避免漏掉切换后的闪现。
      expect(frames.filter(frame => frame.queueLabel !== null
        && (frame.queueStates.length !== 1 || frame.queueStates[0] !== '等待附件上传'))).toEqual([]);
    }
    expect(painted.filter(frame => frame.count !== 1 || !frame.sameNode || !frame.visible || frame.composerShowsMessage)).toEqual([]);
    if (peerSurface) {
      await expect(peerSurface.locator(`.chat-user-bubble[data-chat-item-id="${receipt.message_id}"]`)).toBeVisible();
      const peerFrames = await readFrames(peer);
      result.cases.at(-1).peerFrames = peerFrames;
      expect(peerFrames.some(frame => frame.count === 1)).toBe(true);
      expect(peerFrames.filter(frame => frame.queueLabel !== null)).toEqual([]);
    }
    if (order === 'message-first') {
      const holdQueued = Promise.withResolvers();
      run.addCleanup('queued-while-running', () => { holdQueued.resolve(); });
      await page.route(`**${base}/messages`, async route => {
        await holdQueued.promise;
        await route.continue();
      }, { times: 1 });
      await composer.fill(queued);
      const queuedRequest = page.waitForRequest(request => request.method() === 'POST'
        && new URL(request.url()).pathname === `${base}/messages`);
      await composer.press('Enter');
      const queuedOperation = (await queuedRequest).postDataJSON().operation_id;
      await expect(queue).toBeVisible();
      await expect(surface.locator('.chat-user-bubble').filter({ hasText: queued })).toHaveCount(0);
      await expect(composer).toHaveValue('');
      await queue.click();
      const queuedRow = surface.locator(`[data-status-panel="queue"] [data-operation-id="${queuedOperation}"]`);
      await expect(queuedRow).toBeVisible();
      await expect(queuedRow).toHaveClass(/composer-submission-row/);
      await checkContrast('.backyard-react-surface >> [data-status-panel="queue"]', 'contrast-queue-vs-dark.log');
      holdQueued.resolve();
      await expect(queuedRow).not.toHaveClass(/composer-submission-row/);
      await expect(queuedRow).toBeVisible();
      const peerQueue = peerSurface.locator('[data-status-section="queue"]');
      await expect(peerQueue).toBeVisible();
      await expect(peerQueue).toHaveAttribute('aria-expanded', 'false');
      await queue.click();
      // 最近输入可以查看排队项；要编辑它，必须先从权威队列撤回。
      await composer.press('ArrowUp');
      await expect(composer).toHaveValue(queued);
      await expect(composer).toHaveAttribute('readonly', '');
      await composer.press('ArrowUp');
      await expect(composer).toHaveValue(message);
      await composer.press('ArrowDown');
      await expect(composer).toHaveValue(queued);
      await composer.press('ArrowDown');
      await expect(composer).toHaveValue('');
    }
    await testControl({ action: 'acknowledged', operation_id: model, phase: 'model.response_ready' });
    await testControl({ action: 'release', operation_id: model, phase: 'model.response_ready' });
    if (order === 'message-first') {
      await expect(surface.locator('.chat-user-bubble').filter({ hasText: queued })).toBeVisible({ timeout: 15_000 });
      await expect(surface.getByText('第二条已完成。', { exact: true })).toBeVisible({ timeout: 15_000 });
      await composer.press('ArrowUp');
      await expect(composer).toHaveValue(queued);
      await expect(composer).toBeEditable();
      await composer.evaluate(input => input.setSelectionRange(1, 1));
      await composer.press('ArrowUp');
      await expect(composer).toHaveValue(queued);
      await composer.press('Home');
      await composer.press('ArrowUp');
      await expect(composer).toHaveValue(message);
      await composer.press('ArrowDown');
      await expect(composer).toHaveValue(queued);
      await composer.press('ArrowDown');
      await expect(composer).toHaveValue('');
    } else {
      await expect(surface.getByText('首轮已完成。', { exact: true })).toBeVisible({ timeout: 15_000 });
    }
    if (withAttachment) continue;
    await composer.fill('我原来的草稿');
    await composer.press('Shift+F10');
    const recent = page.getByRole('menuitem', { name: '最近输入…' });
    await expect(recent).toBeEnabled();
    await checkContrast('.context-view .monaco-menu', `contrast-input-menu-${scheme}.log`);
    await recent.click({ delay: 120 });
    const picker = page.locator('.quick-input-widget');
    await picker.locator('input').fill('第一条消息');
    await expect(picker.getByRole('option').filter({ hasText: message })).toBeVisible();
    await checkContrast('.quick-input-widget', `contrast-input-picker-${scheme}.log`);
    await page.screenshot({ path: artifact(`input-picker-${scheme}.png`) });
    await picker.getByRole('option').filter({ hasText: message }).click();
    await expect(composer).toHaveValue(message);
    await composer.press('ArrowDown');
    if (order === 'message-first') {
      await expect(composer).toHaveValue(queued);
      await composer.press('ArrowDown');
    }
    await expect(composer).toHaveValue('我原来的草稿');
    await composer.click({ button: 'right' });
    await recent.click({ delay: 120 });
    await expect(picker).toBeVisible();
    await page.keyboard.press('Escape');
    await expect(composer).toHaveValue('我原来的草稿');
    result.cases.at(-1).composerInputHistory = true;
  }
  result.phase = 'send-failed';
  const session = await api('/api/v1/sessions', { title: '提交结果未知' }, headers);
  const failedBase = `/api/v1/sessions/${session.session_id}/threads/${session.thread_id}`;
  await command('_workbench.open', `backyard://${owner.gateway_id}/workspace/${owner.workspace_id}/resources/session/${session.session_id}/threads/${session.thread_id}`);
  const failedSurface = page.locator(`.backyard-thread[data-thread-id="${session.thread_id}"]`);
  const failedComposer = failedSurface.getByTestId('composer-input');
  await expect(failedComposer).toBeEnabled();
  await expect.poll(() => controls.get(session.thread_id)?.state === 'idle'
    && pending.get(session.thread_id)?.requests?.length === 0).toBe(true);
  await expect(failedSurface.locator('.chat-stream-shell')).toHaveAttribute('aria-busy', 'false');
  await page.route(`**${failedBase}/messages`, route => route.abort('failed'), { times: 1 });
  const failedMessage = '连接失败时仍保留这条输入';
  await failedComposer.fill(failedMessage);
  const failedRequest = page.waitForRequest(request => request.method() === 'POST'
    && new URL(request.url()).pathname === `${failedBase}/messages`);
  await failedSurface.getByTestId('composer-send').click();
  const failedOperation = (await failedRequest).postDataJSON().operation_id;
  await expect(failedComposer).toHaveValue('');
  const failedQueue = failedSurface.locator('[data-status-section="queue"]');
  await expect(failedQueue).toBeVisible();
  await failedQueue.click();
  await expect(failedSurface.locator(`[data-status-panel="queue"] .composer-submission-row[data-operation-id="${failedOperation}"]`)
    .filter({ hasText: failedMessage })).toBeVisible();
  await checkContrast('.backyard-react-surface >> [data-status-panel="queue"]', 'contrast-queue-vs.log');
  await expect(failedSurface.locator('.chat-user-bubble').filter({ hasText: failedMessage })).toHaveCount(0);
  result.failedSubmissionRetained = true;
  expect(result.pageErrors).toEqual([]);
  result.phase = 'complete';
} catch (error) {
  failure = error;
  if (page) {
    try { await page.screenshot({ path: artifact('failure.png') }); }
    catch (diagnosticError) { failure = new AggregateError([error, diagnosticError], '场景与失败截图均未完成'); }
  }
} finally {
  const settled = await Promise.allSettled([
    writeFile(artifact('frames.json'), JSON.stringify(result, null, 2)),
    run.close(),
  ]);
  const errors = settled.flatMap(item => item.status === 'rejected' ? [item.reason] : []);
  if (errors.length) failure = new AggregateError(failure ? [failure, ...errors] : errors, '录制产物或资源清理未完成');
}
if (failure) throw failure;
