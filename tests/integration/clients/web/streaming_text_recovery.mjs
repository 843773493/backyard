import { expect } from 'playwright/test';
import { planChatCalls, testControl } from '../../../support/e2e_control/browser_client.mjs';

export async function checkStreamingTextRecovery({ a, b, result, session, threadId, headers, post, surface, api,
  transcript, transcriptSubscriptions, checkContrast, open, observers }) {
  const command = (page, id) => page.evaluate(id => globalThis.workbench.commands.executeCommand(id), id);
  const observations = result.observations = [];
  const observe = async (phase, aCount, bCount) => {
    result.phase = phase;
    const url = process.env.BACKYARD_BROWSER_BACKEND_URL + '/api/internal/test-stream-observers?'
      + new URLSearchParams({ session_id: session.session_id, thread_id: threadId });
    let backend;
    await expect.poll(async () => {
      const response = await fetch(url, { headers: { 'X-Backyard-Workspace-Id': headers['X-Backyard-Workspace-Id'],
        'X-Local-Token': 'local-dev-token' } });
      expect(response.ok).toBe(true);
      backend = await response.json();
      return [backend.listeners, ...observers.map(read => read())];
    }, { timeout: 15_000 }).toEqual([aCount + bCount, { sockets: 1, subscriptions: aCount }, { sockets: 1, subscriptions: bCount }]);
    observations.push({ phase, backend, clients: observers.map(read => read()) });
    return backend;
  };
  const before = await observe('dual', 1, 1);
  expect(before.samples).toBeGreaterThan(0);
  await command(a, 'workbench.action.splitEditorRight');
  await expect(surface(a)).toHaveCount(2);
  for (const pane of [surface(a).first(), surface(a).last()]) await expect(pane.getByTestId('composer-input')).toBeEditable();
  expect((await observe('split', 1, 1)).samples).toBe(before.samples);
  await command(a, 'workbench.action.closeActiveEditor');
  await expect(surface(a)).toHaveCount(1);
  expect((await observe('unsplit', 1, 1)).samples).toBe(before.samples);
  const answer = '权威历史已确认。';
  const [model] = await planChatCalls(session.session_id, threadId, [{ label: 'recovery', text: answer }],
    'browser-chat-tool-loop-stub', process.env.BACKYARD_BROWSER_MODEL_ENDPOINT);
  const gate = { operation_id: model, phase: 'model.response_ready' };
  await testControl({ action: 'arm', ...gate });
  const samples = result.recovery = [];
  try {
    const accepted = await post('检查换代恢复');
    await testControl({ action: 'acknowledged', ...gate });
    await expect.poll(() => transcript.a.find(frame => frame.event === 'stream.opened')).toBeTruthy();
    const stream = transcript.a.find(frame => frame.event === 'stream.opened').data;
    await command(b, 'workbench.action.closeActiveEditor');
    await expect(surface(b)).toHaveCount(0);
    await observe('one-view', 1, 0);
    await open(b);
    await observe('reopened', 1, 1);
    const replace = async (label, count) => {
      result.phase = label;
      const query = new URLSearchParams({ session_id: session.session_id, thread_id: threadId, turn_id: stream.turn_id, label, count });
      const response = await fetch(process.env.BACKYARD_BROWSER_BACKEND_URL + '/api/internal/test-stream-recovery?' + query,
        { method: 'POST', headers: { 'X-Backyard-Workspace-Id': headers['X-Backyard-Workspace-Id'], 'X-Local-Token': 'local-dev-token' } });
      expect(response.ok, response.statusText).toBe(true);
      const data = await response.json();
      await Promise.all([a, b].map(page => page.evaluate(() => new Promise(resolve => {
        const socket = window.observedRealtimeSocket;
        socket.addEventListener('close', () => {
          setTimeout(() => {
            window.dispatchEvent(new Event('online'));
            resolve();
          }, 0);
        }, { once: true });
        socket.close();
      }))));
      return data;
    };
    expect(stream.job_id).toBe(accepted.job_id);
    const pages = [a, b];
    let prior;
    for (const [label, count] of [['原尾文', 3], ['水位回退', 2], ['同序替换', 2], ['超过旧值', 3]]) {
      const started = performance.now();
      const latest = await replace(label, count);
      await Promise.all(pages.map(page => expect(surface(page).locator('.chat-transcript'))
        .toContainText(label, { timeout: 15_000 })));
      await observe(label, 1, 1);
      samples.push({ label, ...latest, milliseconds: performance.now() - started,
        paths: [transcriptSubscriptions.a.at(-1), transcriptSubscriptions.b.at(-1)] });
      if (prior) {
        for (const path of samples.at(-1).paths) expect(new URL(path, a.url()).searchParams.get('after_seq')).toBe(String(prior.event_seq));
        for (const page of pages) await expect(surface(page).locator('.chat-transcript')).not.toContainText(prior.label);
      }
      prior = samples.at(-1);
    }
    const url = '/api/v1/sessions/' + session.session_id + '/turns/' + stream.turn_id + '/message-stream/snapshot?'
      + new URLSearchParams({ thread_id: threadId, turn_stream_id: stream.turn_stream_id, transcript: 'true' });
    for (let index = 0; index <= 20; index++) {
      const { data, milliseconds, requestId } = await api(url, { headers });
      expect(data.snapshot_seq).toBe(prior.event_seq);
      expect(data.blocks.some(block => block.text?.includes(prior.label))).toBe(true);
      const read = { milliseconds, requestId, bytes: Buffer.byteLength(JSON.stringify(data)) };
      if (index) result.warm.push(read);
      else result.firstRead = read;
    }
    const hold = Promise.withResolvers(), received = Promise.withResolvers();
    await b.route('**/message-stream/snapshot?*', async route => {
      const response = await route.fetch();
      received.resolve(response.status());
      await hold.promise;
      await route.fulfill({ response });
    }, { times: 1 });
    try {
      await replace('引用旧正文', 2);
      expect(await received.promise).toBe(200);
      await expect(surface(a).locator('.chat-transcript')).toContainText('引用旧正文', { timeout: 20_000 });
      await replace('引用新正文', 2);
      await Promise.all(pages.map(page => expect(surface(page).locator('.chat-transcript'))
        .toContainText('引用新正文', { timeout: 35_000 })));
    } finally { hold.resolve(); }
    await expect(surface(b).locator('.chat-transcript')).not.toContainText('引用旧正文');
    await replace('恢复原写入方', 0);
  } finally {
    await testControl({ action: 'release', ...gate });
  }
  for (const page of [a, b]) {
    await expect(surface(page).getByText(answer, { exact: true })).toBeVisible({ timeout: 40_000 });
    await expect(surface(page).locator('.chat-transcript')).not.toContainText('引用新正文');
  }
  await checkContrast(surface(a).locator('.chat-transcript'), '.backyard-react-surface >> .chat-transcript');
  for (const page of [a, b]) {
    await command(page, 'workbench.action.closeActiveEditor');
    await expect(surface(page)).toHaveCount(0);
  }
  expect((await observe('released', 0, 0)).retained).toBe(false);
}
