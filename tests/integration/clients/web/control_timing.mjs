import { expect } from 'playwright/test';
import { planChatCalls, testControl } from '../../../support/e2e_control/browser_client.mjs';

const events = () => testControl({ action: 'events' });
const matches = (list, key, phase) => list.filter(event => event.operation_id === key && event.phase === phase);
const observation = async (key, phase) => {
  let found;
  await expect.poll(async () => {
    found = matches(await events(), key, phase);
    return found.length;
  }, { message: key + '/' + phase, intervals: [10, 20, 50], timeout: 10_000 }).toBe(1);
  return found[0];
};
const summary = samples => Object.fromEntries(Object.keys(samples[0].ms).map(key => {
  const times = samples.map(sample => sample.ms[key]).sort((a, b) => a - b);
  expect(times.every(Number.isFinite)).toBe(true);
  return [key, { p50: times[9], p95: times[18], max: times[19] }];
}));

export async function measureControls({ result, api, pages, section, session, threadRoot, control,
  responseAt, modelRequest, chooseInterrupt, controlEvents, run, turnFor, endpoint }) {
  const [, action, load] = process.env.BACKYARD_STEERING_SCENARIO.split('-');
  const pause = action === 'pause';
  const thread = session.thread_id, page = pages[0];
  const send = target => section(target).getByTestId('composer-send');
  const commandResponse = responseAt('/api/v1/jobs/control');
  const submit = content => api(threadRoot + '/messages', {
    operation_id: crypto.randomUUID().replaceAll('-', ''), message: { content },
    run: { mode: 'single_agent', agent_id: 'default', delivery: 'after_execution' },
  });
  const plan = responses => planChatCalls(session.session_id, thread, responses, 'fixture-chat', endpoint + '/chat/completions');
  const hold = async (operation_id, phase) => {
    const sendControl = action => testControl({ action, operation_id, phase });
    await sendControl('arm');
    const release = () => sendControl('release');
    run.addCleanup(phase + '-' + crypto.randomUUID(), release);
    return { wait: () => sendControl('acknowledged'), release };
  };
  const click = async () => {
    const request = page.waitForRequest(req => req.method() === 'POST' && new URL(req.url()).pathname === '/api/v1/jobs/control');
    await send(page).evaluate(button => button.addEventListener('click', () => {
      window.controlClicked = performance.timeOrigin + performance.now();
    }, { capture: true, once: true }));
    await send(page).click();
    const command = (await request).postDataJSON();
    expect(command.action).toBe(pause ? 'pause' : 'interrupt');
    return { operation: command.operation_id, clicked: await page.evaluate(() => window.controlClicked) };
  };
  const waitIdle = () => expect.poll(async () => (await api(control)).state).toBe('idle');
  const followup = async () => {
    const input = section(pages[1]).getByTestId('composer-input');
    await input.fill('显式续聊，核对提醒。');
    const accepted = pages[1].waitForResponse(responseAt(threadRoot + '/messages'));
    await input.press('Enter');
    expect((await accepted).ok()).toBe(true);
  };
  const calls = list => list.filter(event => event.phase === 'model.request_received').map(event => event.operation_id);
  const job = id => api('/api/v1/jobs/' + id);
  const read = id => ({ id, name: 'read_file', arguments: { path: 'README.md', max_lines: 1 } });
  const details = result.controlMeasurement = { action, load, samples: [], clock: 'Unix ms, same host' };

  if (!load) {
    result.phase = 'control-' + action;
    const [first, later] = await plan([{ label: 'original', text: '自然完成的结果。' },
      { label: 'successor', text: '后续请求完成。' }]);
    const frame = await hold(first, 'model.response_frame/1');
    const opened = await submit('核对控制与执行结算的顺序。');
    await frame.wait();
    const before = await api(control);
    await expect(send(page)).toHaveAttribute('aria-label', '暂停');
    await chooseInterrupt(send(page));
    if (action === 'natural') {
      const selected = await hold(before.execution_id, 'control.selected');
      const http = page.waitForResponse(commandResponse);
      const { operation } = await click();
      await selected.wait();
      details.selected = await observation(before.execution_id, 'control.selected');
      expect(details.selected.details.operation).toBe(operation);
      await frame.release();
      await expect.poll(async () => (await job(before.job_id)).status).toBe('completed');
      await selected.release();
      const receipt = await http;
      expect(receipt.status()).toBe(200);
      expect((await receipt.json()).data.interrupt_receipt).toEqual({ operation_id: operation, execution_id: before.execution_id });
      expect(matches(await events(), operation, 'control.cancelled')).toHaveLength(0);
      await Promise.all(pages.map(target => expect(turnFor(target, opened)).toContainText('自然完成的结果。')));
    } else {
      const registration = (await api('/api/gateway/workspaces')).items.find(item =>
        item.workspace_id === result.owner.workspace_id && item.gateway_id === result.owner.gateway_id);
      expect(registration.managed).toBe(true);
      const projection = await hold(before.execution_id, 'control.before_projection');
      const reminder = await hold(before.execution_id, 'control.before_reminder');
      const { operation } = await click();
      const signal = await observation(operation, 'control.cancelled');
      expect(signal.details.execution).toBe(before.execution_id);
      await Promise.all([projection.wait(), reminder.wait()]);
      const held = await events();
      for (const phase of ['control.before_projection', 'control.before_reminder'])
        expect(matches(held, before.execution_id, phase).map(item => item.pid)).toEqual([signal.pid]);
      // 专用进程在原展示提交之前直接 _exit，新的 Backend 仍由 Gateway 以原组身份启动。
      await projection.release();
      await expect.poll(() => {
        try { process.kill(signal.pid, 0); return true; }
        catch (error) { if (error.code === 'ESRCH') return false; throw error; }
      }, { timeout: 15_000 }).toBe(false);
      const started = await api('/api/gateway/workspaces/' + registration.workspace_id + '/runtime/start', {
        expected_backend_generation: registration.backend_generation, expected_workspace_ids: registration.affected_workspace_ids,
      });
      expect(started.status).toBe('started');
      expect(started.backend_generation).not.toBe(registration.backend_generation);
      details.crash = { signal, started };
      await Promise.all([frame.release(), reminder.release()]);
      await Promise.all(pages.map(async target => {
        await target.reload({ waitUntil: 'domcontentloaded' });
        // 用户打断的控制事实仍在，进程强退使在途请求的真实结果无法核实。
        await expect(turnFor(target, opened)).toContainText('执行丢失', { timeout: 30_000 });
        await expect(turnFor(target, opened)).toContainText('请求结果未知');
      }));
    }
    await waitIdle();
    const reply = await hold(later, 'model.response_frame/1');
    const explicit = Date.now();
    await followup();
    await reply.wait();
    details.followupToFrameMs = Date.now() - explicit;
    const wire = JSON.stringify((await modelRequest(later)).messages);
    details.reminders = wire.split('主动取消。').length - 1;
    if (details.crash) {
      const { event, operation, reminder } = details.crash.signal.details;
      expect(event).toBe('intr_' + operation);
      expect(wire.split(reminder)).toHaveLength(2);
    }
    expect(details.reminders).toBe(action === 'crash' ? 1 : 0);
    await reply.release();
    await Promise.all(pages.map(target => expect(section(target)).toContainText('后续请求完成。')));
    await waitIdle();
    expect(calls(await events())).toEqual([first, later]);
    return;
  }

  for (let index = 0; index < 20; index++) {
    const stage = ['model', 'tool', 'next'][index % 3];
    const sample = { stage, index };
    details.samples.push(sample);
    result.phase = 'control-' + load + '-' + index + '-prepare';
    const tool = 'control-' + index, warm = 'warm-' + index;
    const answer = '完成测量第' + index + '轮。';
    const planned = await plan([
      { label: warm, reasoning: '查看说明。', calls: [read(warm)] },
      { label: tool, calls: [read(tool)] },
      ...(pause ? [{ label: 'finish-' + index, text: answer }] : []),
    ]);
    const [first, second, last] = planned;
    const held = await hold(stage === 'model' ? second : tool, {
      model: 'model.response_frame/1', tool: 'control.read', next: 'control.return',
    }[stage]);
    const pressure = [];
    if (load === 'stream') pressure.push(await hold(first, 'control.stream'));
    if (load === 'diagnostics') pressure.push(await hold(first, 'control.diagnostic'), await hold(thread, 'control.subscription'));
    const start = (await events()).length;
    const opened = await submit('测量控制操作 ' + index);
    await held.wait();
    result.phase = 'control-' + load + '-' + index + '-pressure';
    if (load === 'rollout') {
      pressure.push(await hold(second, 'control.full'));
      await api(control + '&test_pressure=' + second);
    }
    await Promise.all(pressure.map(item => item.wait()));
    if (load === 'rollout') {
      sample.window = (await observation(second, 'control.full')).details;
      expect(sample.window.count).toBe(sample.window.capacity);
    }
    const before = await api(control);
    expect(before.execution_id).toBeTruthy();
    if (index === 0 && !pause) await chooseInterrupt(send(page));
    await expect(send(page)).toHaveAttribute('aria-label', pause ? '暂停' : '打断');
    // 实时流用 user-interrupted，无残缺正文的历史轮用 cancelled。两者都须有原执行的取消广播及 Job 终态。
    const cancelled = '[data-status-kind="user-interrupted"], [data-status-kind="cancelled"]';
    // 在点击前记录两个实际渲染根首次出现终态的时刻，避免等待 HTTP 或轮询带来的偏差。
    await Promise.all(pages.map(target => (pause ? send(target) : section(target).locator('.native-thread-conversation'))
      .evaluate((element, { pause, turn, cancelled }) => {
      const root = element.getRootNode();
      window.controlDisplayed = null;
      const observer = new MutationObserver(() => {
        const displayed = pause
          ? root.querySelector('[data-testid="composer-send"]')?.getAttribute('aria-label') === '继续'
          : root.querySelector(`.chat-turn[data-turn-id="${turn}"]`)?.querySelector(cancelled);
        if (displayed) {
          window.controlDisplayed = performance.timeOrigin + performance.now();
          observer.disconnect();
        }
      });
      observer.observe(root, { subtree: true, childList: true, characterData: true, attributeFilter: ['aria-label', 'data-status-kind'] });
    }, { pause, turn: opened.turn_id, cancelled })));
    const offset = controlEvents.length;
    result.phase = 'control-' + load + '-' + index + '-effect';
    const receipt = page.waitForResponse(commandResponse);
    Object.assign(sample, await click());
    const signal = await observation(sample.operation, pause ? 'control.gated' : 'control.cancelled');
    const times = Object.assign(sample, signal.details);
    expect(times.received).toBeGreaterThanOrEqual(times.clicked);
    expect(times.execution).toBe(before.execution_id);
    expect(times.committed).toBeGreaterThanOrEqual(times.storeStart);
    expect(times.effective).toBeGreaterThanOrEqual(times.committed);
    const blocked = (await events()).slice(start);
    expect(calls(blocked)).toEqual([first, second]);
    expect(matches(blocked, tool, 'control.read')).toHaveLength(stage === 'model' ? 0 : 1);
    result.phase = 'control-' + load + '-' + index + '-settle';
    sample.released = Date.now();
    await Promise.all([...pressure, held].map(item => item.release()));
    const http = await receipt;
    expect(http.status()).toBe(200);
    const envelope = await http.json();
    expect(envelope.request_id).toBe(http.headers()['x-request-id']);
    sample.request = envelope.request_id;
    if (pause) expect(envelope.data.advancement_paused).toBe(true);
    else expect(envelope.data.interrupt_receipt.execution_id).toBe(before.execution_id);
    const stopped = await observation(before.job_id, pause ? 'control.quiet' : 'control.terminal');
    if (!pause) expect(stopped.details.status).toBe('cancelled');
    const visible = await Promise.all(pages.map(async target => {
      if (pause) await expect(send(target)).toHaveAttribute('aria-label', '继续');
      else await expect(turnFor(target, opened).locator(cancelled)).toBeVisible();
      const at = await target.evaluate(() => window.controlDisplayed);
      expect(at).toBeGreaterThan(times.clicked);
      return at;
    }));
    const state = pause ? 'paused' : 'idle';
    const arrived = client => controlEvents.slice(offset).find(item =>
      item.client === client && item.thread === thread && item.state === state)?.at;
    await expect.poll(() => [0, 1].every(client => Boolean(arrived(client)))).toBe(true);
    sample.ms = { clickToReceive: times.received - times.clicked, receiveToCommit: times.committed - times.received,
      store: times.committed - times.storeStart, commitToEffect: times.effective - times.committed,
      effectToStop: stopped.details.ms - times.effective, commitToFirstState: arrived(0) - times.committed,
      commitToPeerState: arrived(1) - times.committed, commitToFirstDisplay: visible[0] - times.committed,
      commitToPeerDisplay: visible[1] - times.committed };
    const quiet = (await events()).slice(start);
    expect(matches(quiet, warm, 'control.read')).toHaveLength(1);
    expect(matches(quiet, warm, 'control.return')).toHaveLength(1);
    expect(calls(quiet)).toEqual([first, second]);
    expect(matches(quiet, tool, 'control.read')).toHaveLength(stage === 'model' ? 0 : 1);
    if (pause) {
      result.phase = 'control-' + load + '-' + index + '-resume';
      const resumed = pages[1].waitForResponse(commandResponse);
      const startResume = Date.now();
      await send(pages[1]).click();
      expect((await resumed).status()).toBe(200);
      await Promise.all(pages.map(target => expect(turnFor(target, opened)).toContainText(answer)));
      sample.ms.resumeToFinal = Date.now() - startResume;
      expect((await modelRequest(last)).messages.filter(message => message.role === 'tool' && message.tool_call_id === tool)).toHaveLength(1);
    }
    await waitIdle();
    const final = (await events()).slice(start);
    expect(calls(final)).toEqual(planned);
    expect(matches(final, tool, 'control.read')).toHaveLength(pause || stage !== 'model' ? 1 : 0);
    if (load === 'rollout') expect((await observation(second, 'control.drained')).details.count).toBe(sample.window.capacity);
  }
  details.summary = summary(details.samples);
}
