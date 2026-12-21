import { appendFile, rename, writeFile } from 'node:fs/promises';
import { chromium } from 'playwright';
import { expect } from 'playwright/test';
import { observeRealtime } from '../../../support/workbench/realtime.mjs';

const { base, logFile, artifacts } = JSON.parse(process.env.BACKYARD_STREAMING_HISTORY_TEST);
const result = { phase: 'initialization', pageErrors: [] };
const browser = await chromium.launch({ executablePath: process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH,
  headless: true, args: ['--no-sandbox', '--disable-dev-shm-usage'] });
const context = await browser.newContext({ viewport: { width: 1400, height: 920 }, reducedMotion: 'reduce' });
const page = await context.newPage();
page.on('pageerror', error => result.pageErrors.push(error.message));
let socket;
let reconnectGate;
await page.routeWebSocket('**/api/gateway/realtime', async route => {
  socket = route;
  if (reconnectGate) await reconnectGate;
  route.connectToServer();
});
const observe = target => {
  const snapshots = new Map();
  observeRealtime(target, {
    data(_request, frame) {
      if (frame.event !== 'snapshot' || !frame.data?.log_id) return;
      const logId = frame.data.log_id;
      if (!snapshots.has(logId)) snapshots.set(logId, []);
      snapshots.get(logId).push(frame.data);
    },
  });
  return (logId = 'gateway:launcher') => snapshots.get(logId) ?? [];
};
const snapshotsFor = observe(page);
try {
  await page.goto(base, { waitUntil: 'domcontentloaded' });
  await page.waitForFunction(() => !!globalThis.workbench?.commands?.executeCommand);
  const credential = await (await page.request.get(new URL('/api/gateway/auth/local-credential', base).href)).json();
  const credentials = { 'X-Local-Token': credential.data.token };
  const api = async (path, data) => {
    const url = new URL(path, base).href;
    const response = data === undefined ? await page.request.get(url, { headers: credentials })
      : await page.request.post(url, { data, headers: credentials });
    expect(response.status()).toBe(200);
    const body = await response.json();
    expect(body.request_id).toBe(response.headers()['x-request-id']);
    return body;
  };
  const health = await api('/api/gateway/health');
  const directory = await api('/api/gateway/workspaces');
  const workspace = await api('/api/v1/workspace');
  expect(directory.data.active_workspace.workspace_id).toBe(workspace.data.workspace_id);
  result.bootstrap = [health.request_id, directory.request_id, workspace.request_id];
  const command = (id, ...args) => page.evaluate(({ id, args }) => globalThis.workbench.commands.executeCommand(id, ...args), { id, args });
  result.phase = 'streaming-output-history';
  const source = { gateway_id: health.data.gateway_id, log_id: 'gateway:launcher' };
  const tag = `HISTORY_${Date.now()}`;
  const record = (message, level = 'INFO') =>
    `2026-11-29T08:30:00.000Z [${level}] service=gateway pid=1 runtime_instance_id=fixture logger=fixture.${level.toLowerCase()} ${message}\n`;
  await appendFile(logFile, Array.from({ length: 1200 }, (_, index) =>
    record(`${tag}_${index.toString().padStart(4, '0')} ${'文x'.repeat(52)}`)).join(''));
  const outputLog = target => target.locator('.output-view .view-lines');
  const historyRequests = [];
  const diagnosticsRequests = [];
  page.on('request', request => {
    const path = new URL(request.url()).pathname;
    if (path.startsWith('/api/gateway/diagnostics')) diagnosticsRequests.push(path);
    if (path === '/api/gateway/diagnostics/logs/history') historyRequests.push(request);
  });
  const secondContext = await browser.newContext({ viewport: { width: 680, height: 810 }, reducedMotion: 'reduce' });
  const other = await secondContext.newPage();
  const otherSnapshotsFor = observe(other);
  await other.goto(base, { waitUntil: 'domcontentloaded' });
  await other.waitForFunction(() => !!globalThis.workbench?.commands?.executeCommand);
  const open = target => expect(async () => {
    let pending = false;
    try {
      await target.evaluate(source => globalThis.workbench.commands.executeCommand('backyard.output.openLog', source), source);
    } catch (error) {
      if (!error.message.includes("command 'backyard.output.openLog' not found")) throw error;
      pending = true;
    }
    expect(pending).toBe(false);
  }).toPass({ timeout: 12_000 });
  await Promise.all([
    open(page), open(other),
  ]);
  await expect(outputLog(page)).toContainText(`${tag}_1199`);
  await expect(outputLog(other)).toContainText(`${tag}_1199`);
  const snapshots = snapshotsFor();
  const otherSnapshots = otherSnapshotsFor();
  const latest = snapshots.at(-1).position.range;
  expect(otherSnapshots.at(-1).position.observation_id).toBe(snapshots.at(-1).position.observation_id);
  const older = page.getByRole('button', { name: '加载更早的日志', exact: true });
  const startedPage = performance.now();
  const historyResponse = page.waitForResponse(response => new URL(response.url()).pathname === '/api/gateway/diagnostics/logs/history');
  await expect(older).toBeVisible();
  result.initialDiagnosticsHttp = diagnosticsRequests.length;
  await command('backyard.output.focus');
  await page.keyboard.press('ControlOrMeta+Home');
  const loaded = await (await historyResponse).json();
  expect(loaded.data.range.end_offset).toBe(latest.start_offset);
  await expect.poll(() => historyRequests.length).toBe(1);
  await expect(outputLog(page)).toContainText(`${tag}_0900`);
  const outputLines = outputLog(page);
  await page.locator('.output-view .monaco-editor').hover({ position: { x: 120, y: 40 } });
  await page.mouse.wheel(0, -160);
  await expect(outputLines).toContainText(`${tag}_0899`);
  const pageVisibleMs = performance.now() - startedPage;
  const textBeforeAppend = await outputLog(page).innerText();
  await appendFile(logFile, record(`${tag}_LIVE`));
  await expect(outputLog(other)).toContainText(`${tag}_LIVE`);
  expect(await outputLog(page).innerText()).toBe(textBeforeAppend);
  const sentBeforeIdle = diagnosticsRequests.length;
  await page.waitForTimeout(2200);
  result.idleDiagnosticsHttp = diagnosticsRequests.slice(sentBeforeIdle);
  expect(result.idleDiagnosticsHttp).toEqual([]);
  await secondContext.close();
  const forwardResponse = page.waitForResponse(response => new URL(response.url()).pathname === '/api/gateway/diagnostics/logs/history'
    && response.request().postDataJSON()?.direction === 'after');
  await command('backyard.output.history.after');
  const forward = await (await forwardResponse).json();
  expect(forward.data.range.start_cursor).toBe(latest.end_cursor);
  expect(forward.data.text).toContain(`${tag}_LIVE`);
  result.forwardRequestId = forward.request_id;
  await appendFile(logFile, record(`${tag}_STILL_LIVE`));
  await command('workbench.output.action.toggleAutoScroll');
  await expect(outputLog(page)).toContainText(`${tag}_STILL_LIVE`);
  const hit = await api('/api/gateway/diagnostics/query', { scope: { source: 'gateway', workspace_ids: [] }, query: `${tag}_0001` });
  const reference = hit.data.items.find(item => item.reference.log_id === source.log_id).reference;
  const timed = async (path, data) => {
    const start = performance.now();
    const response = await page.request.post(new URL(path, base).href, { data, headers: credentials });
    const bytes = await response.body();
    const receipt = JSON.parse(bytes.toString());
    expect(response.status()).toBe(200);
    expect(receipt.request_id).toBe(response.headers()['x-request-id']);
    return { duration_ms: performance.now() - start, bytes: bytes.length, request_id: receipt.request_id,
      raw_bytes: (receipt.data.window ?? receipt.data).range.end_offset - (receipt.data.window ?? receipt.data).range.start_offset };
  };
  const budget = async (path, data) => {
    const cold = await timed(path, data);
    const warm = [];
    for (let index = 0; index < 20; index++) warm.push(await timed(path, data));
    const durations = warm.map(sample => sample.duration_ms).sort((a, b) => a - b);
    const p95 = durations[18], max = durations[19];
    expect(p95).toBeLessThanOrEqual(500);
    expect(max).toBeLessThanOrEqual(1500);
    return { cold, warm, p95, max };
  };
  result.streamingHistory = {
    page_visible_ms: pageVisibleMs, open_request_id: loaded.request_id,
    source_bytes: snapshots.at(-1).size_bytes, observation_id: snapshots.at(-1).position.observation_id,
    history: await budget('/api/gateway/diagnostics/logs/history', { log_id: source.log_id, direction: 'before', cursor: latest.start_cursor }),
    context: await budget('/api/gateway/diagnostics/locate', { scope: { source: 'gateway', workspace_ids: [] }, reference, include_context: true }),
  };

  result.phase = 'burst-and-partial-record';
  const largeLine = `${'大'.repeat(110_000)}${tag}_PARTIAL`;
  await appendFile(logFile, largeLine);
  await expect.poll(() => snapshots.at(-1)?.tail.endsWith(`${tag}_PARTIAL`)).toBe(true);
  expect(snapshots.at(-1).position.observation_id).toBe(result.streamingHistory.observation_id);
  expect(snapshots.at(-1).position.range.end_offset - snapshots.at(-1).position.range.start_offset).toBeLessThanOrEqual(256 * 1024);
  expect(snapshots.at(-1).position.cuts.length).toBeGreaterThan(0);
  await appendFile(logFile, '\n' + record(`${tag}_FILTER_HIDE`) + record(`${tag}_FILTER_KEEP`, 'WARNING'));
  await expect(outputLines).toContainText(`${tag}_FILTER_KEEP`);
  await expect(outputLines).toContainText(`${tag}_FILTER_HIDE`);
  await command('workbench.actions.workbench.panel.output.toggle.info');
  await expect(outputLines).not.toContainText(`${tag}_FILTER_HIDE`);
  await expect(outputLines).toContainText(`${tag}_FILTER_KEEP`);
  await command('workbench.actions.workbench.panel.output.toggle.info');
  result.burstAndPartialRecord = true;

  result.phase = 'clear-reconnect';
  await command('workbench.output.action.clearOutput');
  await expect(outputLog(page)).not.toContainText(tag);
  let releaseRepair, fetchedRepair;
  const repairReleased = new Promise(resolve => { releaseRepair = resolve; });
  const repairFetched = new Promise(resolve => { fetchedRepair = resolve; });
  await page.route('**/api/gateway/diagnostics/logs/history', async route => {
    if (route.request().postDataJSON()?.floor_offset === undefined) return route.continue();
    const response = await route.fetch();
    fetchedRepair(response.status());
    await repairReleased;
    await route.fulfill({ response });
  }, { times: 1 });
  await socket.close({ code: 1012, reason: '验证同文件重连' });
  try {
    await appendFile(logFile, record(`${tag}_MISSED`));
    expect(await Promise.race([repairFetched, new Promise(resolve => setTimeout(() => resolve(0), 12_000))])).toBe(200);
    await appendFile(logFile, record(`${tag}_AFTER`));
    await expect(outputLog(page)).toContainText(`${tag}_AFTER`);
  } finally { releaseRepair(); }
  await expect(outputLog(page)).toContainText(`${tag}_MISSED`);
  await expect(outputLog(page)).not.toContainText(`${tag}_FILTER_KEEP`);
  result.clearAndReconnect = true;
  result.phase = 'rotation';
  await rename(logFile, logFile + '.streaming-history-old');
  await writeFile(logFile, Array.from({ length: 40 }, (_, index) => record(`轮转记录 ${index}`)).join('')
    + record(`${tag}_ROTATED`));
  await expect(outputLog(page)).toContainText(`${tag}_ROTATED`);
  await expect(outputLog(page)).not.toContainText(`${tag}_AFTER`);
  expect(snapshots.at(-1).position.range.file_id).not.toBe(latest.file_id);
  result.rotation = true;

  result.phase = 'follow-unchanged-tail-after-reconnect';
  await command('backyard.output.focus');
  await page.keyboard.press('ControlOrMeta+Home');
  await expect(outputLog(page)).toContainText('轮转记录 0');
  const beforeReconnect = snapshots.at(-1).position;
  await socket.close({ code: 1012, reason: '验证原日志尾部未变化时恢复跟随' });
  await expect.poll(() => snapshots.at(-1).position.observation_id).not.toBe(beforeReconnect.observation_id);
  expect(snapshots.at(-1).position.range.end_cursor).toBe(beforeReconnect.range.end_cursor);
  await page.keyboard.press('ControlOrMeta+End');
  await expect(outputLog(page)).toContainText(`${tag}_ROTATED`);
  await appendFile(logFile, record(`${tag}_FOLLOWING`));
  await expect(outputLog(page)).toContainText(`${tag}_FOLLOWING`);
  result.followAfterUnchangedReconnect = true;

  result.phase = 'truncate-during-reconnect';
  const rotated = snapshots.at(-1).position.range;
  await command('workbench.output.action.clearOutput');
  await expect(outputLog(page)).not.toContainText(tag);
  let allowReconnect;
  reconnectGate = new Promise(resolve => { allowReconnect = resolve; });
  try {
    await socket.close({ code: 1012, reason: '验证断线期间原文件截断' });
    await writeFile(logFile, record('TRUNCATED'));
  } finally {
    allowReconnect();
    reconnectGate = undefined;
  }
  // 同一页面连续断线的第三次恢复仍服从共享 WS 退避。
  await expect.poll(() => snapshots.at(-1)?.tail, { timeout: 12_000 }).toContain('TRUNCATED');
  await expect(outputLog(page)).toContainText('TRUNCATED');
  const truncated = snapshots.at(-1).position.range;
  expect(truncated.file_id).toBe(rotated.file_id);
  expect(truncated.end_offset).toBeLessThan(rotated.end_offset);
  result.truncateDuringReconnect = true;

  result.phase = 'local-workspace-log-history';
  const localWorkspace = { gateway_id: source.gateway_id, workspace_id: workspace.data.workspace_id,
    log_id: `workspace:${workspace.data.workspace_id}:workspace_api` };
  await command('backyard.output.openLog', localWorkspace);
  await expect.poll(() => snapshotsFor(localWorkspace.log_id).at(-1)?.workspace_id).toBe(localWorkspace.workspace_id);
  const workspaceCursor = snapshotsFor(localWorkspace.log_id).at(-1).position.range.start_cursor;
  const workspacePage = await api('/api/gateway/diagnostics/logs/history', { log_id: localWorkspace.log_id,
    workspace_id: localWorkspace.workspace_id, direction: 'after', cursor: workspaceCursor });
  expect(workspacePage.data.workspace_id).toBe(localWorkspace.workspace_id);
  expect(workspacePage.data.range.start_cursor).toBe(workspaceCursor);
  result.workspaceHistory = workspacePage.request_id;
  expect(result.pageErrors).toEqual([]);
  result.phase = 'complete';
} catch (error) {
  result.error = error.stack;
  await page.screenshot({ path: artifacts + '/streaming-history-failed.png', fullPage: true }).catch(() => {});
  throw error;
} finally {
  await browser.close();
  await writeFile(artifacts + '/streaming-history.json', JSON.stringify(result, null, 2) + '\n');
}
