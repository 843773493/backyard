import assert from 'node:assert/strict';
import { writeFile } from 'node:fs/promises';
import { chromium } from 'playwright';
import { expect } from 'playwright/test';
import { observeRealtime } from '../../../../support/workbench/realtime.mjs';
import { selectPluginScope, waitForPluginWorkbench } from '../../../../support/workbench/service_plugin_controls.mjs';

const input = JSON.parse(process.env.BACKYARD_PLUGIN_OBSERVATION_INPUT);
const report = { phase: 'initialization', subscriptions: [], events: [], http: [], errors: [] };
const browser = await chromium.launch({ executablePath: process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH, headless: true });
const observationPath = '/api/gateway/service-plugins/stream.probe/streams/services/events/observations/state/events';
const editorSelector = '.service-plugin-editor[data-package-id="stream.probe"]:visible';
const output = editor => editor.locator('[data-plugin-observation-id="state"] pre');
const lag = { stopAck: false, holdSnapshot: false };

async function open(label) {
  const context = await browser.newContext({ viewport: { width: 1640, height: 1000 } });
  const page = await context.newPage();
  if (label === 'B') await page.routeWebSocket('**/api/gateway/realtime', socket => {
    const server = socket.connectToServer();
    const observations = new Set();
    socket.onMessage(message => {
      assert.equal(typeof message, 'string');
      const frame = JSON.parse(message);
      const id = frame.subscription_id;
      if (frame.type === 'subscribe' && frame.path === observationPath) observations.add(id);
      if (frame.type === 'ack' && observations.has(id) && lag.stopAck) return;
      server.send(message);
    });
    server.onMessage(message => {
      assert.equal(typeof message, 'string');
      const frame = JSON.parse(message);
      if (observations.has(frame.subscription_id)) {
        if (frame.type === 'error' || frame.type === 'end') {
          observations.delete(frame.subscription_id);
          if (lag.stopAck && frame.status === 504) {
            lag.stopAck = false;
            report.slowObserver = { subscriptionId: frame.subscription_id, status: frame.status };
          }
        }
        if (lag.holdSnapshot && frame.event === 'snapshot') {
          lag.holdSnapshot = false;
          lag.deliverLate = () => socket.send(message);
          return;
        }
      }
      socket.send(message);
    });
  });
  page.on('pageerror', error => report.errors.push([label, error.message]));
  page.on('request', request => {
    const url = new URL(request.url());
    if (url.pathname.startsWith('/api/')) report.http.push([label, report.phase, request.method(), url.pathname]);
  });
  const monitor = observeRealtime(page, {
    subscribe: req => {
      if (new URL(req.url).pathname === observationPath) report.subscriptions.push([label, report.phase, req.path]);
    },
    data: (req, frame) => {
      if (new URL(req.url).pathname === observationPath && frame.type === 'event') {
        const { padding, ...value } = frame.data;
        report.events.push([label, frame.event, value, padding?.length ?? 0]);
      }
    },
  });
  await page.goto(input.baseUrl, { waitUntil: 'domcontentloaded' });
  await waitForPluginWorkbench(page);
  await page.evaluate(() => globalThis.workbench.commands.executeCommand('workbench.view.extensions'));
  await selectPluginScope(page, 'gateway');
  await page.locator('.service-plugin-packages-view').getByRole('listitem', { name: '服务流', exact: true }).click();
  const editor = page.locator(editorSelector);
  await editor.locator('.service-plugin-diagnostics > summary').click();
  await expect(output(editor)).toContainText(input.instanceId, { timeout: 12_000 });
  return { context, page, editor, monitor };
}

async function api(page, path, payload) {
  return page.evaluate(async ({ path, payload }) => {
    const credential = await (await fetch('/api/gateway/auth/local-credential')).json();
    const response = await fetch(path, { method: 'POST',
      headers: { 'X-Local-Token': credential.data.token, 'Content-Type': 'application/json' },
      body: JSON.stringify(payload),
    });
    if (!response.ok) throw new Error(await response.text());
    return response.json();
  }, { path, payload });
}

const number = (label, values = report.subscriptions) => values.filter(([name]) => label === name).length;
const counts = monitor => [...monitor.active.keys()].filter(req => new URL(req.url).pathname === observationPath).length;

