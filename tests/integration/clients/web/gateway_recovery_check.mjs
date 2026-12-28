import assert from 'node:assert/strict';
import { expect } from 'playwright/test';
import { observeRealtime } from '../../../support/workbench/realtime.mjs';

export async function trackClient(page, result, owner, index) {
  const events = [];
  await page.addInitScript(() => {
    const shown = new WeakSet();
    globalThis.connectionWarnings = [];
    new MutationObserver(() => {
      const notifications = document.querySelectorAll('.notifications-toasts .notification-list-item');
      for (const item of notifications) {
        const text = item.querySelector('.notification-list-item-message')?.textContent;
        if (!text || shown.has(item) || !/Gateway|rgw_c3_b/i.test(text)) continue;
        shown.add(item);
        globalThis.connectionWarnings.push({ at: new Date().toISOString(), text: text.slice(0, 400) });
      }
    }).observe(document, { childList: true, subtree: true });
  });
  (result.connections ??= [])[index] = events;
  const record = (kind, path) => events.push({ phase: result.phase, at: new Date().toISOString(), kind, path });
  page.on('request', request => {
    const path = new URL(request.url()).pathname;
    if (path.startsWith('/api/')) record(request.method(), path);
  });
  page.on('websocket', socket => {
    if (new URL(socket.url()).pathname !== '/api/gateway/realtime') return;
    record('socket');
    socket.on('close', () => record('socket-close'));
  });
  const wire = observeRealtime(page, {
    subscribe: request => record('subscribe', request.path),
    end: request => record('end', request.path),
    headers: (request, frame) => record('headers-' + frame.status, request.path),
  });
  return {
    active: () => [...wire.active].filter(([request]) => request.path.includes('/threads/' + owner.threadId + '/transcript/events')),
    socketCount: () => events.filter(event => event.kind === 'socket').length,
  };
}

