import { writeFile } from 'node:fs/promises';
import { chromium } from 'playwright';
import { expect } from 'playwright/test';
import { TestRunContext } from '../../../harness/js/run-context.mjs';

const get = name => {
  const value = process.env[name];
  if (!value) throw new Error(`缺少 ${name}`);
  return value;
};
const base = get('BACKYARD_BROWSER_BASE_URL');
const gatewayId = get('BACKYARD_BROWSER_GATEWAY_ID');
const workspaceId = get('BACKYARD_BROWSER_WORKSPACE_ID');
const result = { phase: 'prepare', pageErrors: [], samples: [], requests: [], logicalResources: 2 };
const run = TestRunContext.fromTestFile('tests/integration/clients/web/test_runtime_lifecycle.py');
let failure;
try {
  const browser = await chromium.launch({ executablePath: get('PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH'),
    headless: true, args: ['--no-sandbox', '--disable-dev-shm-usage'] });
  run.addCleanup('运行装具 Chromium', () => browser.close());
  const contexts = [];
  for (const width of [1440, 900]) {
    const context = await browser.newContext({ viewport: { width, height: 900 }, locale: 'zh-CN' });
    run.addCleanup(`工作台上下文 ${width}`, () => context.close());
    contexts.push(context);
  }
  const credential = await (await contexts[0].request.get(`${base}/api/gateway/auth/local-credential`)).json();
  const headers = { 'X-Local-Token': credential.data.token, 'X-Backyard-Target-Gateway-Id': gatewayId,
    'X-Backyard-Workspace-Id': workspaceId };
  // 独立 APIRequestContext 不依赖任一查看端的生命周期。
  const apiClient = await browser.newContext();
  run.addCleanup('验证 API 上下文', () => apiClient.close());
  const api = async (path, data, status = 200, requestHeaders = headers) => {
    const response = await apiClient.request.fetch(`${base}${path}`, {
      method: data === undefined ? 'GET' : 'POST', data, headers: requestHeaders, maxRetries: 0,
    });
    const body = await response.json();
    expect(response.status(), JSON.stringify(body)).toBe(status);
    expect(response.headers()['x-request-id']).toBe(body.request_id);
    result.requests.push({ path, status, request_id: body.request_id });
    return body.data ?? body.detail;
  };
  expect((await api('/api/v1/workspace')).workspace_id).toBe(workspaceId);
  const session = await api('/api/v1/sessions', { title: '生命周期验证', agent_id: 'default' });
  const main = await api(`/api/v1/sessions/${session.session_id}/main-thread`);
  const source = { session_id: session.session_id, thread_id: main.thread_id };
  const tickerUrl = 'data:text/html,' + encodeURIComponent("<title>tick:0</title><script>let counter=0;setInterval(()=>document.title='tick:'+ ++counter,100);</script>");
  const primary = await api('/api/v1/resources/browsers', { ...source, title: '保活验证对象', url: tickerUrl });
  const other = await api('/api/v1/resources/browsers', { ...source, title: '无关浏览器', url: 'about:blank', retention_scope: 'workspace' });
  const resource = `/api/v1/resources/${primary.resource_id}`;
  const browserOperation = `${resource}/browser-operation`;
  const promotedButton = '保留到工作区';
  const policyButton = '后台保持运行';
  const openPanel = async page => {
    page.on('pageerror', cause => result.pageErrors.push(String(cause)));
    await page.goto(base, { waitUntil: 'domcontentloaded' });
    await expect(page.locator('.native-session-navigation')).toBeVisible({ timeout: 30_000 });
    await page.evaluate(() => globalThis.workbench.commands.executeCommand('backyard.browser.focus'));
    const panel = page.locator('.workspace-browser-panel');
    const row = panel.locator('.resource-tree-item').filter({ hasText: /tick:\d+/ });
    await expect(row).toBeVisible();
    await row.locator('.resource-tree-chevron').click();
    return { panel, row, toggle: row.getByRole('button', { name: policyButton, exact: true }) };
  };
  const pages = await Promise.all(contexts.map(context => context.newPage()));
  const [left, right] = await Promise.all(pages.map(openPanel));
  await expect(left.toggle).toHaveCount(0);
  await expect(right.toggle).toHaveCount(0);
  result.phase = 'promote';
  await left.row.getByRole('button', { name: promotedButton, exact: true }).click();
  await expect(left.toggle).toHaveAttribute('aria-pressed', 'false');
  await expect(right.toggle).toHaveAttribute('aria-pressed', 'false');
  const promoted = await api(resource);
  expect(promoted.retention_scope).toBe('workspace');
  expect(promoted.thread_associations).toEqual([source]);

  result.phase = 'policy';
  await api(browserOperation, { expected_revision: primary.owner_revision, action: 'resource-policy',
    payload: { policy: 'keep_alive' } }, 409);
  // 第一轮单列，其后保留二十个暖样本及原 request_id，不挑选成功子集。
  for (let index = 0; index < 21; index += 1) {
    const expected = index % 2 === 0, initiator = index % 2 === 0 ? 0 : 1;
    const actor = initiator === 0 ? left : right, peer = initiator === 0 ? right : left;
    const pending = pages[initiator].waitForResponse(response =>
      new URL(response.url()).pathname === browserOperation && response.request().method() === 'POST');
    const start = performance.now();
    await actor.toggle.focus();
    await actor.toggle.press('Space');
    const response = await pending, payload = await response.json();
    expect(response.status(), JSON.stringify(payload)).toBe(200);
    expect(payload.request_id).toBe(response.headers()['x-request-id']);
    expect(payload.data.browser.resource_id).toBe(primary.resource_id);
    expect(payload.data.browser.metadata.resource_policy).toBe(expected ? 'keep_alive' : 'automatic');
    await expect(actor.toggle).toHaveAttribute('aria-pressed', String(expected));
    await expect(actor.toggle).toBeEnabled();
    const elapsed = performance.now() - start;
    await expect(peer.toggle).toHaveAttribute('aria-pressed', String(expected));
    await expect(peer.toggle).toBeEnabled();
    result.samples.push({ elapsed, syncMs: performance.now() - start, request_id: payload.request_id, expected });
  }
  const sorted = result.samples.slice(1).map(sample => sample.elapsed).sort((a, b) => a - b);
  result.policy = { p95: sorted[Math.ceil(0.95 * sorted.length) - 1], max: sorted.at(-1) };
  expect((await api(`/api/v1/resources/${other.resource_id}`)).metadata.resource_policy).toBe('automatic');

  result.phase = 'disconnect';
  const connect = async (view, timeout = 20_000) => {
    await view.row.locator('.resource-tree-main').click();
    const attach = view.panel.frameLocator('iframe');
    // 嵌入视图隐藏完整工具栏；mode 来自真实 attach 回执，遮罩消失还要求收到实际帧。
    await expect(attach.locator('#attach-toggle')).toHaveAttribute('data-mode', 'attached', { timeout });
    await expect(attach.locator('#screen-overlay')).toHaveAttribute('hidden', '', { timeout });
    await expect(attach.getByRole('textbox', { name: '浏览器地址' })).toBeEditable();
    await expect(attach.locator('canvas').first()).toBeVisible();
    return attach;
  };
  await Promise.all([connect(left), connect(right)]);
  const viewers = async () => (await api(resource)).metadata.client_count;
  await expect.poll(viewers).toBe(2);
  await contexts[0].close();
  await expect.poll(viewers).toBe(1);
  await expect(right.panel.frameLocator('iframe').locator('#attach-toggle')).toHaveAttribute('data-mode', 'attached');
  await contexts[1].close();
  await expect.poll(viewers).toBe(0);
  const read = () => api(browserOperation, { expected_revision: promoted.owner_revision, action: 'read' });
  const first = await read();
  await expect.poll(async () => {
    const detail = await read();
    expect(detail.browser.metadata.active_page_id).toBe(first.browser.metadata.active_page_id);
    expect(detail.browser.thread_associations).toEqual([source]);
    expect(detail.browser.metadata.resource_policy).toBe('keep_alive');
    expect(detail.browser.metadata.client_count).toBe(0);
    return Number(detail.browser.metadata.title.match(/tick:(\d+)/)?.[1] ?? 0);
  }).toBeGreaterThan(Number(first.browser.metadata.title.match(/tick:(\d+)/)?.[1] ?? 0));

  result.phase = 'reopen';
  const restored = await openPanel(await apiClient.newPage());
  await expect(restored.toggle).toHaveAttribute('aria-pressed', 'true');
  const coldStart = performance.now();
  await connect(restored);
  result.coldOpenMs = performance.now() - coldStart;
  await restored.panel.locator('.workspace-runtime-preview-close').click();
  await expect.poll(viewers).toBe(0);
  const start = performance.now();
  await connect(restored);
  expect((await api(resource)).metadata.active_page_id).toBe(first.browser.metadata.active_page_id);
  result.reopenMs = performance.now() - start;
  result.phase = 'complete';
} catch (cause) {
  failure = cause;
  result.error = cause.stack ?? String(cause);
} finally {
  try {
    await writeFile(get('BACKYARD_BROWSER_RESULT_PATH'), JSON.stringify(result, null, 2) + '\n');
  } finally { await run.close(); }
}
if (failure) throw failure;
