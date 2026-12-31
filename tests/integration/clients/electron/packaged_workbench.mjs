import assert from 'node:assert/strict';
import { createServer } from 'node:http';
import { createWriteStream } from 'node:fs';
import { mkdir, readFile, writeFile } from 'node:fs/promises';
import { join } from 'node:path';
import { once } from 'node:events';
import { finished } from 'node:stream/promises';
import { createHash } from 'node:crypto';
import { createProxyServer } from 'http-proxy-3';
import { _electron, expect } from 'playwright/test';
import { TestRunContext } from '../../../harness/js/run-context.mjs';
import { testControl } from '../../../support/e2e_control/browser_client.mjs';
import { paneSample } from '../../../support/workbench/scenarios/pane_appearance.mjs';
import { observeImageCache } from './image_cache.mjs';
import { readonlyDocumentProbe } from './readonly_documents.mjs';

function required(name) {
  const value = process.env[name];
  if (!value) throw new Error(`缺少环境变量 ${name}`);
  return value;
}
const executable = required('BACKYARD_ELECTRON_EXECUTABLE');
const gateway = required('BACKYARD_ELECTRON_GATEWAY');
const { gateway_id: gatewayId, workspace_id: workspaceId } = JSON.parse(required('BACKYARD_ELECTRON_OWNER'));
const runtime = required('BACKYARD_ELECTRON_RUNTIME');
const artifacts = required('BACKYARD_ELECTRON_ARTIFACTS');
const scope = TestRunContext.fromTestFile('tests/integration/clients/electron/test_packaged_workbench.py');
const cwd = join(runtime, 'launch-directory');
const emptyPath = join(runtime, 'empty-path');
const profile = join(runtime, 'profile-a');
const prompt = 'ELECTRON_PACKAGED_USER_MESSAGE';
const answer = 'ELECTRON_PACKAGED_AGENT_RESPONSE';
const draft = 'ELECTRON_PACKAGED_UNSENT_DRAFT';
const pageErrors = [], consoleErrors = [], proxyErrors = [], heldRequests = [], launches = [], receipts = [];
const storageErrors = () => consoleErrors.filter(entry => /IndexedDB|database.*closed/i.test(entry.text));
const checks = {};
const startup = { requests: [] };
let measureStartup = false;
const appearance = {};
const imageReads = [];
const readonlyReads = [], readonlyDocuments = readonlyDocumentProbe(readonlyReads, checks);
let owner, app, page, auxiliary, delay = false, release = () => {}, failure;
let gate = Promise.resolve();
let proxyOrigin;
await mkdir(cwd, { recursive: true });
await mkdir(emptyPath, { recursive: true });

// 延迟点位于原生应用启动之前，避免 firstWindow 返回时初始化请求已完成。
const proxy = createProxyServer({ target: gateway, ws: true, xfwd: true });
proxy.on('error', (error, _request, response) => {
  proxyErrors.push(String(error));
  if (response && 'writeHead' in response && !response.headersSent) response.writeHead(502);
  response?.end(String(error));
});
const sockets = new Set();
const server = createServer((request, response) => {
  const url = new URL(request.url, gateway);
  if (measureStartup && (url.pathname === '/api/gateway/workspaces' || url.pathname.startsWith('/api/v1/'))) {
    const entry = { path: url.pathname, method: request.method, at: performance.now() };
    startup.requests.push(entry);
    response.on('finish', () => {
      entry.status = response.statusCode;
      entry.requestId = response.getHeader('X-Request-ID');
    });
  }
  if (delay && request.method === 'GET' && owner
    && url.pathname === `/api/v1/sessions/${owner.session_id}/bootstrap`
    && url.searchParams.get('thread_id') === owner.thread_id
    && request.headers['x-backyard-workspace-id'] === workspaceId
    && request.headers['x-backyard-target-gateway-id'] === gatewayId) {
    heldRequests.push({ path: request.url, gatewayId: request.headers['x-backyard-target-gateway-id'], workspaceId: request.headers['x-backyard-workspace-id'] });
    void gate.then(() => proxy.web(request, response));
  } else proxy.web(request, response);
});
server.on('connection', socket => { sockets.add(socket); socket.on('close', () => sockets.delete(socket)); });
server.on('upgrade', (request, socket, head) => proxy.ws(request, socket, head));
scope.addCleanup('Electron 延迟代理监听', async () => {
  release();
  server.closeAllConnections();
  for (const socket of sockets) socket.destroy();
  if (server.listening) await new Promise((resolve, reject) => server.close(error => error ? reject(error) : resolve()));
});

