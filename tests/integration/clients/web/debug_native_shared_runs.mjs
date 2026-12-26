import assert from 'node:assert/strict';
import { performance } from 'node:perf_hooks';
import { expect } from 'playwright/test';
import { measureConfigurationList } from './debug_native_ux.mjs';
import { workspaceDebugPane } from './debug_workspace_pane.mjs';
import { testControl } from '../../../support/e2e_control/browser_client.mjs';
import { newOperationId } from '../../../support/operation_ids.mjs';
import { observeRealtime } from '../../../support/workbench/realtime.mjs';

async function openAction(page, label) {
  await page.keyboard.press('F1');
  const quick = page.locator('.quick-input-widget');
  await quick.locator('input').first().fill('>' + label);
  await quick.getByText(label, { exact: true }).click();
  return quick;
}

export async function inspectSharedRuns({ api, browser, baseUrl, page, result, owner, workspaceName, sessionsRow, replay, python }) {
  const entry = python ? 'main.py' : 'debug-ui.mjs';
  const steppedLine = python ? 2 : 4;
  const pane = workspaceDebugPane(page);
  const configurations = '/api/v1/debug/node/workspace/configurations';
  const workspaceNameInUI = '共享调试配置';
  const chooseWorkspace = async (client, name, action) => {
    const target = workspaceDebugPane(client);
    await target.open();
    await expect(target.scope).toHaveAccessibleName(`调试工作区：${workspaceName}`);
    await target.menu(name, action);
  };
  const exactThread = new URLSearchParams({ session_id: owner.sessionId, thread_id: owner.threadId });
  const observeThread = () => api(`/api/v1/debug/node?${exactThread}`, {}, owner);
  const frames = result.dap;
  const waitPause = async (runId, line) => {
    const channel = `/api/v1/debug/node/runs/${runId}/dap`;
    await expect.poll(() => frames.findLast(item => item.channel === channel && item.direction === 'in'
      && item.value.command === 'stackTrace' && item.value.success)?.value.body.stackFrames[0]?.line).toBe(line);
  };
  const executeAgent = async (interactions, text, marker) => {
    const planned = await testControl({ action: 'plan_model', session_id: owner.sessionId, thread_id: owner.threadId, interactions });
    const accepted = await api(`/api/v1/sessions/${owner.sessionId}/threads/${owner.threadId}/messages`, {
      method: 'POST', body: { operation_id: newOperationId(), message: { content: text },
        run: { mode: 'single_agent', agent_id: 'default' } },
    }, owner);
    await expect.poll(async () => (await api(`/api/v1/jobs/${accepted.job_id}`, {}, owner)).status,
      { timeout: 45_000 }).toMatch(/^(completed|succeeded)$/);
    const trace = await api(`/api/v1/sessions/${owner.sessionId}/traces`, {}, owner);
    const calls = Object.fromEntries(trace.items.filter(item => item.type === 'tool_call_end'
      && item.raw?.payload?.tool_call_id?.startsWith(marker)).map(item => {
      const entry = item.raw.payload;
      assert.equal(entry.status, 'success', JSON.stringify(entry));
      return [entry.tool_call_id, JSON.parse(entry.result)];
    }));
    return { planned, calls };
  };

  result.phase = 'workspace-native-create';
  await pane.open();
  await expect(pane.scope).toHaveAccessibleName(`调试工作区：${workspaceName}`);
  const timing = result.timing = { entry };
  const started = performance.now();
  await pane.create(workspaceNameInUI, entry);
  const quick = page.locator('.quick-input-widget');
  const input = quick.locator('input').first();
  const configuration = (await api(configurations, {}, owner)).find(item => item.name === workspaceNameInUI);
  assert(configuration);
  result.workspaceCreateMs = performance.now() - started;
  const configurationId = configuration.configuration_id;
  const runRoute = `/api/v1/debug/node/runs/current?configuration_id=${configurationId}`;
  const startRoute = `/api/v1/debug/node/workspace/configurations/${configurationId}/start`;
  const root = (await api('/api/v1/workspace/files/roots', {}, owner)).workspace_uri;

  result.phase = 'workspace-native-breakpoint';
  await page.keyboard.press('Control+p');
  await input.fill(root + '/' + entry);
  await quick.getByText('打开链接', { exact: true }).click();
  const monaco = page.locator('.editor-instance .monaco-editor:visible');
  await expect(monaco.locator('.view-lines')).toContainText(python ? 'from helper import increment' : 'const state');
  await monaco.locator('.view-lines').click();
  await page.keyboard.press('Control+g');
  await input.fill(':3');
  await input.press('Enter');
  await page.keyboard.press('F9');
  const read = () => api(`${configurations}/${configurationId}`, {}, owner);
  assert.equal((await read()).breakpoints.length, 0);
  const selectionStarted = performance.now();
  await chooseWorkspace(page, workspaceNameInUI, '选中以编辑断点');
  await expect(quick).not.toBeVisible();
  // 等待真正具备写资格的 gutter，不把完成命令回执或加载占位当可用。
  await monaco.locator('.margin-view-overlays > div').nth(2).hover({ position: { x: 4, y: 4 } });
  await expect(monaco.locator('.glyph-margin-widgets .codicon-debug-hint')).toBeVisible();
  timing.selectionToEditableMs = performance.now() - selectionStarted;
  const patch = page.waitForResponse(response => response.request().method() === 'PATCH'
    && new URL(response.url()).pathname === `/api/v1/debug/node/workspace/configurations/${configurationId}/breakpoints`);
  await monaco.locator('.glyph-margin-widgets .codicon-debug-hint').click();
  const update = await patch;
  assert.equal(update.status(), 200, await update.text());
  await measureConfigurationList(page, owner, configurationId, timing);
  assert.equal((await read()).breakpoints[0].line, 3);
  const originalThread = await observeThread();
  assert.equal(originalThread.status, 'idle');
  assert.equal(originalThread.breakpoints.length, 0);

  result.phase = 'workspace-native-start';
  const launch = page.waitForResponse(response => new URL(response.url()).pathname === startRoute);
  const launchStarted = performance.now();
  await chooseWorkspace(page, workspaceNameInUI, '启动或附加');
  const launchReply = await launch;
  assert.equal(launchReply.status(), 200, await launchReply.text());
  const receipt = await launchReply.json();
  assert.equal(launchReply.headers()['x-request-id'], receipt.request_id);
  timing.launchRequestId = receipt.request_id;
  timing.launchToReceiptMs = performance.now() - launchStarted;
  const first = receipt.data;
  assert.equal(first.session_id ?? null, null);
  assert.equal(first.thread_id ?? null, null);
  await waitPause(first.run_id, 3);
  await expect(page.locator('.debug-toolbar .codicon-debug-step-over:visible')).toBeEnabled();
  timing.launchToPauseMs = performance.now() - launchStarted;
  const afterDuplicate = await api(`${startRoute}?expected_revision=${(await read()).revision}`, { method: 'POST' }, owner);
  assert.equal(afterDuplicate.run_id, first.run_id);
  assert.equal((await observeThread()).status, 'idle');

  result.phase = 'workspace-agent-attach-step';
  const shared = await executeAgent(JSON.parse(JSON.stringify(replay.workspace).replaceAll('WORKSPACE_RUN_REFERENCE', first.run_id)),
    '找到工作区运行并显式附加，读取变量后单步。', 'debug-native-workspace-');
  const workspaceResults = shared.calls;
  assert(workspaceResults['debug-native-workspace-1'].runs.some(item => item.runReference === first.run_id && item.source === 'workspace'));
  assert.equal(workspaceResults['debug-native-workspace-2'].selected.runReference, first.run_id);
  assert(workspaceResults['debug-native-workspace-3'].variables.some(item => item.name === (python ? 'value' : 'state')));
  const stepped = workspaceResults['debug-native-workspace-4'].state;
  assert.equal(stepped.run_id, first.run_id);
  if (python) {
    assert(stepped.call_stack[0].path.endsWith('helper.py'));
    const evaluated = workspaceResults['debug-native-workspace-5'].state;
    assert.equal(evaluated.run_id, first.run_id);
    assert.equal(evaluated.last_evaluation.value, '42');
  }
  assert.equal(workspaceResults[python ? 'debug-native-workspace-6' : 'debug-native-workspace-5'].selected, null);
  await waitPause(first.run_id, steppedLine);
  result.workspaceRun = { runId: first.run_id, configurationId, requestId: receipt.request_id,
    duplicateReused: true, actorResults: workspaceResults };

  result.phase = 'agent-start-thread-native-attach';
  const threadRun = await executeAgent(replay.thread,
    '在当前 Thread 临时启动脚本并传入断点。', 'debug-native-thread-');
  const paused = await observeThread();
  assert.equal(threadRun.calls['debug-native-thread-1'].state.run_id, paused.run_id);
  assert.equal(paused.status, 'paused');
  assert.equal(paused.call_stack[0].line, 2);
  assert.notEqual(paused.run_id, first.run_id);
  assert.deepEqual((await api(configurations, {}, owner)).map(item => item.configuration_id), [configurationId]);
  assert.equal(paused.breakpoints[0].line, 2);
  assert.equal((await read()).breakpoints[0].line, 3);
  const workspaceChannel = `/api/v1/debug/node/runs/${first.run_id}/dap`;
  const workspaceStops = () => frames.filter(item => item.channel === workspaceChannel && item.value.event === 'stopped').length;
  const workspaceStopsBeforeAttach = workspaceStops();
  assert.equal((await api(runRoute, {}, owner)).status, 'paused');
  const writes = [], received = [], sent = [];
  const attachFromCleanWindow = async ({ fromSummary = false } = {}) => {
    const client = await browser.newPage({ viewport: { width: 1200, height: 900 } });
    const summaries = [];
    observeRealtime(client, { headers(request, response) {
      if (response.status === 200 && new URL(request.url).pathname === '/api/v1/debug/node/summary-events') summaries.push(request);
    } });
    client.on('request', request => {
      const { pathname } = new URL(request.url());
      if (pathname.startsWith('/api/v1/debug/node/') && ['POST', 'PATCH', 'PUT', 'DELETE'].includes(request.method())) writes.push(pathname);
    });
    client.on('websocket', socket => {
      if (!new URL(socket.url()).pathname.includes(paused.run_id)) return;
      socket.on('framereceived', event => received.push(JSON.parse(event.payload.toString())));
      socket.on('framesent', event => sent.push(JSON.parse(event.payload.toString())));
    });
    try {
      await client.goto(baseUrl, { waitUntil: 'domcontentloaded' });
      // 单击打开后再操作精确的 Thread；双击会并发触发打开与固定预览两个入口。
      await client.getByTestId(sessionsRow).locator(`button[data-session-id="${owner.sessionId}"]`).click();
      const thread = client.locator(`section.backyard-thread[data-thread-id="${owner.threadId}"]`);
      await thread.getByTestId('composer-input').click();
      if (fromSummary) {
        const resources = thread.getByRole('button', { name: '切换会话资源', exact: true });
        if (await resources.getAttribute('aria-expanded') !== 'true') await resources.click();
        await thread.getByRole('tab', { name: '调试', exact: true }).click();
        const summary = thread.getByRole('region', { name: '源码调试' });
        await expect(summary.getByRole('status')).toContainText(entry);
        await expect(summary.getByRole('status')).toContainText(entry + ':2');
        const subscription = summaries.find(request => {
          const { searchParams } = new URL(request.url);
          return searchParams.get('session_id') === owner.sessionId && searchParams.get('thread_id') === owner.threadId
            && request.headers['x-backyard-workspace-id'] === owner.workspaceId
            && request.headers['x-backyard-target-gateway-id'] === owner.gatewayId;
        });
        assert(subscription, '会话右栏必须观察当前 Thread，而不是同文件的工作区运行');
        assert.equal(await summary.getByRole('button').count(), 1, '右栏只留原生入口');
        await summary.getByRole('button', { name: '在运行和调试中打开' }).click();
      } else {
        const attach = await openAction(client, '附加到调试运行…');
        await attach.getByRole('option', { name: python ? /^main\.py(?:,|$)/ : /^debug-ui\.mjs(?:,|$)/ }).click();
      }
      await expect.poll(() => received.findLast(frame => frame.command === 'stackTrace' && frame.success)
        ?.body.stackFrames[0].line, { timeout: 20_000 }).toBe(2);
      return client;
    } catch (error) {
      await client.close();
      throw error;
    }
  };

  const newClient = await attachFromCleanWindow({ fromSummary: true });
  await newClient.close();
  const stillPaused = await observeThread();
  assert.equal(stillPaused.run_id, paused.run_id);
  assert.equal(stillPaused.pid, paused.pid);
  assert.deepEqual(stillPaused.breakpoints, paused.breakpoints);
  assert.equal(stillPaused.status, 'paused');
  assert.deepEqual(writes, []);
  assert(!sent.some(frame => ['launch', 'continue', 'restart'].includes(frame.command)));
  assert.equal(workspaceStops(), workspaceStopsBeforeAttach, '另一已附加客户端不接收 Thread 的附加快照');

  result.phase = 'reattach-thread-and-stop-both-runs';
  received.length = 0;
  const reopened = await attachFromCleanWindow();
  try {
    // 调用栈返回后，等待新窗口已经绑定原生焦点及可以使用的控制条。
    const step = reopened.locator('.debug-toolbar .codicon-debug-step-over:visible');
    for (const line of [3, 4]) {
      await step.click();
      await expect.poll(() => received.findLast(frame => frame.command === 'stackTrace' && frame.success)
        ?.body.stackFrames[0].line).toBe(line);
    }
    await reopened.locator('.debug-toolbar .debug-stop-actions.codicon-chevron-down:visible').click();
    await reopened.getByRole('menuitem', { name: /^停止(?:$| )/ }).click();
    try {
      let stopped;
      await expect.poll(async () => {
        stopped = await observeThread();
        return stopped.status;
      }, { timeout: 15_000 }).toBe('exited');
      const stopRequests = sent.filter(frame => frame.command === 'terminate'
        || (frame.command === 'disconnect' && frame.arguments?.terminateDebuggee === true));
      assert.equal(stopRequests.length, 1);
      await expect.poll(() => received.find(frame => frame.type === 'response'
        && frame.request_seq === stopRequests[0].seq)?.success).toBe(true);
      assert.equal(stopped.run_id, paused.run_id);
      assert.equal(stopped.error_message ?? null, null);
      assert.deepEqual(stopped.actions.filter(item => item.actor === 'human').slice(-3).map(item => item.action),
        ['step_over', 'step_over', 'stop']);
    } finally {
      result.reattachedDap = { sent, received };
    }
  } finally {
    await reopened.close();
  }
  const afterStop = await executeAgent(replay.afterStop, '汇报调试情况。', 'debug-native-after-stop-');
  const unchanged = await executeAgent(replay.unchanged, '继续说明。', 'debug-native-unchanged-');
  result.manualControlModelCalls = { otherOwner: shared.planned, afterStop: afterStop.planned[0], unchanged: unchanged.planned[0] };
  assert.equal((await api(runRoute, {}, owner)).run_id, first.run_id);
  await page.locator('.debug-toolbar .codicon-debug-disconnect:visible').click();
  await expect(page.locator('.debug-toolbar:visible')).toHaveCount(0);
  const workspaceBeforeReattach = await api(runRoute, {}, owner);
  assert.equal(workspaceBeforeReattach.run_id, first.run_id);
  assert.equal(workspaceBeforeReattach.status, 'paused');
  const reattachStart = frames.length, attachStarted = performance.now();
  await chooseWorkspace(page, workspaceNameInUI, '附加已有运行');
  await expect.poll(() => frames.slice(reattachStart).findLast(item => item.channel === workspaceChannel
    && item.direction === 'in' && item.value.command === 'stackTrace' && item.value.success)
    ?.value.body.stackFrames[0]?.line).toBe(steppedLine);
  await expect(page.locator('.debug-toolbar .codicon-debug-step-over:visible')).toBeEnabled();
  timing.attachToPauseMs = performance.now() - attachStarted;
  await page.locator('.debug-toolbar .debug-stop-actions.codicon-chevron-down:visible').click();
  await page.getByRole('menuitem', { name: /^停止(?:$| )/ }).click();
  await expect.poll(async () => (await api(runRoute, {}, owner)).status, { timeout: 15_000 }).toBe('exited');
  result.workspaceExited = true;
  result.nativeCollaboration = { threadRunId: paused.run_id, threadPid: paused.pid,
    breakpointWritesAtAttach: writes.length, retainedAfterWindowClosed: true, concurrentWorkspaceRun: true };
}

