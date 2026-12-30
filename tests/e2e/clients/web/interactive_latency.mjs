import { writeFile } from 'node:fs/promises';
import { chromium } from 'playwright';
import { expect } from 'playwright/test';
import { TestRunContext } from '../../../harness/js/run-context.mjs';
import { Perf } from '../../../harness/js/performance.mjs';
import { observePage } from '../../../harness/js/browser-performance.mjs';

const baseUrl = process.env.BACKYARD_BROWSER_BASE_URL;
const resultPath = process.env.BACKYARD_BROWSER_RESULT_PATH;
const locale = process.env.BACKYARD_TEST_DISPLAY_LOCALE ?? 'zh-cn';
if (!['zh-cn', 'en'].includes(locale)) throw new Error(`未知显示语言：${locale}`);
if (!baseUrl || !resultPath) throw new Error('延迟验收缺少隔离 Gateway 或产物目录');
const run = TestRunContext.fromTestFile('tests/e2e/clients/web/test_interactive_latency.py');
const perf = new Perf(run);
const result = { classification: 'E2E', phase: 'startup', pageErrors: [], forbiddenExecutions: [],
  locale, externalTranslationRequests: [],
  samples: [], navigationMs: [], sessionOpenMs: [], fileOpenMs: [],
  boundary: '真实 Workbench/Gateway/Backend；无模型请求、HTTP 替身、浏览器缓存预写；目录32会话/128文件，非深历史验收' };
let page, failure, token, route;
const observations = [];
const pending = new Map();

function summary(values) {
  const ordered = [...values].sort((a, b) => a - b);
  return { count: values.length, p50: ordered[Math.ceil(values.length * 0.5) - 1],
    p95: ordered[Math.ceil(values.length * 0.95) - 1], max: ordered.at(-1) };
}

async function api(path, data) {
  const receipt = await page.evaluate(async ({ path, data, token, route }) => {
    // 从发起到完整正文消费：校验、队列、Gateway和Backend全算，不能只计服务helper。
    const started = performance.now();
    const response = await fetch(path, { method: data === undefined ? 'GET' : 'POST',
      headers: { 'X-Local-Token': token, 'Content-Type': 'application/json',
        ...(route ? { 'X-Backyard-Target-Gateway-Id': route.gateway_id, 'X-Backyard-Workspace-Id': route.workspace_id } : {}) },
      body: data === undefined ? undefined : JSON.stringify(data) });
    const headersMs = performance.now() - started;
    const text = await response.text(), body = JSON.parse(text);
    return { body, headersMs, status: response.status, ok: response.ok, requestHeader: response.headers.get('x-request-id'),
      elapsedMs: performance.now() - started, bytes: new TextEncoder().encode(text).length, path };
  }, { path, data, token, route });
  const { body, ok, requestHeader, ...sample } = receipt;
  const passed = ok && body.request_id && body.request_id === requestHeader;
  result.samples.push({ ...sample, requestId: body.request_id, phase: result.phase });
  perf.record('end', 'http.browser_api', { stage_id: crypto.randomUUID(), elapsed_ns: Math.round(receipt.elapsedMs * 1e6),
    status: passed ? 'passed' : 'failed', request_id: body.request_id, response_bytes: receipt.bytes, inclusive: true }, { phase: result.phase });
  if (!passed) {
    if (result.phase === 'startup' && path === '/api/v1/workspace' && receipt.status === 503
      && body.detail?.code === 'workspace_starting' && body.detail.workspace_id === route.workspace_id
      && body.detail.gateway_id === route.gateway_id && body.request_id && body.request_id === requestHeader) return null;
    throw new Error(JSON.stringify({ path, status: receipt.status, body }));
  }
  return { ...sample, body: body.data, requestId: body.request_id };
}

const command = (id, ...args) => page.evaluate(
  ({ id, args }) => globalThis.workbench.commands.executeCommand(id, ...args), { id, args });

