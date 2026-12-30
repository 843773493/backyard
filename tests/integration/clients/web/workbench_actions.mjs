import { launchSettingsDesktop, scheduleSettingsTask } from '../../../support/workbench/settings_desktop.mjs';
import { spawnSync } from 'node:child_process';
import { writeFile } from 'node:fs/promises';
import { join } from 'node:path';
import { chromium } from 'playwright';
import { expect } from 'playwright/test';
import { TestRunContext } from '../../../harness/js/run-context.mjs';
import { planChatCalls, testControl } from '../../../support/e2e_control/browser_client.mjs';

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
    const desktop = kind === 'owner' && process.env.BACKYARD_SETTINGS_TEST_HOME;
    const page = desktop ? await launchSettingsDesktop(baseURL, close => run.addCleanup('Electron', close), evidence)
      : await browser.newPage({ viewport: { width: kind === 'observer' ? 820 : 1280, height: 860 } });
    page.on('pageerror', error => evidence.errors.push(error.message));
    page.on('websocket', socket => socket.on('framereceived', ({ payload }) => {
      if (typeof payload === 'string' && payload.includes('"event":"action"') && payload.includes('"action_id"')) {
        evidence.actions[kind]++;
        if (evidence.phase === 'ptc') {
          const { kind, operation_id, payload: command } = JSON.parse(payload).data;
          evidence.taskActions.push({ kind, operation_id, action: command.action });
        }
      }
    }));
    if (!desktop) await page.goto(baseURL + '?client=' + kind, { waitUntil: 'domcontentloaded' });
    await expect(page.locator('.native-session-navigation')).toBeVisible({ timeout: 30000 });
    return page;
  };
  owner = await launch('owner');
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
  const token = await owner.evaluate(async () => (await (await fetch('/api/gateway/auth/local-credential')).json()).data.token);
  const directory = async () => {
    const response = await fetch(baseURL + '/api/gateway/client-actions/dispatch', { method: 'POST',
      headers: { 'Content-Type': 'application/json', 'X-Local-Token': token },
      body: JSON.stringify({ gateway_id: target.gateway_id, workspace_id: target.workspace_id, kind: 'settings',
        operation_id: crypto.randomUUID(), payload: { action: 'list_clients' } }),
    });
    if (!response.ok) throw new Error(await response.text());
    return (await response.json()).data.clients;
  };
  await expect.poll(async () => (await directory()).length).toBe(1);
  const initial = (await directory())[0];
  expect(initial.host).toBe(evidence.desktop ? 'electron' : 'web');
  const home = initial.client_ref;
  const otherWindow = async () => {
    observer = await launch('observer');
    await expect.poll(async () => (await directory()).length).toBe(2);
    await expect(thread(observer)).toHaveCount(0);
    return (await directory()).find(c => c.client_ref !== home).client_ref;
  };
  const targetRef = await otherWindow();
  expect((await directory()).find(client => client.client_ref === targetRef).host).toBe('web');
  evidence.target = targetRef;
  const extension = (id, tool_name, args) => ({ label: id, calls: [{ id, name: 'invoke_extension_tool', arguments: { tool_name, arguments: args } }] });
  const send = async (id, steps) => {
    evidence.phase = id;
    const text = '工作台操作结束 ' + id;
    evidence.planned.push(...await planChatCalls(sessionId, threadId, [...steps, { label: 'done-' + id, text }],
      'browser-chat-tool-loop-stub', process.env.BACKYARD_BROWSER_MODEL_ENDPOINT));
    if (id === 'ptc') {
      evidence.task = await scheduleSettingsTask({ url: baseURL, token, gateway: target.gateway_id,
        workspace: target.workspace_id, session: sessionId, thread: threadId }, '定时核对并修改指定工作台的编辑器字号');
      await expect(thread(owner).getByText(text, { exact: true })).toBeVisible({ timeout: 60000 });
      return;
    }
    await owner.bringToFront();
    await thread(owner).getByTestId('composer-input').fill('请处理工作台设置 ' + id);
    const accepted = owner.waitForResponse(r => r.url().endsWith('/threads/' + threadId + '/messages') && r.request().method() === 'POST');
    await expect(thread(owner).getByTestId('composer-send')).toHaveAttribute('aria-disabled', 'false');
    await thread(owner).getByTestId('composer-input').press('Enter');
    const receipt = await accepted;
    expect(receipt.status()).toBe(200);
    expect(receipt.request().headers()['x-backyard-client-channel']).toBeUndefined();
    await expect(thread(owner).getByText(text, { exact: true })).toBeVisible({ timeout: 45000 });
    await expect(dialog(owner)).toHaveCount(0);
  };
  if (process.env.BACKYARD_BROWSER_SCENARIO === 'client-fields') {
    const backup = '/profiles/provider.backup_1/settings', info = backup + '/model_options/api_mode/model_info';
    const idle = '/agents/default/derived_tasks/context_compaction/idle';
    const submit = async (id, change, checks) => {
      const preview_id = await testControl({ action: 'next_uuid', namespace: 'settings_preview' });
      await send(id, [extension('preview-' + id, 'preview_settings', change), extension(id, 'apply_settings', { preview_id }),
        ...Object.entries(checks).map(([label, identity]) => extension(label, 'read_settings', { domain: 'field', identity }))]);
    };
    await send('invalid', [extension('invalid', 'preview_settings', { fields: { [idle + '/quiet_after']: '00:75:00' } })]);
    await submit('configure', { fields: {
      [backup + '/model_options/endpoint']: 'https://settings.invalid/v1', [backup + '/network/proxy/mode']: 'direct',
      [info + '/max_input_tokens']: 222222, [info + '/supports_vision']: true,
      '/profiles/provider.backup_4/settings/model_options/auth/codex_home': '~/isolated-b',
      '/agents/default/tools/confirmation_required': ['read_file'],
      [idle + '/quiet_after']: '00:03:10', [idle + '/trigger']: 'at_deadline', [idle + '/enabled']: false,
    } }, { limit: info + '/max_input_tokens' });
    await submit('inherit', { remove: [info + '/max_input_tokens'] },
      { restored: info + '/max_input_tokens', vision: info + '/supports_vision' });
  } else if (process.env.BACKYARD_BROWSER_SCENARIO === 'client-install') {
    const code = `async def tool(name, args):
    response = await call("invoke_extension_tool", {"tool_name":name,"arguments":args})
    return response["result"]
async def lookup():
    result = await tool("search_settings", {"domain":"plugin","query":"proof.workspace"})
    return result["items"][0]
async def change(action):
    preview = await tool("preview_settings", {"plugin_action":action})
    return await tool("apply_settings", {"preview_id":preview["preview_id"]})
`;
    await send('install', [{ label: 'install', calls: [{ name: 'run_code', id: 'install', arguments: { code: code + `
before = await lookup()
installed = await change({"identity":before["id"],"action":"install","runtime_digest":before["runtime_artifact_digests"][0]})
after = await lookup()
if "next_action" in installed:
    installed = await tool("read_settings", installed["next_action"]["arguments"])
[before, installed, after]` } }] }]);
    const fields = '/api/gateway/service-plugins/configuration-schemas/fields';
    const matched = owner.waitForResponse(response => response.url().endsWith(fields)
      && response.request().postDataJSON().workspace_id === target.workspace_id
      && response.request().postDataJSON().query === 'renderStyle');
    await command(owner, 'backyard.quickAccess.settings');
    const picker = owner.locator('.quick-input-widget');
    await picker.locator('input').first().fill('settings renderStyle');
    evidence.pluginPage = (await (await matched).json()).data;
    const row = picker.locator('.monaco-list-row').filter({ hasText: 'proof.workspace/1.0.0/guide/options/mode' });
    await expect(row).toContainText('渲染方式');
    await row.click();
    await expect(picker).toContainText('proof.workspace/guide@1.0.0');
    await owner.keyboard.press('Escape');
    await send('remove', [{ label: 'remove', calls: [{ name: 'run_code', id: 'remove', arguments: { code: code + `
after = await lookup()
page = await tool("search_settings", {"domain":"plugin_field","query":"renderStyle"})
row = page["items"][0]
args = row["next_action"]["arguments"]
read = await tool("read_settings", args)
removed = await change({"identity":after["id"],"action":"uninstall","installation_id":after["installation_id"]})
stale = await call("invoke_extension_tool", {"tool_name":"read_settings","arguments":args})
[row, read, removed, await lookup(), stale]` } }] }]);
    expect(evidence.actions).toEqual({ owner: 0, observer: 0 });
  } else await profileActions();

  async function profileActions() {
    const setting = '/backyard.appearance.theme', lake = '雪山湖泊 · Alpine Lake';
    const read = (id, identity, client_ref = targetRef) => extension(id, 'read_settings', { domain: 'client', client_ref, identity });
    const change = async (id, client_ref, key, value, fault) => {
      const preview_id = await testControl({ action: 'next_uuid', namespace: 'settings_preview' });
      evidence.results.push({ id, preview_id, key, value });
      let interrupted;
      if (fault) {
        let began = false;
        await observer.route('**/client-actions/reply', async route => {
          const { phase, result } = route.request().postDataJSON();
          if (phase === 'begin') began = true;
          if (began && phase === fault) {
            if (phase === 'finish') expect(result).toMatchObject({ state: 'applied', actual: value });
            await route.abort();
            await observer.close();
          } else await route.continue();
        });
        interrupted = observer.waitForEvent('close', { timeout: 40000 });
      }
      await Promise.all([send(id, [
        extension('preview-' + id, 'preview_settings', { client_ref, fields: { [key]: value } }),
        extension(id, 'apply_settings', { preview_id }),
      ]), interrupted]);
    };
    await send('list', [extension('clients', 'search_settings', { domain: 'clients' }),
      extension('issuing', 'read_settings', { domain: 'context', identity: 'current' }),
      extension('ambiguous', 'read_settings', { domain: 'client', identity: setting }),
      extension('find-theme', 'search_settings', { query: '把我本地的主题配置关掉', client_ref: targetRef }),
      extension('find-wallpaper', 'search_settings', { domain: 'client', query: '壁纸', client_ref: targetRef }),
      read('initial', setting)]);
    expect(evidence.actions).toEqual({ owner: 0, observer: 3 });
    const root = observer.locator('.monaco-workbench');
    await change('enable-plugin-theme', targetRef, setting, lake);
    await expect(root).toHaveClass(/backyard-theme-composer-ornament/);
    await expect(owner.locator('.monaco-workbench')).not.toHaveClass(/backyard-theme-composer-ornament/);
    await change('overlay', targetRef, '/backyard.appearance.overrides.background.overlay', '#12345680');
    await change('disable-wallpaper', targetRef, '/backyard.appearance.overrides.background', 'off');
    await change('disable-plugin-theme', targetRef, setting, null);
    await expect(root).not.toHaveClass(/backyard-theme-composer-ornament/);
    await change('sound', targetRef, '/backyard.notifications.newReply.sound', false);
    const permission = await fetch(new URL('/api/v1/tools/selection', baseURL), { method: 'PATCH',
      headers: { 'Content-Type': 'application/json', 'X-Local-Token': token,
        'X-Backyard-Target-Gateway-Id': target.gateway_id, 'X-Backyard-Workspace-Id': target.workspace_id },
      body: JSON.stringify({ agent_id: 'default', changes: [
        { tool_id: 'workbench_ui', execution_enabled: false, model_visible: false },
      ] }) });
    if (!permission.ok) throw new Error(await permission.text());
    evidence.taskActions = [];
    const code = `p = await call("invoke_extension_tool", {"tool_name":"preview_settings","arguments":{"client_ref":"${targetRef}","fields":{"/editor.fontSize":19}}})
r = await call("invoke_extension_tool", {"tool_name":"apply_settings","arguments":{"preview_id":p["result"]["preview_id"]}})
r["result"]`;
    await send('ptc', [
      extension('ptc-search', 'search_settings', { domain: 'client', client_ref: targetRef, query: 'editor.fontSize' }),
      read('ptc-before', '/editor.fontSize'),
      { label: 'ptc-edit', calls: [{ name: 'run_code', id: 'ptc-edit', arguments: { code } }] },
      read('edit-read', '/editor.fontSize'), read('owner-sound', '/backyard.notifications.newReply.sound', home),
      read('target-sound', '/backyard.notifications.newReply.sound'), read('target-background', '/backyard.appearance.overrides.background'),
      read('target-overlay', '/backyard.appearance.overrides.background.overlay')]);
    await expect(thread(observer)).toHaveCount(0);
    await owner.setViewportSize({ width: 840, height: 860 });
    const checked = spawnSync('bun', ['run', 'check:theme-contrast', '--', evidence.desktop ? observer.url() : owner.url(), '--cdp',
      'http://127.0.0.1:' + cdp, '--selector', '.monaco-workbench .part.editor'], { encoding: 'utf8', timeout: 20000 });
    await writeFile(artifact('contrast.log'), checked.stdout + checked.stderr);
    expect(checked.status).toBe(0);
    await owner.screenshot({ path: artifact('owner.png') });
    await change('closed', targetRef, '/editor.wordWrap', 'on', 'begin');
    const reopened = await otherWindow();
    expect(reopened).not.toBe(targetRef);
    await send('stale', [read('stale-ref', '/editor.wordWrap')]);
    await change('lost', reopened, '/editor.wordWrap', 'on', 'finish');
  }
  expect(evidence.errors).toEqual([]);
  evidence.phase = 'done';
} finally {
  const live = owner?.isClosed() ? observer : owner;
  if (evidence.phase !== 'done' && live && !live.isClosed()) await live.screenshot({ path: artifact('failure.png') });
  await writeFile(artifact('browser-result.json'), JSON.stringify(evidence, null, 2));
  await run.close();
}
