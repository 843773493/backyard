import assert from 'node:assert/strict';
import { execFile } from 'node:child_process';
import { mkdtemp, readFile, writeFile } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { promisify } from 'node:util';
import { chromium } from 'playwright';
import { expect } from 'playwright/test';
import { selectManagementTargetOption } from '../../../support/workbench/service_plugin_controls.mjs';

const input = JSON.parse(process.env.BACKYARD_SOURCE_OWNERSHIP_FIXTURE);
assert(input.artifacts && input.resultPath, '必须显式设置正式产物目录');
const result = { phase: 'initialization', pageErrors: [], requests: [], receipts: [], cleanupErrors: [], responseErrors: [] };
let browser;
const contexts = [];
const pages = [];
const receiptTasks = [];
try {
  browser = await chromium.launch({ executablePath: process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH, headless: true });
  const command = (page, id, ...args) => page.evaluate(async ({ id, args }) => {
    await globalThis.workbench.commands.executeCommand(id, ...args);
  }, { id, args });
  const api = (page, path, owner) => page.evaluate(async ({ path, owner }) => {
    const credential = (await (await fetch('/api/gateway/auth/local-credential')).json()).data.token;
    const response = await fetch(path, { headers: { 'X-Local-Token': credential,
      'X-Backyard-Target-Gateway-Id': owner.gatewayId, 'X-Backyard-Workspace-Id': owner.workspaceId,
      ...(owner.connectionId ? { 'X-Backyard-Gateway-Connection-Id': owner.connectionId } : {}) } });
    const body = await response.json();
    if (!response.ok || body.code !== 0 || response.headers.get('X-Request-ID') !== body.request_id) throw new Error(JSON.stringify(body));
    return body.data;
  }, { path, owner });
  const ownerA = { gatewayId: input.gatewayA, workspaceId: input.workspaceId };
  const ownerB = { gatewayId: input.gatewayB, workspaceId: input.workspaceId, connectionId: input.connectionId };
  const selectTarget = (page, name) => selectManagementTargetOption(page,
    page.locator('.settings-editor:visible').getByRole('button', { name: /^运行目标 · / }), name);
  const text = page => page.locator('.editor-instance:visible .monaco-editor .view-lines').last();
  const tab = page => page.locator('.tabs-container .tab.active:visible').last();
  const modal = page => page.locator('.monaco-dialog-box[role="dialog"]');
  const replace = async (page, content) => {
    await page.bringToFront();
    await text(page).click(); await page.keyboard.press('Control+Home'); await page.keyboard.press('Control+A');
    await page.evaluate(value => navigator.clipboard.writeText(value), content);
    await page.keyboard.press('Control+V');
    await expect(tab(page)).toHaveClass(/\bdirty\b/);
  };
  const copyDraft = async page => {
    await page.bringToFront();
    await text(page).click(); await page.keyboard.press('Control+A'); await page.keyboard.press('Control+C');
    return page.evaluate(() => navigator.clipboard.readText());
  };
  const save = async page => {
    await command(page, 'workbench.action.files.save');
    await expect(modal(page)).toBeHidden();
    await expect(tab(page)).not.toHaveClass(/\bdirty\b/);
  };
  const openSource = async (page, sourceKey) => {
    const quick = page.locator('.quick-input-widget');
    const opening = command(page, 'backyard.settings.openSource');
    await expect(quick).toBeVisible();
    await quick.locator('.monaco-list-row').filter({ hasText: input.workspaceId }).click();
    await expect(quick.locator('.monaco-list-row').filter({ hasText: sourceKey })).toBeVisible();
    await quick.locator('.monaco-list-row').filter({ hasText: sourceKey }).click();
    await opening;
    await expect(text(page)).toBeVisible();
    await expect(tab(page)).toContainText(`${sourceKey}.jsonc`);
  };
  const contrast = process.env.BACKYARD_SYNC_CONTRAST === '1';
  const profile = contrast ? await mkdtemp(join(tmpdir(), 'settings-sync-')) : undefined;
  const preparePage = async (label, remote) => {
    const options = { viewport: { width: 1500, height: 950 }, permissions: ['clipboard-read', 'clipboard-write'] };
    const context = profile && !remote ? await chromium.launchPersistentContext(profile, {
      ...options, executablePath: process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH, headless: true,
      args: ['--remote-debugging-port=0'],
    }) : await browser.newContext(options);
    contexts.push(context);
    const page = context.pages()[0] ?? await context.newPage(); pages.push(page); page.setDefaultTimeout(20_000);
    page.on('pageerror', error => result.pageErrors.push({ page: label, message: error.message }));
    page.on('request', request => {
      const url = new URL(request.url());
      if (!url.pathname.includes('/config/sources')) return;
      result.requests.push({ page: label, method: request.method(), path: url.pathname,
        headers: { gateway_id: request.headers()['x-backyard-target-gateway-id'], workspace_id: request.headers()['x-backyard-workspace-id'],
          connection_id: request.headers()['x-backyard-gateway-connection-id'] },
        body: request.postData() ? JSON.parse(request.postData()) : null });
    });
    page.on('response', response => {
      if (!new URL(response.url()).pathname.includes('/config/sources')) return;
      receiptTasks.push((async () => {
        const body = await response.json();
        assert.equal(body.request_id, response.headers()['x-request-id']);
        result.receipts.push({ page: label, method: response.request().method(), path: new URL(response.url()).pathname,
          status: response.status(), request_id: response.headers()['x-request-id'], body });
      })().catch(error => result.responseErrors.push(String(error))));
    });
    await page.goto(input.baseUrl, { waitUntil: 'domcontentloaded' });
    await expect(page.locator('#workbench')).toBeVisible();
    await page.waitForFunction(() => !!globalThis.workbench?.commands?.executeCommand);
    await api(page, '/api/gateway/health', ownerA);
    await api(page, '/api/v1/workspace', ownerA);
    await expect(page.getByTestId(`workspace-node-${JSON.stringify([input.gatewayA, input.workspaceId])}`)).toBeVisible({ timeout: 30_000 });
    await command(page, 'workbench.action.openSettings');
    await page.locator('.settings-toc-entry').filter({ hasText: /^Agent 管理$/ }).click();
    const settings = page.locator('.settings-editor:visible');
    await expect(settings.locator('.settings-context-label')).toContainText(input.gatewayA);
    if (remote) {
      await selectTarget(page, input.remoteName);
      await expect(settings.locator('.settings-context-label')).toContainText(input.gatewayB);
    }
    return page;
  };
  const pageB = await preparePage('B', true);
  const rootPath = '/api/v1/config/sources/workspace_root_mutable_override';
  const localBefore = await api(pageB, rootPath, ownerA);
  const remoteBefore = await api(pageB, rootPath, ownerB);
  result.phase = 'remote-draft-after-navigation';
  // 先真实激活 B，再编辑绑定 B 的来源；随后导航和设置焦点都回到 A。
  await command(pageB, 'backyard.workspace.activate', ownerB);
  await expect.poll(async () => (await api(pageB, '/api/gateway/workspaces', ownerA)).active_workspace.gateway_id).toBe(input.gatewayB);
  await openSource(pageB, 'workspace_root_mutable_override');
  const remoteFixture = JSON.parse(remoteBefore.jsonc);
  remoteFixture.settings.workspace.agents ??= {};
  remoteFixture.settings.workspace.agents['remote-sync-agent'] = {
    name: '远端同步 Agent', model_plan_id: 'default', instructions: { system_prompt: '远端同步验收' },
  };
  const remoteDraft = JSON.stringify(remoteFixture, null, 2) + '\n// 远端 B 草稿切换导航后保存\n';
  await replace(pageB, remoteDraft);
  await command(pageB, 'backyard.workspace.activate', ownerA);
  await expect.poll(async () => (await api(pageB, '/api/gateway/workspaces', ownerA)).active_workspace.gateway_id).toBe(input.gatewayA);
  await command(pageB, 'backyard.settings.agents');
  await selectTarget(pageB, '本地');
  await expect(pageB.locator('.settings-editor:visible .settings-context-label')).toContainText(input.gatewayA);
  await pageB.locator('.tabs-container .tab:visible').filter({ hasText: 'workspace_root_mutable_override.jsonc' }).click();
  const beforeRemoteSave = result.requests.length;
  await save(pageB);
  const remoteWrite = result.requests.slice(beforeRemoteSave).find(item => item.method === 'PUT');
  assert(remoteWrite, '必须观察真实来源 PUT');
  assert.equal(remoteWrite.body.gateway_id, input.gatewayB); assert.equal(remoteWrite.headers.gateway_id, input.gatewayB);
  assert.equal(remoteWrite.body.workspace_id, input.workspaceId); assert.equal(remoteWrite.headers.workspace_id, input.workspaceId);
  assert.equal(remoteWrite.headers.connection_id, input.connectionId);
  assert.equal((await api(pageB, rootPath, ownerB)).jsonc, remoteDraft);
  assert.equal((await api(pageB, rootPath, ownerA)).jsonc, localBefore.jsonc);
  result.remoteOwner = { gateway_id: remoteWrite.body.gateway_id, workspace_id: remoteWrite.body.workspace_id,
    connection_id: remoteWrite.headers.connection_id,
    navigation_gateway_id: (await api(pageB, '/api/gateway/workspaces', ownerA)).active_workspace.gateway_id,
    saved_jsonc: remoteDraft, local_unchanged: true };

  result.phase = 'two-workspace-shared-source-drafts';
  const pageA = await preparePage('A', false);
  // B 的目标选择刚切回本地；通过原 Settings 选择器重新绑定远端。
  await command(pageB, 'backyard.settings.agents');
  await selectTarget(pageB, input.remoteName);
  await expect(pageB.locator('.settings-editor:visible .settings-context-label')).toContainText(input.gatewayB);
  const directory = await api(pageA, '/api/v1/config/sources', ownerA);
  const [shared] = directory.sources.filter(item => item.layer === 'source');
  assert(shared?.source_key, JSON.stringify(directory));
  const sharedPath = `/api/v1/config/sources/${encodeURIComponent(shared.source_key)}`;
  const agentLocation = (source_key, owner) => ({version: 2, source_key, name: owner === ownerB ? input.remoteName : '本地',
    gateway_id: owner.gatewayId, workspace_id: owner.workspaceId, gateway_connection_id: owner.connectionId});
  const form = page => page.locator('.configuration-entities[data-definition-kind="agents"]:visible');
  const choices = page => page.locator('.backyard-search-dropdown');
  await command(pageB, 'backyard.settings.agents', agentLocation('workspace_root_mutable_override', ownerB), 'shared-review');
  await pageB.setViewportSize({width: 800, height: 900});
  await expect(form(pageB).getByRole('heading',{name:'共享审查 Agent'})).toBeVisible();
  await expect(pageB.locator('.settings-editor:visible .settings-context-label')).toContainText(input.gatewayB);
  await pageB.screenshot({path: `${input.artifacts}/remote-agent-settings-narrow.png`});
  const effectivePlan = form(pageB).getByRole('button', {name:'工作区有效默认方案', exact:true});
  const effectiveBefore = await effectivePlan.innerText();
  await effectivePlan.click();
  await choices(pageB).getByText('工作区专属方案',{exact:true}).click();
  await expect(effectivePlan).toHaveText(/工作区专属方案/);
  await effectivePlan.click();
  await choices(pageB).getByText('使用 Agent 默认',{exact:true}).click();
  await expect(effectivePlan).toHaveText(effectiveBefore);
  await expect.poll(async () => (await api(pageB, '/api/v1/agents', ownerB))
    .find(agent => agent.agent_id === 'shared-review')?.workspace_default_model_plan_id).toBeNull();
  const activeDefault = form(pageB).getByRole('button', {name:'此工作区实际使用的默认 Agent', exact:true});
  const activeBefore = await activeDefault.innerText();
  await activeDefault.click();
  await choices(pageB).getByText('共享审查 Agent', {exact:true}).click();
  await expect(activeDefault).toHaveText(/共享审查 Agent/);
  await activeDefault.click();
  await choices(pageB).getByText('清除工作区覆盖', {exact:true}).click();
  await expect(activeDefault).toHaveText(activeBefore);
  await pageB.setViewportSize({width: 1500, height: 950});
  await openSource(pageA, shared.source_key);
  await openSource(pageB, shared.source_key);
  const baselineA = await api(pageA, sharedPath, ownerA);
  const baselineB = await api(pageB, sharedPath, ownerB);
  assert.equal(baselineA.file_digest, baselineB.file_digest);
  assert.equal(baselineA.jsonc, baselineB.jsonc);
  const draftA = baselineA.jsonc + '\n// Workspace A 已提交的共享来源\n';
  const draftB = baselineB.jsonc + '\n// Workspace B 旧基线草稿必须完整保留\n';
  await replace(pageA, draftA); await replace(pageB, draftB);
  await save(pageA);
  assert.equal((await api(pageA, sharedPath, ownerA)).jsonc, draftA);
  result.phase = 'stale-shared-source-save';
  const writesBeforeConflict = result.requests.filter(item => item.page === 'B' && item.method === 'PUT').length;
  const rejection = pageB.waitForResponse(response => response.request().method() === 'POST'
    && new URL(response.url()).pathname === sharedPath + '/preflight' && response.status() === 409);
  await command(pageB, 'workbench.action.files.save');
  const rejected = await rejection;
  const error = await rejected.json();
  assert.equal(error.request_id, rejected.headers()['x-request-id']);
  await expect(pageB.locator('.notification-list-item-message').filter({ hasText: '草稿已保留' })).toBeVisible();
  await expect(tab(pageB)).toHaveClass(/\bdirty\b/);
  assert.equal(await copyDraft(pageB), draftB);
  assert.equal(result.requests.filter(item => item.page === 'B' && item.method === 'PUT').length, writesBeforeConflict);
  const rejectedIntent = rejected.request().postDataJSON();
  assert.equal(rejectedIntent.base_file_digest, baselineB.file_digest);
  assert.equal(rejectedIntent.jsonc, draftB);
  const latest = await api(pageB, sharedPath, ownerB);
  assert.equal(latest.jsonc, draftA); assert.notEqual(latest.file_digest, baselineB.file_digest);
  result.conflict = { status: rejected.status(), request_id: error.request_id, source_key: shared.source_key,
    original_file_digest: baselineB.file_digest, current_file_digest: latest.file_digest,
    draft_preserved: true, draft_jsonc: draftB, committed_jsonc: latest.jsonc, rejected_intent: rejectedIntent };
  result.phase = 'same-source-agent-plan-draft';
  const sourceDraft = JSON.parse(baselineA.jsonc);
  const primary = (await api(pageA, `/api/v1/workspaces/${ownerA.workspaceId}/model-plans`, ownerA)).plans.find(plan => plan.model_plan_id === 'default').primary;
  sourceDraft.settings.workspace.llm = {model_plans:{'draft-plan':{name:'同源未保存方案',primary:{
    provider_id:primary.provider_id, model_id:primary.model_id,
  }}}};
  await replace(pageA, JSON.stringify(sourceDraft, null, 2));
  await command(pageA, 'backyard.settings.agents', agentLocation(shared.source_key, ownerA), 'shared-review');
  const sourcePlan = form(pageA).getByRole('button', {name:'默认模型方案', exact:true});
  await sourcePlan.click();
  await expect(choices(pageA).getByText('同源未保存方案',{exact:true})).toBeVisible();
  await expect(choices(pageA).getByText('工作区专属方案',{exact:true})).toHaveCount(0);
  await choices(pageA).getByText('同源未保存方案',{exact:true}).click();
  await expect(sourcePlan).toHaveText(/同源未保存方案/);
  assert.equal((await api(pageA, sharedPath, ownerA)).jsonc, draftA);
  result.agentPlans = { remoteAgentAndPlanDefaultsCleared: true, sharedDraftVisible: true, workspaceOnlyExcluded: true };
  result.phase = 'remote-definition-sync';
  await command(pageA, 'backyard.settings.agents', agentLocation('workspace_root_mutable_override', ownerA));
  const quick = pageA.locator('.quick-input-widget');
  const choose = async (title, value) => {
    await expect(quick.locator('.quick-input-title')).toHaveText(title);
    await quick.locator('.monaco-list-row').filter({ hasText: value }).click();
  };
  const openSync = async () => {
    await command(pageA, 'notifications.hideToasts');
    await form(pageA).getByRole('button', { name: '更多操作...', exact: true }).click();
    await pageA.locator('.monaco-menu-container:visible').getByText('从其他位置同步…', { exact: true }).click();
    await choose('选择配置来源服务器', input.remoteName);
    await choose('选择来源工作区', input.workspaceId);
    await choose('选择来源范围', 'workspace_root_mutable_override');
    await expect(quick.locator('.quick-input-title')).toHaveText('选择要同步的配置');
    await quick.locator('.monaco-list-row').filter({ hasText: '远端同步 Agent' }).locator('label').click();
    await quick.locator('.quick-input-action:visible .monaco-button').click();
    await expect(modal(pageA)).toContainText('新增 远端同步 Agent (remote-sync-agent)');
    await expect(modal(pageA)).toContainText('API 密钥、环境变量凭据引用、OAuth 登录');
  };
  const beforeSync = result.requests.length;
  const themeContrast = async (theme, cssClass) => {
    if (!profile) return;
    const selecting = command(pageA, 'workbench.action.selectTheme');
    await quick.locator('input').first().fill(theme);
    await quick.locator('.monaco-list-row').filter({ hasText: theme }).first().click();
    await selecting;
    await expect(pageA.locator('.monaco-workbench').first()).toHaveClass(new RegExp(`(?:^| )${cssClass}(?: |$)`));
  };
  const measure = async cssClass => {
    if (!profile) return;
    const [port] = (await readFile(join(profile, 'DevToolsActivePort'), 'utf8')).split('\n');
    const { stdout, stderr } = await promisify(execFile)('bun', ['run', 'check:theme-contrast', '--', pageA.url(),
      '--cdp', `http://127.0.0.1:${port}`, '--selector', '.monaco-dialog-box'], { timeout: 25_000 });
    await writeFile(join(input.artifacts, `configuration-sync-contrast-${cssClass}.log`), stdout + stderr);
    expect(stdout + stderr).not.toContain('[低对比度]');
  };
  await themeContrast('Dark Modern', 'vs-dark');
  await openSync();
  await pageA.screenshot({ path: `${input.artifacts}/configuration-sync-preview.png` });
  await measure('vs-dark');
  await pageA.keyboard.press('Escape');
  await expect(modal(pageA)).toBeHidden();
  assert.equal((await api(pageA, rootPath, ownerA)).jsonc, localBefore.jsonc);
  await themeContrast('Light Modern', 'vs');
  await openSync();
  await measure('vs');
  await modal(pageA).getByRole('button', { name: '加入草稿' }).click();
  await expect(form(pageA).getByText('远端同步 Agent', { exact: true })).toBeVisible();
  assert.equal((await api(pageA, rootPath, ownerA)).jsonc, localBefore.jsonc);
  const saved = pageA.waitForResponse(response => response.request().method() === 'PUT'
    && new URL(response.url()).pathname === rootPath);
  await form(pageA).getByRole('button', { name: '保存来源', exact: true }).click();
  assert.equal((await saved).status(), 200);
  expect((await api(pageA, rootPath, ownerA)).jsonc).toContain('remote-sync-agent');
  const syncRequests = result.requests.slice(beforeSync);
  assert(syncRequests.some(item => item.method === 'GET' && item.path.endsWith('/definition-sync')
    && item.headers.gateway_id === input.gatewayB && item.headers.connection_id === input.connectionId));
  assert.equal(syncRequests.filter(item => item.method === 'PUT').length, 1);
  assert.equal(syncRequests.find(item => item.method === 'PUT').headers.gateway_id, input.gatewayA);
  assert.equal((await api(pageA, rootPath, ownerB)).jsonc, remoteDraft);
  result.definitionSync = { cancelWithoutWrite: true, draftBeforeSave: true, sourceUnchanged: true };
  await Promise.all(receiptTasks);
  assert.deepEqual(result.responseErrors, []);
  result.phase = 'complete';
} catch (error) {
  result.error = error instanceof Error ? error.stack : String(error);
} finally {
  if (result.phase !== 'complete') for (let i = 0; i < pages.length; i++) {
    try {
      result.notifications ??= [];
      result.notifications.push(await pages[i].locator('.notification-list-item-message').allTextContents());
      await pages[i].screenshot({ path: `${input.artifacts}/source-owner-failure-${i}.png`, fullPage: true });
    }
    catch (error) { result.screenshotError = String(error); }
  }
  await Promise.all(receiptTasks);
  for (const context of contexts.reverse()) {
    try { await context.close(); } catch (error) { result.cleanupErrors.push(String(error)); }
  }
  if (browser) {
    try { await browser.close(); } catch (error) { result.cleanupErrors.push(String(error)); }
  }
  await writeFile(input.resultPath, JSON.stringify(result, null, 2) + '\n');
}
if (result.error || result.cleanupErrors.length) throw new Error(JSON.stringify({ error: result.error, cleanupErrors: result.cleanupErrors }));
