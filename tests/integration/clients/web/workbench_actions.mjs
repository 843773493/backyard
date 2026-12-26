import { spawnSync } from 'node:child_process';
import { writeFile } from 'node:fs/promises';
import { join } from 'node:path';
import { chromium } from 'playwright';
import { expect } from 'playwright/test';
import { TestRunContext } from '../../../harness/js/run-context.mjs';
import { planChatCalls } from '../../../support/e2e_control/browser_client.mjs';

const baseURL = process.env.BACKYARD_BROWSER_BASE_URL;
const cdp = process.env.BACKYARD_BROWSER_CDP_PORT;
const artifact = name => join(process.env.BACKYARD_BROWSER_ARTIFACT_ROOT, name);
const run = TestRunContext.fromTestFile('tests/integration/clients/web/test_assisted_settings.py');
const evidence = { phase: 'launch', sessions: [], planned: [], actions: { owner: 0, observer: 0 }, results: [], errors: [] };
let owner, observer;
try {
  const browser = await chromium.launch({ executablePath: process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH,
    args: ['--no-sandbox', '--disable-dev-shm-usage', '--remote-debugging-port=' + cdp] });
  run.addCleanup('Chromium', () => browser.close());
  const launch = async kind => {
    const page = await browser.newPage({ viewport: { width: kind === 'observer' ? 820 : 1280, height: 860 } });
    page.on('pageerror', error => evidence.errors.push(error.message));
    page.on('websocket', socket => socket.on('framereceived', ({ payload }) => {
      if (typeof payload === 'string' && payload.includes('"event":"action"') && payload.includes('"action_id"'))
        evidence.actions[kind]++;
    }));
    await page.goto(baseURL + '?client=' + kind, { waitUntil: 'domcontentloaded' });
    await expect(page.locator('.native-session-navigation')).toBeVisible({ timeout: 30000 });
    return page;
  };
  owner = await launch('owner');
  observer = await launch('observer');
  const { target, session } = await owner.evaluate(async () => {
    const headers = { 'Content-Type': 'application/json',
      'X-Local-Token': (await (await fetch('/api/gateway/auth/local-credential')).json()).data.token };
    const target = (await (await fetch('/api/gateway/workspaces', { headers })).json()).data.active_workspace;
    const created = await fetch('/api/v1/sessions', { method: 'POST', headers: { ...headers,
      'X-Backyard-Target-Gateway-Id': target.gateway_id, 'X-Backyard-Workspace-Id': target.workspace_id },
      body: JSON.stringify({ agent_id: 'default' }) });
    return { target, session: (await created.json()).data };
  });
  const { session_id: sessionId, thread_id: threadId } = session;
  evidence.sessions.push(sessionId);
  const thread = page => page.locator('.backyard-thread[data-thread-id="' + threadId + '"]');
  const dialog = page => page.locator('.monaco-dialog-box');
  const command = (page, id, ...args) => page.evaluate(({ id, args }) =>
    globalThis.workbench.commands.executeCommand(id, ...args), { id, args });
  const open = async page => {
    await command(page, '_workbench.open', 'backyard://' + target.gateway_id + '/workspace/' + target.workspace_id
      + '/resources/session/' + sessionId + '/threads/' + threadId);
    await expect(thread(page).getByTestId('composer-input')).toBeEditable({ timeout: 30000 });
  };
  await open(owner);
  await open(observer);
  const submit = async (page, id, args, contrast, fault) => {
    evidence.phase = id;
    const answer = '客户端操作结束 ' + id;
    evidence.planned.push(...await planChatCalls(sessionId, threadId, [
      { label: id, calls: [{ id, name: 'invoke_extension_tool', arguments: { tool_name: 'workbench_settings', arguments: args } }] },
      { label: 'response-' + id, text: answer },
    ], 'browser-chat-tool-loop-stub', process.env.BACKYARD_BROWSER_MODEL_ENDPOINT));
    await page.bringToFront();
    await thread(page).getByTestId('composer-input').fill('请处理工作台设置 ' + id);
    const accepted = page.waitForResponse(r => r.url().endsWith('/threads/' + threadId + '/messages') && r.request().method() === 'POST');
    const finish = fault ? null : page.waitForResponse(r => r.url().endsWith('/client-actions/reply') && r.request().postDataJSON().phase === 'finish', { timeout: 60000 });
    await expect(thread(page).getByTestId('composer-send')).toHaveAttribute('aria-disabled', 'false');
    await thread(page).getByTestId('composer-input').press('Enter');
    const receipt = await accepted;
    expect(receipt.status()).toBe(200);
    expect(receipt.request().headers()['x-backyard-client-channel']).toMatch(/^[a-f0-9]{64}$/);
    if (args.action !== 'check_update' && !['stale-digest', 'unsupported-plugin'].includes(id)) {
      await expect(dialog(page)).toBeVisible({ timeout: 30000 });
      await expect(dialog(page)).toContainText(target.workspace_id);
      await expect(dialog(page === owner ? observer : owner)).toHaveCount(0);
      if (args.digest) {
        await expect(dialog(page)).toContainText(args.digest);
        await expect(dialog(page)).toContainText('proof.workspace@1.0.0');
        await expect(dialog(page)).not.toContainText('FORGED_AUTHORIZATION');
      }
      if (contrast) {
        const checked = spawnSync('bun', ['run', 'check:theme-contrast', '--', page.url(), '--cdp',
          'http://127.0.0.1:' + cdp, '--selector', '.monaco-dialog-box'], { encoding: 'utf8', timeout: 20000 });
        await writeFile(artifact('contrast-' + id + '.log'), checked.stdout + checked.stderr);
        expect(checked.status).toBe(0);
        expect(checked.stdout).toMatch(/已判定 [1-9]\d* 项，警告 0 项/);
        await page.screenshot({ path: artifact(id + '.png') });
      }
      const approve = () => dialog(page).getByRole('button', { name: '仅允许本次' }).press('Enter');
      if (fault) {
        if (fault === 'lost') {
          await page.route('**/client-actions/reply', route => route.request().postDataJSON().phase === 'finish'
            ? route.abort() : route.continue());
          const receipt = page.waitForRequest(r => r.url().endsWith('/client-actions/reply') && r.postDataJSON().phase === 'finish');
          await approve();
          const result = (await receipt).postDataJSON().result;
          expect(result).toMatchObject({ state: 'applied', actual: args.value });
          evidence.results.push(result);
        }
        await page.close();
        const other = page === owner ? observer : owner;
        await expect(thread(other).getByText(answer, { exact: true })).toBeVisible({ timeout: 30000 });
        await expect(dialog(other)).toHaveCount(0);
        return;
      }
      if (id === 'reject-install') await page.keyboard.press('Escape');
      else await approve();
    }
    const completed = await finish;
    expect(completed.status()).toBe(200);
    const { result } = completed.request().postDataJSON();
    evidence.results.push(result);
    await expect(thread(page).getByText(answer, { exact: true })).toBeVisible({ timeout: 30000 });
    return result;
  };
  if (process.env.BACKYARD_BROWSER_SCENARIO === 'client-install') {
    const { checkInstallation } = await import('./workbench_install.mjs');
    await checkInstallation(owner, submit);
  } else {
    const first = await submit(owner, 'read-initial', { action: 'read' }, true);
    expect(first.sound).toBe(true);
    const next = first.theme.includes('Light') ? 'Dark Modern' : 'Light Modern';
    expect(first.themes).toContain(next);
    expect(await submit(owner, 'switch-theme', { action: 'set', setting: 'theme', value: next })).toMatchObject({ actual: next, state: 'applied' });
    await owner.setViewportSize({ width: 840, height: 860 });
    expect(await submit(owner, 'mute', { action: 'set', setting: 'sound', value: false }, true)).toMatchObject({ state: 'applied', actual: false });
    expect(await submit(owner, 'edit', { action: 'set', setting: 'font_size', value: 19 })).toMatchObject({ state: 'applied', actual: 19 });
    expect(await submit(owner, 'unsupported', { action: 'check_update' })).toEqual({ state: 'unsupported' });
    expect(await submit(owner, 'read-owner', { action: 'read' })).toMatchObject({ sound: false, theme: next, font_size: 19 });
    expect(await submit(observer, 'read-observer', { action: 'read' })).toEqual(first);
    // 关闭确认窗口后不改投。换一个全新 Profile，再丢弃实际写入后的回执。
    await submit(observer, 'closed', { action: 'set', setting: 'sound', value: false }, false, 'closed');
    observer = await launch('observer');
    await open(observer);
    await submit(owner, 'lost', { action: 'set', setting: 'word_wrap', value: 'on' }, false, 'lost');
  }
  expect(evidence.errors).toEqual([]);
  evidence.phase = 'done';
} finally {
  const live = owner?.isClosed() ? observer : owner;
  if (evidence.phase !== 'done' && live && !live.isClosed()) await live.screenshot({ path: artifact('failure.png') });
  await writeFile(artifact('browser-result.json'), JSON.stringify(evidence, null, 2));
  await run.close();
}
