import assert from 'node:assert/strict';
import { spawnSync } from 'node:child_process';
import { writeFile } from 'node:fs/promises';
import { join } from 'node:path';
import { chromium } from 'playwright';
import { expect } from 'playwright/test';

const { base, session, calling, audio, browser, answer, artifacts } = JSON.parse(process.env.BACKYARD_BROWSER_FIXTURE);
const result = { phase: 'open', requests: [], syntheticMicrophone: true, codingModel: 'model_stream' };
const instance = await chromium.launch({ executablePath: browser, args: [
  '--use-fake-device-for-media-stream', '--use-file-for-fake-audio-capture=' + audio + '%noloop',
] });
try {
  const page = await instance.newPage({ viewport: { width: 1440, height: 900 }, permissions: ['microphone'] });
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
  await page.addInitScript(() => {
    // 只观察产品实际采集和播放的轨道；不替换协商、录音或上游事件。
    window.tracks = [];
    const capture = navigator.mediaDevices.getUserMedia.bind(navigator.mediaDevices);
    navigator.mediaDevices.getUserMedia = async options => {
      const stream = await capture(options);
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
      window.playback = () => new Promise(resolve => {
        recorder.onstop = async () => resolve([...new Uint8Array(await new Blob(chunks).arrayBuffer())]);
        recorder.stop();
      });
      recorder.start();
    };
  });
  result.documentStatus = (await page.goto(base, { waitUntil: 'domcontentloaded' })).status();
  result.phase = 'session';
  await page.locator('button[data-session-id="' + session + '"]').dblclick({ timeout: 45000 });
  result.phase = 'editor';
  const thread = page.locator('section.backyard-thread[data-session-id="' + session + '"]');
  const turns = thread.locator('.chat-turn');
  const input = thread.getByTestId('composer-input');
  await expect(input).toBeEditable({ timeout: 15000 });
  const start = performance.now();
  result.phase = calling ? 'call' : 'dictation';
  await thread.getByTestId(calling ? 'composer-call' : 'composer-dictate').click();
  if (calling) await page.getByRole('button', { name: '开始通话', exact: true }).click();
  if (!calling) {
    const finish = thread.getByRole('button', { name: '完成听写' });
    await expect(finish).toBeVisible();
    await page.waitForTimeout(4300);
    await finish.click();
    await expect.poll(async () => /silver window/i.test(await input.inputValue()), { timeout: 40000 }).toBe(true);
    result.transcriptionMs = performance.now() - start;
    await expect(turns).toHaveCount(0);
    await input.fill('only send edited words');
    await thread.getByTestId('composer-send').click();
  }
  result.phase = 'turn';
  await expect(turns).toContainText(answer, { timeout: 75000 });
  await expect(turns).toHaveCount(1);
  result.replyMs = performance.now() - start;
  if (calling) {
    result.phase = 'playback';
    await expect(thread.getByLabel('助手字幕')).toContainText(new RegExp(answer, 'i'), { timeout: 20000 });
    // 通过本地离线识别核对播放轨道中的随机标记。只留布尔结论，不保存声音及转写内容。
    await page.waitForTimeout(2500);
    const data = Buffer.from(await page.evaluate(() => window.playback()));
    const model = '/usr/share/pocketsphinx/model/en-us';
    const check = spawnSync('ffmpeg', ['-nostdin', '-v', 'error', '-i', 'pipe:0', '-af',
      'aresample=16000,apad=pad_dur=1,asr=hmm=' + model + '/en-us:dict=' + model + '/cmudict-en-us.dict:lm='
      + model + '/en-us.lm.bin,ametadata=print:key=lavfi.asr.text:file=-', '-f', 'null', '-'],
      { input: data, encoding: 'utf8', timeout: 15000 });
    result.markerHeard = check.status === 0 && check.stdout.toLowerCase().includes(answer);
    const closed = page.waitForResponse(r => r.request().method() === 'DELETE' && r.url().includes('/voice/calls/'));
    await thread.getByRole('button', { name: '挂断' }).click();
    assert((await closed).ok());
    assert(result.markerHeard, '本地离线识别未确认播放标记');
  }
  await expect.poll(() => page.evaluate(() => window.tracks.map(track => track.readyState))).toEqual(['ended']);
  assert.equal(result.requests.length, 1);
  assert(result.requests[0].status === 200 && result.requests[0].id);
  result.phase = 'complete';
} catch (error) {
  result.error = error.name;
  result.line = Number(error.stack?.match(/live_voice\.mjs:(\d+):/)?.[1]);
  throw error;
} finally {
  await instance.close();
  await writeFile(join(artifacts, 'live-result.json'), JSON.stringify(result, null, 2));
}
