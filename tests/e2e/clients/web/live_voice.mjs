import assert from 'node:assert/strict';
import { readFile, writeFile } from 'node:fs/promises';
import { join } from 'node:path';
import { chromium } from 'playwright';
import { expect } from 'playwright/test';
import { checkPlayback } from './voice_playback.mjs';
import { selectThread } from '../../../integration/clients/web/persistent_tasks/workbench.mjs';

const { mode, base, owner, calling, audio, browser, answer, artifacts, history, desktop } = JSON.parse(process.env.BACKYARD_BROWSER_FIXTURE);
const session = owner.sessionId;
const result = { mode, phase: 'open', requests: [], syntheticMicrophone: true, codingModel: desktop && mode !== 'replay' ? 'provider' : 'model_stream' };
const instance = await chromium.launch({ executablePath: browser, args: [
  '--use-fake-device-for-media-stream',
  ...(mode === 'live' || calling && mode === 'record' ? ['--use-file-for-fake-audio-capture=' + audio + '%noloop'] : []),
] });
let page;
try {
  page = await instance.newPage({ viewport: { width: 1440, height: 900 }, permissions: ['microphone'] });
  page.on('pageerror', error => { result.pageError = error.name; });
  page.on('response', response => {
    const path = new URL(response.url()).pathname;
    if (response.status() >= 400) (result.errors ??= []).push({
      status: response.status(), id: response.headers()['x-request-id'], resource: response.request().resourceType(),
    });
    if (response.request().method() === 'POST' && path.startsWith('/api/v1/voice/')) {
      result.requests.push({ path, status: response.status(), id: response.headers()['x-request-id'] });
    }
  });
  if (!calling && mode !== 'live') {
    // 合成 WAV 的字节固定，避免 MediaRecorder 时间戳及录制结束时机影响内容摘要。
    await page.addInitScript(data => {
      window.MediaRecorder = class {
        static isTypeSupported(type) { return type === 'audio/wav'; }
        start() { this.state = 'recording'; }
        stop() {
          this.state = 'inactive';
          this.ondataavailable({ data: new Blob([Uint8Array.from(atob(data), c => c.charCodeAt(0))]) });
          this.onstop();
        }
      };
    }, (await readFile(audio)).toString('base64'));
  }
  if (calling && mode === 'replay') {
    await page.addInitScript(() => {
      window.RTCPeerConnection = class {
        addTrack(track) { assertTrack(track); }
        createDataChannel() { return {}; }
        async createOffer() { return { type: 'offer', sdp: 'test-offer' }; }
        async setLocalDescription(offer) { this.localDescription = offer; }
        async setRemoteDescription(answer) {
          if (answer.sdp !== 'test-answer') throw new Error('离线协商不符');
          this.connectionState = 'connected';
          this.onconnectionstatechange();
        }
        close() { this.connectionState = 'closed'; }
      };
      function assertTrack(track) {
        if (track.kind !== 'audio' || track.readyState !== 'live') throw new Error('麦克风轨道未启用');
      }
    });
  }
  await page.exposeFunction('captureVoiceState', state => { result.microphone = state; });
  await page.addInitScript(() => {
    // 记录产品实际持有的轨道，核实挂断释放。
    window.tracks = [];
    const capture = navigator.mediaDevices.getUserMedia.bind(navigator.mediaDevices);
    navigator.mediaDevices.getUserMedia = async options => {
      const stream = await capture(options).catch(error => {
        void window.captureVoiceState(error.name);
        throw error;
      });
      void window.captureVoiceState('active');
      window.tracks.push(...stream.getTracks());
      return stream;
    };
    const play = HTMLMediaElement.prototype.play;
    HTMLMediaElement.prototype.play = async function () {
      await play.call(this);
      if (!(this.srcObject instanceof MediaStream) || window.playback) return;
      const recorder = new MediaRecorder(this.srcObject);
      const chunks = [];
      recorder.ondataavailable = event => chunks.push(event.data);
      window.playback = () => new Promise((resolve, reject) => {
        // 长通话避免把每个音频字节分别序列化为 Playwright 对象。
        recorder.onstop = () => {
          const reader = new FileReader();
          reader.onerror = () => reject(reader.error);
          reader.onload = () => resolve(reader.result.split(',')[1]);
          reader.readAsDataURL(new Blob(chunks));
        };
        recorder.stop();
      });
      recorder.start(1000);
    };
  });
  result.documentStatus = (await page.goto(base, { waitUntil: 'domcontentloaded' })).status();
  result.phase = 'session';
  await expect(page.locator('button[data-session-id="' + session + '"]')).toBeVisible({ timeout: 45000 });
  result.phase = 'editor';
  // 全新浏览器的欢迎页稍后激活会取消会话打开意图。
  await expect(page.locator('.gettingStartedContainer:visible')).toBeVisible({ timeout: 30000 });
  const thread = await selectThread(page, owner, 0);
  const turns = thread.locator('.chat-turn');
  const input = thread.getByTestId('composer-input');
  await expect(input).toBeEditable({ timeout: 15000 });
  await input.focus();
  await expect(input).toBeFocused();
  const start = performance.now();
  result.phase = calling ? 'call' : 'dictation';
  await thread.getByTestId(calling ? 'composer-call' : 'composer-dictate').click();
  result.voiceAlert = await thread.locator('.composer-voice-status [role=alert]').isVisible();
  if (calling) {
    const confirm = page.getByRole('button', { name: '开始通话', exact: true });
    await confirm.click();
    await expect(confirm).toHaveCount(0);
    await expect(thread.getByRole('button', { name: '挂断' })).toBeVisible();
  }
  if (!calling) {
    const finish = thread.getByRole('button', { name: '完成听写' });
    await expect(finish).toBeVisible();
    await page.waitForTimeout(4300);
    await finish.click();
    await expect.poll(async () => /silver window/i.test(await input.inputValue()), { timeout: 40000 }).toBe(true);
    result.transcriptionMs = performance.now() - start;
    await expect(turns).toHaveCount(0);
    await input.fill('only send edited words');
    await expect(input).toHaveValue('only send edited words');
    const send = thread.getByTestId('composer-send');
    await expect(send).toBeEnabled();
    await send.click();
  }
  try {
    result.phase = 'turn';
    const reply = desktop ? turns.locator('.chat-final-responses .chat-markdown').last() : turns;
    const marker = desktop ? new RegExp(`\\b${answer}\\b`, 'i') : new RegExp(answer, 'i');
    await expect(reply).toContainText(desktop ? marker : answer, { timeout: desktop ? 155000 : 75000 });
    await expect(turns).toHaveCount(1);
    result.replyMs = performance.now() - start;
    if (calling) {
      if (mode !== 'replay') {
        result.phase = 'playback';
        await expect(thread.getByLabel('助手字幕')).toContainText(marker, { timeout: 20000 });
        // 通过本地离线识别核对播放轨道中的随机标记。只留布尔结论，不保存声音及转写内容。
        await page.waitForTimeout(2500);
        const data = Buffer.from(await page.evaluate(() => window.playback()), 'base64');
        result.playbackBytes = data.length;
        result.markerHeard = await checkPlayback(data, artifacts, desktop, answer);
      } else {
        await expect.poll(async () => JSON.parse(await readFile(join(artifacts, 'voice-receipt.json'))).confirmed,
          { timeout: 15000 }).toBe(true);
      }
    }
  } finally {
    if (calling) {
      const closed = page.waitForResponse(r => r.request().method() === 'DELETE' && r.url().includes('/voice/calls/'));
      await thread.getByRole('button', { name: '挂断' }).click();
      assert((await closed).ok());
      result.hungUp = true;
    }
    await expect.poll(() => page.evaluate(() => window.tracks.map(track => track.readyState))).toEqual(['ended']);
    result.tracks = await page.evaluate(() => window.tracks.map(track => track.readyState));
  }
  if (calling && mode !== 'replay') assert(result.markerHeard, '本地离线识别未确认播放标记');
  assert.equal(result.requests.length, 1);
  assert(result.requests[0].status === 200 && result.requests[0].id);
  if (history) {
    result.phase = 'history';
    const turnId = await turns.getAttribute('data-turn-id');
    assert(turnId && history.cacheBytes > 0);
    const samples = [];
    result.history = { ...history, session, turnId, samples, domNodes: await thread.locator('*').count() };
    const token = await page.evaluateHandle(async () => {
      const credential = await fetch('/api/gateway/auth/local-credential');
      if (!credential.ok) throw new Error('无法读取本机凭据');
      return (await credential.json()).data.token;
    });
    // 回放委派产生的同一实际 Turn，首读单列，暖读不筛样本。计时到完整 JSON 解析。
    for (let i = 0; i <= 20; i++) {
      const sample = await page.evaluate(async ({ session, history, turnId, answer, token }) => {
        const start = performance.now();
        const response = await fetch(`/api/v1/sessions/${session}/threads/${history.threadId}/history`, {
          method: 'POST', headers: { 'Content-Type': 'application/json', 'X-Local-Token': token,
            'X-Backyard-Target-Gateway-Id': history.gatewayId, 'X-Backyard-Workspace-Id': history.workspaceId },
          body: JSON.stringify({ turn_ids: [turnId], include: ['tool_call', 'tool_result'] }),
        });
        const bytes = await response.arrayBuffer();
        const body = JSON.parse(new TextDecoder().decode(bytes));
        const ms = performance.now() - start;
        const requestId = response.headers.get('x-request-id');
        const turn = body.data?.items?.[0];
        const tools = turn?.response_items?.filter(item => item.kind === 'tool_result') ?? [];
        return { ms, bytes: bytes.byteLength, requestId, status: response.status,
          verified: !!requestId && body.request_id === requestId && body.data?.thread_id === history.threadId
            && body.data.items.length === 1 && turn.session_id === session && turn.turn_id === turnId
            && tools.length === 1 && tools[0].source.model_call_id === history.modelCallId
            && JSON.stringify(tools[0]).includes(answer) };
      }, { session, history, turnId, answer, token });
      samples.push(sample);
      assert(sample.status === 200 && sample.verified && sample.bytes <= 512 * 1024);
    }
    const warm = samples.slice(1).map(s => s.ms).sort((a, b) => a - b);
    Object.assign(result.history, { first: samples[0].ms, p50: warm[9], p95: warm[18], max: warm[19] });
    assert.equal(new Set(samples.map(s => s.requestId)).size, 21);
    assert(result.history.first <= 3000 && result.history.p95 <= 200 && result.history.max <= 1500);
  }
  result.phase = 'complete';
} catch (error) {
  result.error = error.name;
  if (page && !page.isClosed()) {
    if (['history', 'editor'].includes(result.phase)) await page.screenshot({ path: join(artifacts, result.phase + '-failure.png') });
    const thread = page.locator('section.backyard-thread[data-session-id="' + session + '"]');
    result.voiceAlert = await thread.locator('.composer-voice-status [role=alert]').isVisible();
    result.voiceButtons = await thread.locator('.composer-voice-status button').count();
    result.hasSend = await thread.getByTestId('composer-send').count();
    result.hasDialog = await page.getByRole('dialog').count();
    result.tracks = await page.evaluate(() => window.tracks?.map(track => track.readyState));
  }
  result.line = Number(error.stack?.match(/live_voice\.mjs:(\d+):/)?.[1]);
  throw error;
} finally {
  await instance.close();
  await writeFile(join(artifacts, 'live-result.json'), JSON.stringify(result, null, 2));
}