export async function checkConnections({ pages, first, second, owner, result, api, timed, observeIdle, thread,
  showTasks, testControl, clients, checkThemes }) {
  const [a, b] = pages;
  const control = operation => testControl({ action: 'process', name: 'gateway', operation });
  const command = id => a.evaluate(id => globalThis.workbench.commands.executeCommand(id), id);
  const goal = async objective => {
    const old = (await api(a, '/api/v1/persistent-tasks?session_id=' + owner.sessionId)).body.data.session_goal;
    const receipt = await api(a, '/api/v1/sessions/' + owner.sessionId + '/goal', { method: 'PUT', body: JSON.stringify({
      objective, status: 'paused', expected_control_revision: old.control_revision,
      operation_id: 'op_' + crypto.randomUUID().replaceAll('-', ''),
    }) });
    return receipt.requestId;
  };
  const ready = () => expect.poll(() => clients.map(client => client.active().length), { timeout: 60_000 }).toEqual([1, 1]);
  await ready();
  result.phase = 'split';
  await command('workbench.action.splitEditorRight');
  await expect(first).toHaveCount(2);
  for (const pane of [first.first(), first.last()]) await expect(pane.getByTestId('composer-input')).toBeEditable();
  await ready();
  result.split = clients.map(client => client.active().length);
  await command('workbench.action.closeActiveEditor');
  await expect(first).toHaveCount(1);
  await ready();

  const root = (await api(a, '/api/v1/workspace/files/roots')).body.data.workspace_uri;
  const measure = async phase => {
    result.phase = phase;
    const samples = result[phase] = [];
    for (let index = 0; index <= 20; index++) {
      const sample = { index, hops: [] };
      samples.push(sample);
      const directory = await timed(async () => {
        for (const path of ['/api/gateway/workspaces?check_health=false', '/api/v1/workspace', '/api/v1/session-catalog/roots']) {
          const { ms, requestId, bytes, body } = await api(a, path);
          assert(body.data);
          if (path === '/api/v1/workspace') assert.equal(body.data.workspace_id, owner.workspaceId);
          sample.hops.push({ path, ms, bytes, requestId });
        }
      });
      sample.directoryMs = directory.ms;
      const file = await timed(async () => {
        await a.evaluate(({ owner, root }) => {
          const { commands, URI } = globalThis.workbench;
          return commands.executeCommand('_workbench.open', URI.from({ scheme: 'backyard-file', authority: owner.gatewayId,
            path: '/' + owner.workspaceId + '/' + encodeURIComponent(root) + '/local-health.txt' }), [undefined, { pinned: true }]);
        }, { owner, root });
        await expect(a.locator('.monaco-editor:visible .view-lines')).toContainText('LOCAL_WORKBENCH_READY');
      });
      sample.fileMs = file.ms;
      await command('workbench.action.closeActiveEditor');
      await expect(first).toBeVisible();
      await command('workbench.action.closeActiveEditor');
      await expect(first).toHaveCount(0);
      sample.composerMs = (await timed(() => thread(a))).ms;
      sample.dom = await a.evaluate(() => document.querySelectorAll('*').length);
    }
  };
  await measure('baseline');
  result.phase = 'remote-timeout';
  result.remote = await control('suspend');
  try {
    const reconnect = pages.map(page => api(page, '/api/gateway/remote-gateways/rgw_c3_b/reconnect',
      { method: 'POST' }, [200, 409, 502, 503]));
    const responses = Promise.all(reconnect);
    void responses.catch(() => {});
    await measure('degraded');
    result.manual = (await responses).map(({ status, requestId, ms }) => ({ status, requestId, ms }));
    assert(result.manual.some(item => item.status !== 200));
    result.background = await control('background');
  } finally {
    await control('resume');
  }

  result.notifications = await Promise.all(pages.map(page => page.evaluate(() => globalThis.connectionWarnings)));
  for (const notices of result.notifications) assert(notices.length <= 1, JSON.stringify(notices));
  if (checkThemes) {
    await a.evaluate(() => history.replaceState(history.state, '', '#connection-contrast'));
    await checkThemes(a, 'connection', '.monaco-workbench .part.statusbar');
  }
  result.phase = 'offline';
  await b.context().setOffline(true);
  try {
    assert(await b.evaluate(() => fetch('/api/gateway/health').then(() => false, () => true)));
    result.firstWrite = await goal('离线时提交的目标');
    await expect(await showTasks(first)).toContainText('离线时提交的目标', { timeout: 35_000 });
  } finally { await b.context().setOffline(false); }
  await expect(await showTasks(second)).toContainText('离线时提交的目标', { timeout: 35_000 });
  await ready();
  result.phase = 'entry-restart';
  const previous = clients.map(client => client.socketCount());
  const startup = await timed(() => control('restart'));
  result.restart = { ...startup.value, ms: startup.ms };
  assert.notEqual(startup.value.before, startup.value.after);
  result.continuation = await control('continuation');
  for (const page of pages) {
    const crash = page.locator('.app-fatal-error');
    assert.equal(await crash.count(), 0, (await crash.allTextContents()).join('\n'));
  }
  await expect.poll(() => clients.every((client, i) => client.socketCount() > previous[i]), { timeout: 60_000 }).toBe(true);
  await ready();
  result.phase = 'resync';
  for (const pane of [first, second]) await expect(pane.getByTestId('composer-input')).toBeEditable();
  result.secondWrite = await goal('入口重启后提交的目标');
  for (const pane of [first, second]) await expect(await showTasks(pane)).toContainText('入口重启后提交的目标', { timeout: 35_000 });
  assert.equal(result.connections.flat().filter(event => event.kind === 'PUT' && event.path.endsWith('/goal')).length, 2);
  result.phase = 'idle';
  result.dualIdle = await observeIdle(pages);
  await ready();
  for (const events of result.connections) assert.equal(events.filter(event =>
    event.phase === 'idle' && event.kind === 'subscribe').length, 0);
}
