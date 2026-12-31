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
  responseAt, modelRequest, chooseInterrupt, controlEvents, run, turnFor, checkControlContrast, artifact, endpoint }) {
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

  if (load === 'tools' || load === 'overlap') {
    const overlap = load === 'overlap';
    result.phase = 'control-pause-tools';
    const ids = ['control-a', 'control-b', 'control-c', 'control-d', 'control-e'];
    const gates = await Promise.all(ids.slice(0, 2).map(id => hold(id, 'control.read')));
    const tools = ids.map((id, index) => {
        if (index === 2) return {id, name: 'write_file', arguments: {file_path: 'pause-once.txt', content: 'once'}};
        const call = read(id);
        call.arguments.timeout_ms = 30000;
        return call;
    });
    const answer = '五项工具都已结算。';
    const requests = overlap ? await testControl({
      action: 'plan_responses', session_id: session.session_id, thread_id: thread, model: 'fixture-responses',
      url: endpoint + '/responses', outputs: [
        tools.map(call => ({type: 'function_call', id: 'fc-' + call.id, call_id: call.id, name: call.name,
          status: 'completed', arguments: JSON.stringify(call.arguments)})),
        [{type: 'message', id: 'msg-final', role: 'assistant', status: 'completed',
          content: [{type: 'output_text', text: answer, annotations: []}]}],
      ],
    }) : await plan([{label: 'five-tools', calls: tools}, {label: 'after-tools', text: answer}]);
    const tail = overlap ? await hold(requests[0], 'model.response_frame/14') : null;
    await submit('同时读取两次，再执行写入和后续两次读取。');
    await Promise.all(gates.map(gate => gate.wait()));
    if (tail) {
      await tail.wait();
      result.phase = 'overlap-two-running';
      await expect(send(page)).toHaveAttribute('aria-label', '暂停');
      await send(page).click();
      for (const target of pages) await expect(section(target)).toContainText('正在暂停，等待模型和 2 个工具结束');
      const previous = await api(control);
      if (!pause) {
        result.phase = 'overlap-interrupt';
        await send(page).click({button: 'right'});
        const menu = page.getByRole('menu', {name: '执行控制', exact: true});
        const receipt = page.waitForResponse(commandResponse);
        await menu.getByRole('menuitem', {name: '打断', exact: true}).click();
        const stopped = await (await receipt).json();
        details.interruptResponse = stopped;
        expect(stopped.data, JSON.stringify(stopped)).toBeTruthy();
        expect(stopped.data.interrupt_receipt.execution_id).toBe(previous.execution_id);
        details.interruption = stopped.data.interrupt_receipt;
        await Promise.all([...gates, tail].map(gate => gate.release()));
        await waitIdle();
        for (const target of pages) {
          await expect(section(target).locator('[data-status-kind="user-interrupted"], [data-status-kind="cancelled"]').first()).toBeVisible();
        }
        const finished = await events();
        expect(calls(finished)).toEqual(requests.slice(0, 1));
        for (const id of ids.slice(2)) expect(matches(finished, id, 'control.return')).toHaveLength(0);
        return;
      }
      await send(pages[1]).click();
      await expect(send(page)).toHaveAttribute('aria-label', '暂停');
      await gates[0].release();
      await observation(ids[0], 'control.return');
      details.previous = previous;
    }
    await expect(send(page)).toHaveAttribute('aria-label', '暂停');
    await send(page).click();
    for (const target of pages) {
      await expect(section(target)).toContainText(overlap ? '正在暂停，等待模型和 1 个工具结束' : '正在暂停，等待 2 个工具结束');
      await expect(send(target)).toHaveAttribute('aria-label', '继续');
    }
    const group = section(page).locator('.chat-activity-group').last();
    const heading = group.locator(':scope > button');
    if (await heading.getAttribute('aria-expanded') !== 'true') await heading.press('Enter');
    const rows = group.locator('.chat-tool-row');
    if (tail) {
      result.phase = 'overlap-four';
      await expect(rows).toHaveCount(4);
      await expect(rows.filter({hasText: '等待执行'})).toHaveCount(1);
      await expect(rows.filter({hasText: '参数生成中'})).toHaveCount(1);
      await expect(group.locator('.is-complete .chat-live-activity-duration')).toHaveCount(1);
      await expect(group.locator('.is-active .chat-live-activity-duration')).toHaveCount(1);
      await expect(heading).toContainText('工具 4');
      details.four = await heading.innerText();
      await page.screenshot({path: artifact('tools-four.png')});
      await tail.release();
    }
    await expect(rows).toHaveCount(5);
    await expect(rows.filter({ hasText: '等待执行' })).toHaveCount(3);
    await expect(group.locator('.is-active .chat-live-activity-duration')).toHaveCount(overlap ? 1 : 2);
    await expect(group.locator('.is-declared .chat-live-activity-duration')).toHaveCount(0);
    if (tail) {
      await expect(heading).toContainText('工具 5');
      details.five = await heading.innerText();
    }
    if (!overlap) await gates[1].release();
    for (const target of pages) await expect(section(target)).toContainText('正在暂停，等待 1 个工具结束');
    details.handoff = await heading.innerText();
    await expect(heading).toHaveAttribute('aria-expanded', 'true');
    await expect(group.locator('.is-active .chat-live-activity-duration')).toHaveCount(1);
    await expect(group.locator('.is-complete .chat-live-activity-duration')).toHaveCount(1);
    // 重开观察端只有快照，没有亲历本次开始的单调时钟样本。另一端的计时不得中断。
    const observer = pages[1];
    await observer.reload({ waitUntil: 'domcontentloaded' });
    await expect(section(observer)).toContainText('正在暂停，等待 1 个工具结束', {timeout: 30000});
    const restored = section(observer).locator('.chat-activity-group').last();
    const toggle = restored.locator(':scope > button');
    await expect(toggle).toBeVisible();
    if (await toggle.getAttribute('aria-expanded') !== 'true') await toggle.press('Enter');
    await expect(restored.locator('.chat-tool-row')).toHaveCount(5);
    await expect(restored.locator('.chat-tool-row.is-active')).toHaveCount(1);
    await expect(restored.locator('.is-active .chat-live-activity-duration')).toHaveCount(0);
    await expect(restored.locator('.is-complete .chat-live-activity-duration')).toHaveCount(1);
    await expect(group.locator('.is-active .chat-live-activity-duration')).toHaveCount(1);
    await observer.screenshot({path: artifact('tools-reopened.png')});
    await gates[overlap ? 1 : 0].release();
    for (const target of pages) {
      await expect(section(target)).toContainText('已暂停 · 3 个工具等待执行');
      await expect(section(target)).toContainText('已完成 2 · 等待 3');
    }
    const clock = section(page).locator('.chat-activity-duration-text').first();
    const frozen = await clock.innerText();
    const paused = await api(control);
    expect(paused.state).toBe('paused');
    expect(paused.paused_at).toBeTruthy();
    if (overlap) {
      expect(details.previous.pause_id).toBeTruthy();
      expect(paused.pause_id).not.toBe(details.previous.pause_id);
      const rejected = await api(control, {action:'resume', expected_execution_id:paused.execution_id,
        expected_pause_id:details.previous.pause_id}).then(value => ({value}), error => String(error));
      details.oldResume = rejected;
      expect(rejected).toContain('\"status\":409');
      expect((await api(control)).pause_id).toBe(paused.pause_id);
    }
    const quiet = await events();
    expect(calls(quiet)).toEqual(requests.slice(0, 1));
    for (const id of ids.slice(2)) expect(matches(quiet, id, 'control.return')).toHaveLength(0);
    const fixed = group.locator('.is-complete .chat-live-activity-duration');
    await expect(fixed).toHaveCount(2);
    const settledTimes = await fixed.allTextContents();
    await page.bringToFront();
    await page.screenshot({path: artifact('tools-paused.png')});
    await checkControlContrast('tools-paused', '.backyard-react-surface >> .chat-activity-group, .composer-actions');
    await page.setViewportSize({width: 830, height: 760});
    await expect(group).toBeVisible();
    await page.screenshot({path: artifact('tools-paused-narrow.png')});
    expect(await group.evaluate(node => node.scrollWidth - node.clientWidth)).toBeLessThanOrEqual(1);
    await expect(fixed).toHaveText(settledTimes);
    expect(await clock.innerText()).toBe(frozen);
    await send(pages[1]).press('Enter');
    await Promise.all(pages.map(target => expect(section(target)).toContainText('五项工具都已结算。')));
    await waitIdle();
    const finished = await events();
    expect(calls(finished)).toEqual(requests);
    const received = await modelRequest(requests[1]);
    const replies = overlap ? received.input.filter(item => item.type === 'function_call_output')
      .map(item => ({tool_call_id: item.call_id, content: item.output})) : received.messages.filter(item => item.role === 'tool');
    expect(replies.map(item => item.tool_call_id)).toEqual(ids);
    for (const id of ids) expect(matches(finished, id, 'control.return')).toHaveLength(1);
    expect(JSON.parse(replies[2].content).status).toBe('success');
    details.paused = paused;
    details.frozen = frozen;
    details.completed = replies.map(item => item.tool_call_id);
    return;
  }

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
