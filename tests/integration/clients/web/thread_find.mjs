import { execFile } from 'node:child_process';
import { mkdtemp, readFile, writeFile } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { promisify } from 'node:util';
import { chromium } from 'playwright';
import { expect } from 'playwright/test';
import { TestRunContext } from '../../../harness/js/run-context.mjs';
import { planChatCalls } from '../../../support/e2e_control/browser_client.mjs';
import { newOperationId } from '../../../support/operation_ids.mjs';

const run = TestRunContext.fromTestFile('tests/integration/clients/web/test_thread_find.py');
const artifacts = process.env.BACKYARD_BROWSER_ARTIFACT_ROOT;
const result = { phase: 'prepare', searches: [], locates: [], pageErrors: [], toHighlightMs: [] };
let page;
try {
  const profile = await mkdtemp(join(tmpdir(), 'thread-find-'));
  const browser = await chromium.launchPersistentContext(profile, {
    executablePath: process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH,
    viewport: { width: 1200, height: 850 },
    args: ['--no-sandbox', '--disable-dev-shm-usage', '--remote-debugging-port=0'],
  });
  run.addCleanup('Chromium', () => browser.close());
  page = browser.pages()[0];
  page.on('pageerror', error => result.pageErrors.push(String(error)));
  await page.goto(process.env.BACKYARD_BROWSER_BASE_URL, { waitUntil: 'domcontentloaded' });
  await expect(page.locator('.native-session-navigation')).toBeVisible({ timeout: 30_000 });
  const api = (path, owner, data) => page.evaluate(async ({ path, owner, data }) => {
    const { data: credential } = await (await fetch('/api/gateway/auth/local-credential')).json();
    const response = await fetch(path, {
      method: data === undefined ? 'GET' : 'POST', body: JSON.stringify(data),
      headers: {
        'Content-Type': 'application/json', 'X-Local-Token': credential.token,
        ...(owner ? { 'X-Backyard-Target-Gateway-Id': owner.gateway_id, 'X-Backyard-Workspace-Id': owner.workspace_id } : {}),
      },
    });
    const body = await response.json();
    if (!response.ok || body.request_id !== response.headers.get('X-Request-ID')) throw new Error(JSON.stringify(body));
    return body.data;
  }, { path, owner, data });
  const { active_workspace: owner } = await api('/api/gateway/workspaces?check_health=false');
  const { session_id: sessionId } = await api('/api/v1/sessions', owner, { title: 'Thread 正文查找验收' });
  const sessionPath = `/api/v1/sessions/${sessionId}`;
  const { thread_id: threadId } = await api(sessionPath + '/main-thread', owner);
  const threadPath = `${sessionPath}/threads/${threadId}`;
  const uri = `backyard://${owner.gateway_id}/workspace/${owner.workspace_id}/resources/session/${sessionId}/threads/${threadId}`;
  const userQuery = '用户😀命中', modelQuery = '模型😀命中';
  const oldText = '开始\n' + '长'.repeat(66_000) + userQuery + '\n末尾' + userQuery;
  const send = async (content, responses) => {
    await planChatCalls(sessionId, threadId, responses, 'browser-chat-tool-loop-stub',
      process.env.BACKYARD_BROWSER_MODEL_ENDPOINT);
    const accepted = await api(threadPath + '/messages', owner, {
      operation_id: newOperationId(), message: { content }, run: {},
    });
    await expect.poll(async () => {
      const job = await api('/api/v1/jobs/' + accepted.job_id, owner);
      if (['failed', 'cancelled', 'timed_out', 'execution_lost'].includes(job.status)) throw new Error(JSON.stringify(job));
      return job.status;
    }, { timeout: 25_000 }).toBe('completed');
    return accepted;
  };
  const old = await send(oldText, [
    { label: 'process', text: '过程中的' + modelQuery, calls: [{
      id: 'find-process-tool', name: 'task', arguments: { description: '产生过程正文', agent_id: 'missing-test-agent' },
    }] },
    { label: 'final', text: '最终回复中的' + modelQuery },
  ]);
  for (let i = 0; i < 6; i++) await send('后续轮次 ' + i, [{ label: 'new-' + i, text: '已回复 ' + i }]);

  result.phase = 'thread-find';
  page.on('request', request => {
    const path = new URL(request.url()).pathname;
    if (path === threadPath + '/history/search') result.searches.push(request.postDataJSON());
    if (path === threadPath + '/history' && request.postDataJSON()?.anchor_message) result.locates.push(request.postDataJSON());
  });
  await page.evaluate(target => globalThis.workbench.commands.executeCommand('_workbench.open', target), uri);
  const thread = page.locator(`.backyard-thread[data-thread-id="${threadId}"]`);
  const composer = thread.getByTestId('composer-input');
  const mark = thread.locator('mark[data-message-item-id]');
  await expect(composer).toBeEnabled({ timeout: 25_000 });
  await expect(thread.locator(`.chat-turn[data-turn-id="${old.turn_id}"]`)).toHaveCount(0);
  const layout = async () => Promise.all([
    thread.locator('.native-thread-toolbar').boundingBox(),
    thread.locator('.chat-stream-shell').boundingBox(),
  ]);
  const beforeFind = await layout();
  expect(beforeFind.every(Boolean)).toBe(true);
  await composer.focus();
  await page.keyboard.press('ControlOrMeta+f');
  const find = thread.getByRole('search', { name: '在当前 Thread 中查找' });
  const field = find.getByRole('textbox');
  await expect(field).toBeFocused();
  expect(await layout()).toEqual(beforeFind);
  const waitSearch = () => page.waitForResponse(response => new URL(response.url()).pathname === threadPath + '/history/search');
  const firstSearch = waitSearch();
  const start = performance.now();
  await field.fill(userQuery);
  const response = await firstSearch;
  expect(response.ok(), await response.text()).toBe(true);
  expect(result.searches[0]).toMatchObject({
    limit: 1, navigation: { direction: 'before', scopes: ['user', 'final', 'assistant'] },
  });
  const hits = (await response.json()).data.items;
  expect(hits).toHaveLength(1);
  const [hit] = hits;
  expect(hit.turn_id).toBe(old.turn_id);
  await expect(find.getByRole('status')).toHaveText('已定位一处');
  await expect(mark).toHaveText(userQuery);
  await expect(mark).toBeInViewport();
  result.toHighlightMs.push(performance.now() - start);
  const later = hit.reference.start_codepoint;
  expect(later).toBeGreaterThan(65_536);
  await field.press('Shift+Enter');
  await expect.poll(() => result.locates.at(-1)?.anchor_message.start_codepoint).toBeLessThan(later);
  await field.press('Enter');
  await expect.poll(() => result.locates.at(-1)?.anchor_message.start_codepoint).toBe(later);

  const gear = find.getByRole('button', { name: '选择搜索的消息类型' });
  await find.getByRole('button', { name: '下一个匹配项', exact: true }).press('Tab');
  await expect(gear).toBeFocused();
  await page.keyboard.press('Tab');
  await expect(find.getByRole('button', { name: '关闭', exact: true })).toBeFocused();
  const filters = page.locator('.backyard-thread-find-filters');
  const expectFilterAlignment = async () => {
    for (const column of [filters.getByRole('checkbox'), filters.locator('.checkbox-label')]) {
      const positions = await column.evaluateAll(items => items.map(item => item.getBoundingClientRect().left));
      expect(positions).toHaveLength(3);
      expect(new Set(positions).size).toBe(1);
    }
  };
  const setScope = async (label, checked, scopes) => {
    const scope = filters.getByRole('checkbox', { name: label, exact: true });
    await expect(scope).toHaveAttribute('aria-checked', String(!checked));
    const pending = waitSearch();
    await scope.click();
    await expect(scope).toHaveAttribute('aria-checked', String(checked));
    await expect(gear).toHaveAttribute('aria-expanded', 'true');
    const response = await pending;
    expect(response.request().postDataJSON().navigation.scopes).toEqual(scopes);
    return (await response.json()).data;
  };
  await gear.click();
  await expectFilterAlignment();
  expect((await setScope('用户消息', false, ['final', 'assistant'])).items).toEqual([]);
  await expect(find.getByRole('status')).toHaveText('前面没有匹配项');
  await expect(mark).toHaveCount(0);
  await setScope('模型最终回复', false, ['assistant']);
  const processScope = filters.getByRole('checkbox', { name: '模型过程正文', exact: true });
  await expect(processScope).toHaveAttribute('aria-disabled', 'true');
  await expectFilterAlignment();
  await page.keyboard.press('Escape');
  await expect(filters).toBeHidden();
  await expect(gear).toBeFocused();
  await expect(find).toBeVisible();
  const earlierProcess = waitSearch();
  await field.fill(modelQuery);
  const resolveHit = async initial => {
    let [match] = initial.items;
    if (!match) {
      await expect(find.getByRole('status')).toHaveText('前面没有匹配项');
      const later = waitSearch();
      await field.press('Enter');
      [match] = (await (await later).json()).data.items;
    }
    expect(match?.role).toBe('assistant');
    await expect(mark).toHaveAttribute('data-message-item-id', match.reference.item_id);
    return match;
  };
  const processHit = await resolveHit((await (await earlierProcess).json()).data);
  expect(processHit.preview).toContain('过程中的');
  await gear.click();
  await setScope('模型最终回复', true, ['assistant', 'final']);
  const final = await resolveHit(await setScope('模型过程正文', false, ['final']));
  expect(final.preview).toContain('最终回复中的');
  await gear.click();
  await expect(filters).toBeHidden();

  if (process.env.BACKYARD_THREAD_FIND_CONTRAST === '1') {
    result.phase = 'contrast';
    const [port] = (await readFile(join(profile, 'DevToolsActivePort'), 'utf8')).split('\n');
    await page.waitForFunction(() => performance.getEntriesByName('code/didHandleExtensionPoint/themes', 'mark').length > 0);
    for (const [name, theme] of [['Dark Modern', 'vs-dark'], ['Light Modern', 'vs']]) {
      const selecting = page.evaluate(() => globalThis.workbench.commands.executeCommand('workbench.action.selectTheme'));
      const picker = page.locator('.quick-input-widget input');
      await expect(picker).toBeVisible();
      await picker.fill(name);
      await page.locator('.quick-input-list .monaco-list-row').filter({ hasText: name }).first().click();
      await selecting;
      await expect(page.locator('.monaco-workbench').first()).toHaveClass(new RegExp(`(?:^| )${theme}(?: |$)`));
      await gear.click();
      await expect(filters).toBeVisible();
      await page.mouse.move(0, 0);
      const { stdout, stderr } = await promisify(execFile)('bun', ['run', 'check:theme-contrast', '--', page.url(),
        '--cdp', `http://127.0.0.1:${port}`, '--selector', '.backyard-thread-find, .backyard-thread-find-filters'], { timeout: 25_000 });
      await writeFile(join(artifacts, `contrast-${theme}.log`), stdout + stderr);
      expect(stdout + stderr).not.toContain('[低对比度]');
      await find.screenshot({ path: join(artifacts, `find-${theme}.png`) });
      await filters.screenshot({ path: join(artifacts, `find-filters-${theme}.png`) });
      await gear.click();
    }
  }
  await page.setViewportSize({ width: 720, height: 760 });
  const narrowThread = await thread.boundingBox();
  const narrowFind = await find.boundingBox();
  expect(narrowFind.x).toBeGreaterThanOrEqual(narrowThread.x);
  expect(narrowFind.x + narrowFind.width).toBeLessThanOrEqual(narrowThread.x + narrowThread.width);
  await gear.click();
  await expectFilterAlignment();
  await page.keyboard.press('Escape');
  await expect(filters).toBeHidden();
  await field.press('Escape');
  await expect(find).toBeHidden();
  await expect(mark).toHaveCount(0);
  await expect(composer).toBeFocused();
  expect(result.pageErrors).toEqual([]);
  result.phase = 'complete';
} catch (error) {
  if (page) await page.screenshot({ path: join(artifacts, 'find-failure.png') });
  throw error;
} finally {
  await writeFile(join(artifacts, 'browser-result.json'), JSON.stringify(result, null, 2));
  await run.close();
}
