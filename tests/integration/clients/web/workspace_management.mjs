import { launchSettingsDesktop } from '../../../support/workbench/settings_desktop.mjs';
import { writeFile } from 'node:fs/promises';
import { join } from 'node:path';
import { chromium } from 'playwright';
import { expect } from 'playwright/test';
import { planChatCalls } from '../../../support/e2e_control/browser_client.mjs';

const scene = JSON.parse(process.env.BACKYARD_MANAGEMENT_SCENE);
const browser = await chromium.launch({ executablePath: process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH,
  args: ['--no-sandbox', '--disable-dev-shm-usage'] });
const evidence = { phase: 'start', actions: [0, 0], writes: [], errors: [] };
let closeDesktop;
const launch = async index => {
  const desktop = index === 1 && process.env.BACKYARD_SETTINGS_TEST_HOME;
  const page = desktop ? await launchSettingsDesktop(scene.url, close => { closeDesktop = close; }, evidence)
    : await browser.newPage({ viewport: { width: index ? 820 : 1280, height: 860 } });
  page.setDefaultTimeout(30000);
  page.on('pageerror', error => evidence.errors.push(error.message));
  page.on('websocket', socket => socket.on('framereceived', ({ payload }) => {
    if (typeof payload === 'string' && payload.includes('"event":"action"') && payload.includes('"action_id"'))
      evidence.actions[index]++;
  }));
  page.on('request', request => {
    if (request.url().includes('/definition-sync')
      || (request.url().includes('/config/sources/') && ['PUT', 'POST'].includes(request.method())))
      evidence.writes.push({ index, method: request.method(), path: new URL(request.url()).pathname });
  });
  if (!desktop) await page.goto(scene.url, { waitUntil: 'domcontentloaded' });
  await expect(page.locator('.native-session-navigation')).toBeVisible({ timeout: 30000 });
  return page;
};
let owner;
try {
  owner = await launch(0);
  const { gateway, session, thread } = await owner.evaluate(async () => {
    const headers = { 'Content-Type': 'application/json',
      'X-Local-Token': (await (await fetch('/api/gateway/auth/local-credential')).json()).data.token };
    const target = (await (await fetch('/api/gateway/workspaces', { headers })).json()).data.active_workspace;
    const response = await fetch('/api/v1/sessions', { method: 'POST', headers: { ...headers,
      'X-Backyard-Target-Gateway-Id': target.gateway_id, 'X-Backyard-Workspace-Id': target.workspace_id },
      body: JSON.stringify({ agent_id: 'default' }) });
    const data = (await response.json()).data;
    return { gateway: target.gateway_id, session: data.session_id, thread: data.thread_id };
  });
  const open = async page => {
    await expect(page.getByTestId('workspace-node-' + JSON.stringify([gateway, scene.workspace]))).toBeVisible({ timeout: 30000 });
    await page.evaluate(uri => globalThis.workbench.commands.executeCommand('_workbench.open', uri),
      'backyard://' + gateway + '/workspace/' + scene.workspace + '/resources/session/' + session + '/threads/' + thread);
    await expect(page.getByTestId('composer-input')).toBeEditable({ timeout: 30000 });
  };
  await open(owner);
  const token = await owner.evaluate(async () => (await (await fetch('/api/gateway/auth/local-credential')).json()).data.token);
  async function clients() {
    const response = await fetch(new URL('/api/gateway/client-actions/dispatch', scene.url), { method: 'POST',
      headers: { 'Content-Type': 'application/json', 'X-Local-Token': token },
      body: JSON.stringify({ gateway_id: gateway, workspace_id: scene.workspace, kind: 'ui',
        operation_id: crypto.randomUUID(), payload: { action: 'list_clients' } }) });
    if (!response.ok) throw new Error(await response.text());
    return (await response.json()).data.clients;
  }
  await expect.poll(async () => (await clients()).length).toBe(1);
  const ownerRef = (await clients())[0].client_ref;
  const observer = await launch(1);
  await expect.poll(async () => (await clients()).length).toBe(2);
  const ref = (await clients()).find(client => client.client_ref !== ownerRef).client_ref;
  expect((await clients()).find(client => client.client_ref === ref).host).toBe(evidence.desktop ? 'electron' : 'web');
  evidence.updates = await observer.evaluate(() => Boolean(window.backyardInstalledUpdates));
  const replies = evidence.replies = [];
  observer.on('request', request => {
    if (request.url().includes('/client-actions/reply')) {
      const { phase, result } = request.postDataJSON();
      if (phase === 'finish') replies.push(result);
    }
  });
  await owner.bringToFront();
  const composer = owner.getByTestId('composer-input');
  evidence.planned = [];
  const code = `async def ui(args):
    response = await call("invoke_extension_tool", {"tool_name":"workbench_ui","arguments":args})
    return response["result"]
opened = await ui({"action":"open","client_ref":"${ref}","page":"notifications"})
view = opened["view_ref"]
snapshot = await ui({"action":"snapshot","view_ref":view})
sound = [item for item in snapshot["items"] if item["role"] == "checkbox"][-1]
clicked = await ui({"action":"click","view_ref":view,"control_ref":sound["control_ref"]})
expired = await ui({"action":"click","view_ref":view,"control_ref":sound["control_ref"]})
closed = await ui({"action":"close","view_ref":view})
[opened["mode"], clicked["state"], expired["state"], closed["state"]]`;
  const extension = (id, tool_name, args) => ({ label: id, calls: [{ id, name: 'invoke_extension_tool', arguments: { tool_name, arguments: args } }] });
  const create = `async def ui(args):
    response = await call("invoke_extension_tool", {"tool_name":"workbench_ui","arguments":args})
    return response["result"]
view = (await ui({"action":"open","client_ref":"${ref}","page":"add_workspace"}))["view_ref"]
async def snapshot():
    return await ui({"action":"snapshot","view_ref":view})
async def find_control(name):
    for attempt in range(8):
        state = await snapshot()
        matches = [item for item in state["items"] if item.get("name") == name and item.get("control_ref")]
        if len(matches) == 1:
            return matches[0]
    raise ValueError(name)
local = await find_control("当前电脑")
await ui({"action":"click","view_ref":view,"control_ref":local["control_ref"]})
directory = ${JSON.stringify(scene.directory)}
for attempt in range(5):
    path = await find_control("目标主机目录路径")
    filled = await ui({"action":"fill","view_ref":view,"control_ref":path["control_ref"],"value":directory})
    if filled["state"] != "expired_control":
        break
for attempt in range(8):
    current = await snapshot()
    fields = [item for item in current["items"] if item.get("name") == "目标主机目录路径" and item.get("value") == directory]
    buttons = [item for item in current["items"] if item.get("name") == "添加工作区" and item.get("control_ref")]
    if len(fields) == 1 and len(buttons) == 1:
        submitted = await ui({"action":"click","view_ref":view,"control_ref":buttons[0]["control_ref"]})
        if submitted["state"] == "dispatched":
            break
for attempt in range(10):
    result = (await snapshot()).get("receipt")
    if result and result["state"] != "pending":
        break
await ui({"action":"close","view_ref":view})
result`;
  const planned = [
    { label: 'discovery', calls: [{ id: 'discover', name: 'search_tools', arguments: { tool_ids: ['workbench_ui'] } }] },
    extension('clients', 'workbench_ui', { action: 'list_clients' }),
    extension('ambiguous', 'workbench_ui', { action: 'open', page: 'notifications' }),
    { label: 'ui', calls: [{ id: 'ui', name: 'run_code', arguments: { code } }] },
    extension('verify', 'read_settings', { domain: 'client', identity: '/backyard.notifications.newReply.sound', client_ref: ref }),
    extension('unsupported', 'workbench_ui', { action: 'open', page: 'updates', client_ref: ref }),
    { label: 'create', calls: [{ id: 'create', name: 'run_code', arguments: { code: create } }] },
    extension('release', 'workbench_ui', { action: 'open', page: 'connections', client_ref: ref }),
    { label: 'done', text: '工作台回执已收到' },
  ];
  evidence.planned = await planChatCalls(session, thread, planned, 'browser-chat-tool-loop-stub', scene.endpoint);
  evidence.phase = 'ui';
  await composer.fill('在指定的第二个工作台中关闭通知声音，添加测试工作区，再查看连接。');
  await expect(owner.getByTestId('composer-send')).toHaveAttribute('aria-disabled', 'false');
  await composer.press('Enter');
  await expect(owner.getByText('工作台回执已收到', { exact: true })).toBeVisible({ timeout: 65000 });
  await expect(observer.locator('iframe[title="Agent 正在操作工作台"]')).toHaveCount(0);
  expect(evidence.actions).toEqual([0, replies.length]);
  expect(replies.some(item => item.receipt?.state === 'created')).toBe(true);
  expect(evidence.writes).toEqual([]);
  expect(replies.slice(0, 7).map(item => item.state)).toEqual(['opened', 'snapshot', 'dispatched', 'expired_control', 'closed',
    'read', evidence.updates ? 'opened' : 'unsupported']);
  expect(replies.filter(reply => reply.state === 'opened')).toHaveLength(evidence.updates ? 4 : 3);
  expect(replies.filter(reply => reply.state === 'closed')).toHaveLength(evidence.updates ? 4 : 3);
  expect(replies[5].effective).toBe(false);
  await expect(observer.getByTestId('composer-input')).toHaveCount(0);
  expect(evidence.errors).toEqual([]);
  evidence.phase = 'done';
} finally {
  if (evidence.phase !== 'done' && owner) await owner.screenshot({ path: join(scene.artifacts, 'failure.png') });
  await writeFile(join(scene.artifacts, 'browser-result.json'), JSON.stringify(evidence, null, 2));
  try { await closeDesktop?.(); } finally { await browser.close(); }
}
