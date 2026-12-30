import { waitForPluginWorkbench, pluginDetailAction, openInstalledPlugin, pluginPackageGroup, pluginScopeAction, selectPluginScope, selectPluginWorkspace, pluginScopeSelector, selectPluginSource } from '../../../../support/workbench/service_plugin_controls.mjs';
import assert from 'node:assert/strict';
import { readFile, writeFile } from 'node:fs/promises';
import { chromium } from 'playwright';
import { expect } from 'playwright/test';

const input = JSON.parse(process.env.BACKYARD_PLUGIN_VERSION_FAILURE_FIXTURE);
const result = { phase: 'initialization', pageErrors: [], externalRequests: [], receipts: [], exitedPids: [] };
let browser, page;
async function scenario() {
  browser = await chromium.launch({ executablePath: process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH, headless: true });
  page = await browser.newPage({ viewport: { width: 1500, height: 950 } });
  page.setDefaultTimeout(15_000);
  page.on('pageerror', error => result.pageErrors.push(error.message));
  page.on('request', request => {
    const url = new URL(request.url());
    if (['http:', 'https:'].includes(url.protocol) && url.origin !== new URL(input.baseUrl).origin) result.externalRequests.push(request.url());
  });
  const api = (path, options = {}) => page.evaluate(async ({ path, options }) => {
    const credential = await (await fetch('/api/gateway/auth/local-credential')).json();
    const response = await fetch(path, { ...options, headers: { 'X-Local-Token': credential.data.token,
      'Content-Type': 'application/json' }, body: options.body && JSON.stringify(options.body) });
    const envelope = await response.json();
    if (envelope.request_id !== response.headers.get('X-Request-ID')) throw new Error(`request_id 不一致: ${path}`);
    return { status: response.status, ...envelope };
  }, { path, options });
  const read = async (path, options) => {
    const receipt = await api(path, options); assert.equal(receipt.status, 200, JSON.stringify(receipt));
    result.receipts.push({ path, ...receipt }); return receipt.data;
  };
  await page.goto(input.baseUrl, { waitUntil: 'domcontentloaded' });
  await waitForPluginWorkbench(page);
  const health = await read('/api/gateway/health'), workspaces = await read('/api/gateway/workspaces');
  await expect.poll(async () => {
    const response = await api('/api/v1/workspace');
    if (response.status === 503 && response.detail?.code === 'workspace_starting') return false;
    assert.equal(response.status, 200, JSON.stringify(response));
    return true;
  }, { timeout: 60_000 }).toBe(true);
  assert.equal(workspaces.active_workspace.gateway_id, health.gateway_id);
  const target = { gateway_id: health.gateway_id };
  const status = async () => (await read('/api/gateway/service-plugins/status', { method: 'POST', body: target })).plugins
    .find(item => item.binding.package_id === 'proof.version-failures');
  const source = () => read('/api/gateway/config/sources/gateway_mutable_override');
  const installedVersions = async () => (await read('/api/gateway/service-plugins/inventory', { method: 'POST', body: target })).packages
    .filter(item => item.manifest?.package_id === 'proof.version-failures').map(item => item.manifest.version).sort();
  const starts = async () => (await readFile(input.attempts, 'utf8')).trim().split('\n').map(line => JSON.parse(line));
  await page.evaluate(() => globalThis.workbench.commands.executeCommand('workbench.view.extensions'));
  const view = page.locator('.service-plugin-packages-view'), quick = page.locator('.quick-input-widget');
  const details = page.locator('.service-plugin-editor:visible');
  const group = pluginPackageGroup(page, '换版失败探针包');
  await selectPluginScope(page, 'gateway');
  const pick = async label => { await expect(quick).toBeVisible(); await quick.locator('.monaco-list-row').filter({ hasText: label }).first().click(); };
  if (input.phase === 'missing-repair' || input.phase === 'missing-remove') {
    result.phase = input.phase;
    const binding = view.locator('section[aria-label="安装声明不可用的插件绑定"]');
    await expect(binding).toHaveCount(1);
    await expect(binding.getByRole('heading')).toHaveText('proof.version-failures/probe@1.0.0');
    await expect(binding.locator('[data-plugin-runtime-row]')).toHaveAttribute('title', /启用 @1\.0\.0 · 实际：失败/);
    await expect(binding.locator('[data-plugin-runtime-error]')).toContainText('插件包版本不存在');
    await expect(binding.getByRole('button', { name: '编辑参数 JSON', exact: true })).toHaveCount(0);
    assert.equal((await starts()).length, input.expectedStarts);
    if (input.phase === 'missing-remove') {
      const saved = page.waitForResponse(response => response.request().method() === 'PUT'
        && new URL(response.url()).pathname.endsWith('/config/sources/gateway_mutable_override'));
      await binding.getByRole('button', { name: '解除此范围绑定', exact: true }).click();
      await selectPluginSource(page, 'gateway_mutable_override'); await pick('确认保存Gateway插件绑定');
      const response = await saved; assert.equal(response.status(), 200);
      const receipt = await response.json(); assert.equal(receipt.request_id, response.headers()['x-request-id']);
      result.receipts.push({ action: 'remove-missing-binding', ...receipt });
      await expect(binding).toHaveCount(0);
      assert.equal(await status(), undefined);
      assert.equal((await source()).source_effective.plugins.runtime.entries.length, 0);
      assert.equal((await starts()).length, input.expectedStarts);
      result.missingRemoved = true; result.phase = 'complete'; return;
    }
    await binding.getByRole('button', { name: '补装插件包', exact: true }).click(); await pick('ZIP 文件');
    const field = quick.locator('input').first(); await field.fill(input.packages[0]); await field.press('Enter');
    await expect(binding).toHaveCount(0);
    assert.equal((await starts()).length, input.expectedStarts, '补装不自动重启失败绑定');
  } else {
    const packages = input.phase === 'missing-prepare' ? input.packages.slice(0, 1) : input.packages;
    for (let i = 0; i < packages.length; i++) {
      await (await pluginScopeAction(page, '安装插件包')).click({ delay: 150 }); await pick('ZIP 文件');
      const field = quick.locator('input').first(); await field.fill(packages[i]); await field.press('Enter');
      await expect.poll(installedVersions).toEqual(['1.0.0', '2.0.0', '3.0.0'].slice(0, i + 1));
      await expect(group).toBeVisible();
    }
  }
  const open = async version => {
    await openInstalledPlugin(page, group, '运行探针', version);
    await expect(details.locator('.title .version')).toHaveText(version);
  };
  const apply = async (version, action) => {
    await open(version); await details.getByRole('button', { name: action, exact: true }).click();
    await selectPluginSource(page, 'gateway_mutable_override');
    const saved = page.waitForResponse(response => response.request().method() === 'PUT'
      && new URL(response.url()).pathname.endsWith('/config/sources/gateway_mutable_override'));
    await pick('确认保存Gateway插件绑定');
    const response = await saved; assert.equal(response.status(), 200);
    const receipt = await response.json();
    assert.equal(receipt.request_id, response.headers()['x-request-id']);
    assert.equal(receipt.data.edit.source_saved, true); assert.equal(receipt.data.edit.state, 'active');
    result.receipts.push({ action, version, ...receipt });
    await expect(details.getByLabel('插件配置与运行版本')).toHaveAttribute('title', new RegExp(`配置：启用 @${version}`));
  };
  const call = item => api(`/api/gateway/service-plugins/${item.binding.package_id}/probe/instances/${item.instance.instance_id}/services/echo/value?package_version=${item.instance.package_version}`);
  const restart = async version => {
    await open(version);
    const completed = page.waitForResponse(response => response.request().method() === 'POST'
      && new URL(response.url()).pathname.endsWith('/service-plugins/restart'));
    await (await pluginDetailAction(page, details, '重启实例')).click({ delay: 150 });
    const response = await completed; assert.equal(response.status(), 200);
    const receipt = await response.json(); assert.equal(receipt.request_id, response.headers()['x-request-id']);
    result.receipts.push({ restart: version, ...receipt });
    await expect(details.getByLabel('插件配置与运行版本')).toHaveAttribute('title', new RegExp(`实际：已就绪 @${version}`));
    return status();
  };
  if (input.phase === 'missing-repair') {
    const repaired = await restart('1.0.0');
    assert.equal((await call(repaired)).version, '1.0.0');
    assert.equal((await starts()).length, input.expectedStarts + 1);
    result.missingRepaired = true; result.phase = 'complete'; return;
  }
  await apply('1.0.0', '启用此范围');
  const original = await status(); assert.equal(original.state, 'ready');
  assert.equal((await call(original)).version, '1.0.0');
  const installed = await starts(); assert.equal(installed.length, 1);
  if (input.phase === 'missing-prepare') { result.missingPrepared = true; result.phase = 'complete'; return; }

  result.phase = 'start-failure';
  await apply('2.0.0', '切换到此版本（保留开关）');
  await expect(details.getByLabel('插件运行失败原因')).toContainText('启动实例失败: 插件在 ready 前退出: exit_code=23');
  await expect(details.getByLabel('插件配置与运行版本')).toHaveAttribute('title', /实际：失败 · 尚无 ready 实例回执/);
  const failed = await status(); assert.equal(failed.binding.package_version, '2.0.0'); assert.equal(failed.binding.enabled, true);
  assert.equal(failed.instance, null); assert.equal((await call(original)).status, 409);
  assert.equal((await source()).source_effective.plugins.runtime.entries[0].package_version, '2.0.0');
  for (let i = 0; i < 2; i++) {
    await page.evaluate(() => globalThis.workbench.commands.executeCommand('workbench.extensions.action.refreshExtension'));
    await expect(details.getByLabel('插件运行失败原因')).toContainText('启动实例失败');
  }
  assert.deepEqual((await starts()).map(item => item.version), ['1.0.0', '2.0.0']);
  result.exitedPids.push(original.instance.process_id, (await starts())[1].pid);
  result.startFailure = true;
  const recovered = await restart('2.0.0');
  assert.equal(recovered.binding.package_version, '2.0.0'); assert.equal(recovered.error, null);
  assert.notEqual(recovered.instance.instance_id, original.instance.instance_id);
  assert.equal((await call(recovered)).version, '2.0.0'); assert.equal((await starts()).length, 3);

  result.phase = 'stop-failure';
  await apply('3.0.0', '切换到此版本（保留开关）');
  const beforeStop = await status(); assert.equal(beforeStop.state, 'ready');
  result.exitedPids.push(recovered.instance.process_id);
  await apply('1.0.0', '切换到此版本（保留开关）');
  await expect(details.getByLabel('插件运行失败原因')).toContainText('停止原实例失败（原运行版本 3.0.0；未启动新实例）: 插件 shutdown 回执失败；原进程已核实退出');
  await expect(details.getByLabel('插件配置与运行版本')).toHaveAttribute('title', /实际：失败 @3\.0\.0/);
  const stopped = await status(); assert.equal(stopped.binding.package_version, '1.0.0'); assert.equal(stopped.binding.enabled, true);
  assert.deepEqual(stopped.instance, beforeStop.instance);
  assert.equal((await call(beforeStop)).status, 409); assert.equal((await starts()).length, 4);
  assert.equal((await source()).source_effective.plugins.runtime.entries[0].package_version, '1.0.0');
  result.exitedPids.push(beforeStop.instance.process_id);
  result.stopFailure = true;
  const final = await restart('1.0.0');
  assert.equal(final.error, null); assert.equal((await call(final)).version, '1.0.0');
  assert.equal((await starts()).length, 5); result.explicitRecovery = true;
  result.phase = 'lifecycle-observation';
  const writes = [];
  const endpoint = url => url.pathname === '/api/gateway/service-plugins/restart';
  page.on('request', request => {
    if (endpoint(new URL(request.url()))) writes.push({ at: Date.now(), body: request.postDataJSON() });
  });
  const invoke = async () => (await pluginDetailAction(page, details, '重启实例')).click({ delay: 150 });
  const label = details.getByLabel('插件配置与运行版本');
  const response = () => page.waitForResponse(r => endpoint(new URL(r.url())), { timeout: 40_000 });
  await writeFile(input.attempts.replace(/\.jsonl$/, '.slow'), '');
  const slow = response();
  await invoke();
  await expect(label).toHaveAttribute('title', /实际：正在停止/);
  const completed = await slow;
  assert.equal(completed.status(), 200);
  const slowResult = await completed.json();
  assert.equal(slowResult.data.state, 'ready');
  const elapsedMs = Date.now() - writes[0].at;
  assert.ok(elapsedMs >= 17_000 && elapsedMs < 60_000);
  await expect(label).toHaveAttribute('title', /实际：已就绪/);
  assert.equal(writes.length, 1);
  await writeFile(input.attempts.replace(/\.jsonl$/, '.reject'), '');
  const failedRestart = response();
  await invoke();
  const failedResponse = await failedRestart;
  assert.equal(failedResponse.status(), 200);
  const failedBody = await failedResponse.json();
  assert.equal(failedBody.data.state, 'failed');
  await expect(details.getByLabel('插件运行失败原因')).toContainText('停止原实例失败');
  assert.equal((await starts()).length, 6);
  // 让真实请求到达目标，只扣留原响应。新实例的事件不能代替这次操作的回执。
  const lost = Promise.withResolvers(), delayed = Promise.withResolvers();
  await page.route(endpoint, async route => {
    const actual = await route.fetch({ timeout: 40_000 });
    lost.resolve(await actual.json());
    await new Promise(resolve => setTimeout(resolve, 61_000));
    await route.fulfill({ response: actual });
    delayed.resolve();
  }, { times: 1 });
  await invoke();
  const receipt = await lost.promise;
  assert.equal(receipt.data.state, 'ready');
  await expect(label).toHaveAttribute('title', /实际：已就绪/);
  await expect(page.locator('.notification-list-item-message').filter({ hasText: '插件操作结果未知' }).first())
    .toBeVisible({ timeout: 65_000 });
  assert.equal(writes.length, 3);
  const current = await status();
  assert.equal(current.instance.instance_id, receipt.data.instance.instance_id);
  assert.equal((await starts()).length, 7);
  await page.screenshot({ path: input.resultPath.replace(/\.json$/, '-unknown.png') });
  result.phase = 'disconnect-and-switch';
  await delayed.promise;
  const accepted = Promise.withResolvers(), disconnect = Promise.withResolvers();
  await page.route(endpoint, async route => {
    const actual = await route.fetch({ timeout: 40_000 });
    accepted.resolve(await actual.json());
    await disconnect.promise;
    await route.abort('connectionfailed');
  }, { times: 1 });
  await invoke();
  const late = await accepted.promise;
  assert.equal(late.data.state, 'ready');
  assert.notEqual(late.data.instance.instance_id, current.instance.instance_id);
  const workspaceName = workspaces.items.find(item => item.workspace_id === workspaces.active_workspace.workspace_id).name;
  await selectPluginWorkspace(page, workspaceName);
  disconnect.resolve();
  await expect(pluginScopeSelector(page)).toHaveText(workspaceName);
  await expect(page.locator('.notification-list-item-message').filter({ hasText: current.instance.instance_id }).first())
    .toBeVisible({ timeout: 10_000 });
  await selectPluginScope(page, 'gateway');
  await open('1.0.0');
  await expect(label).toHaveAttribute('title', /实际：已就绪/);
  const confirmed = await status();
  assert.equal(confirmed.instance.instance_id, late.data.instance.instance_id);
  assert.equal((await starts()).length, 8);
  assert.equal(writes.length, 4);
  assert.ok(writes.every(({ body }) => body.gateway_id === health.gateway_id && !body.workspace_id));
  result.observation = { elapsedMs, writes, failed: failedBody, current, confirmed, starts: await starts() };
  result.phase = 'complete';
  assert.deepEqual(result.pageErrors, []); assert.deepEqual(result.externalRequests, []);
}
try {
  await scenario();
} catch (error) {
  result.error = String(error); result.stack = error.stack;
  if (page) await page.screenshot({ path: input.resultPath.replace(/\.json$/, '.png'), fullPage: true }).catch(screenshotError => { result.screenshotError = String(screenshotError); });
  throw error;
} finally {
  await writeFile(input.resultPath, JSON.stringify(result, null, 2) + '\n');
  await browser?.close();
}
