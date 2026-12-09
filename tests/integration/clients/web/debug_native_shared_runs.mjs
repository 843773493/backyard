import assert from 'node:assert/strict';
import { performance } from 'node:perf_hooks';
import { expect } from 'playwright/test';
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

export async function inspectSharedRuns({ api, browser, baseUrl, page, result, owner, workspaceName, sessionsRow, replay }) {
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
  const started = performance.now();
  await pane.create(workspaceNameInUI, 'debug-ui.mjs');
  const quick = page.locator('.quick-input-widget');
  const input = quick.locator('input').first();
  let configuration;
  await expect.poll(async () => {
    configuration = (await api(configurations, {}, owner)).find(item => item.name === workspaceNameInUI);
    return configuration?.name;
  }).toBe(workspaceNameInUI);
  result.workspaceCreateMs = performance.now() - started;
  const configurationId = configuration.configuration_id;
  const runRoute = `/api/v1/debug/node/runs/current?configuration_id=${configurationId}`;
  const startRoute = `/api/v1/debug/node/configurations/${configurationId}/start`;
  const root = (await api('/api/v1/workspace/files/roots', {}, owner)).workspace_uri;

  result.phase = 'workspace-native-breakpoint';
  await page.keyboard.press('Control+p');
  await input.fill(root + '/debug-ui.mjs');
  await quick.getByText('打开链接', { exact: true }).click();
  const monaco = page.locator('.editor-instance .monaco-editor:visible');
  await expect(monaco.locator('.view-lines')).toContainText('const state');
  await monaco.locator('.view-lines').click();
  await page.keyboard.press('Control+g');
  await input.fill(':3');
  await input.press('Enter');
  await page.keyboard.press('F9');
  const read = () => api(`${configurations}/${configurationId}`, {}, owner);
  assert.equal((await read()).breakpoints.length, 0);
  await chooseWorkspace(page, workspaceNameInUI, '选中以编辑断点');
  await expect(quick).not.toBeVisible();
  // 等待真正具备写资格的 gutter，不把完成命令回执或加载占位当可用。
  await monaco.locator('.margin-view-overlays > div').nth(2).hover({ position: { x: 4, y: 4 } });
  await expect(monaco.locator('.glyph-margin-widgets .codicon-debug-hint')).toBeVisible();
  const patch = page.waitForResponse(response => response.request().method() === 'PATCH'
    && new URL(response.url()).pathname === `/api/v1/debug/node/configurations/${configurationId}/breakpoints`);
  await monaco.locator('.glyph-margin-widgets .codicon-debug-hint').click();
  const update = await patch;
  assert.equal(update.status(), 200, await update.text());
  assert.equal((await read()).breakpoints[0].line, 3);
  const originalThread = await observeThread();
  assert.equal(originalThread.status, 'idle');
  assert.notEqual(originalThread.active_configuration_id, configurationId);
  assert.equal(originalThread.breakpoints.length, 0);

  result.phase = 'workspace-native-start';
  const launch = page.waitForResponse(response => new URL(response.url()).pathname === startRoute);
  await chooseWorkspace(page, workspaceNameInUI, '启动或附加');
  const launchReply = await launch;
  assert.equal(launchReply.status(), 200, await launchReply.text());
  const receipt = await launchReply.json();
  assert.equal(launchReply.headers()['x-request-id'], receipt.request_id);
  const first = receipt.data;
  assert.equal(first.session_id ?? null, null);
  assert.equal(first.thread_id ?? null, null);
  await waitPause(first.run_id, 3);
  const afterDuplicate = await api(`${startRoute}?expected_revision=${(await read()).revision}`, { method: 'POST' }, owner);
  assert.equal(afterDuplicate.run_id, first.run_id);
  assert.equal((await observeThread()).status, 'idle');

  result.phase = 'workspace-agent-attach-step';
  const shared = await executeAgent(JSON.parse(JSON.stringify(replay.workspace).replaceAll('WORKSPACE_RUN_REFERENCE', first.run_id)),
    '找到工作区运行并显式附加，读取变量后单步。', 'debug-native-workspace-');
  const workspaceResults = shared.calls;
  assert(workspaceResults['debug-native-workspace-1'].runs.some(item => item.runReference === first.run_id && item.source === 'workspace'));
  assert.equal(workspaceResults['debug-native-workspace-2'].selected.runReference, first.run_id);
  assert(workspaceResults['debug-native-workspace-3'].variables.some(item => item.name === 'state'));
  assert.equal(workspaceResults['debug-native-workspace-4'].state.run_id, first.run_id);
  assert.equal(workspaceResults['debug-native-workspace-5'].selected, null);
  await waitPause(first.run_id, 4);
  result.workspaceRun = { runId: first.run_id, configurationId, requestId: receipt.request_id,
    duplicateReused: true, actorResults: workspaceResults };

  result.phase = 'agent-start-thread-native-attach';
  const draft = await api('/api/v1/debug/node/configurations', { method: 'POST', body: {
    session_id: owner.sessionId, thread_id: owner.threadId, name: workspaceNameInUI,
    script_path: 'debug-ui.mjs', working_directory: '.', breakpoints: [{ path: 'debug-ui.mjs', line: 2 }],
  } }, owner);
  const threadRun = await executeAgent(JSON.parse(JSON.stringify(replay.thread).replaceAll('THREAD_CONFIGURATION_REFERENCE',
    draft.active_configuration_id)), '在当前 Thread 从已保存的调试配置启动。', 'debug-native-thread-');
  const paused = await observeThread();
  assert.equal(threadRun.calls['debug-native-thread-1'].state.run_id, paused.run_id);
  assert.equal(paused.status, 'paused');
  assert.equal(paused.call_stack[0].line, 2);
  assert.notEqual(paused.run_id, first.run_id);
  const threadConfiguration = (await api(`/api/v1/debug/node/configurations/${draft.active_configuration_id}?${exactThread}`, {}, owner));
  assert.equal(threadConfiguration.breakpoints[0].line, 2);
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
      const thread = client.locator(`section.boxteam-thread[data-thread-id="${owner.threadId}"]`);
      await thread.getByTestId('composer-input').click();
      if (fromSummary) {
        const resources = thread.getByRole('button', { name: '切换会话资源', exact: true });
        if (await resources.getAttribute('aria-expanded') !== 'true') await resources.click();
        await thread.getByRole('tab', { name: '调试', exact: true }).click();
        const summary = thread.getByRole('region', { name: 'Node 源码调试' });
        await expect(summary.getByRole('status')).toContainText(workspaceNameInUI);
        await expect(summary.getByRole('status')).toContainText('debug-ui.mjs:2');
        const subscription = summaries.find(request => {
          const { searchParams } = new URL(request.url);
          return searchParams.get('session_id') === owner.sessionId && searchParams.get('thread_id') === owner.threadId
            && request.headers['x-boxteam-workspace-id'] === owner.workspaceId
            && request.headers['x-boxteam-target-gateway-id'] === owner.gatewayId;
        });
        assert(subscription, '会话右栏必须观察当前 Thread，而不是同文件的工作区运行');
        assert.equal(await summary.getByRole('button').count(), 1, '右栏只留原生入口');
        await summary.getByRole('button', { name: '在运行和调试中打开' }).click();
      } else {
        const attach = await openAction(client, '附加到 Thread 调试运行…');
        await attach.getByText(workspaceNameInUI, { exact: true }).click();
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
  assert.equal(stillPaused.configuration_revision, paused.configuration_revision);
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
  const reattachStart = frames.length;
  await chooseWorkspace(page, workspaceNameInUI, '附加已有运行');
  await expect.poll(() => frames.slice(reattachStart).findLast(item => item.channel === workspaceChannel
    && item.direction === 'in' && item.value.command === 'stackTrace' && item.value.success)
    ?.value.body.stackFrames[0]?.line).toBe(4);
  await expect(page.locator('.debug-toolbar .codicon-debug-step-over:visible')).toBeVisible();
  await page.locator('.debug-toolbar .debug-stop-actions.codicon-chevron-down:visible').click();
  await page.getByRole('menuitem', { name: /^停止(?:$| )/ }).click();
  await expect.poll(async () => (await api(runRoute, {}, owner)).status, { timeout: 15_000 }).toBe('exited');
  result.workspaceExited = true;
  result.nativeCollaboration = { threadRunId: paused.run_id, threadPid: paused.pid,
    breakpointWritesAtAttach: writes.length, retainedAfterWindowClosed: true, concurrentWorkspaceRun: true };
}
