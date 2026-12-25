import { execFile } from 'node:child_process';
import { readFile, writeFile } from 'node:fs/promises';
import { join } from 'node:path';
import { promisify } from 'node:util';
import { chromium } from 'playwright';
import { expect } from 'playwright/test';

const base = process.env.BACKYARD_BROWSER_BASE_URL;
const artifacts = process.env.BACKYARD_BROWSER_ARTIFACTS;
const cdpPort = process.env.BACKYARD_BROWSER_CDP_PORT;
const load = JSON.parse(await readFile(join(artifacts, 'request-log-load.json'), 'utf8'));
const { gateway_id, workspace_id, sessionId, threadId } = load.owner;
const route = `/api/v1/sessions/${sessionId}/llm-request-logs`;
const byCall = `/api/v1/sessions/${sessionId}/threads/${threadId}/llm-request-logs/by-model-call/log-benchmark-519`;
const result = { phase: 'api', api: {}, ui: {}, pageErrors: [] };
const browser = await chromium.launch({
  executablePath: process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH, headless: true,
  args: ['--no-sandbox', '--disable-dev-shm-usage', `--remote-debugging-port=${cdpPort}`],
});
const page = await browser.newPage({ viewport: { width: 1450, height: 1000 } });
page.on('pageerror', error => result.pageErrors.push(error.message));
const command = (target, id, ...args) => target.evaluate(
  ({ id, args }) => globalThis.workbench.commands.executeCommand(id, ...args), { id, args });
const ready = async target => {
  await target.goto(base, { waitUntil: 'domcontentloaded' });
  await expect(target.getByRole('button', { name: '请求日志分页验收', exact: true })).toBeVisible({ timeout: 30_000 });
};
const measure = async (name, path, body) => {
  result.api[name] = await page.evaluate(async ({ path, body, gateway_id, workspace_id }) => {
    const { data: { token } } = await (await fetch('/api/gateway/auth/local-credential')).json();
    const reads = [];
    for (let i = 0; i <= 20; i++) {
      const started = performance.now();
      const response = await fetch(path, {
        method: body === undefined ? 'GET' : 'POST', body: body === undefined ? undefined : JSON.stringify(body),
        headers: { 'X-Local-Token': token, 'X-Backyard-Target-Gateway-Id': gateway_id,
          'X-Backyard-Workspace-Id': workspace_id, 'Content-Type': 'application/json' },
      });
      const raw = await response.text(), envelope = JSON.parse(raw);
      const ms = performance.now() - started, requestId = response.headers.get('X-Request-ID');
      if (!response.ok || envelope.request_id !== requestId) throw new Error(`${path} HTTP ${response.status}: ${raw}`);
      reads.push({ ms, bytes: new TextEncoder().encode(raw).length, requestId });
      if (i === 20) return { reads, data: envelope.data };
    }
  }, { path, body, gateway_id, workspace_id });
  return result.api[name].data;
};
const contrast = async (name, selector) => {
  await expect(page.locator(selector).first()).toBeVisible();
  await page.screenshot({ path: join(artifacts, `${name}.png`) });
  const { stdout, stderr } = await promisify(execFile)('bun', ['run', 'check:theme-contrast', '--', page.url(),
    '--cdp', `http://127.0.0.1:${cdpPort}`], { timeout: 30_000 });
  await writeFile(join(artifacts, `${name}-contrast.log`), stdout + stderr);
};
const theme = async name => {
  const picker = command(page, 'workbench.action.selectTheme');
  const quick = page.locator('.quick-input-widget:visible');
  await quick.locator('input').first().fill(name);
  await quick.locator('.monaco-list-row').filter({ hasText: name }).first().click();
  await picker;
  await expect(page.locator('.monaco-workbench')).toHaveClass(name.startsWith('Dark') ? /\bvs-dark\b/ : /\bvs\b/);
};

