import { createServer, connect } from 'node:net';
import { once } from 'node:events';
import { setTimeout as delay } from 'node:timers/promises';
import { expect } from 'playwright/test';
import { planChatCalls } from '../../../../../support/e2e_control/browser_client.mjs';
import { newOperationId } from '../../../../../support/operation_ids.mjs';
import { observeRealtime } from '../../../../../support/workbench/realtime.mjs';
import { selectPluginScope, selectPluginTarget } from '../../../../../support/workbench/service_plugin_controls.mjs';

// 只转发已选 SSH 路径的 TCP 字节。中止已建立的连接并关闭监听，直到测试明确恢复。
async function forward(run, tunnel, evidence) {
  const sockets = new Set();
  const server = createServer(client => {
    const remote = connect(tunnel.target, '127.0.0.1');
    for (const socket of [client, remote]) {
      sockets.add(socket);
      socket.on('error', error => evidence.socketErrors.push(error.code));
      socket.on('close', () => { sockets.delete(socket); client.destroy(); remote.destroy(); });
    }
    client.pipe(remote).pipe(client);
  });
  const start = () => once(server.listen(tunnel.port, '127.0.0.1'), 'listening');
  const stop = async () => {
    const stopped = once(server, 'close');
    server.close();
    for (const socket of sockets) socket.destroy();
    await stopped;
  };
  await start();
  run.addCleanup('已选 TCP 转发', () => server.listening && stop());
  return { start, stop };
}

