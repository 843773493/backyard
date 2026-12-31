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
  // 监听已登记时第二端的初始读取仍可能未返回。以两端实收首帧为分屏前的采样边界。
  for (const frames of [transcript.a, transcript.b]) {
    await expect.poll(() => frames.some(frame => frame.event === 'transcript.history_version')).toBe(true);
  }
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
    const write = async (label, count, append = false, width = 0) => {
      result.phase = label;
      const query = new URLSearchParams({ session_id: session.session_id, thread_id: threadId, turn_id: stream.turn_id,
        label, count, append, width });
      const response = await fetch(process.env.BACKYARD_BROWSER_BACKEND_URL + '/api/internal/test-stream-recovery?' + query,
        { method: 'POST', headers: { 'X-Backyard-Workspace-Id': headers['X-Backyard-Workspace-Id'], 'X-Local-Token': 'local-dev-token' } });
      expect(response.ok, response.statusText).toBe(true);
      const data = await response.json();
      if (append) return data;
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
      const latest = await write(label, count);
      await Promise.all(pages.map(page => expect(surface(page).locator('.chat-transcript'))
        .toContainText(label, { timeout: 15_000 })));
      await observe(label, 1, 1);
      samples.push({ label, ...latest, milliseconds: performance.now() - started,
        paths: [transcriptSubscriptions.a.at(-1), transcriptSubscriptions.b.at(-1)] });
      if (prior) {
        expect(latest.stream_epoch).not.toBe(prior.stream_epoch);
        for (const path of samples.at(-1).paths) {
          const query = new URL(path, a.url()).searchParams;
          expect(query.get('after_seq')).toBe(String(prior.event_seq));
          expect(query.get('stream_epoch')).toBe(prior.stream_epoch);
        }
        for (const page of pages) await expect(surface(page).locator('.chat-transcript')).not.toContainText(prior.label);
      }
      prior = samples.at(-1);
    }
    const url = '/api/v1/sessions/' + session.session_id + '/turns/' + stream.turn_id + '/message-stream/snapshot?'
      + new URLSearchParams({ thread_id: threadId, turn_stream_id: stream.turn_stream_id, transcript: 'true' });
    for (let index = 0; index <= 20; index++) {
      const { data, milliseconds, requestId } = await api(url, { headers });
      expect(data.stream_epoch).toBe(prior.stream_epoch);
      expect(data.snapshot_seq).toBe(prior.event_seq);
      expect(data.blocks.some(block => block.text?.includes(prior.label))).toBe(true);
      const read = { milliseconds, requestId, bytes: Buffer.byteLength(JSON.stringify(data)) };
      if (index) result.warm.push(read);
      else result.firstRead = read;
    }
    const startFrame = transcript.b.length;
    const startA = transcriptSubscriptions.a.length;
    await b.context().setOffline(true);
    let resumed;
    try {
      await b.evaluate(() => new Promise(resolve => {
        const socket = window.observedRealtimeSocket;
        if (socket.readyState === WebSocket.CLOSED) return resolve();
        socket.addEventListener('close', () => resolve(), { once: true });
        socket.close();
      }));
      resumed = await write('同代增量', 1, true);
      expect(resumed.stream_epoch).toBe(prior.stream_epoch);
      await expect(surface(a).locator('.chat-transcript')).toContainText('同代增量');
    } finally {
      await b.context().setOffline(false);
    }
    await expect(surface(b).locator('.chat-transcript')).toContainText('同代增量', { timeout: 15_000 });
    await observe('same-generation', 1, 1);
    const cursor = new URL(transcriptSubscriptions.b.at(-1), b.url()).searchParams;
    expect(cursor.get('stream_epoch')).toBe(prior.stream_epoch);
    expect(cursor.get('after_seq')).toBe(String(prior.event_seq));
    expect(transcriptSubscriptions.a.length).toBe(startA);
    result.shortReplay = transcript.b.slice(startFrame).map(frame => frame.event);
    expect(result.shortReplay).toContain('block.delta');
    expect(result.shortReplay).not.toContain('stream.snapshot');
    expect(result.shortReplay).not.toContain('transcript.snapshot_reference');
    // 保持 Backend 和两端页面存活，只替换入口进程，由客户端自行恢复连接。
    const gateway = operation => testControl({ action: 'process', name: 'chat_gateway', operation });
    result.gatewayRestarts = [];
    for (const [label, count, width] of [['刚好三十二', 32, 0], ['超过三十二', 33, 0], ['超过字节限额', 2, 35_000]]) {
      result.phase = label;
      const start = [transcript.a.length, transcript.b.length];
      const counts = [transcriptSubscriptions.a.length, transcriptSubscriptions.b.length];
      const stopped = await gateway('stop');
      const next = await write(label, count, true, width);
      expect(next.stream_epoch).toBe(resumed.stream_epoch);
      expect(next.event_seq).toBe(resumed.event_seq + count);
      const started = await gateway('start');
      expect(started.pid).not.toBe(stopped.pid);
      expect(started.port).toBe(stopped.port);
      const evidence = { label, count, width, stopped, started, from: resumed, to: next, clients: [] };
      result.gatewayRestarts.push(evidence);
      for (const [index, name] of ['a', 'b'].entries()) {
        const page = pages[index];
        const view = surface(page).locator('.chat-transcript');
        await expect(view).toContainText(label, { timeout: 40_000 });
        expect((await view.innerText()).split(label)).toHaveLength(2);
        const subscriptions = transcriptSubscriptions[name];
        expect(subscriptions.length).toBeGreaterThan(counts[index]);
        const cursor = new URL(subscriptions.at(-1), page.url()).searchParams;
        expect(cursor.get('stream_epoch')).toBe(resumed.stream_epoch);
        expect(cursor.get('after_seq')).toBe(String(resumed.event_seq));
        const frames = transcript[name].slice(start[index]).map(frame => frame.event)
          .filter(event => ['block.delta', 'stream.snapshot', 'transcript.snapshot_reference'].includes(event));
        evidence.clients.push({ name, frames, path: subscriptions.at(-1) });
        if (count === 32) expect(frames).toEqual(Array(count).fill('block.delta'));
        else expect(frames).toEqual(['stream.snapshot']);
      }
      await observe(label + '重连', 1, 1);
      resumed = next;
    }
    const hold = Promise.withResolvers(), received = Promise.withResolvers();
    await b.route('**/message-stream/snapshot?*', async route => {
      const response = await route.fetch();
      received.resolve(response.status());
      await hold.promise;
      await route.fulfill({ response });
    }, { times: 1 });
    try {
      await write('引用旧正文', 2);
      expect(await received.promise).toBe(200);
      await expect(surface(a).locator('.chat-transcript')).toContainText('引用旧正文', { timeout: 20_000 });
      await write('引用新正文', 2);
      await Promise.all(pages.map(page => expect(surface(page).locator('.chat-transcript'))
        .toContainText('引用新正文', { timeout: 35_000 })));
    } finally { hold.resolve(); }
    await expect(surface(b).locator('.chat-transcript')).not.toContainText('引用旧正文');
    await write('折叠观察', 4);
    await observe('active-reasoning', 1, 1);
    const toggle = page => surface(page).locator('.chat-turn-activity > .chat-process-header > .chat-thinking-toggle').last();
    const body = page => surface(page).locator('.chat-turn-activity > .chat-thinking-body').last();
    const expand = async page => {
      await expect(toggle(page)).toBeVisible({ timeout: 20_000 });
      if (await toggle(page).getAttribute('aria-expanded') === 'false') await toggle(page).click();
      const group = body(page).locator('.chat-activity-group > button').first();
      if (await group.getAttribute('aria-expanded') === 'false') await group.click();
      const detail = body(page).locator('.chat-activity-item > button').first();
      if (await detail.getAttribute('aria-expanded') === 'false') await detail.click();
      const full = body(page).locator('.chat-markdown-show-full');
      if (await full.getAttribute('aria-expanded') === 'false') await full.click();
      await expect.poll(() => body(page).evaluate(node =>
        ['过程开始0', '消息流展示已截断', '过程结尾3'].map(label => node.textContent.includes(label))),
      ).toEqual([true, true, true]);
    };
    const memory = result.activeMemory = [];
    const measure = async (page, stage) => {
      const cdp = await page.context().newCDPSession(page);
      try {
        await cdp.send('HeapProfiler.collectGarbage');
        const { usedSize } = await cdp.send('Runtime.getHeapUsage');
        const { nodes } = await cdp.send('Memory.getDOMCounters');
        memory.push({ stage, client: page === a ? 'a' : 'b', usedSize, nodes,
          views: await surface(page).count(), bodies: await body(page).count() });
      } finally { await cdp.detach(); }
    };
    for (const page of pages) {
      await expand(page);
      await measure(page, 'expanded');
      await toggle(page).click();
      await expect(body(page)).toHaveCount(0);
    }
    const position = name => transcript[name].findLast(frame => frame.event === 'transcript.history_version')?.data;
    const activePosition = result.activePosition = position('a');
    expect(activePosition?.active_turn_stream_id).toBe(stream.turn_stream_id);
    expect(position('b')).toEqual(activePosition);
    const draft = '折叠和换代期间保留此草稿';
    await surface(a).getByTestId('composer-input').fill(draft);
    const collapsed = performance.now();
    const requestStart = result.requests.length;
    await observe('collapsed-active', 1, 1);
    // 真实等待超过历史缓存回收期。未交接过程应继续由活动投影持有。
    await expect.poll(() => performance.now() - collapsed, { intervals: [61_000], timeout: 70_000 })
      .toBeGreaterThan(60_000);
    result.collapsedMs = performance.now() - collapsed;
    for (const page of pages) {
      await measure(page, 'collapsed');
      await expand(page);
    }
    expect(result.requests.slice(requestStart).filter(request => /\/(history|message-stream\/snapshot)$/.test(request.path))).toEqual([]);
    for (const page of pages) {
      await command(page, 'workbench.action.closeActiveEditor');
      await expect(surface(page)).toHaveCount(0);
      const backend = await observe('closed-active', 0, page === a ? 1 : 0);
      expect(backend.retained).toBe(page === a);
      await measure(page, 'closed');
    }
    for (const page of pages) {
      await open(page);
      await expand(page);
    }
    await observe('reopened-active', 1, 1);
    for (const name of ['a', 'b']) expect(position(name)).toEqual(activePosition);
    await expect(surface(a).getByTestId('composer-input')).toHaveValue(draft);
    await write('恢复原写入方', 0);
    for (const page of pages) await surface(page).locator('.chat-transcript').evaluate((node, answer) => {
      const samples = window.answerCounts = [];
      const observe = () => {
        const sources = [...node.getRootNode().querySelectorAll('.chat-response-bubble')]
          .filter(bubble => bubble.textContent.includes(answer))
          .map(bubble => JSON.parse(bubble.dataset.responseSources ?? '[]'));
        if (JSON.stringify(samples.at(-1)?.sources) !== JSON.stringify(sources)) {
          samples.push({ count: sources.length, time: performance.now(), sources });
        }
      };
      window.answerObserver = new MutationObserver(observe);
      window.answerObserver.observe(node.getRootNode(), { childList: true, subtree: true, characterData: true,
        attributes: true, attributeFilter: ['data-response-sources'] });
      observe();
    }, answer);
  } finally {
    await testControl({ action: 'release', ...gate });
  }
  for (const page of [a, b]) {
    await expect(surface(page).locator('.chat-transcript')).toContainText(answer, { timeout: 40_000 });
    await expect.poll(() => surface(page).locator('.chat-response-bubble').evaluateAll((nodes, answer) =>
      nodes.some(bubble => bubble.textContent.includes(answer) && JSON.parse(bubble.dataset.responseSources ?? '[]')
        .some(part => part.source.item_id && part.projection !== 'streaming')), answer),
      { timeout: 20_000, message: '必须由已提交的历史 Item 接管最终正文' }).toBe(true);
    await expect(surface(page).getByText(answer, { exact: true })).toHaveCount(1, { timeout: 40_000 });
    await expect(surface(page).getByText(answer, { exact: true })).toBeVisible();
    await expect(surface(page).locator('.chat-transcript')).not.toContainText('引用新正文');
  }
  result.answers = await Promise.all([a, b].map(page => page.evaluate(() => {
    window.answerObserver.disconnect();
    return window.answerCounts;
  })));
  for (const samples of result.answers) expect(Math.max(...samples.map(s => s.count))).toBe(1);
  // 保持两个页面和 Gateway 存活，在历史接管后重启真实 Backend。空闲重连也要交付基线。
  result.phase = 'idle-backend-restart';
  const idlePosition = name => transcript[name].findLast(frame => frame.event === 'transcript.history_version')?.data;
  const clients = [['a', a], ['b', b]];
  for (const [name] of clients) await expect.poll(() => idlePosition(name)?.active_turn_stream_id).toBeNull();
  const beforeRestart = idlePosition('a');
  expect(idlePosition('b')).toEqual(beforeRestart);
  const offsets = clients.map(([name]) => transcript[name].length);
  const restart = await testControl({ action: 'process', name: 'chat_backend', operation: 'restart' });
  for (const [index, [name, page]] of clients.entries()) {
    await expect.poll(() => transcript[name].slice(offsets[index]).find(frame =>
      frame.event === 'transcript.history_version')?.data, { timeout: 40_000 }).toEqual(beforeRestart);
    await expect(surface(page).getByText(answer, { exact: true })).toHaveCount(1);
  }
  await observe('idle-reconnected', 1, 1);
  const successorText = '重启后的新一轮已完整交付。';
  await planChatCalls(session.session_id, threadId, [{ label: 'after-restart', text: successorText }],
    'browser-chat-tool-loop-stub', process.env.BACKYARD_BROWSER_MODEL_ENDPOINT);
  const successor = await post('重启后继续');
  const evidence = result.backendRestart = { restart, beforeRestart, successor, streams: [] };
  for (const [name, page] of clients) {
    await expect(surface(page).getByText(successorText, { exact: true })).toBeVisible({ timeout: 40_000 });
    await expect(page.getByText('实时观察目标或授权已变化', { exact: false })).toHaveCount(0);
    await expect(surface(page).getByText(answer, { exact: true })).toHaveCount(1);
    const events = transcript[name].filter(frame => frame.data?.job_id === successor.job_id);
    const opened = events.find(frame => frame.event === 'stream.opened')?.data.turn_stream_id;
    expect(opened).toBeTruthy();
    expect(opened).not.toBe(result.activePosition.active_turn_stream_id);
    await expect.poll(() => transcript[name].filter(frame => frame.event === 'stream.completed'
      && frame.data.job_id === successor.job_id).map(frame => frame.data.turn_stream_id)).toEqual([opened]);
    evidence.streams.push(opened);
  }
  expect(evidence.streams[0]).toBe(evidence.streams[1]);
  await checkContrast(surface(a).locator('.chat-transcript'), '.backyard-react-surface >> .chat-transcript');
  for (const page of [a, b]) {
    await command(page, 'workbench.action.closeActiveEditor');
    await expect(surface(page)).toHaveCount(0);
  }
  expect((await observe('released', 0, 0)).retained).toBe(false);
}