try {
  await ready(page);
  const first = await measure('summary', route + '?limit=32');
  expect(first.items).toHaveLength(32);
  expect(first.next_cursor).toBeTruthy();
  const exact = await measure('byCall', byCall);
  expect(exact.reference.file_name).toBe(first.items[0].file_name);
  const query = { workspace_id, category: 'llm_request', operation: 'content', match_mode: 'literal',
    query: '最后一条性能样本', limit: 1 };
  let cursor;
  for (let offset = 0; offset < 8; offset++) {
    const { llm_requests: search } = await measure(`search-${offset}`, '/api/v1/search', { ...query, cursor });
    expect(search.scanned_nodes).toBeLessThanOrEqual(64);
    expect(search.scanned_records).toBeLessThanOrEqual(128);
    if (search.items.length) {
      expect(search.items[0].match.reference.file_name).toBe(exact.reference.file_name);
      result.searchFound = true;
      break;
    }
    expect(search.cursor).toBeTruthy();
    cursor = search.cursor;
  }
  expect(result.searchFound).toBe(true);

  result.phase = 'pagination';
  const opened = [];
  page.on('request', request => {
    const url = new URL(request.url());
    if (url.pathname.startsWith(route)) opened.push(url.pathname + url.search);
  });
  await page.getByRole('button', { name: '请求日志分页验收', exact: true }).click();
  const thread = page.locator(`section.backyard-thread[data-session-id="${sessionId}"]`);
  await thread.locator('#viewModeButton').click();
  let started = performance.now();
  await page.getByRole('menuitemradio', { name: /请求视图/ }).click();
  const cards = thread.locator('.request-log-card');
  await expect(cards).toHaveCount(32);
  result.ui.firstPageMs = performance.now() - started;
  expect(opened).toEqual([route + '?limit=32']);
  started = performance.now();
  const loadEarlier = thread.getByRole('button', { name: '加载更早的请求' });
  await loadEarlier.click();
  await expect(cards).toHaveCount(64);
  await expect(cards.nth(32).locator('.request-log-card-summary')).toBeFocused();
  result.ui.nextPageMs = performance.now() - started;
  expect(opened).toHaveLength(2);
  expect(opened[1]).toContain('cursor=');
  const firstSummary = cards.first().locator('.request-log-card-summary');
  await firstSummary.focus();
  await page.keyboard.press('Enter');
  await expect(cards.first()).toContainText('响应预览');
  await expect(firstSummary).toBeFocused();
  expect(opened).toHaveLength(3);
  expect(opened[2]).toBe(route + '/' + exact.reference.file_name);
  await contrast('request-light', '.request-log-panel');
  await theme('Dark Modern');
  await contrast('request-dark', '.request-log-panel');
  await firstSummary.focus();
  await page.keyboard.press('Enter');
  await expect(firstSummary).toHaveAttribute('aria-expanded', 'false');
  await expect(firstSummary).toBeFocused();
  const chain = thread.locator('.request-log-key-flow > button');
  await expect(chain).toHaveAccessibleName('读取最近 32 条请求的链路');
  await chain.focus();
  await page.keyboard.press('Enter');
  await expect(thread.locator('.request-log-key-flow-list')).toContainText('容量样本的模型答复');
  await expect(chain).toBeFocused();
  await page.keyboard.press('Enter');
  await expect(thread.locator('.request-log-key-flow-list')).toHaveCount(0);
  await page.keyboard.press('Enter');
  await expect(thread.locator('.request-log-key-flow-list')).toContainText('容量样本的模型答复');
  expect(opened.slice(3)).toEqual(first.items.map(item => route + '/' + item.file_name));
  result.ui.chainBodyReads = opened.length - 3;
  await page.route(`**${route}?*`, async read => {
    if (new URL(read.request().url()).searchParams.has('cursor')) {
      await read.fulfill({ status: 500, json: { detail: '请求分页临时失败' } });
    } else {
      await read.continue();
    }
  }, { times: 1 });
  await loadEarlier.focus();
  await page.keyboard.press('Enter');
  await expect(thread.locator('.request-log-panel').getByRole('alert')).toContainText('请求分页临时失败');
  await expect(cards).toHaveCount(64);
  await expect(loadEarlier).toBeFocused();
  await page.keyboard.press('Enter');
  await expect(cards).toHaveCount(96);
  await expect(cards.nth(64).locator('.request-log-card-summary')).toBeFocused();
  await expect(thread.locator('.request-log-key-flow-list')).toContainText('容量样本的模型答复');
  expect(opened).toHaveLength(37);
  expect(opened.at(-1)).toContain('cursor=');
  expect(opened.at(-1)).toBe(opened.at(-2));

  result.phase = 'hot-settings';
  const observer = await browser.newPage({ viewport: { width: 1050, height: 950 } });
  observer.on('pageerror', error => result.pageErrors.push(error.message));
  await ready(observer);
  const openSettings = target => command(target, 'backyard.settings.openTarget', undefined,
    { workspace_id, source_scope: 'workspace', source_key: 'workspace_root_mutable_override' },
    { settingsCategory: 'observability' });
  await Promise.all([openSettings(page), openSettings(observer)]);
  const id = 'logging.llm_requests.retention.max_records';
  const limit = target => target.locator(`.settings-editor:visible [data-key="${id}"]`);
  await expect(limit(page)).toContainText(/当前生效 1 · 来源 .+ · 修订 \d+/);
  await expect(limit(observer)).toContainText('当前生效 1');
  const control = limit(page).locator('input');
  await control.fill('0');
  await expect(page.getByText('值必须大于或等于 1。', { exact: true }).first()).toBeVisible();
  await expect(limit(page)).toContainText('当前生效 1');
  result.ui.invalidLimitRejected = true;
  let interruptedReads = 0;
  await observer.route('**/api/v1/config/sources/workspace_root_mutable_override', async route => {
    if (route.request().method() !== 'GET' || interruptedReads) return route.continue();
    interruptedReads++;
    await route.fulfill({ status: 502, json: { detail: '测试 Gateway 上游连接断开' } });
  });
  await control.fill('3');
  await control.press('Tab');
  await command(page, 'workbench.action.files.save');
  await expect(limit(page)).toContainText('当前生效 3');
  await expect(limit(observer)).toContainText('当前生效 3', { timeout: 20_000 });
  result.ui.observerUpdated = true;
  expect(interruptedReads).toBe(1);
  await contrast('settings-dark', '.settings-editor');
  await theme('Light Modern');
  await contrast('settings-light', '.settings-editor');
  expect(result.pageErrors).toEqual([]);
  result.phase = 'passed';
} catch (error) {
  result.error = String(error.stack ?? error);
  await page.screenshot({ path: join(artifacts, 'request-log-retention-failure.png') });
  throw error;
} finally {
  await writeFile(join(artifacts, 'request-log-retention.json'), JSON.stringify(result, null, 2) + '\n');
  await browser.close();
}