export async function verifyThreadRecovery({ page, run, api, command, quick, phase, result, fixture, hostAction, b, ready }) {
  const evidence = result.threadRecovery = { socketErrors: [], directory: [], observations: [], alternate: [] };
  const tunnel = await forward(run, fixture.tunnel, evidence);
  const { selected } = await hostAction('register-primary');
  const connectionId = selected.gateway_connection_id;
  const other = fixture.connections[0].gateway_connection_id;
  evidence.selected = connectionId;
  evidence.registration = selected.registration_id;
  evidence.backup = other;
  expect(connectionId).not.toBe(other);
  const owner = { ...b, connectionId };
  await phase('prepare-history');
  const title = '双连接 Thread 自动恢复';
  const message = '选中路径的真实历史';
  const reply = '已创建用于 Thread 引用的产品历史。';
  const { session_id: session } = await api('/api/v1/sessions', owner, { title });
  const { thread_id: thread } = await api(`/api/v1/sessions/${session}/main-thread`, owner);
  const path = `/api/v1/sessions/${session}/threads/${thread}`;
  const { match, url } = fixture.interaction.request;
  await planChatCalls(session, thread, [
    { label: 'remote-notice', calls: [{ id: 'remote-notice-failure', name: 'task',
      arguments: { description: '验证子 Agent 失败提示', agent_id: 'missing-test-agent' } }] },
    { label: 'remote-reply', text: reply },
  ], match.model, url);
  const accepted = await api(`${path}/messages`, owner, { operation_id: newOperationId(), message: { content: message }, run: {} });
  await expect.poll(async () => {
    const job = await api(`/api/v1/jobs/${accepted.job_id}`, owner);
    if (['failed', 'cancelled', 'timed_out', 'execution_lost'].includes(job.status)) throw new Error(JSON.stringify(job));
    return job.status;
  }, { timeout: 45_000 }).toBe('completed');
  const streams = new Map();
  const observed = observeRealtime(page, {
    subscribe(request) {
      if (!request.path.includes(session)) return;
      const entry = { phase: result.phase, path: request.path, id: request.subscription_id,
        connection: request.headers['x-backyard-gateway-connection-id'] };
      if (request.path.endsWith('/status-notices/events')) entry.ids = JSON.parse(request.body).notice_ids;
      evidence.observations.push(entry);
      streams.set(request, entry);
    },
    headers(request, frame) {
      const entry = streams.get(request);
      if (entry) entry.status = frame.status;
    },
    end(request, frame) {
      const entry = streams.get(request);
      if (entry) entry.end = frame?.type ?? 'unsubscribe';
    },
    data(request, frame) {
      if (frame.event === 'notice_state') streams.get(request).covered = frame.data.covered_ids;
      if (request.path !== '/api/gateway/management/gateways/events' || frame.event !== 'snapshot') return;
      const routes = frame.data.items.filter(item => item.gateway_id === b.gatewayId);
      const primary = routes.find(item => item.gateway_connection_id === connectionId);
      const backup = routes.find(item => item.gateway_connection_id === other);
      evidence.directory.push({ phase: result.phase, at: performance.now(), sequence: frame.data.sequence,
        primary: primary?.status, scope: primary?.failure_scope, backup: backup?.status, registration: primary?.registration_id });
    },
  });
  run.addCleanup('Thread 订阅观察', () => observed.dispose());
  const pane = page.locator(`section.backyard-thread[data-session-id="${session}"][data-thread-id="${thread}"]`);
  const composer = pane.getByTestId('composer-input');
  const summary = pane.locator('[data-status-section="system"]');
  const active = () => [...observed.active.keys()].filter(request => request.path.includes(`${path}/transcript/events`)
    && streams.get(request)?.status === 200);
  const visible = async () => {
    await expect(pane).toContainText(reply, { timeout: 20_000 });
    await expect(composer).toBeEnabled();
    await expect.poll(() => active().length, { timeout: 15_000 }).toBe(1);
    await expect(summary).toHaveText('提示 1', { timeout: 12_000 });
    await expect.poll(() => [...observed.active.keys()].filter(request => streams.get(request)?.covered?.length === 1).length).toBe(1);
  };
  await phase('explicit-deep-link');
  const query = new URLSearchParams({ gateway_id: b.gatewayId, workspace_id: b.workspaceId, gateway_connection_id: connectionId });
  await page.goto(`${fixture.baseUrl}/session/${session}?${query}`, { waitUntil: 'domcontentloaded' });
  await ready();
  await visible();
  const draft = '离线仍保留的草稿';
  await composer.fill(draft);
  await page.evaluate(() => globalThis.backyardWorkbenchLifecycle.prepareToClose());
  await page.goto('about:blank');
  for (const scenario of ['reopen', 'existing']) {
    const credential = Promise.withResolvers();
    if (scenario === 'existing') {
      // 两个独立中断窗口。连续在线满 30 秒才重置真实重拨退避，不延长历史读取的 10 秒期限。
      const connected = evidence.directory.at(-1);
      expect(connected.primary).toBe('connected');
      await delay(Math.max(0, 30_100 - (performance.now() - connected.at)));
      expect(evidence.directory.at(-1).primary).toBe('connected');
      await phase('credential-wait');
      // 只使首次大纲请求的本机凭据过期。原入口签认 401，暂缓真实刷新回执直至选中路径断开。
      const started = performance.now();
      await page.route(`**${path}/history`, route => route.continue({
        headers: { ...route.request().headers(), 'x-local-token': 'expired-integration-token' },
      }), { times: 1 });
      await page.route('**/api/gateway/auth/local-credential', async route => {
        const response = await route.fetch();
        credential.resolve(() => route.fulfill({ response }));
      }, { times: 1 });
      const rejected = page.waitForResponse(response => response.url().endsWith(`${path}/history`));
      await command('workbench.action.quickOpen', '@');
      const first = await rejected;
      expect(first.status()).toBe(401);
      const id = first.headers()['x-request-id'];
      expect(id).toBeTruthy();
      expect(first.headers()['x-backyard-local-auth-rejected']).toBe(id);
      expect(first.request().postDataJSON().include).toEqual(['input_preview']);
      await expect.poll(() => result.requests.some(item => item.phase === 'credential-wait'
        && item.path.endsWith('/local-credential'))).toBe(true);
      evidence.refresh = { started, requestId: id, rejected: first.status() };
    }
    await phase(`${scenario}-disconnected`);
    await tunnel.stop();
    if (scenario === 'existing') {
      // 凭据失效也会关闭目录 WS。TCP 已中断后先交还刷新回执，目录才能重建并报告断线。
      await (await credential.promise)();
      evidence.refresh.released = performance.now();
    }
    if (scenario === 'reopen') {
      // 重开不带深链接，明确验证原编辑器序列化的登记身份。
      await page.goto(fixture.baseUrl, { waitUntil: 'domcontentloaded' });
      await ready();
    }
    const latest = () => evidence.directory.at(-1);
    await expect.poll(() => latest()?.phase === result.phase && latest().scope !== 'rpc'
      && ['connecting', 'reconnecting'].includes(latest().primary), { timeout: 15_000 }).toBe(true);
    expect(latest().backup).toBe('connected');
    expect(latest().registration).toBe(evidence.registration);
    const backup = await api('/api/v1/workspace', { ...b, connectionId: other });
    expect(backup.workspace_id).toBe(b.workspaceId);
    evidence.alternate.push({ scenario, id: other, workspace: backup.workspace_id });
    await expect(page.locator('.tab').filter({ hasText: title })).toBeVisible();
    if (scenario === 'existing') await expect(pane).toContainText(reply);
    if (scenario === 'reopen') await command('workbench.action.quickOpen', '@');
    await expect(quick).toBeVisible();
    const reads = () => result.bodyReads.filter(item => item.phase.startsWith(scenario) && item.path.includes(session));
    expect(reads()).toEqual([]);
    await phase(`${scenario}-resumed`);
    await tunnel.start();
    await expect(quick).toContainText(message, { timeout: 15_000 });
    if (scenario === 'existing') {
      evidence.refresh.elapsed = performance.now() - evidence.refresh.started;
      expect(evidence.refresh.elapsed).toBeLessThan(10_000);
    }
    await page.keyboard.press('Escape');
    await visible();
    await expect(composer).toHaveValue(draft);
    await expect.poll(() => reads().every(read => read.receipt?.status === 200)).toBe(true);
    const outline = reads().filter(read => read.body?.include?.join(',') === 'input_preview');
    expect(outline).toHaveLength(1);
    if (scenario === 'reopen') expect(reads().filter(read => read.path.endsWith('/bootstrap'))).toHaveLength(1);
    const resumed = evidence.observations.filter(item => item.phase === result.phase && item.path.includes('/transcript/events'));
    expect(resumed.map(item => item.status)).toEqual([200]);
    expect(reads().every(read => read.connectionId === connectionId)).toBe(true);
    evidence[scenario] = { reads: reads().map(read => ({ path: read.path, connection: read.connectionId,
      requestId: read.receipt.requestId, outline: outline.includes(read) })), recoveredAt: performance.now() };
  }
  await phase('search-thread');
  await composer.focus();
  await page.keyboard.press('ControlOrMeta+f');
  const find = pane.getByRole('search', { name: '在当前 Thread 中查找' });
  await find.getByRole('textbox').fill(message);
  await expect(find.getByRole('status')).toHaveText('已定位一处');
  expect(result.requests.filter(item => item.path === `${path}/history/search`).map(item => item.connectionId)).toEqual([connectionId]);
  await page.keyboard.press('Escape');
  await phase('inspect-thread');
  await command('outline.focus');
  const row = page.locator('.backyard-outline-row').filter({ hasText: message });
  await row.click({ button: 'right' });
  const menu = page.locator('.backyard-chat-item-menu:visible').first();
  await menu.getByText('复制输入内容', { exact: true }).click({ delay: 120 });
  await expect.poll(() => page.evaluate(() => navigator.clipboard.readText())).toBe(message);
  expect(result.requests.filter(item => item.path === `${path}/items/inspect`).map(item => item.connectionId)).toEqual([connectionId]);
  await phase('acknowledge-notice');
  const notices = evidence.observations.filter(item => item.ids && item.status === 200);
  expect(notices.map(item => [item.phase, item.ids, item.covered])).toEqual(
    ['explicit-deep-link', 'reopen-resumed', 'existing-resumed'].map(label => [label, notices[0].ids, notices[0].ids]));
  await summary.click();
  const acknowledged = page.waitForResponse(response => response.url().endsWith('/status-notices/acknowledged'));
  await pane.locator('[data-status-panel="system"]').getByRole('button', { name: '关闭提示' }).click();
  const confirmation = await acknowledged;
  expect((await confirmation.json()).data.acknowledged_ids).toEqual(notices[0].ids);
  await expect(summary).toHaveCount(0);
  await phase('search-file');
  await composer.fill('@same-uri');
  await expect(page.getByText('same-uri.txt', { exact: true }).first()).toBeVisible();
  await composer.press('Tab');
  await expect(composer).toHaveValue(/backyard:.*same-uri\.txt /);
  const navigation = operation => result.requests.filter(item => item.path.endsWith('/resources/navigation')
    && item.body.operation === operation && item.phase === result.phase);
  expect(navigation('search').map(item => item.connectionId)).toEqual([connectionId]);
  await composer.fill(draft);
  await phase('describe-file');
  const resources = pane.getByRole('button', { name: '切换会话资源', exact: true });
  if (await resources.getAttribute('aria-expanded') !== 'true') await resources.click();
  await pane.getByRole('tab', { name: '文件', exact: true }).click();
  const root = pane.locator('button.root[data-file-uri$="/resources/files/root"]');
  if (await root.getAttribute('aria-expanded') !== 'true') await root.click();
  await pane.locator('button.files-tree-item[data-file-uri$="/same-uri.txt"]').click({ button: 'right' });
  await page.locator('.backyard-file-tree-menu').getByRole('menuitem', { name: '在编辑器中打开', exact: true }).click({ delay: 120 });
  await expect(page.locator('.editor-instance .monaco-editor:visible .view-lines').first()).toContainText('REMOTE-TEXT-B');
  await expect.poll(() => navigation('describe').length).toBeGreaterThan(0);
  expect(navigation('describe').every(item => item.connectionId === connectionId)).toBe(true);
  await command('workbench.action.closeActiveEditor');
  await phase('plugin-setup');
  await command('workbench.action.splitEditorRight');
  await command('workbench.view.extensions');
  await selectPluginTarget(page, selected.name);
  await selectPluginScope(page, 'gateway');
  await page.locator('.service-plugin-packages-view').getByRole('listitem', { name: 'Guide gateway', exact: true }).click();
  await page.locator('.plugin-presentation:visible').getByRole('button', { name: '在对话中开始配置' }).click();
  await quick.locator('.monaco-list-row').filter({ hasText: title }).first().click();
  await expect(pane.locator('.composer-skill-chip-name:visible')).toHaveText('$gateway-guide');
  await expect(composer).toHaveValue(/^离线仍保留的草稿\n.*Guide gateway/);
  for (const suffix of ['/composer-skills/setup', '/status-notices/acknowledged']) {
    expect(result.requests.filter(item => item.path.endsWith(suffix)).map(item => item.connectionId)).toEqual([connectionId]);
  }
  expect(evidence.observations.filter(item => item.connection !== connectionId)).toEqual([]);
  evidence.complete = true;
}