try {
  const left = await open('A');
  const right = await open('B');
  assert.equal(number('A'), 1);
  assert.equal(number('B'), 1);
  report.phase = 'split';
  await right.page.evaluate(() => globalThis.workbench.commands.executeCommand('workbench.action.splitEditorRight'));
  await expect(right.editor).toHaveCount(2);
  // 分屏沿用原编辑器的诊断展开状态，两份视图应共用一个订阅。
  await expect(right.editor.locator('.service-plugin-diagnostics[open]')).toHaveCount(2);
  for (const editor of await right.editor.all()) await expect(output(editor)).toContainText(input.instanceId);
  assert.equal(number('B'), 1);
  assert.equal(counts(right.monitor), 1);

  report.phase = 'idle';
  const idleStarted = performance.now();
  await new Promise(resolve => setTimeout(resolve, 61_000));
  report.idleMs = performance.now() - idleStarted;
  assert.deepEqual(report.subscriptions.filter(([, phase]) => phase === 'idle'), []);
  assert.deepEqual(report.http.filter(([, phase, , path]) => phase === 'idle' && path.includes('/service-plugins/')), []);

  report.phase = 'update';
  const advance = instance => '/api/gateway/service-plugins/stream.probe/streams/instances/'
    + instance + '/services/events/stream/advance?package_version=1.0.0';
  await api(left.page, advance(input.instanceId), {});
  await expect(output(left.editor)).toContainText('"revision": 1');
  for (const editor of await right.editor.all()) await expect(output(editor)).toContainText('"revision": 1');

  const restart = async (revision, instanceId) => {
    const operationId = crypto.randomUUID();
    const result = await api(left.page, '/api/gateway/service-plugins/restart', {
      gateway_id: input.gatewayId, package_id: 'stream.probe', package_version: '1.0.0',
      plugin_id: 'streams', revision, operation_id: operationId, expected_instance_id: instanceId,
    });
    assert.equal(result.data.gateway_id, input.gatewayId);
    assert.equal(result.data.operation_id, operationId);
    return result;
  };
  report.phase = 'replace';
  const replacement = await restart(input.revision, input.instanceId);
  const next = replacement.data.instance.instance_id;
  assert.notEqual(next, input.instanceId);
  await expect(output(left.editor)).toContainText(next, { timeout: 15_000 });
  for (const editor of await right.editor.all()) await expect(output(editor)).toContainText(next);
  assert.equal(counts(right.monitor), 1);
  assert.equal(counts(left.monitor), 1);

  report.phase = 'slow-consumer';
  const slowStart = number('B');
  lag.stopAck = true;
  for (let revision = 1; revision <= 24; revision++) {
    await api(left.page, advance(next) + '&padded=true', {});
    await expect(output(left.editor)).toContainText(`"revision": ${revision},`);
  }
  await expect.poll(() => report.slowObserver?.status, { timeout: 45_000 }).toBe(504);
  await expect.poll(() => number('B'), { timeout: 15_000 }).toBe(slowStart + 1);
  await api(left.page, advance(next), {});
  for (const editor of await right.editor.all()) await expect(output(editor)).toContainText('"revision": 25');
  assert.equal(counts(right.monitor), 1);

  report.phase = 'replace-in-flight';
  for (const editor of await right.editor.all()) await editor.locator('.service-plugin-diagnostics[open] > summary').click();
  await expect.poll(() => counts(right.monitor)).toBe(0);
  lag.holdSnapshot = true;
  await right.editor.locator('.service-plugin-diagnostics:not([open]) > summary').first().click();
  await expect.poll(() => Boolean(lag.deliverLate)).toBe(true);
  const replaced = await restart(replacement.data.revision, next);
  const finalInstance = replaced.data.instance.instance_id;
  assert.notEqual(finalInstance, next);
  const activeOutput = right.editor.locator('.service-plugin-diagnostics[open] [data-plugin-observation-id="state"] pre');
  await expect(activeOutput).toContainText(finalInstance, { timeout: 15_000 });
  await activeOutput.evaluate((node, previousInstance) => {
    const appeared = records => records.some(record => record.removedNodes.length
      && [...record.removedNodes].some(value => value.textContent?.includes(previousInstance)));
    let accepted = false;
    const observer = new MutationObserver(records => { accepted ||= appeared(records); });
    observer.observe(node, { childList: true });
    globalThis.latePluginSnapshotAccepted = () => accepted || appeared(observer.takeRecords());
  }, next);
  lag.deliverLate();
  await api(left.page, advance(finalInstance), {});
  await expect(activeOutput).toContainText('"revision": 1');
  await expect(activeOutput).toContainText(finalInstance);
  assert.equal(await right.page.evaluate(() => globalThis.latePluginSnapshotAccepted()), false);
  report.discardedLateSnapshot = true;

  report.phase = 'close-peer';
  await left.context.close();
  await api(right.page, advance(finalInstance), {});
  await expect(activeOutput).toContainText('"revision": 2');
  assert.equal(counts(right.monitor), 1);
  assert(report.subscriptions.every(([, , path]) => path === observationPath));
  assert.deepEqual(report.http.filter(([, , , path]) => path.includes('/observations/')), []);
  report.phase = 'complete';
} finally {
  await writeFile(input.result, JSON.stringify(report, null, 2));
  await browser.close();
}