export async function inspectSummaryRecovery({ api, page, result, owner }) {
  const scope = { session_id: owner.sessionId, thread_id: owner.threadId };
  const debug = '/api/v1/debug/node';
  const notes = result.summary = { subscriptions: 0, runs: [], requests: [] };
  const start = async line => {
    const path = 'debug-ui.mjs';
    const run = await api(debug + '/start', { method: 'POST', body: { ...scope, path, breakpoints: [{ path, line }] } }, owner);
    notes.runs.push(run.run_id);
    await expect.poll(async () => (await api(debug + '?' + new URLSearchParams(scope), {}, owner)).status).toBe('paused');
  };
  const stop = () => api(debug + '/action', { method: 'POST', body: { ...scope, action: 'stop' } }, owner);
  let disconnect, release, hold = false;
  const active = new Set();
  // 只延迟真实摘要，其他订阅和所有操作继续走产品 Gateway。
  await page.routeWebSocket('**/api/gateway/realtime', client => {
    const server = client.connectToServer();
    disconnect = () => { client.close({ code: 1011 }); server.close(); active.clear(); };
    client.onMessage(raw => {
      const frame = JSON.parse(raw.toString());
      if (frame.type === 'subscribe' && frame.path.startsWith(debug + '/summary-events?')) {
        notes.subscriptions++;
        active.add(frame.subscription_id);
      }
      if (frame.type === 'unsubscribe') active.delete(frame.subscription_id);
      server.send(raw);
    });
    server.onMessage(raw => {
      const frame = JSON.parse(raw.toString());
      if (frame.event === 'state' && active.has(frame.subscription_id) && hold) {
        release = () => { hold = false; client.send(raw); };
      } else client.send(raw);
    });
  });
  await start(2);
  await page.reload({ waitUntil: 'domcontentloaded' });
  const row = page.getByTestId('catalog-node-' + JSON.stringify([owner.gatewayId, owner.workspaceId]) + '-' + owner.sessionId);
  await row.locator('button[data-session-id="' + owner.sessionId + '"]').click();
  const threads = page.locator('section.backyard-thread[data-thread-id="' + owner.threadId + '"]');
  await threads.first().getByTestId('composer-input').click();
  await page.evaluate(() => globalThis.workbench.commands.executeCommand('workbench.action.splitEditorRight'));
  await expect(threads).toHaveCount(2);
  const tab = (thread, name) => thread.getByRole('tab', { name, exact: true });
  const summaries = threads.getByRole('region', { name: '源码调试' });
  const traffic = request => {
    const path = new URL(request.url()).pathname;
    if (path.startsWith(debug)) notes.requests.push(path);
  };
  page.on('request', traffic);
  result.phase = 'summary-split';
  for (const thread of [threads.first(), threads.last()]) {
    const resources = thread.getByRole('button', { name: '切换会话资源', exact: true });
    if (await resources.getAttribute('aria-expanded') !== 'true') await resources.click();
    await tab(thread, '调试').click();
    await expect(thread.getByRole('status').filter({ hasText: 'debug-ui.mjs:2' })).toBeVisible();
  }
  assert.equal(notes.subscriptions, 1);
  await tab(threads.first(), '文件').click();
  assert.equal(active.size, 1);
  result.phase = 'summary-reconnect';
  hold = true;
  disconnect();
  await expect.poll(() => !!release, { timeout: 20_000 }).toBe(true);
  await expect(summaries.getByRole('button')).toBeDisabled();
  release();
  await expect(summaries).toContainText('debug-ui.mjs:2');
  await tab(threads.last(), '文件').click();
  await expect.poll(() => active.size).toBe(0);
  page.off('request', traffic);
  await stop();
  await start(3);
  result.phase = 'summary-replacement';
  page.on('request', traffic);
  hold = true;
  release = undefined;
  await tab(threads.last(), '调试').click();
  await expect.poll(() => !!release).toBe(true);
  await expect(summaries.getByRole('button')).toBeDisabled();
  await expect(summaries).not.toContainText('debug-ui.mjs:2');
  release();
  await expect(summaries).toContainText('debug-ui.mjs:3');
  await expect(summaries.getByRole('button')).toBeEnabled();
  page.off('request', traffic);
  assert.deepEqual(notes.requests, []);
  assert.deepEqual(result.dap, []);
  await stop();
  await expect(summaries).toContainText('已退出');
  await tab(threads.last(), '文件').click();
  await expect.poll(() => active.size).toBe(0);
}