function holdBootstrap() {
  delay = true;
  gate = new Promise(resolve => { release = resolve; });
}
function threadSurface(target) {
  return target.locator(`section.backyard-thread[data-workspace-id="${owner.workspace_id}"][data-session-id="${owner.session_id}"][data-thread-id="${owner.thread_id}"]`);
}
async function showConversation(thread) {
  const toggle = thread.getByRole('button', { name: '切换会话资源', exact: true });
  if (await toggle.getAttribute('aria-expanded') === 'true') await toggle.click();
  await expect(thread.getByTestId('composer-input')).toBeVisible();
}
async function expectRestoredAnswer(thread) {
  const transcript = thread.locator('.chat-stream-shell');
  await transcript.locator('.chat-markdown-show-full[aria-expanded="false"]').click();
  await expect(transcript).toContainText(answer);
}
const chooseTheme = async (target, name, scheme) => {
  const command = page.evaluate(() => globalThis.workbench.commands.executeCommand('workbench.action.selectTheme'));
  await target.locator('.quick-input-widget input').fill(name);
  await target.locator('.quick-input-list .monaco-list-row').filter({ hasText: name }).first().click();
  await command;
  await expect(target.locator('.monaco-workbench')).toHaveClass({
    dark: /\bvs-dark\b/, light: /\bvs\b(?!-dark)/, contrast: /\bhc-black\b/,
  }[scheme]);
};
const surfaceColor = target => target.evaluate(node => {
  const style = getComputedStyle(node);
  return [style.colorScheme, style.getPropertyValue('--bkyd-reading-background').trim(),
    style.getPropertyValue('--bkyd-reading-foreground').trim()];
});
async function payload(response) {
  assert.equal(response.status(), 200, await response.text());
  const value = await response.json();
  assert.ok(value.request_id);
  assert.equal(response.headers()['x-request-id'], value.request_id);
  receipts.push({ path: new URL(response.url()).pathname, requestId: value.request_id });
  return value.data;
}
async function api(target, path, body) {
  return target.evaluate(async ({ path, gatewayId, workspaceId, body }) => {
    const credential = await fetch('/api/gateway/auth/local-credential');
    if (!credential.ok) throw new Error(`本地凭据 HTTP ${credential.status}`);
    const token = (await credential.json()).data.token;
    const headers = { 'X-Local-Token': token, 'X-Backyard-Target-Gateway-Id': gatewayId, 'X-Backyard-Workspace-Id': workspaceId };
    const request = body === undefined ? { headers }
      : { method: 'POST', body: JSON.stringify(body), headers: { ...headers, 'Content-Type': 'application/json' } };
    const response = await fetch(path, request);
    const value = await response.json();
    if (!response.ok) throw new Error(`HTTP ${response.status}: ${JSON.stringify(value)}`);
    if (!value.request_id || response.headers.get('x-request-id') !== value.request_id) throw new Error(`request_id 不一致：${path}`);
    return value;
  }, { path, gatewayId, workspaceId, body });
}
async function removeResource(target, resource) {
  const path = `/api/v1/resources/${resource.resource_id}`;
  const { request_id: requestId } = await api(target, `${path}/delete`, { expected_revision: resource.owner_revision });
  receipts.push({ path: `${path}/delete`, requestId });
}
async function terminalColors(target, frame) {
  const rows = frame.locator('.xterm-rows');
  const ansi = rows.getByText('ANSI_NATIVE', { exact: true });
  const plain = rows.getByText('PLAIN_NATIVE', { exact: true });
  await expect(ansi).toBeVisible();
  const readColor = (locator, property) => locator.evaluate((node, name) => getComputedStyle(node).getPropertyValue(name), property);
  const ansiColor = await readColor(ansi, 'color');
  const plainColor = await readColor(plain, 'color');
  const bounds = await ansi.boundingBox();
  assert.ok(bounds);
  await target.mouse.dblclick(bounds.x + bounds.width / 2, bounds.y + bounds.height / 2);
  const selection = frame.locator('.xterm-selection div').first();
  await expect(selection).toBeVisible();
  const colors = {
    ansi: ansiColor,
    plain: plainColor,
    selection: await readColor(selection, 'background-color'),
  };
  await frame.locator('.xterm-helper-textarea').focus();
  const cursor = frame.locator('.xterm-rows .xterm-cursor-block');
  await expect(cursor).toBeVisible();
  await expect.poll(async () => {
    colors.cursor = await readColor(cursor, 'background-color');
    return colors.cursor;
  }).not.toBe('rgba(0, 0, 0, 0)');
  assert.notEqual(colors.ansi, colors.plain);
  assert.notEqual(colors.selection, 'rgba(0, 0, 0, 0)');
  return colors;
}
async function launch(home, { awaitEditors = true } = {}) {
  const args = ['--no-sandbox', '--use-fake-device-for-media-stream', `--gateway=${proxyOrigin}`];
  const instance = await _electron.launch({ executablePath: executable, args, cwd,
    env: { ...process.env, BACKYARD_HOME: home, PATH: emptyPath }, timeout: 60_000 });
  const nativeProcess = instance.process();
  const logs = [];
  scope.addCleanup(`原生应用 ${launches.length + 1}`, async () => {
    const errors = [];
    try { if (nativeProcess.exitCode === null && nativeProcess.signalCode === null) await instance.close(); }
    catch (error) { errors.push(error); }
    for (const { channel, log } of logs) {
      nativeProcess[channel].unpipe(log);
      if (!log.writableEnded) log.end();
      try { await finished(log); } catch (error) { errors.push(error); }
    }
    if (errors.length) throw new AggregateError(errors, '释放原生应用及日志失败');
  });
  const logNumber = launches.length + 1;
  for (const channel of ['stdout', 'stderr']) {
    const log = createWriteStream(join(artifacts, `electron-${logNumber}.${channel}.log`), { flags: 'wx' });
    nativeProcess[channel].pipe(log);
    logs.push({ channel, log });
  }
  const location = await instance.evaluate(({ app }) => ({ appPath: app.getAppPath(), packaged: app.isPackaged,
    userData: app.getPath('userData'), cwd: process.cwd(), path: process.env.PATH }));
  assert.equal(location.packaged, true);
  assert.ok(location.appPath.endsWith('/resources/app.asar'));
  assert.equal(location.userData, join(home, 'clients/electron'));
  assert.equal(location.cwd, cwd);
  assert.equal(location.path, emptyPath);
  const launchRecord = { args, location };
  launches.push(launchRecord);
  app = instance;
  page = await instance.firstWindow();
  readonlyDocuments.observe(page);
  page.setDefaultTimeout(30_000);
  page.on('pageerror', error => pageErrors.push(String(error)));
  page.on('console', message => {
    if (message.type() === 'error') consoleErrors.push({ launch: logNumber, text: message.text(), location: message.location() });
  });
  // firstWindow 只交付窗口，先等待真实根文档加载，再开始原有控件可见性断言。
  await page.waitForURL(url => url.protocol === 'http:' && url.hostname === '127.0.0.1'
    && url.pathname === '/' && url.search === '', { waitUntil: 'domcontentloaded' });
  launchRecord.url = page.url();
  await page.waitForFunction(mark => performance.getEntriesByName(mark, 'mark').length > 0,
    awaitEditors ? 'code/didRestoreEditors' : 'code/willStartWorkbench');
  await expect(page.locator('#workbench .monaco-workbench')).toBeVisible();
  await expect(page.getByTestId("workspace-navigation-root-drop-target")).toBeVisible();
  return page;
}
async function closeNative() {
  const processHandle = app.process();
  const exited = once(processHandle, 'exit');
  await app.evaluate(({ BrowserWindow }) => BrowserWindow.getAllWindows()[0].close());
  const [code, signal] = await exited;
  assert.equal(code, 0);
  assert.equal(signal, null);
  app = undefined;
}

