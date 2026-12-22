import { spawnSync } from 'node:child_process';
import { writeFile } from 'node:fs/promises';
import { join } from 'node:path';
import { chromium } from 'playwright';
import { expect } from 'playwright/test';
import { TestRunContext } from '../../../harness/js/run-context.mjs';
import { planChatCalls, testControl } from '../../../support/e2e_control/browser_client.mjs';
import { observeRealtime } from '../../../support/workbench/realtime.mjs';

const baseURL = process.env.BACKYARD_BROWSER_BASE_URL;
const cdpPort = process.env.BACKYARD_BROWSER_CDP_PORT;
const artifact = name => join(process.env.BACKYARD_BROWSER_ARTIFACT_ROOT, name);
const run = TestRunContext.fromTestFile('tests/integration/clients/web/test_composer_predictions.py');
const evidence = { phase: 'launch', warm: [], predictions: [], composer: [], interactions: [], errors: [] };
let page, failure;
try {
  const browser = await chromium.launch({ executablePath: process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH,
    args: ['--no-sandbox', '--disable-dev-shm-usage', `--remote-debugging-port=${cdpPort}`] });
  run.addCleanup('Chromium', () => browser.close());
  page = await browser.newPage({ viewport: { width: 1280, height: 860 } });
  page.on('pageerror', error => evidence.errors.push(String(error)));
  await page.goto(baseURL, { waitUntil: 'domcontentloaded' });
  await expect(page.locator('.native-session-navigation')).toBeVisible({ timeout: 30_000 });

  const command = (id, ...args) => page.evaluate(({ id, args }) => globalThis.workbench.commands.executeCommand(id, ...args), { id, args });
  const api = (path, body, headers = {}, target = page, method = body === undefined ? 'GET' : 'POST') => target.evaluate(async ({ path, body, headers, method }) => {
    const token = (await (await fetch('/api/gateway/auth/local-credential')).json()).data.token;
    const started = performance.now();
    const response = await fetch(path, {
      method,
      headers: { 'Content-Type': 'application/json', 'X-Local-Token': token, ...headers },
      body: body === undefined ? undefined : JSON.stringify(body),
    });
    const raw = await response.text();
    const envelope = JSON.parse(raw);
    if (!response.ok || envelope.code !== 0) throw new Error(JSON.stringify({ path, status: response.status, envelope }));
    return { data: envelope.data, elapsedMs: performance.now() - started, bytes: new TextEncoder().encode(raw).length,
      requestId: response.headers.get('X-Request-ID') };
  }, { path, body, headers, method });
  const { data: { active_workspace: owner } } = await api('/api/gateway/workspaces');
  const headers = { 'X-Backyard-Target-Gateway-Id': owner.gateway_id, 'X-Backyard-Workspace-Id': owner.workspace_id };
  const { data: session } = await api('/api/v1/sessions', { title: '预测验收' }, headers);
  const id = session.thread_id;
  const root = `/api/v1/sessions/${session.session_id}`;
  const resource = `backyard://${owner.gateway_id}/workspace/${owner.workspace_id}/resources/session/${session.session_id}/threads/${id}`;
  const bootstrap = `${root}/bootstrap?thread_id=${id}`;
  const surface = page.locator(`.backyard-thread[data-thread-id="${id}"]`);
  const input = surface.getByTestId('composer-input');
  const suggestion = surface.locator('.composer-prediction');
  const messagePosts = [];
  page.on('request', request => {
    if (request.method() === 'POST' && new URL(request.url()).pathname.endsWith(`/threads/${id}/messages`)) {
      messagePosts.push(request.postDataJSON());
    }
  });

  evidence.phase = 'cold-open';
  const opening = performance.now();
  const receivedBootstrap = page.waitForResponse(response => response.url().endsWith(bootstrap)).then(async response => {
    const body = await response.body();
    JSON.parse(body.toString());
    return { elapsedMs: performance.now() - opening, bytes: body.length, requestId: response.headers()['x-request-id'] };
  });
  await command('_workbench.open', resource);
  await expect(input).toBeEditable({ timeout: 20_000 });
  const editableMs = performance.now() - opening;
  evidence.cold = await receivedBootstrap;
  evidence.composer.push({ elapsedMs: editableMs, requestId: evidence.cold.requestId });

  const replies = ['已核对备份。', '已核对索引。', '已完成操作。', '已整理核对清单。', '已完成复查。'];
  const predictions = ['请给出恢复步骤。', '请给出索引大小。', '请给出最终核对清单。', '请标出待完成项。', '请列出复查发现。'];
  const calls = await planChatCalls(session.session_id, id, [
    { label: 'first', text: replies[0] }, { label: 'first-prediction', text: predictions[0] },
    { label: 'second', text: replies[1] }, { label: 'second-prediction', text: predictions[1] },
    { label: 'third', text: replies[2] }, { label: 'third-prediction', text: predictions[2] },
    { label: 'fourth', text: replies[3] }, { label: 'fourth-prediction', text: predictions[3] },
    { label: 'fifth', text: replies[4] }, { label: 'fifth-prediction', text: predictions[4] },
  ], 'browser-chat-tool-loop-stub', process.env.BACKYARD_BROWSER_MODEL_ENDPOINT);

  const sendAndObserve = async (text, operation, expected) => {
    const phase = 'model.response_ready';
    await testControl({ action: 'arm', operation_id: operation, phase });
    run.addCleanup(operation, () => testControl({ action: 'release', operation_id: operation, phase }));
    if (text !== undefined) await input.fill(text);
    await expect(surface.getByTestId('composer-send')).toBeEnabled();
    await input.press('Enter');
    await expect(input).toHaveValue('');
    await input.focus();
    await testControl({ action: 'acknowledged', operation_id: operation, phase });
    const response = page.waitForResponse(candidate => candidate.url().endsWith(`/threads/${id}/composer-predictions`),
      { timeout: 15_000 });
    const started = performance.now();
    await testControl({ action: 'release', operation_id: operation, phase });
    const returned = await response;
    const responseJson = await returned.json();
    evidence.predictions.push({ elapsedMs: performance.now() - started, requestId: returned.headers()['x-request-id'],
      status: returned.status(), result: responseJson });
    expect(responseJson.data).toEqual({ status: 'ready', suggestion: expected });
    await expect(suggestion).toContainText(expected);
    await expect(input).toHaveValue('');
  };

  const chooseTheme = async (name, scheme) => {
    const operation = command('workbench.action.selectTheme');
    await page.locator('.quick-input-widget input').fill(name);
    await page.locator('.quick-input-list .monaco-list-row').filter({ hasText: name }).first().click();
    await operation;
    await expect(page.locator('.monaco-workbench')).toHaveClass(new RegExp(`(?:^| )${scheme}(?: |$)`));
  };
  const checkContrast = async (name, selector = '.composer-prediction') => {
    await page.mouse.move(4, 4);
    const contrast = spawnSync('bun', ['run', 'check:theme-contrast', '--', page.url(), '--cdp',
      `http://127.0.0.1:${cdpPort}`, '--selector', `.backyard-react-surface >> ${selector}`], {
      encoding: 'utf8', timeout: 18_000, stdio: ['ignore', 'pipe', 'pipe'],
    });
    await writeFile(artifact(`contrast-${name}.log`), contrast.stdout + contrast.stderr);
    expect(contrast.status).toBe(0);
    await page.screenshot({ path: artifact(`${name}.png`) });
  };

  evidence.phase = 'predict-and-dismiss';
  await chooseTheme('Dark Modern', 'vs-dark');
  await sendAndObserve('请核对备份。', calls[0], predictions[0]);
  expect(messagePosts).toHaveLength(1);
  await checkContrast('prediction-dark');
  await input.dispatchEvent('keydown', { key: 'Tab', isComposing: true, bubbles: true });
  await expect(input).toHaveValue('');
  await expect(suggestion).toContainText(predictions[0]);
  expect(await input.evaluate(element => element.dispatchEvent(new KeyboardEvent('keydown', {
    key: 'Tab', shiftKey: true, bubbles: true, cancelable: true,
  })))).toBe(true);
  await expect(suggestion).toContainText(predictions[0]);
  await input.press('Escape');
  await expect(suggestion).toHaveCount(0);
  await expect(input).toHaveValue('');
  await input.press('ArrowUp');
  await expect(input).toHaveValue('请核对备份。');
  await input.press('Escape');
  await expect(input).toHaveValue('');
  await input.fill('/');
  await expect(page.getByRole('listbox', { name: /斜杠指令|Slash commands/ })).toBeVisible();
  await input.press('Escape');
  await expect(input).toHaveValue('/');
  await input.fill('@');
  await expect(page.getByRole('listbox', { name: /引用工作区文件|Reference workspace files/i })).toBeVisible();
  await input.press('Escape');
  await expect(input).toHaveValue('@');
  await input.fill('');
  expect(messagePosts).toHaveLength(1);
  evidence.interactions.push('ime', 'shift-tab', 'escape', 'history', 'slash', 'reference');

  evidence.phase = 'predict-accept-send';
  await page.setViewportSize({ width: 840, height: 860 });
  await chooseTheme('Light Modern', 'vs');
  await sendAndObserve('请核对索引。', calls[2], predictions[1]);
  const accept = suggestion.getByRole('button', { name: '使用建议' });
  expect(await accept.evaluate(button => {
    const range = button.ownerDocument.createRange();
    range.selectNodeContents(button);
    const [label] = range.getClientRects();
    const bounds = button.getBoundingClientRect();
    return range.getClientRects().length === 1 && label.left >= bounds.left && label.right <= bounds.right;
  })).toBe(true);
  await checkContrast('prediction-light');
  const history = async () => (await api(`${root}/threads/${id}/history`, {
    direction: 'tail', turns: 10, include: ['user', 'assistant'],
  }, headers)).data.items;
  const beforeAccept = await history();
  await input.press('Tab');
  await expect(suggestion).toHaveCount(0);
  await expect(input).toHaveValue(predictions[1]);
  expect(messagePosts).toHaveLength(2);
  expect(await history()).toEqual(beforeAccept);
  evidence.interactions.push('tab', 'accept-keeps-history');

  // 独立浏览器上下文读同一 Thread，原页面的草稿和旧收敛机会都不转发。
  const peer = await browser.newPage({ viewport: { width: 840, height: 860 } });
  const peerRealtime = observeRealtime(peer);
  run.addCleanup('peer observation', () => peerRealtime.dispose());
  const peerPosts = [];
  peer.on('request', request => {
    const path = new URL(request.url()).pathname;
    if (request.method() === 'POST' && [
      `/threads/${id}/messages`, `/threads/${id}/composer-predictions`,
    ].some(suffix => path.endsWith(suffix))) {
      peerPosts.push(request.url());
    }
  });
  await peer.goto(new URL('#prediction-peer', baseURL).href, { waitUntil: 'domcontentloaded' });
  const peerSession = peer.locator('.native-session-navigation').getByText('预测验收', { exact: true });
  await expect(peerSession).toBeVisible({ timeout: 30_000 });
  await peerSession.dblclick();
  await expect(peer.getByTestId('composer-input')).toHaveValue('');
  await expect(peer.getByText(replies[1], { exact: true })).toBeVisible();
  expect(peerPosts).toEqual([]);
  const watchesThread = request => new URL(request.url).pathname.includes(`/threads/${id}/transcript`);
  await expect.poll(() => [...peerRealtime.active.keys()].filter(watchesThread).length).toBe(1);
  await peer.context().setOffline(true);

  evidence.phase = 'restore-draft-and-send';
  await page.bringToFront();
  await page.reload({ waitUntil: 'domcontentloaded' });
  await expect(input).toBeEditable({ timeout: 30_000 });
  await expect(input).toHaveValue(predictions[1]);
  await expect(suggestion).toHaveCount(0);
  const send = surface.getByTestId('composer-send');
  await expect(send).toBeEnabled();
  await chooseTheme('Dark High Contrast', 'hc-black');
  const finalGate = { operation_id: calls[4], phase: 'model.response_ready' };
  await testControl({ action: 'arm', ...finalGate });
  run.addCleanup(calls[4], () => testControl({ action: 'release', ...finalGate }));
  await send.click();
  await expect.poll(() => messagePosts.length).toBe(3);
  await expect(input).toHaveValue('');
  await input.focus();
  await testControl({ action: 'acknowledged', ...finalGate });
  await testControl({ action: 'release', ...finalGate });
  await expect(surface.getByText(replies[2], { exact: true })).toBeVisible();
  expect(messagePosts).toHaveLength(3);
  expect(messagePosts.at(-1).message.content).toBe(predictions[1]);
  await expect(suggestion).toContainText(predictions[2]);
  await checkContrast('prediction-high-contrast');
  await command('editor.action.toggleTabFocusMode');
  expect(await input.evaluate(element => element.dispatchEvent(new KeyboardEvent('keydown', {
    key: 'Tab', bubbles: true, cancelable: true,
  })))).toBe(true);
  await expect(input).toHaveValue('');
  await command('editor.action.toggleTabFocusMode');
  await suggestion.getByRole('button').click();
  await expect(input).toHaveValue(predictions[2]);
  await expect(suggestion).toHaveCount(0);
  expect(messagePosts).toHaveLength(3);
  evidence.interactions.push('workbench-tab-focus-mode', 'accept-button', 'separate-send');

  evidence.phase = 'switch-composer-owners';
  await sendAndObserve(undefined, calls[6], predictions[3]);
  const { data: other } = await api('/api/v1/sessions', { title: '独立草稿' }, headers);
  const otherResource = `backyard://${owner.gateway_id}/workspace/${owner.workspace_id}/resources/session/${other.session_id}/threads/${other.thread_id}`;
  const otherSurface = page.locator(`.backyard-thread[data-thread-id="${other.thread_id}"]`);
  const otherInput = otherSurface.getByTestId('composer-input');
  for (let change = 0; change < 2; change++) {
    await command('_workbench.open', otherResource);
    await expect(otherInput).toBeEditable();
    await expect(otherSurface.locator('.composer-prediction')).toHaveCount(0);
    await expect(otherInput).toHaveValue(change === 0 ? '' : '仅在另一 Thread 保存的草稿');
    await otherInput.fill('仅在另一 Thread 保存的草稿');
    await command('_workbench.open', resource);
    await expect(input).toBeEditable();
    await expect(input).toHaveValue('');
    await expect(suggestion).toHaveCount(0);
  }
  expect(messagePosts).toHaveLength(4);
  evidence.interactions.push('repeated-thread-switch-preserves-owner-drafts-and-clears-prediction');

  evidence.phase = 'cross-context-reconnect-and-revoke';
  await sendAndObserve('请复查结果。', calls[8], predictions[4]);
  await peer.context().setOffline(false);
  await expect(peer.getByText(replies[4], { exact: true })).toBeVisible({ timeout: 20_000 });
  await expect.poll(() => [...peerRealtime.active.keys()].filter(watchesThread).length).toBe(1);
  expect(new Set(peerRealtime.active.values()).size).toBe(1);
  expect(peerPosts).toEqual([]);
  const changed = await api('/api/v1/agents/default/workspace-default-model-plan', {
    model_plan_id: 'prediction-test-secondary',
  }, headers, peer, 'PUT');
  expect(changed.data.find(agent => agent.agent_id === 'default').workspace_default_model_plan_id).toBe('prediction-test-secondary');
  await expect(suggestion).toHaveCount(0);
  await expect(input).toHaveValue('');
  expect(messagePosts).toHaveLength(5);
  const idle = [];
  const recordIdle = request => {
    if (new URL(request.url()).pathname.startsWith('/api/')) idle.push([request.method(), new URL(request.url()).pathname]);
  };
  evidence.phase = 'name-suggestion-and-confirm';
  await page.bringToFront();
  const title = '工作区核对清单';
  const namingModel = 'browser-naming-test-stub';
  const [cancelledTitleCall, editedTitleCall, titleCall] = await planChatCalls(session.session_id, id, [
    { label: 'abandoned-name-suggestion', text: '已关闭的建议' },
    { label: 'manually-edited-name-suggestion', text: '不应覆盖手动输入' },
    { label: 'name-suggestion', text: title },
  ], namingModel, process.env.BACKYARD_BROWSER_MODEL_ENDPOINT);
  const writes = [];
  const recordCatalogWrite = request => {
    if (request.method() === 'POST' && new URL(request.url()).pathname === '/api/v1/session-catalog/operations:enqueue') {
      writes.push(request.postDataJSON());
    }
  };
  page.on('request', recordCatalogWrite);
  const row = page.locator('.native-session-navigation').getByText('预测验收', { exact: true });
  const dialog = page.getByRole('dialog', { name: '重命名会话', exact: true });
  const titleInput = dialog.getByLabel('会话名称', { exact: true });
  const generate = dialog.getByRole('button', { name: '生成会话名称', exact: true });
  const openRename = async () => {
    await row.click({ button: 'right' });
    await page.getByRole('menuitem', { name: '重命名', exact: true }).click();
    await expect(titleInput).toHaveValue('预测验收');
    await expect(generate).toHaveCount(1);
  };
  const startSuggestion = async operation => {
    const gate = { operation_id: operation, phase: 'model.response_ready' };
    await testControl({ action: 'arm', ...gate });
    run.addCleanup(operation, () => testControl({ action: 'release', ...gate }));
    await generate.click();
    await testControl({ action: 'acknowledged', ...gate });
    return () => testControl({ action: 'release', ...gate });
  };
  await openRename();
  const releaseClosed = await startSuggestion(cancelledTitleCall);
  await dialog.getByRole('button', { name: '取消', exact: true }).click();
  await expect(dialog).toBeHidden();
  await releaseClosed();
  await openRename();
  const releaseEdited = await startSuggestion(editedTitleCall);
  await titleInput.fill('用户自己输入的名称');
  await releaseEdited();
  await expect(titleInput).toHaveValue('用户自己输入的名称');
  await expect(generate).toBeEnabled();
  expect(writes).toEqual([]);
  const nameResult = page.waitForResponse(response => response.url().endsWith(`${root}/name-suggestion`)
    && response.request().method() === 'POST');
  await generate.click();
  const generated = await nameResult;
  expect(generated.ok()).toBe(true);
  await expect(titleInput).toHaveValue(title);
  const confirmName = dialog.getByRole('button', { name: '保存', exact: true });
  await titleInput.fill('中'.repeat(15) + 'a'.repeat(11));
  await expect(titleInput).toHaveValue('中'.repeat(15) + 'a'.repeat(11));
  await expect(dialog.getByText(/40.*显示列/)).toBeVisible();
  await expect(confirmName).toBeDisabled();
  await checkContrast('name-width-error', '.session-name-error');
  await titleInput.fill('中'.repeat(15) + 'a'.repeat(10));
  await expect(confirmName).toBeEnabled();
  await titleInput.fill(title);
  expect(writes).toEqual([]);
  await expect(peerSession).toBeVisible();
  await confirmName.click();
  await expect(dialog).toBeHidden();
  await expect(peer.locator('.native-session-navigation').getByText(title, { exact: true })).toBeVisible();
  expect(writes).toHaveLength(1);
  expect(writes[0].intents[0].kind).toBe('rename_node');
  page.off('request', recordCatalogWrite);
  evidence.naming = { cancelledTitleCall, editedTitleCall, modelCallId: titleCall,
    requestId: generated.headers()['x-request-id'], catalogWrites: writes.length };

  evidence.phase = 'independent-naming-policies';
  evidence.naming.policies = [];
  for (const [agent, question, expectedTitle, automatic] of [
    ['coder', '请检查试验目录', '试验目录检查', true],
    ['default', '请列出部署结果', '请列出部署结果', false],
  ]) {
    const { data: target } = await api('/api/v1/sessions', { agent_id: agent }, headers);
    const targetRoot = `/api/v1/sessions/${target.session_id}`;
    const targetResource = `backyard://${owner.gateway_id}/workspace/${owner.workspace_id}/resources/session/${target.session_id}/threads/${target.thread_id}`;
    const expectedReply = '命名验收对话已经处理。';
    const foreground = { label: 'naming-chat', text: expectedReply };
    const planned = await planChatCalls(target.session_id, target.thread_id, automatic ? [
      { label: 'automatic-name', text: expectedTitle, model: namingModel }, foreground,
    ] : [foreground], 'browser-chat-tool-loop-stub', process.env.BACKYARD_BROWSER_MODEL_ENDPOINT);
    await page.bringToFront();
    await command('_workbench.open', targetResource);
    const targetSurface = page.locator(`.backyard-thread[data-thread-id="${target.thread_id}"]`);
    const targetInput = targetSurface.getByTestId('composer-input');
    await expect(targetInput).toBeEditable();
    await targetInput.fill(question);
    const targetSend = page.waitForResponse(response => response.url().endsWith(`/threads/${target.thread_id}/messages`)
      && response.request().method() === 'POST');
    await targetSurface.getByTestId('composer-send').click();
    expect((await targetSend).ok()).toBe(true);
    await expect(targetSurface.getByText(expectedReply, { exact: true })).toBeVisible({ timeout: 20_000 });
    const targetRow = peer.locator('.native-session-navigation').getByText(expectedTitle, { exact: true });
    await expect(targetRow).toBeVisible();
    await peer.mouse.move(4, 4);
    await targetRow.click({ button: 'right' });
    await peer.getByRole('menuitem', { name: '重命名', exact: true }).click();
    const peerDialog = peer.getByRole('dialog', { name: '重命名会话', exact: true });
    await expect(peerDialog.getByLabel('会话名称', { exact: true })).toHaveValue(expectedTitle);
    await expect(peerDialog.getByRole('button', { name: '生成会话名称', exact: true })).toHaveCount(automatic ? 0 : 1);
    await peerDialog.getByRole('button', { name: '取消', exact: true }).click();
    const policy = await api(`${targetRoot}/name-suggestion`, undefined, headers, peer);
    expect(policy.data.enabled).toBe(!automatic);
    evidence.naming.policies.push({ agent, sessionId: target.session_id, planned, question, expectedTitle,
      automatic, requestId: policy.requestId });
  }

  // 两端都已渲染同一目录提交，从这个业务边界开始观察闲置请求。
  evidence.phase = 'idle-business-requests';
  await peer.context().close();
  page.on('request', recordIdle);
  await new Promise(resolve => setTimeout(resolve, 5000));
  page.off('request', recordIdle);
  evidence.reconnectedOwner = { gatewayId: owner.gateway_id, workspaceId: owner.workspace_id,
    configRequestId: changed.requestId, idleSampleMs: 5000, idleBusinessRequests: idle };
  expect(idle).toEqual([]);

  evidence.phase = 'warm-bootstrap';
  for (let i = 0; i < 20; i++) {
    const { data, ...sample } = await api(bootstrap, undefined, headers);
    expect(data).toBeTruthy();
    evidence.warm.push(sample);
  }
  const ordered = evidence.warm.map(sample => sample.elapsedMs).sort((a, b) => a - b);
  evidence.warmP95Ms = ordered[Math.ceil(ordered.length * 0.95) - 1];
  evidence.warmMaxMs = ordered.at(-1);
  expect(evidence.warm.every(sample => sample.bytes <= 512 * 1024 && sample.requestId)).toBe(true);
  expect(evidence.warmP95Ms).toBeLessThanOrEqual(500);
  expect(evidence.warmMaxMs).toBeLessThanOrEqual(1500);
  expect(evidence.cold.elapsedMs).toBeLessThanOrEqual(3000);
  expect(evidence.composer[0].elapsedMs).toBeLessThanOrEqual(2000);

  evidence.phase = 'idle-compaction-observation';
  evidence.idleCompaction = [];
  for (const summaryFailed of [false, true]) {
    const quietTitle = summaryFailed ? '静默摘要失败验收' : '静默摘要验收';
    const { data: quiet } = await api('/api/v1/sessions', { title: quietTitle, agent_id: 'coder' }, headers);
    const quietPath = `/api/v1/sessions/${quiet.session_id}/threads/${quiet.thread_id}`;
    const quietResource = `backyard://${owner.gateway_id}/workspace/${owner.workspace_id}/resources/session/${quiet.session_id}/threads/${quiet.thread_id}`;
    const quietSurface = target => target.locator(`.backyard-thread[data-thread-id="${quiet.thread_id}"]`);
    const quietInput = quietSurface(page).getByTestId('composer-input');
    const quietStatus = target => quietSurface(target).locator('[data-status-section="idle-compaction"]');
    const [, resumeCall, summaryCall] = await planChatCalls(quiet.session_id, quiet.thread_id, [
      { label: 'quiet-history', text: '已记录静默前的约束。' },
      { label: 'quiet-resume', text: '已继续处理新要求。' },
      { label: 'quiet-summary', text: '较早的约束已经核对，保留原目标。', status: summaryFailed ? 400 : 200 },
    ], 'browser-chat-tool-loop-stub', process.env.BACKYARD_BROWSER_MODEL_ENDPOINT);
    const quietPeer = await browser.newPage({ viewport: { width: 840, height: 860 } });
    const observations = [];
    let historyJobId;
    const quietRealtime = observeRealtime(quietPeer, { data(request, frame) {
      if (new URL(request.url).pathname.endsWith(`${quietPath}/transcript/events`) && frame.event === 'transcript.settled') {
        historyJobId = frame.data.job_id;
      }
      if (new URL(request.url).pathname.endsWith(`${quietPath}/compaction/events`) && frame.event === 'compaction_status') {
        observations.push(frame.data.status);
      }
    } });
    run.addCleanup('quiet observation', () => quietRealtime.dispose());
    await quietPeer.goto(new URL('#idle-compaction-peer', baseURL).href, { waitUntil: 'domcontentloaded' });
    const quietRow = quietPeer.locator('.native-session-navigation').getByText(quietTitle, { exact: true });
    await expect(quietRow).toBeVisible({ timeout: 30_000 });
    await quietRow.dblclick();
    await expect.poll(() => observations).toContain('idle');
    await page.bringToFront();
    await command('_workbench.open', quietResource);
    await expect(quietInput).toBeEditable();
    const quietSend = quietSurface(page).getByTestId('composer-send');
    await quietInput.fill('fixture-history-constraint '.repeat(3500));
    const acceptedHistory = page.waitForResponse(response => response.url().endsWith(`${quietPath}/messages`)
      && response.request().method() === 'POST');
    await quietSend.click();
    expect((await acceptedHistory).ok()).toBe(true);
    await expect(quietSurface(page).getByText('已记录静默前的约束。', { exact: true })).toBeVisible({ timeout: 20_000 });
    // 正文已显示时调度可能仍在决定后继，静默从无后继的结算边界起算。
    await expect.poll(() => historyJobId).toMatch(/^job_/);
    await testControl({ action: 'advance_wait', seconds: 61 });
    await testControl({ action: 'advance_residency', seconds: 61 });
    const summaryGate = { operation_id: summaryCall, phase: 'model.response_ready' };
    await testControl({ action: 'arm', ...summaryGate });
    run.addCleanup('quiet summary response', () => testControl({ action: 'release', ...summaryGate }));
    await quietInput.fill('新要求：整理核对结果。');
    await quietSend.click();
    await testControl({ action: 'acknowledged', ...summaryGate });
    await expect(quietStatus(page)).toBeVisible();
    await expect(quietStatus(quietPeer)).toBeVisible();
    await expect(quietInput).toBeEditable();
    if (!summaryFailed) {
      await checkContrast('idle-compaction-preparing', '[data-status-section="idle-compaction"]');
      await quietPeer.context().close();
    }
    await testControl({ action: 'release', ...summaryGate });
    await expect(quietSurface(page).getByText('已继续处理新要求。', { exact: true })).toBeVisible({ timeout: 20_000 });
    await expect(quietStatus(page)).toHaveCount(0);
    if (summaryFailed) {
      const systemStatus = target => quietSurface(target).locator('[data-status-section="system"]');
      const failureNotice = target => quietSurface(target).locator('.thread-system-notice')
        .filter({ hasText: '上下文压缩失败' });
      await systemStatus(page).click();
      await expect(failureNotice(page)).toBeVisible();
      await checkContrast('idle-compaction-failed', '.thread-system-notice');
      await systemStatus(quietPeer).click();
      await expect(failureNotice(quietPeer)).toBeVisible();
      await failureNotice(quietPeer).getByRole('button', { name: '关闭提示' }).click();
      await expect(systemStatus(page)).toHaveCount(0);
      await expect(systemStatus(quietPeer)).toHaveCount(0);
      await quietPeer.context().close();
    }
    const { data: quietHistory } = await api(`${quietPath}/history`, {
      direction: 'tail', turns: 10, include: ['user', 'assistant'],
    }, headers);
    expect(JSON.stringify(quietHistory)).not.toContain('正在准备上下文摘要');
    expect(JSON.stringify(quietHistory)).not.toContain('上下文压缩失败');
    expect(observations).toContain('preparing_idle');
    if (summaryFailed) expect(observations).toContain('failed');
    evidence.idleCompaction.push({ historyJobId, summaryCall, resumeCall, observations, summaryFailed });
  }
  expect(evidence.errors).toEqual([]);
  evidence.phase = 'complete';
} catch (error) {
  failure = error;
  evidence.failure = String(error.stack ?? error);
  if (page) {
    try { await page.screenshot({ path: artifact('failure.png'), timeout: 3000 }); }
    catch (diagnosticError) { failure = new AggregateError([error, diagnosticError]); }
  }
} finally {
  const settled = await Promise.allSettled([
    writeFile(artifact('browser-result.json'), JSON.stringify(evidence, null, 2)), run.close(),
  ]);
  const errors = settled.flatMap(outcome => outcome.status === 'rejected' ? [outcome.reason] : []);
  if (errors.length) failure = new AggregateError(failure ? [failure, ...errors] : errors);
}
if (failure) throw failure;
