import { launchSettingsDesktop, scheduleSettingsTask } from '../../../support/workbench/settings_desktop.mjs';
import { writeFile } from 'node:fs/promises';
import { join } from 'node:path';
import { chromium } from 'playwright';
import { expect } from 'playwright/test';
import { planChatCalls } from '../../../support/e2e_control/browser_client.mjs';

const scene = JSON.parse(process.env.BACKYARD_MANAGEMENT_SCENE);
const browser = await chromium.launch({ executablePath: process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH,
  args: ['--no-sandbox', '--disable-dev-shm-usage'] });
const evidence = { phase: 'start', actions: [0, 0], writes: [], errors: [] };
const starts = new Map();
let closeDesktop;
const launch = async index => {
  const desktop = index === 1 && process.env.BACKYARD_SETTINGS_TEST_HOME;
  const page = desktop ? await launchSettingsDesktop(scene.url, close => { closeDesktop = close; }, evidence)
    : await browser.newPage({ viewport: { width: index ? 820 : 1280, height: 860 } });
  page.setDefaultTimeout(30000);
  page.on('pageerror', error => evidence.errors.push(error.message));
  page.on('websocket', socket => socket.on('framereceived', ({ payload }) => {
    if (typeof payload === 'string' && payload.includes('"event":"action"') && payload.includes('"action_id"')) {
      evidence.actions[index]++;
      starts.set(JSON.parse(payload).data.action_id, performance.now());
    }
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
  evidence.timings = [];
  observer.on('request', request => {
    if (request.url().includes('/client-actions/reply')) {
      const { phase, result, action_id } = request.postDataJSON();
      if (phase === 'finish') {
        replies.push(result);
        evidence.timings.push({ state: result.state, bytes: new TextEncoder().encode(JSON.stringify(result)).length,
          elapsed: starts.has(action_id) ? performance.now() - starts.get(action_id) : null });
      }
    }
  });
  const command = (id, ...args) => observer.evaluate(([id, ...args]) =>
    globalThis.workbench.commands.executeCommand(id, ...args), [id, ...args]);
  await command('workbench.action.files.newUntitledFile');
  await command('type', { text: 'observer-draft' });
  const draft = observer.locator('.editor-instance:visible .monaco-editor .view-lines').last();
  await expect(draft).toContainText('observer-draft');
  const focus = await observer.evaluateHandle(() => document.activeElement);
  evidence.focus = [await focus.evaluate(node => node.localName + '.' + node.className)];
  const layout = await draft.boundingBox();
  await owner.bringToFront();
  const schedule = content => scheduleSettingsTask({ ...scene, token, gateway, session, thread }, content);
  evidence.planned = [];
  const code = `async def ui(args):
    response = await call("invoke_extension_tool", {"tool_name":"workbench_ui","arguments":args})
    return response["result"]
preview = await call("invoke_extension_tool", {"tool_name":"preview_settings","arguments":{"client_ref":"${ref}","fields":{"/backyard.notifications.newReply.sound":True}}})
opened = await ui({"action":"open","client_ref":"${ref}","page":"notifications"})
view = opened["view_ref"]
snapshot = await ui({"action":"snapshot","view_ref":view})
sound = [item for item in snapshot["items"] if item["role"] == "checkbox"][-1]
clicked = await ui({"action":"click","view_ref":view,"control_ref":sound["control_ref"]})
expired = await ui({"action":"click","view_ref":view,"control_ref":sound["control_ref"]})
closed = await ui({"action":"close","view_ref":view})
stale = await call("invoke_extension_tool", {"tool_name":"apply_settings","arguments":{"preview_id":preview["result"]["preview_id"]}})
[opened["mode"], clicked["state"], expired["state"], closed["state"], stale["result"]["state"]]`;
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
  const connection = `async def ui(args):
    response = await call("invoke_extension_tool", {"tool_name":"workbench_ui","arguments":args})
    return response["result"]
view = (await ui({"action":"open","client_ref":"${ref}","page":"connections"}))["view_ref"]
async def snapshot():
    return await ui({"action":"snapshot","view_ref":view})
for attempt in range(10):
    state = await snapshot()
    choices = [row for row in state["items"] if row.get("name","").startswith("导入目标") and row.get("control_ref")]
    if len(choices) == 1:
        break
await ui({"action":"click","view_ref":view,"control_ref":choices[0]["control_ref"]})
state = await snapshot()
status = [row["name"] for row in state["items"] if row.get("name") == "已连接"][0]
add = [row for row in state["items"] if row.get("name") == "添加 SSH 连接"][0]
await ui({"action":"click","view_ref":view,"control_ref":add["control_ref"]})
manual = (await snapshot())["receipt"]
shot = await ui({"action":"screenshot","view_ref":view})
await ui({"action":"close","view_ref":view})
[status, manual["state"], shot["state"]]`;
  const planned = [
    { label: 'discovery', calls: [{ id: 'discover', name: 'search_tools', arguments: { tool_ids: ['workbench_ui'] } }] },
    extension('clients', 'workbench_ui', { action: 'list_clients' }),
    extension('ambiguous', 'workbench_ui', { action: 'open', page: 'notifications' }),
    extension('current', 'workbench_ui', { action: 'open', page: 'notifications', client_target: 'current' }),
    extension('gone', 'workbench_ui', { action: 'open', page: 'notifications', client_ref: '0'.repeat(32) }),
    extension('wrong', 'workbench_ui', { action: 'open', page: 'notifications', client_ref: ownerRef, mode: 'existing' }),
    { label: 'ui', calls: [{ id: 'ui', name: 'run_code', arguments: { code } }] },
    extension('verify', 'read_settings', { domain: 'client', identity: '/backyard.notifications.newReply.sound', client_ref: ref }),
    extension('unsupported', 'workbench_ui', { action: 'open', page: 'updates', client_ref: ref }),
    { label: 'create', calls: [{ id: 'create', name: 'run_code', arguments: { code: create } }] },
    { label: 'connection', calls: [{ id: 'connection', name: 'run_code', arguments: { code: connection } }] },
    extension('navigate', 'workbench_ui', { action: 'open', page: 'plugins', mode: 'existing', client_ref: ref }),
    extension('release', 'workbench_ui', { action: 'open', page: 'connections', client_ref: ref }),
    { label: 'done', text: '工作台回执已收到' },
  ];
  evidence.planned = await planChatCalls(session, thread, planned, 'browser-chat-tool-loop-stub', scene.endpoint);
  evidence.phase = 'ui';
  evidence.task = await schedule('/workbench existing ' + ref + '\n在指定的第二个工作台中关闭通知声音，添加测试工作区，再查看连接。');
  await expect.poll(() => replies.some(reply => reply.receipt?.state === 'created'), { timeout: 90000 }).toBe(true);
  await expect(draft).toContainText('observer-draft');
  expect(await draft.boundingBox()).toEqual(layout);
  evidence.focus.push(await observer.evaluate(() => document.activeElement.localName + '.' + document.activeElement.className));
  expect(await observer.evaluate(node => node === document.activeElement, focus)).toBe(true);
  await command('undo');
  await expect(draft).not.toContainText('observer-draft');
  await command('workbench.action.revertAndCloseActiveEditor');
  evidence.draft = 'preserved';
  const stop = observer.getByRole('button', { name: '停止操作', exact: true });
  await expect(stop).toBeVisible({ timeout: 90000 });
  await expect.poll(() => replies.some(reply => reply.mode === 'existing' && reply.state === 'opened')).toBe(true);
  await observer.keyboard.press('Escape');
  await expect(stop).toBeHidden();
  evidence.takeover = true;
  await expect(owner.getByText('工作台回执已收到', { exact: true })).toBeVisible({ timeout: 65000 });
  await expect(observer.locator('iframe[title="Agent 正在操作工作台"]')).toHaveCount(0);
  expect(evidence.actions).toEqual([0, replies.length]);
  expect(replies.some(item => item.receipt?.state === 'created')).toBe(true);
  expect(evidence.writes).toEqual([]);
  expect(replies.slice(0, 9).map(item => item.state)).toEqual(['preview', 'opened', 'snapshot', 'dispatched', 'expired_control', 'closed',
    'conflict', 'read', evidence.updates ? 'opened' : 'unsupported']);
  expect(replies.filter(reply => reply.state === 'opened')).toHaveLength(evidence.updates ? 6 : 5);
  expect(replies.filter(reply => reply.state === 'closed')).toHaveLength(evidence.updates ? 5 : 4);
  expect(replies[0].before).toBe(true);
  expect(replies[7].effective).toBe(false);
  await expect(observer.getByTestId('composer-input')).toHaveCount(0);
  expect(replies.some(item => item.state === 'expired')).toBe(true);
  expect(evidence.errors).toEqual([]);
  expect(evidence.timings.every(sample => sample.elapsed !== null)).toBe(true);
  // 常驻流不会结束。以最后一个清理回执为界，只统计后续业务 HTTP。
  evidence.idleRequests = [];
  observer.on('request', request => {
    const path = new URL(request.url()).pathname;
    if (evidence.phase === 'ui' && path.startsWith('/api/')) evidence.idleRequests.push(path);
  });
  await new Promise(resolve => setTimeout(resolve, 3000));
  // 真机不支持检查时，单独验证真实页面与 IPC 契约。只替换安装桥，绝不连接用户的安装实例。
  if (evidence.desktop && !evidence.updates) {
    evidence.phase = 'update-bridge';
    const boundary = await observer.evaluateHandle(() => {
      let state = { status: 'idle', version: '1.0.0', operation: null };
      const calls = [], subscriptions = new Set();
      window.backyardInstalledUpdates = {
        async installation() { return { ...state, source_url: 'https://example.invalid/private-source' }; },
        observe(listener) { subscriptions.add(listener); return () => subscriptions.delete(listener); },
        async check() {
          calls.push('check');
          state = { status: 'available', version: '1.0.1', operation: 'test-operation' };
          return false;
        },
        async download() { calls.push('download'); state.status = 'ready'; },
        async restart() { calls.push('restart'); },
      };
      return () => {
        delete window.backyardInstalledUpdates;
        return { calls, subscriptions: subscriptions.size };
      };
    });
    const update = `async def ui(args):
    response = await call("invoke_extension_tool", {"tool_name":"workbench_ui","arguments":args})
    return response["result"]
denied = await ui({"action":"open","page":"updates","client_ref":"${ref}","mode":"existing"})
opened = await ui({"action":"open","page":"updates","client_target":"electron"})
view = opened["view_ref"]
async def snap():
    return await ui({"action":"snapshot","view_ref":view})
states = []
for expected in ["idle","available","ready"]:
    state = await snap()
    states.append(state["receipt"])
    if state["receipt"]["state"] != expected or expected == "ready":
        break
    start = [item for item in state["items"] if item.get("name") == "检查并更新"][0]
    await ui({"action":"click","view_ref":view,"control_ref":start["control_ref"]})
await ui({"action":"close","view_ref":view})
[denied["state"], opened["mode"], states, [item.get("name") for item in state["items"] if item.get("control_ref")]]`;
    evidence.updatePlan = await planChatCalls(session, thread, [
      { label: 'updates', calls: [{ id: 'updates', name: 'run_code', arguments: { code: update } }] },
      { label: 'end-updates', text: '更新准备流程已结束' },
    ], 'browser-chat-tool-loop-stub', scene.endpoint);
    evidence.updateTask = await schedule('检查并准备桌面更新，不重启');
    await expect(owner.getByText('更新准备流程已结束', { exact: true })).toBeVisible({ timeout: 60000 });
    evidence.bridge = await boundary.evaluate(finish => finish());
    expect(evidence.bridge).toEqual({ calls: ['check', 'download'], subscriptions: 0 });
  }
  evidence.phase = 'done';
} finally {
  if (evidence.phase !== 'done' && owner) await owner.screenshot({ path: join(scene.artifacts, 'failure.png') });
  await writeFile(join(scene.artifacts, 'browser-result.json'), JSON.stringify(evidence, null, 2));
  try { await closeDesktop?.(); } finally { await browser.close(); }
}
