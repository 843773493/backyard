import assert from 'node:assert/strict';
import { execFile } from 'node:child_process';
import { writeFile } from 'node:fs/promises';
import { join } from 'node:path';
import { promisify } from 'node:util';
import { chromium } from 'playwright';
import { expect } from 'playwright/test';
import { captureRealtimeSocket, observeRealtime } from '../../../support/workbench/realtime.mjs';

const { base, artifacts, cdp, gateway_id, workspace_id, sessions, endpoint, draft } = JSON.parse(process.env.BACKYARD_BROWSER_FIXTURE);
const result = { gateway_id, workspace_id, sessions, phase: 'init', errors: [], requests: [], opens: [], reads: [], contrast: {},
  inputs: ['Chromium fake media device', 'local OpenAI transcription HTTP fixture', 'exact model_stream replay'] };
const browser = await chromium.launch({ executablePath: process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH,
  args: ['--use-fake-device-for-media-stream', '--remote-debugging-port=' + cdp] });
const command = (page, id, ...args) => page.evaluate(async ({ id, args }) => {
  await globalThis.workbench.commands.executeCommand(id, ...args);
}, { id, args });
const thread = (page, index = 0) => page.locator('section.backyard-thread[data-workspace-id="' + workspace_id
  + '"][data-session-id="' + sessions[index].session_id + '"][data-thread-id="' + sessions[index].thread_id + '"]');