try {
  const browser = await chromium.launch({ executablePath: process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH,
    headless: true, args: ['--no-sandbox', '--disable-dev-shm-usage'] });
  run.addCleanup('Chromium', () => browser.close());
  const context = await browser.newContext({ locale: 'en-US', viewport: { width: 1440, height: 1000 } });
  run.addCleanup('BrowserContext', () => context.close());
  page = await context.newPage();
  const observer = await observePage(page, perf, context);
  if (observer.close) run.addCleanup('页面性能观察', () => observer.close());
  // Chromium网络事件证明实际传输；不把合成响应或DOM可见冒充完整正文传输。
  const cdp = await context.newCDPSession(page), transfers = new Map();
  cdp.on('Network.responseReceived', event => {
    if (new URL(event.response.url).pathname !== '/api/v1/workspace/files/raw') return;
    transfers.set(event.requestId, { url: event.response.url, status: event.response.status,
      headers: event.response.headers, bytes: 0, finished: false });
  });
  // Blob读取在本机Chromium的dataLength可为0；encodedDataLength才是实际正文传输量。
  cdp.on('Network.dataReceived', event => {
    const transfer = transfers.get(event.requestId);
    if (transfer) transfer.bytes += event.encodedDataLength;
  });
  cdp.on('Network.loadingFinished', event => {
    const transfer = transfers.get(event.requestId);
    if (transfer) transfer.finished = true;
  });
  await cdp.send('Network.enable');
  page.on('pageerror', error => result.pageErrors.push(String(error)));
  page.on('requestfinished', request => pending.delete(request));
  page.on('requestfailed', request => {
    pending.delete(request);
    observations.push({ kind: 'request-failed', url: request.url(), error: request.failure() });
  });
  page.on('request', request => {
    const url = new URL(request.url());
    if (/^https?:$/.test(url.protocol) && url.origin !== new URL(baseUrl).origin
      && /locale|nls|l10n|i18n|gallery|marketplace|vsix/i.test(url.href)) result.externalTranslationRequests.push(url.href);
    if (url.pathname.startsWith('/api/')) pending.set(request, performance.now());
    if (request.method() !== 'GET' && /\/(messages|jobs)(\/|$)/.test(new URL(request.url()).pathname)) {
      result.forbiddenExecutions.push(request.url());
    }
  });
  // 进程/静态资源启动独立于已就绪后的交互预算，原始启动耗时仍要报告。
  const startup = performance.now();
  await page.goto(baseUrl, { waitUntil: 'domcontentloaded' });
  await expect(page.getByTestId("workspace-navigation-root-drop-target")).toBeVisible({ timeout: 30_000 });
  result.startupMs = performance.now() - startup;
  const pickerStart = performance.now();
  await command('workbench.action.configureLocale');
  const languagePicker = page.locator('.quick-input-widget');
  await expect(languagePicker).toBeVisible();
  await expect(languagePicker).toContainText('English');
  result.languagePickerMs = performance.now() - pickerStart;
  if (locale === 'en') {
    await languagePicker.locator('.monaco-list-row').filter({ hasText: 'English' }).click();
    const dialog = page.locator('.monaco-dialog-box[role="dialog"]');
    await expect(dialog).toBeVisible();
    const reloadStarted = performance.now();
    await Promise.all([page.waitForEvent('domcontentloaded'), dialog.getByRole('button', { name: /重新加载|重载|Reload/ }).click()]);
    await expect(page.getByRole('region', { name: 'Workspace and session explorer', exact: true }))
      .toBeVisible({ timeout: 30_000 });
    result.languageReloadMs = performance.now() - reloadStarted;
  } else await page.keyboard.press('Escape');
  await expect(page.locator('html')).toHaveAttribute('lang', locale === 'en' ? 'en' : 'zh-Hans');
  token = await page.evaluate(async () => (await (await fetch('/api/gateway/auth/local-credential')).json()).data.token);
  const health = (await api('/api/gateway/health')).body;
  route = (await api('/api/gateway/workspaces')).body.active_workspace;
  expect(route.gateway_id).toBe(health.gateway_id);
  expect(route.workspace_id).toBeTruthy();
  // 导航壳先于工作区就绪。仅在启动阶段等待已确认的同一目标，采样阶段不重试。
  let workspace;
  const readyStart = performance.now();
  await expect.poll(async () => {
    workspace = (await api('/api/v1/workspace'))?.body;
    return workspace !== undefined;
  }, { timeout: 30_000 }).toBe(true);
  result.workspaceReadyMs = performance.now() - readyStart;
  expect(workspace.workspace_id).toBe(route.workspace_id);
  const roots = (await api('/api/v1/workspace/files/roots')).body;
  result.owner = { gatewayId: health.gateway_id, workspaceId: workspace.workspace_id, route };
  result.phase = 'prepare-catalog';
  const sessions = [];
  for (let index = 0; index < 32; index++) {
    const created = (await api('/api/v1/sessions', { title: `latency-session-${String(index).padStart(2, '0')}` })).body;
    if (index < 2) {
      const main = (await api(`/api/v1/sessions/${created.session_id}/main-thread`)).body;
      sessions.push({ sessionId: created.session_id, threadId: main.thread_id });
    }
  }

  result.phase = 'first-data-read';
  const cold = await api('/api/v1/session-catalog/export');
  result.firstReadMs = cold.elapsedMs;
  expect(cold.body.items.length).toBeGreaterThanOrEqual(32);
  for (const session of sessions) expect(cold.body.items.some(item => item.node_id === session.sessionId)).toBe(true);
  expect(cold.elapsedMs, '首次目录数据读取总预算').toBeLessThanOrEqual(3000);

  result.phase = 'warm-navigation';
  for (let iteration = 0; iteration < 20; iteration++) {
    const started = performance.now();
    const listing = await api('/api/gateway/workspaces');
    const current = await api('/api/v1/workspace');
    const catalog = await api('/api/v1/session-catalog/export');
    result.navigationMs.push(performance.now() - started);
    expect(listing.body.active_workspace).toEqual(route);
    expect(current.body.workspace_id).toBe(workspace.workspace_id);
    expect(catalog.body.items.length).toBeGreaterThanOrEqual(32);
  }
  result.navigation = summary(result.navigationMs);
  result.api = {};
  for (const path of ['/api/gateway/workspaces', '/api/v1/workspace', '/api/v1/session-catalog/export']) {
    const samples = result.samples.filter(item => item.phase === 'warm-navigation' && item.path === path);
    result.api[path] = summary(samples.map(item => item.elapsedMs));
    expect(result.api[path].p95, `${path} p95总处理时间`).toBeLessThanOrEqual(500);
    expect(result.api[path].max, `${path} 最慢一次`).toBeLessThanOrEqual(1500);
    expect(Math.max(...samples.map(item => item.bytes))).toBeLessThanOrEqual(512 * 1024);
  }
  expect(result.navigation.p95).toBeLessThanOrEqual(1000);
  expect(result.navigation.max).toBeLessThanOrEqual(2000);

  const observedPaths = [
    '/api/v1/workspace/files?path=' + encodeURIComponent(roots.workspace_uri) + '&limit=50',
    '/api/v1/workspace/files/transfers',
  ];
  result.fileObservationApi = {};
  for (const path of observedPaths) {
    result.phase = 'first-file-observation-read';
    const first = await api(path);
    result.phase = 'warm-file-observation-read';
    const warm = [];
    for (let index = 0; index < 20; index++) {
      const sample = await api(path);
      expect(sample.body.items).toEqual(first.body.items);
      warm.push(sample.elapsedMs);
    }
    const measured = result.fileObservationApi[path] = { items: first.body.items.length,
      first: first.elapsedMs, warm: summary(warm) };
    expect(measured.warm.p95).toBeLessThanOrEqual(500);
    expect(measured.warm.max).toBeLessThanOrEqual(1500);
  }
  expect(result.fileObservationApi[observedPaths[0]].items).toBe(50);

  // 暖读仍经完整产品路由，逐次核对来源和正文。样本只记体积、耗时与请求身份。
  const session = sessions[0];
  const sourceKey = 'workspace_root_mutable_override';
  for (const [kind, path, verify] of [
    ['session', `/api/v1/sessions/${session.sessionId}/bootstrap?thread_id=${session.threadId}`, data => {
      expect(data.session.workspace_id).toBe(workspace.workspace_id);
      expect(data.session.session_id).toBe(session.sessionId);
      expect(data.thread_id).toBe(session.threadId);
    }],
    ['settings', '/api/v1/config/sources/' + sourceKey, data => {
      expect(data.gateway_id).toBe(health.gateway_id);
      expect(data.workspace_id).toBe(workspace.workspace_id);
      expect(data.source_key).toBe(sourceKey);
      expect(data.jsonc.trim()).not.toBe('');
    }],
  ]) {
    result.phase = 'first-' + kind + '-read';
    const first = await api(path);
    verify(first.body);
    result.phase = 'warm-' + kind + '-read';
    const warm = [];
    for (let index = 0; index < 20; index++) {
      const sample = await api(path);
      verify(sample.body);
      if (kind === 'settings') expect(sample.body.jsonc).toBe(first.body.jsonc);
      warm.push(sample.elapsedMs);
    }
    result.api[path] = { first: first.elapsedMs, ...summary(warm) };
  }

  // 记录既定样本后按最慢一次判定，首开慢样本也保留，不重跑挑最好结果。
  result.phase = 'file-editor-open';
  for (let index = 0; index < 6; index++) {
    await command('workbench.action.closeAllEditors');
    const name = `latency-${String(index).padStart(3, '0')}.txt`;
    const uri = await page.evaluate(({ gatewayId, workspaceId, root, name }) =>
      globalThis.workbench.URI.from({ scheme: 'backyard-file', authority: gatewayId,
        path: `/${workspaceId}/${encodeURIComponent(root)}/${name}` }).toString(),
    { gatewayId: health.gateway_id, workspaceId: workspace.workspace_id, root: roots.workspace_uri, name });
    const started = performance.now();
    const [response] = await Promise.all([
      page.waitForResponse(response => response.request().method() === 'GET' && new URL(response.url()).pathname === '/api/v1/workspace/files/raw'
        && new URL(response.url()).searchParams.get('path')?.endsWith('/' + name), { timeout: 15_000 }),
      command('_workbench.open', uri, [undefined, { pinned: true }]),
    ]);
    await expect(page.locator('.editor-group-container.active .view-lines')).toContainText(`LATENCY FILE ${String(index).padStart(3, '0')}`);
    let transfer;
    await expect.poll(() => {
      transfer = [...transfers.values()].find(item => Object.entries(item.headers).some(([key, value]) =>
        key.toLowerCase() === 'x-request-id' && value === response.headers()['x-request-id']));
      return transfer?.finished;
    }, { timeout: 15_000 }).toBe(true);
    const bytes = transfer.bytes;
    result.transfers = [...transfers.values()];
    const elapsed = performance.now() - started;
    result.fileOpenMs.push(elapsed);
    expect(response.status()).toBe(200);
    expect(transfer.status).toBe(200);
    expect(response.headers()['x-request-id']).toBeTruthy();
    expect(bytes).toBeGreaterThanOrEqual(128 * 1024);
    result.samples.push({ phase: result.phase, path: new URL(response.url()).pathname, bytes,
      requestId: response.headers()['x-request-id'], elapsedMs: elapsed });
    perf.record('end', 'ui.file.open', { stage_id: crypto.randomUUID(), elapsed_ns: Math.round(elapsed * 1e6), status: 'passed', inclusive: true },
      { bytes, cache_state: index === 0 ? 'first_explicit_open' : 'subsequent_open' });
    await observer.checkpoint('file.open', index);

  }
  expect(Math.max(...result.fileOpenMs), '每次文件打开到真实正文可见的总预算').toBeLessThanOrEqual(2000);
  result.phase = 'session-editor-open';
  const quick = page.locator('.quick-input-widget');
  for (let index = 0; index < 6; index++) {
    await command('workbench.action.closeAllEditors');
    const owner = sessions[index % 2];
    await command('workbench.action.quickOpen', `latency-session-0${index % 2}`);
    const pick = quick.locator(`[data-quick-input-id="session:${health.gateway_id}/${workspace.workspace_id}/${owner.sessionId}"]`);
    await expect(pick).toHaveCount(1);
    const started = performance.now();
    // 多个分支会替换候选节点，等选中行可见并完成刷新后点击。等待也计入总预算。
    await expect(pick).toBeVisible();
    await expect(quick.locator('.monaco-progress-container.active')).toHaveCount(0);
    // 15秒只用于保留慢操作的原始结果；成功仍须满足下面的2秒断言。
    // 并行等待必须统一收敛，防止失败清理时未处理的Promise覆盖真正失败原因。
    const bootstrap = url => url.pathname === `/api/v1/sessions/${owner.sessionId}/bootstrap`
      && url.searchParams.get('thread_id') === owner.threadId;
    // 按同一点击记录派发、响应头与输入就绪，保留完整耗时用于预算判定。
    const [requestMs, { response, headersMs }, clickMs] = await Promise.all([
      page.waitForRequest(request => bootstrap(new URL(request.url())), { timeout: 15_000 }).then(() => performance.now() - started),
      page.waitForResponse(response => bootstrap(new URL(response.url())), { timeout: 15_000 }).then(response => ({ response, headersMs: performance.now() - started })),
      pick.click().then(() => performance.now() - started),
    ]);
    const thread = page.locator(`section.backyard-thread[data-workspace-id="${workspace.workspace_id}"]`
      + `[data-session-id="${owner.sessionId}"][data-thread-id="${owner.threadId}"]`);
    await expect(thread.getByTestId('composer-input')).toBeVisible({ timeout: 15_000 });
    await expect(thread.getByTestId('composer-input')).toBeEditable();
    const body = await response.json();
    expect(body.data.session.session_id).toBe(owner.sessionId);
    expect(body.data.session.workspace_id).toBe(workspace.workspace_id);
    expect(body.data.thread_id).toBe(owner.threadId);
    expect(response.status()).toBe(200);
    expect(body.request_id).toBe(response.headers()['x-request-id']);
    const elapsed = performance.now() - started;
    result.sessionOpenMs.push(elapsed);
    result.samples.push({ phase: result.phase, path: new URL(response.url()).pathname,
      requestId: body.request_id, bytes: Buffer.byteLength(JSON.stringify(body)), clickMs, requestMs, headersMs, elapsedMs: elapsed });
    perf.record('end', 'ui.session.open', { stage_id: crypto.randomUUID(), elapsed_ns: Math.round(elapsed * 1e6), status: 'passed', inclusive: true },
      { cache_state: 'alternating_existing_sessions' });
    await observer.checkpoint('session.open', index);

  }

  expect(Math.max(...result.sessionOpenMs), '每次接受会话到正确Composer可操作的总预算').toBeLessThanOrEqual(2000);
  result.domNodes = await page.locator('*').count();
  expect(result.domNodes).toBeLessThan(20_000);
  // 全部取样后统一断言，避免一个慢请求遮蔽文件及会话打开的真实结果。
  for (const [path, measured] of Object.entries(result.api)) {
    if (measured.first === undefined) continue;
    expect(measured.first, path).toBeLessThanOrEqual(3000);
    expect(measured.p95, path).toBeLessThanOrEqual(500);
    expect(measured.max, path).toBeLessThanOrEqual(1500);
  }
  expect(result.pageErrors).toEqual([]);
  expect(result.forbiddenExecutions).toEqual([]);
  expect(result.externalTranslationRequests).toEqual([]);
  result.phase = 'passed';
} catch (error) {
  failure = error;
  result.observations = observations;
  result.pendingRequests = [...pending].map(([request, started]) => ({ url: request.url(), elapsedMs: performance.now() - started }));
  result.error = error instanceof Error ? error.stack : String(error);
  if (page) {
    try { await page.screenshot({ path: resultPath.replace(/\.json$/, '-failure.png'), fullPage: true }); }
    catch (diagnostic) { failure = new AggregateError([failure, diagnostic], '验收和截图均失败'); }
  }
} finally {
  try { await writeFile(resultPath, JSON.stringify(result, null, 2) + '\n'); }
  catch (diagnostic) { failure = failure ? new AggregateError([failure, diagnostic], '验收和结果保存均失败') : diagnostic; }
  try { await run.close(); }
  catch (cleanup) { failure = failure ? new AggregateError([failure, cleanup], '验收和清理均失败') : cleanup; }
}
if (failure) throw failure;