try {
  server.listen(Number(required('BACKYARD_ELECTRON_PROXY_PORT')), '127.0.0.1');
  await once(server, 'listening');
  proxyOrigin = `http://127.0.0.1:${server.address().port}`;
  await launch(profile);
  const blockRenderer = route => route.abort();
  await page.route('**/out/main.js', blockRenderer);
  try {
    await page.reload();
    const diagnostic = page.locator('#startup-error');
    await diagnostic.locator('summary').click();
    const details = diagnostic.locator('pre');
    await expect(details).toContainText('/out/main.js');
    appearance.startup = {};
    for (const scheme of ['light', 'dark']) {
      // 在同一个打包 renderer 中固定首屏的媒体条件，避免依赖 Xvfb 的桌面主题通知。
      await page.emulateMedia({ colorScheme: scheme });
      await page.waitForFunction(scheme => matchMedia('(prefers-color-scheme: ' + scheme + ')').matches, scheme);
      appearance.startup[scheme] = await diagnostic.evaluate(node => {
        const { color, backgroundColor } = getComputedStyle(node);
        return { color, backgroundColor };
      });
      await page.screenshot({ path: join(artifacts, `native-startup-${scheme}.png`) });
    }
    assert.notDeepEqual(appearance.startup.light, appearance.startup.dark);
    await diagnostic.getByRole('button', { name: '复制安全诊断', exact: true }).click();
    await expect(diagnostic.getByRole('status')).toHaveText('已复制');
    assert.equal(await app.evaluate(({ clipboard }) => clipboard.readText()), await details.textContent());
  } finally {
    await page.emulateMedia({ colorScheme: null });
    await page.unroute('**/out/main.js', blockRenderer);
  }
  await page.locator('#startup-error').getByRole('button', { name: '重试', exact: true }).click();
  await page.waitForFunction(() => performance.getEntriesByName('code/didRestoreEditors', 'mark').length > 0);
  await expect(page.getByTestId('workspace-navigation-root-drop-target')).toBeVisible();
  checks.startupRetry = true;
  let probeImage = await observeImageCache(page, imageReads);
  checks.packagedAsar = true;
  const origin = new URL(page.url()).origin;
  for (const path of ['/api/gateway/health', '/api/gateway/workspaces', '/api/v1/workspace']) {
    const value = await api(page, path);
    receipts.push({ path, requestId: value.request_id });
    if (path.endsWith('/workspaces')) assert.deepEqual(value.data.active_workspace, { gateway_id: gatewayId, workspace_id: workspaceId });
  }
  assert.deepEqual(await page.evaluate(() => ({ require: typeof globalThis.require,
    process: typeof globalThis.process, electron: typeof globalThis.electron })),
  { require: 'undefined', process: 'undefined', electron: 'undefined' });
  const preferences = await app.evaluate(({ BrowserWindow }) => {
    const value = BrowserWindow.getAllWindows()[0].webContents.getLastWebPreferences();
    return { nodeIntegration: value.nodeIntegration, contextIsolation: value.contextIsolation,
      sandbox: value.sandbox, webviewTag: value.webviewTag };
  });
  assert.deepEqual(preferences, { nodeIntegration: false, contextIsolation: true, sandbox: true, webviewTag: false });
  checks.noRendererNode = true;
  // 仅替换硬件，授权仍由正式主进程判断。
  const permissions = await page.evaluate(async () => {
    async function request(frame, constraints) {
      try {
        const stream = await frame.navigator.mediaDevices.getUserMedia(constraints);
        const tracks = stream.getTracks();
        tracks.forEach(track => track.stop());
        return tracks.map(track => [track.kind, track.readyState]);
      } catch (error) {
        return error.name;
      }
    }
    const audio = await request(window, { audio: true });
    const video = await request(window, { video: true });
    const mixed = await request(window, { audio: true, video: true });
    const frame = document.createElement('iframe');
    frame.srcdoc = '<body></body>';
    await new Promise(resolve => {
      frame.onload = resolve;
      document.body.append(frame);
    });
    const nested = await request(frame.contentWindow, { audio: true });
    frame.remove();
    return { audio, video, mixed, nested };
  });
  assert.deepEqual(permissions, {
    audio: [['audio', 'ended']], video: 'NotAllowedError', mixed: 'NotAllowedError', nested: 'NotAllowedError',
  });
  checks.microphonePermission = true;

  const workspaceRow = page.getByTestId(`workspace-node-${JSON.stringify([gatewayId, workspaceId])}`);
  await workspaceRow.hover();
  const [createdResponse] = await Promise.all([
    page.waitForResponse(response => response.request().method() === 'POST'
      && new URL(response.url()).pathname === '/api/v1/sessions'),
    workspaceRow.getByRole('button', { name: '新建会话', exact: true }).click(),
  ]);
  assert.equal(createdResponse.request().headers()['x-backyard-workspace-id'], workspaceId);
  assert.equal(createdResponse.request().headers()['x-backyard-target-gateway-id'], gatewayId);
  owner = await payload(createdResponse);
  assert.ok(owner.session_id && owner.thread_id);
  assert.equal(owner.workspace_id, workspaceId);
  let thread = threadSurface(page);
  // 与正式 Web Composer 初始化同为 30 秒；新 profile 还需完成模型目录读取。
  await expect(thread.getByTestId('composer-input')).toBeVisible({ timeout: 30_000 });
  await chooseTheme(page, 'Dark Modern', 'dark');
  const agent = thread.locator('.composer-agent-button');
  await agent.click();
  const agentMenu = thread.locator('.composer-agent-menu');
  await expect(agentMenu).toBeVisible();
  await page.keyboard.press('Escape');
  await expect(agentMenu).toBeHidden();
  await expect(agent).toBeFocused();
  checks.themeAndOverlay = true;
  const workbench = page.locator('.monaco-workbench');
  const choosePreset = async label => {
    const selection = page.evaluate(() => globalThis.workbench.commands.executeCommand('backyard.appearance.selectPluginTheme'));
    await page.locator('.quick-input-widget .quick-input-list').getByText(label, { exact: true }).click();
    await selection;
  };
  const originalBackground = await workbench.evaluate(element => getComputedStyle(element).backgroundImage);
  await choosePreset('雪山湖泊 · Alpine Lake');
  await expect(workbench).toHaveClass(/backyard-plugin-theme/);
  await expect(workbench).toHaveCSS('background-image', /\/theme-packages\/.*alpine-lake\/background/);
  await choosePreset('雪峰溪谷 · Snowy Valley');
  await expect(workbench).toHaveCSS('background-image', /\/theme-packages\/.*snowy-valley\/background/);
  await chooseTheme(page, 'Dark High Contrast', 'contrast');
  await expect(workbench).toHaveCSS('background-image', 'none');
  await agent.click();
  await expect(agentMenu).toBeVisible();
  await page.screenshot({ path: join(artifacts, 'native-high-contrast.png') });
  await page.keyboard.press('Escape');
  await expect(agent).toBeFocused();
  await chooseTheme(page, 'Dark Modern', 'dark');
  await expect(workbench).toHaveCSS('background-image', /\/theme-packages\/.*snowy-valley\/background/);
  await choosePreset(/^(关闭插件主题|Disable Plugin Theme)$/);
  await expect(workbench).toHaveCSS('background-image', originalBackground);
  checks.pluginPresetAndContrast = true;
  const modelCallIds = await testControl({ action: 'plan_model', session_id: owner.session_id,
    thread_id: owner.thread_id, interactions: JSON.parse(required('BACKYARD_ELECTRON_INTERACTIONS')) });
  assert.equal(modelCallIds.length, 2);
  await thread.getByTestId('composer-input').fill(prompt);
  const threadPath = `/api/v1/sessions/${owner.session_id}/threads/${owner.thread_id}`;
  const messagePath = threadPath + '/messages';
  // 原请求超时后，产品会按同一操作查询回执。观察这两条正式返回路径，不重发。
  const sent = page.waitForRequest(request => request.method() === 'POST' && new URL(request.url()).pathname === messagePath);
  const response = page.waitForResponse(async reply => {
    const path = new URL(reply.url()).pathname;
    if (path === messagePath && reply.request().method() === 'POST') return true;
    if (!path.startsWith(threadPath + '/message-submissions/')) return false;
    return path.endsWith('/' + (await sent).postDataJSON().operation_id);
  });
  await thread.getByTestId('composer-send').click();
  const request = await sent;
  assert.equal(request.headers()['x-backyard-workspace-id'], workspaceId);
  assert.equal(request.headers()['x-backyard-target-gateway-id'], gatewayId);
  const reply = await response;
  const receipt = await payload(reply);
  if (reply.request().method() === 'GET') assert.equal(receipt.status, 'accepted');
  const accepted = reply.request().method() === 'GET' ? receipt.accepted : receipt;
  assert.equal(accepted.operation_id, request.postDataJSON().operation_id);
  assert.equal(accepted.session_id, owner.session_id);
  assert.equal(accepted.thread_id, owner.thread_id);
  await expect.poll(async () => {
    const job = (await api(page, `/api/v1/jobs/${accepted.job_id}`)).data;
    if (['failed', 'cancelled', 'timed_out', 'execution_lost'].includes(job.status)) throw new Error(JSON.stringify(job));
    return job.status;
  }, { timeout: 60_000 }).toBe('completed');
  await expect(thread.locator('.chat-stream-shell')).toContainText(answer, { timeout: 60_000 });

  const listing = (await api(page, '/api/v1/workspace/files')).data;
  const imageOwner = { gatewayId: (await api(page, '/api/gateway/health')).data.gateway_id,
    workspaceId: owner.workspace_id, rootUri: listing.path };
  const listed = listing.items.find(item => item.name === 'README.md');
  assert.ok(listed, '测试工作区必须提供 README.md');
  const fileUri = listed.path;
  assert.ok(fileUri.startsWith(`backyard://workspace/${owner.workspace_id}/`));
  const fileEndpoint = `/api/v1/workspace/files/content?scope=workspace&path=${encodeURIComponent(fileUri)}`;
  const original = (await api(page, fileEndpoint)).data;
  assert.equal(original.path, fileUri);
  const toggle = thread.getByRole('button', { name: '切换会话资源', exact: true });
  await toggle.click();
  await thread.getByRole('tab', { name: '文件', exact: true }).click();
  const root = thread.locator("[data-file-uri=" + JSON.stringify(listing.path) + "]").and(thread.locator('button.root'));
  await expect(root).toBeVisible();
  if (await root.getAttribute('aria-expanded') !== 'true') await root.click();
  const row = thread.locator("[data-file-uri=" + JSON.stringify(fileUri) + "]").and(thread.locator('button.files-tree-item'));
  await expect(row).toHaveCount(1);
  await row.click();
  await expect(thread.getByRole('region', { name: '文件代码预览区', exact: true })).toContainText('统一测试工作区');
  await expect(page.locator('.tabs-container .tab[data-resource-name="README.md"]')).toHaveCount(0);
  const backToFiles = thread.getByRole('button', { name: '返回文件树', exact: true });
  if (await backToFiles.isVisible()) await backToFiles.click();
  await row.click({ button: 'right' });
  await page.getByRole('menuitem', { name: '在编辑器中打开', exact: true }).click({ delay: 160 });
  const editor = page.locator('.monaco-editor:visible').getByRole('textbox');
  const content = `${original.content}\nELECTRON_PACKAGED_VIRTUAL_FILE_SAVE\n`;
  await expect(editor).toBeVisible();
  await editor.press('ControlOrMeta+A');
  await page.keyboard.insertText(content);
  const saving = page.waitForResponse(response => response.request().method() === 'PUT'
    && new URL(response.url()).pathname === '/api/v1/workspace/files/content');
  await editor.press('ControlOrMeta+S');
  const savedResponse = await saving;
  assert.equal(savedResponse.request().postDataJSON().expected_revision, original.revision);
  const saved = await payload(savedResponse);
  assert.equal(saved.content, content);
  assert.notEqual(saved.revision, original.revision);
  assert.equal((await api(page, fileEndpoint)).data.content, content);
  checks.fileSaved = true;
  const file = { uri: fileUri, revision: saved.revision,
    sha256: createHash('sha256').update(content).digest('hex') };
  await page.evaluate(() => globalThis.workbench.commands.executeCommand('workbench.action.closeActiveEditor'));
  thread = threadSurface(page);
  await expect(thread.getByTestId('composer-input')).toBeVisible();
  const coldImage = await probeImage(imageOwner, 'cold', 200);
  const warmImage = await probeImage(imageOwner, 'warm', 304);
  assert.equal(warmImage.response.etag, coldImage.response.etag);
  checks.imageRevalidated = true;
  thread = threadSurface(page);
  await showConversation(thread);
  await page.evaluate(() => globalThis.workbench.commands.executeCommand('workbench.action.splitEditorRight'));
  const split = thread.locator('.new-chat-input-area');
  await expect(split).toHaveCount(2);
  await expect(split.nth(1)).toBeVisible();
  assert.deepEqual(await surfaceColor(split.first()), await surfaceColor(split.nth(1)));
  const firstBounds = await split.first().boundingBox();
  const secondBounds = await split.nth(1).boundingBox();
  assert.ok(firstBounds && secondBounds && Math.abs(firstBounds.width - secondBounds.width) < 2);
  await page.evaluate(() => globalThis.workbench.commands.executeCommand('workbench.action.joinAllGroups'));
  await expect(split).toHaveCount(1);
  checks.splitTheme = true;
  await chooseTheme(page, 'Light Modern', 'light');
  const panel = page.locator('.part.panel');
  const attached = {};
  const resourceIds = new Set();
  for (const [kind, name, iframe] of [
    ['terminal', '新建交互终端', '.terminal-panel-frame'],
    ['browser', '新建浏览器', 'iframe.workspace-runtime-preview-frame.browser'],
  ]) {
    if (kind === 'browser') {
      // 冷启动共享 Chromium 可能超过 UI 的普通请求期限。经真实 Gateway 预热，随后由原按钮创建验收资源。
      const path = '/api/v1/resources/browsers';
      const { data: warm, request_id: requestId } = await api(page, path, {
        session_id: owner.session_id, thread_id: owner.thread_id, title: '原生验收预热',
      });
      receipts.push({ path, requestId });
      await removeResource(page, warm);
    }
    await page.evaluate(kind => globalThis.workbench.commands.executeCommand(`backyard.${kind}.focus`), kind);
    const [createdResource] = await Promise.all([
      page.waitForResponse(response => response.request().method() === 'POST'
        && new URL(response.url()).pathname === `/api/v1/resources/${kind}s`, { timeout: 45_000 }),
      panel.locator(':scope > .title').getByRole('button', { name, exact: true })
        .and(panel.locator(':not([aria-haspopup])')).click(),
    ]);
    resourceIds.add((await payload(createdResource)).resource_id);
    const frame = panel.frameLocator(iframe);
    await expect(frame.locator('#attach-toggle.is-attached')).toBeAttached();
    await expect.poll(async () => (await surfaceColor(frame.locator('html')))[0]).toBe('light');
    const light = await surfaceColor(frame.locator('html'));
    await chooseTheme(page, 'Dark Modern', 'dark');
    await expect.poll(async () => (await surfaceColor(frame.locator('html')))[0]).toBe('dark');
    await expect(frame.locator('#attach-toggle.is-attached')).toBeAttached();
    const dark = await surfaceColor(frame.locator('html'));
    assert.equal(light[0], 'light');
    assert.notEqual(light[1], dark[1]);
    const selected = panel.locator(':scope > .title .composite-bar .action-item.checked > .action-label');
    const sample = await paneSample(selected, artifacts, 'native-' + kind);
    const roles = ['focus-border', 'toolbar-active-background', 'text-disabled'];
    const palette = await panel.locator(iframe).evaluate((node, roles) =>
      roles.map(role => getComputedStyle(node).getPropertyValue('--bkyd-' + role).trim()), roles);
    assert.ok(palette.every(Boolean), kind + ' 宿主缺少必需颜色');
    const frameColors = () => frame.locator('html').evaluate((node, roles) =>
      roles.map(role => node.style.getPropertyValue('--bkyd-' + role).trim()), roles);
    await expect.poll(frameColors).toEqual(palette);
    await choosePreset('雪山湖泊 · Alpine Lake');
    await expect(workbench).toHaveCSS('background-image', /\/theme-packages\/.*alpine-lake\/background/);
    const focus = await workbench.evaluate(node => getComputedStyle(node).getPropertyValue('--vscode-focusBorder').trim());
    assert.notEqual(focus, palette[0]);
    await expect.poll(async () => (await frameColors())[0]).toEqual(focus);
    const alpine = await paneSample(selected, artifacts, 'native-alpine-' + kind);
    await choosePreset(/^(关闭插件主题|Disable Plugin Theme)$/);
    await expect.poll(frameColors).toEqual(palette);
    attached[kind] = { light, dark, sample, alpine, palette };
    await chooseTheme(page, 'Light Modern', 'light');
  }
  appearance.attached = attached;
  await page.evaluate(() => globalThis.workbench.commands.executeCommand('workbench.action.closePanel'));
  await chooseTheme(page, 'Dark Modern', 'dark');
  checks.attachedTheme = true;
  const popup = app.waitForEvent('window');
  await page.evaluate(() => globalThis.workbench.commands.executeCommand('workbench.action.copyEditorToNewWindow'));
  auxiliary = await popup;
  const auxiliaryThread = threadSurface(auxiliary);
  const auxiliaryComposer = auxiliaryThread.locator('.new-chat-input-area');
  await expect(auxiliaryComposer).toBeVisible();
  appearance.auxiliaryDark = await surfaceColor(auxiliaryComposer);
  assert.deepEqual(appearance.auxiliaryDark, await surfaceColor(thread.locator('.new-chat-input-area')));
  await auxiliaryThread.getByRole('button', { name: '切换会话资源', exact: true }).click();
  await auxiliaryThread.getByRole('tab', { name: '运行与连接', exact: true }).click();
  await auxiliaryThread.locator('.resource-tree-item[data-resource-kind="terminal"] .resource-tree-main').click();
  const terminalFrame = auxiliaryThread.frameLocator('iframe.workspace-runtime-preview-frame.terminal');
  await expect(terminalFrame.locator('#attach-toggle.is-attached')).toBeAttached();
  await expect.poll(() => surfaceColor(terminalFrame.locator('html'))).toEqual(attached.terminal.dark);
  const terminalInput = terminalFrame.locator('.xterm-helper-textarea');
  await auxiliary.bringToFront();
  await terminalInput.focus();
  await expect(terminalInput).toBeFocused();
  await terminalInput.pressSequentially("printf '\\033[31mANSI_%s\\033[0m\\nPLAIN_%s\\n\\033[?25h' NATIVE NATIVE; read -r theme_line", { delay: 1 });
  await terminalInput.press('Enter');
  const darkTerminal = await terminalColors(auxiliary, terminalFrame);
  // 主题选择器属于当前活动的扩展窗口；选择后同时核对主窗口和终端。
  await chooseTheme(auxiliary, 'Light Modern', 'light');
  await expect(page.locator('.monaco-workbench')).toHaveClass(/\bvs\b(?!-dark)/);
  await expect.poll(() => surfaceColor(terminalFrame.locator('html'))).toEqual(attached.terminal.light);
  await expect(terminalFrame.locator('#attach-toggle.is-attached')).toBeAttached();
  await auxiliary.bringToFront();
  const lightTerminal = await terminalColors(auxiliary, terminalFrame);
  assert.notEqual(lightTerminal.plain, darkTerminal.plain);
  assert.notEqual(lightTerminal.cursor, darkTerminal.cursor);
  assert.notEqual(lightTerminal.selection, darkTerminal.selection);
  await terminalInput.press('Enter');
  appearance.auxiliaryTerminal = { shell: attached.terminal, xterm: { light: lightTerminal, dark: darkTerminal } };
  await auxiliaryThread.getByRole('button', { name: '切换会话资源', exact: true }).click();
  await expect.poll(() => surfaceColor(auxiliaryComposer)).toEqual(await surfaceColor(thread.locator('.new-chat-input-area')));
  appearance.auxiliaryLight = await surfaceColor(auxiliaryComposer);
  assert.notDeepEqual(appearance.auxiliaryLight, appearance.auxiliaryDark);
  await auxiliary.screenshot({ path: join(artifacts, 'native-auxiliary-theme.png') });
  await auxiliary.close();
  checks.auxiliaryTheme = true;

  await chooseTheme(page, 'Dark Modern', 'dark');
  // 保留只读 Diff 的两个编辑器组供下一次原生启动核对。
  await readonlyDocuments.prepare(page, { owner, gatewayId: imageOwner.gatewayId });
  thread = threadSurface(page);
  await showConversation(thread);
  await thread.getByTestId('composer-input').fill(draft);
  await page.screenshot({ path: join(artifacts, 'native-synced.png') });
  await closeNative();
  checks.nativeClose = true;
  const state = JSON.parse(await readFile(join(profile, 'clients/electron/renderer-origin.json'), 'utf8'));
  assert.equal(origin, `http://127.0.0.1:${state.port}`);

  readonlyDocuments.restarting();
  holdBootstrap();
  await launch(profile);
  await expect(page.locator('.monaco-workbench')).toHaveClass(/\bvs-dark\b/);
  checks.themeRestored = true;
  probeImage = await observeImageCache(page, imageReads);
  assert.equal(new URL(page.url()).origin, origin);
  checks.stableOrigin = true;
  thread = threadSurface(page);
  const cached = thread.locator('.native-thread-cached-history');
  await expect(cached).toBeVisible();
  await expect(cached).toContainText(answer);
  await expect.poll(() => heldRequests.length).toBeGreaterThan(0);
  await cached.getByRole('group', { name: '用户消息', exact: true }).first().click({ button: 'right' });
  await expect(page.getByRole('menuitem', { name: '复制此项', exact: true })).toBeEnabled();
  await expect(page.getByRole('menuitem', { name: '编辑并从此处继续', exact: true })).toHaveCount(0);
  await expect(page.getByRole('menuitem', { name: '分支到子线程', exact: true })).toBeDisabled();
  await page.keyboard.press('Escape');
  const cachedStatus = '正在显示本机历史缓存，后端确认后恢复操作。';
  const syncStatus = thread.getByTestId('thread-status').locator('button[data-status-section="availability"]');
  await syncStatus.click();
  const syncDetails = thread.locator('[data-status-panel="availability"]');
  await expect(syncDetails).toBeVisible();
  await expect(syncDetails).toContainText(cachedStatus);
  const cachedDraft = `${draft}（同步期间）`;
  await expect(thread.getByTestId('composer-input')).toHaveValue(draft);
  await thread.getByTestId('composer-input').fill(cachedDraft);
  await expect(thread.locator('#sendButton')).toBeDisabled();
  checks.cacheBeforeSync = true;
  checks.cacheReadOnly = true;
  await page.screenshot({ path: join(artifacts, 'native-cached.png') });
  const synchronized = page.waitForResponse(response => new URL(response.url()).pathname === `/api/v1/sessions/${owner.session_id}/bootstrap`);
  delay = false;
  release();
  const bootstrap = await payload(await synchronized);
  assert.equal(bootstrap.thread_id, owner.thread_id);
  assert.equal(bootstrap.session.workspace_id, owner.workspace_id);
  await expect(cached).toHaveCount(0);
  await expect(thread.getByTestId('composer-input')).toHaveValue(cachedDraft);
  await expect(thread.locator('#sendButton')).toBeEnabled();
  await expectRestoredAnswer(thread);
  checks.liveAfterSync = true;
  const restoredResources = (await api(page, '/api/v1/resources')).data.items;
  assert.deepEqual(new Set(restoredResources.filter(resource => resourceIds.has(resource.resource_id))
    .map(resource => resource.resource_id)), resourceIds);
  checks.attachedResourcesRestored = true;
  for (const resource of restoredResources.filter(resource => resourceIds.has(resource.resource_id))) {
    await removeResource(page, resource);
  }
  const restartedImage = await probeImage(imageOwner, 'restart', 304);
  assert.equal(restartedImage.response.etag, coldImage.response.etag);
  assert.notEqual(restartedImage.response['x-request-id'], warmImage.response['x-request-id']);
  checks.imageCacheSurvivesRestart = true;
  await readonlyDocuments.restored(page);
  await closeNative();

  const previousHeld = heldRequests.length;
  holdBootstrap();
  await launch(join(runtime, 'profile-b'));
  await readonlyDocuments.isolated(page);
  probeImage = await observeImageCache(page, imageReads);
  await page.locator(`button[data-session-id="${owner.session_id}"]`).dblclick();
  thread = threadSurface(page);
  await expect(thread).toBeVisible();
  await expect.poll(() => heldRequests.length).toBeGreaterThan(previousHeld);
  await expect(thread.locator('.native-thread-cached-history')).toHaveCount(0);
  await expect(thread.locator('.chat-turn')).toHaveCount(0);
  await expect(thread.locator('.chat-stream-empty-title')).toHaveText('正在加载最新 Turn');
  delay = false;
  release();
  await expectRestoredAnswer(thread);
  await expect(thread.getByTestId('composer-input')).toHaveValue('');
  checks.profileIsolation = true;
  await probeImage(imageOwner, 'independent-profile', 200);
  checks.imageProfileIsolation = true;
  await closeNative();
  const localToken = required('BACKYARD_ELECTRON_TEST_TOKEN');
  const headers = { 'X-Local-Token': localToken, 'X-Backyard-Target-Gateway-Id': gatewayId,
    'X-Backyard-Workspace-Id': workspaceId, 'Content-Type': 'application/json' };
  const directory = await fetch(new URL('/api/gateway/workspaces', gateway), { headers }).then(response => response.json());
  const target = directory.data.items.find(item => item.gateway_id === gatewayId && item.workspace_id === workspaceId);
  const barrier = { phase: 'gateway.workspace.before_startup_proof', operation_id: workspaceId };
  await testControl({ action: 'arm', ...barrier });
  const restart = fetch(new URL(`/api/gateway/workspaces/${workspaceId}/runtime/restart-force`, gateway), {
    method: 'POST', headers, body: JSON.stringify({ expected_backend_generation: target.backend_generation,
      expected_workspace_ids: target.affected_workspace_ids }), signal: AbortSignal.timeout(100_000),
  });
  // 观察尚未完成的真实 Gateway 管理请求，失败也必须释放证明闸门。
  void restart.catch(() => {});
  let tasksRead;
  try {
    await testControl({ action: 'acknowledged', ...barrier, timeout: 30 });
    measureStartup = true;
    startup.start = performance.now();
    await launch(profile, { awaitEditors: false });
    await expect(page.getByRole('button', { name: /工作区：.*正在启动后端/ })).toBeVisible({ timeout: 15_000 });
    assert.equal((await api(page, '/api/gateway/health')).data.status, 'ok');
    assert.equal((await api(page, '/api/gateway/management/gateways')).data.items.length > 0, true);
    await page.evaluate(() => globalThis.workbench.commands.executeCommand('backyard.installationUpdate.run'));
    const update = page.getByRole('dialog', { name: '更新本机安装…' });
    await expect(update).toContainText('此安装方式不支持在线更新');
    await page.keyboard.press('Escape');
    await expect(update).not.toBeVisible();
    checks.startupUpdateEntry = true;
    await page.evaluate(() => globalThis.workbench.commands.executeCommand('backyard.terminal.focus'));
    await expect(page.getByTestId('terminal-panel')).toContainText('正在读取工作区终端');
    const search = page.evaluate(() => globalThis.workbench.commands.executeCommand('workbench.action.findInFiles', {
      query: 'NATIVE_READONLY_AGENT_SPEC', triggerSearch: true, useExcludeSettingsAndIgnoreFiles: false,
    }));
    void search.catch(() => {});
    await expect(page.locator('.search-view')).toBeVisible();
    tasksRead = page.waitForResponse(response => response.request().method() === 'GET'
      && new URL(response.url()).pathname === '/api/v1/persistent-tasks');
    void tasksRead.catch(() => {});
    await page.evaluate(() => globalThis.workbench.commands.executeCommand('backyard.quickAccess.persistentTasks'));
    await expect(page.locator('.quick-input-widget input')).toBeVisible();
    await new Promise(resolve => setTimeout(resolve, Math.max(0, startup.start + 15_500 - performance.now())));
    assert.equal(startup.requests.filter(item => item.path === '/api/gateway/workspaces').length, 1);
    assert.deepEqual(startup.requests.filter(item => item.path.startsWith('/api/v1/')), []);
    await page.screenshot({ path: join(artifacts, 'native-awaiting-workspace.png') });
  } finally {
    startup.released = performance.now();
    await testControl({ action: 'release', ...barrier });
  }
  const restarted = await restart;
  assert.equal(restarted.status, 200, await restarted.text());
  startup.restartRequestId = restarted.headers.get('X-Request-ID');
  const tasksResponse = await tasksRead;
  assert.ok(Array.isArray((await payload(tasksResponse)).items));
  startup.tasksRequestId = tasksResponse.headers()['x-request-id'];
  if (await page.locator('.quick-input-widget input').isVisible()) await page.keyboard.press('Escape');
  await expect(page.locator('.search-view')).toContainText('AGENTS.md');
  await expect(page.getByTestId('terminal-panel')).toContainText('当前工作区没有已保留的终端');
  await page.waitForFunction(() => performance.getEntriesByName('code/didRestoreEditors', 'mark').length > 0);
  thread = threadSurface(page);
  await expect(thread.getByTestId('composer-input')).toBeVisible({ timeout: 15_000 });
  const collapsedAnswer = thread.locator('.chat-markdown-show-full[aria-expanded="false"]');
  if (await collapsedAnswer.count()) await collapsedAnswer.click();
  await expect(thread.locator('.chat-stream-shell')).toContainText(answer);
  await expect(page.locator('.monaco-diff-editor .editor.modified .lines-content > .view-lines[role="presentation"]'))
    .toContainText('NATIVE_HISTORY_LINE_01');
  startup.ready = performance.now();
  await closeNative();
  checks.startupReadiness = true;
  assert.deepEqual(pageErrors, []);
  assert.deepEqual(storageErrors(), [], '正常关窗与重启不能出现持久存储写入错误');
  assert.deepEqual(proxyErrors, []);
  await writeFile(join(artifacts, 'native-result.json'), JSON.stringify({ classification: 'Integration',
    checks, owner, modelCallIds, jobId: accepted.job_id, file, preferences, launches, heldRequests,
    receipts, imageReads, readonlyReads, appearance, startup, pageErrors, consoleErrors, storageErrors: storageErrors(), proxyErrors }, null, 2));
} catch (error) {
  failure = error;
} finally {
  const errors = failure ? [failure] : [];
  delay = false;
  release();
  if (failure && page && !page.isClosed()) {
    try { await page.screenshot({ path: join(artifacts, 'native-failure.png') }); }
    catch (error) { errors.push(error); }
  }
  if (failure && auxiliary && !auxiliary.isClosed()) {
    try { await auxiliary.screenshot({ path: join(artifacts, 'native-auxiliary-failure.png') }); }
    catch (error) { errors.push(error); }
  }
  if (failure) await writeFile(join(artifacts, 'native-diagnostics.json'), JSON.stringify({ error: String(failure),
    pageUrl: page?.url(), checks, owner, launches, heldRequests, receipts, pageErrors,
    consoleErrors, imageReads, readonlyReads, appearance, startup, storageErrors: storageErrors(), proxyErrors }, null, 2));
  try { await scope.close(); } catch (error) { errors.push(error); }
  if (errors.length) throw new AggregateError(errors, '便携 Electron 原生回归失败');
}