const input = (page, index) => thread(page, index).getByTestId('composer-input');
const open = async name => {
  const context = await browser.newContext({ viewport: { width: 1440, height: 900 }, permissions: ['microphone'] });
  const page = await context.newPage();
  page.setDefaultTimeout(15000);
  page.on('pageerror', error => result.errors.push(error.message));
  page.on('request', request => {
    const path = new URL(request.url()).pathname;
    if (path.startsWith('/api/')) result.requests.push({ name, path, method: request.method(), phase: result.phase });
  });
  observeRealtime(page, { headers: request => {
    if (request.path.includes('/config/')) result.subscriptions = (result.subscriptions ?? 0) + 1;
  } });
  await page.addInitScript(captureRealtimeSocket);
  await page.addInitScript(() => {
    window.tracks = [];
    const media = navigator.mediaDevices;
    const capture = media.getUserMedia.bind(media);
    media.getUserMedia = async options => {
      const stream = await capture(options);
      window.tracks.push(...stream.getAudioTracks());
      return stream;
    };
  });
  await page.goto(base, { waitUntil: 'domcontentloaded' });
  await expect(page.locator('button[data-session-id="' + sessions[0].session_id + '"]')).toBeVisible({ timeout: 30000 });
  return page;
};
const tracks = page => page.evaluate(() => window.tracks.map(track => track.readyState));
const activate = async (page, index = 0) => {
  const button = page.locator('button[data-session-id="' + sessions[index].session_id + '"]');
  await expect(button).toBeVisible();
  const start = performance.now();
  await button.dblclick();
  const field = input(page, index);
  await expect(field).toBeVisible();
  await expect(field).toBeEditable();
  await field.focus();
  await expect(field).toBeFocused();
  result.opens.push({ index, ms: performance.now() - start, nodes: await thread(page, index).locator('*').count() });
};
const api = async (page, path, method = 'GET') => page.evaluate(async ({ path, method, gateway_id, workspace_id }) => {
  const credential = (await (await fetch('/api/gateway/auth/local-credential')).json()).data;
  const start = performance.now();
  const response = await fetch(path, { method, headers: { 'Content-Type': 'application/json', 'X-Local-Token': credential.token,
    'X-Backyard-Target-Gateway-Id': gateway_id, 'X-Backyard-Workspace-Id': workspace_id }, body: method === 'POST' ? '{}' : undefined });
  const raw = await response.text(), envelope = JSON.parse(raw);
  if (!response.ok || !envelope.request_id || envelope.request_id !== response.headers.get('x-request-id')) throw new Error(path + ' ' + response.status);
  return { data: envelope.data, proof: { path, id: envelope.request_id, bytes: new TextEncoder().encode(raw).length, ms: performance.now() - start } };
}, { path, method, gateway_id, workspace_id });
const history = async (page, index, count) => {
  const { session_id, thread_id } = sessions[index];
  const { data, proof } = await api(page, '/api/v1/sessions/' + session_id + '/threads/' + thread_id + '/history', 'POST');
  assert.equal(data.items.length, count);
  assert(!JSON.stringify(data.items).includes(draft));
  (result.history ??= []).push({ ...proof, count });
};
const sample = async page => {
  for (let i = 0; i <= 20; i++) {
    const { data, proof } = await api(page, '/api/v1/voice/calls/voices');
    assert(data.voices.length > 0);
    result.reads.push({ ...proof, voices: data.voices.length });
  }
  const warm = result.reads.slice(1).map(read => read.ms).sort((a, b) => a - b);
  result.summary = { first: result.reads[0].ms, p50: warm[9], p95: warm[18], max: warm[19] };
};
const settings = async page => {
  await command(page, 'backyard.settings.voice', { version: 2, gateway_id, workspace_id,
    source_key: 'workspace_root_mutable_override', name: '语音测试' });
  const pane = page.locator('.configuration-entities[data-definition-kind="voice"]');
  await expect(pane.locator('select').last()).toBeEnabled({ timeout: 15000 });
  return pane;
};
const themes = async page => {
  const composer = thread(page).locator('footer.composer');
  for (const [theme, scheme] of [['Light Modern', 'vs'], ['Dark Modern', 'vs-dark'], ['Dark High Contrast', 'hc-black']]) {
    result.phase = theme;
    const select = command(page, 'workbench.action.selectTheme');
    await page.locator('.quick-input-widget:visible input').first().fill(theme);
    await page.locator('.quick-input-list .monaco-list-row').filter({ hasText: theme }).first().click();
    await select;
    await expect(page.locator('.monaco-workbench').first()).toHaveClass(new RegExp('(?:^| )' + scheme + '(?: |$)'));
    for (const width of [1440, 680]) {
      await page.setViewportSize({ width, height: 900 });
      await page.mouse.move(4, 4);
      const buttons = composer.locator('.composer-voice-button');
      await expect(buttons).toHaveCount(2);
      await expect.poll(() => buttons.evaluateAll(items => items.every(button => {
        const box = button.getBoundingClientRect(), panel = button.closest('footer').getBoundingClientRect();
        return box.width > 0 && box.left >= panel.left && box.right <= panel.right &&
          button.contains(button.getRootNode().elementFromPoint(box.x + box.width / 2, box.y + box.height / 2));
      }))).toBe(true);
      await page.screenshot({ path: join(artifacts, scheme + '-' + width + '.png') });
    }
    const check = await promisify(execFile)('bun', ['run', 'check:theme-contrast', '--', page.url(), '--cdp',
      'http://127.0.0.1:' + cdp, '--selector', '.backyard-react-surface >> footer.composer'], { timeout: 25000 });
    result.contrast[theme] = check.stdout + check.stderr;
    await page.setViewportSize({ width: 1440, height: 900 });
  }
};
let first, second;
try {
  first = await open('A');
  result.phase = 'sample';
  await sample(first);
  result.phase = 'open';
  await activate(first);
  await themes(first);
  result.phase = 'open B';
  second = await open('B');
  await activate(second);
  const mic = page => thread(page).getByTestId('composer-dictate');
  const call = page => thread(page).getByTestId('composer-call');
  for (const page of [first, second]) {
    await expect(mic(page)).toBeEnabled();
    await expect(call(page)).toBeVisible();
    assert.deepEqual(await tracks(page), []);
  }
  result.phase = 'switch';
  await mic(first).click();
  await expect(first.getByRole('button', { name: '完成听写' })).toBeVisible();
  await activate(first, 1);
  await expect.poll(() => tracks(first)).toEqual(['ended']);
  await expect(input(first, 1)).toHaveValue('');
  await activate(first);
  result.phase = 'reconnect';
  const before = result.subscriptions;
  await second.evaluate(() => window.observedRealtimeSocket.close());
  await expect.poll(() => result.subscriptions, { timeout: 15000 }).toBeGreaterThan(before);
  result.phase = 'settings';
  const b = await settings(second);
  await b.locator('select').last().selectOption({ index: 1 });
  await b.getByRole('button', { name: '授权麦克风并列出设备' }).click();
  await b.locator('select').first().selectOption({ index: 1 });
  assert.deepEqual(await tracks(second), ['ended']);
  await activate(second);
  const a = await settings(first);
  for (const option of await a.locator('select').all()) await expect(option).toHaveValue('');
  const realtime = a.locator('section.configuration-entity-field').filter({ hasText: '实时通话' });
  await realtime.getByRole('button', { name: '关闭', exact: true }).click();
  const saved = first.waitForResponse(r => r.request().method() === 'PUT' && r.url().includes('/config/sources/'));
  await a.getByRole('button', { name: '保存来源', exact: true }).click();
  const response = await saved;
  assert(response.ok() && (await response.json()).data.edit.source_saved);
  result.save = response.headers()['x-request-id'];
  await expect(call(second)).toHaveCount(0, { timeout: 15000 });
  await activate(first);
  await expect(call(first)).toHaveCount(0);
  result.phase = 'dictate';
  await mic(first).click();
  const finish = first.getByRole('button', { name: '完成听写' });
  await expect(finish).toBeVisible();
  await first.waitForTimeout(700);
  const upload = first.waitForResponse(r => r.url().endsWith('/voice/transcriptions'));
  await finish.click();
  await expect(first.getByText('正在转写…', { exact: true })).toBeVisible();
  await history(second, 0, 0);
  assert((await fetch(endpoint + '/release', { method: 'POST' })).ok);
  const answer = await upload;
  result.upload = { status: answer.status(), request_id: answer.headers()['x-request-id'] };
  assert(answer.ok(), String(answer.status()));
  await expect.poll(async () => await input(first).inputValue() === draft).toBe(true);
  await expect(input(second)).toHaveValue('');
  await history(second, 0, 0);
  await history(second, 1, 0);
  await input(first).fill('只发送编辑后的内容');
  await thread(first).getByTestId('composer-send').click();
  result.phase = 'sent';
  for (const page of [first, second]) {
    await expect(thread(page).locator('.chat-turn')).toHaveCount(1, { timeout: 30000 });
    await expect(thread(page).locator('.chat-turn')).toContainText('编辑后的消息已收到。', { timeout: 30000 });
    // 正文早于本轮结算到达。等到完成标记和只读收尾请求均已到达，再计量空闲阶段。
    await expect(thread(page).locator('.chat-turn-activity .chat-thinking-toggle .codicon-check')).toBeVisible({ timeout: 30000 });
  }
  await history(second, 0, 1);
  assert.deepEqual(await tracks(first), ['ended', 'ended']);
  await second.context().close();
  await history(first, 0, 1);
  result.phase = 'idle';
  await first.waitForTimeout(4000);
  assert.deepEqual(result.requests.filter(r => r.phase === 'idle'), []);
  assert.equal(result.requests.filter(r => r.path.startsWith('/api/v1/voice/') && r.method === 'POST').length, 1);
  assert.deepEqual(result.errors, []);
  assert(result.opens.every(item => item.ms <= 2000));
  assert(result.summary.first <= 3000 && result.summary.p95 <= 500 && result.summary.max <= 1500);
  result.phase = 'complete';
} finally {
  await writeFile(join(artifacts, 'browser-result.json'), JSON.stringify(result, null, 2).replaceAll(draft, '[redacted]'));
  await browser.close();
}
