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
const started = new WeakMap();
result.importSamples = [];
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
  const modalSelector = '.monaco-dialog-box[role="dialog"]';
  const modal = page => page.locator(modalSelector);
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
    await quick.locator('input').first().fill(sourceKey);
    await expect(quick.locator('.monaco-list-row')).toHaveCount(1);
    await quick.locator('.monaco-list-row').filter({ hasText: sourceKey }).click();
    await opening;
    await expect(text(page)).toBeVisible();
    await expect(tab(page)).toContainText(`${sourceKey}.jsonc`);
  };
  const contrast = process.env.BACKYARD_SYNC_CONTRAST === '1';
  const repeats = process.env.BACKYARD_IMPORT_BUDGET === '1' ? 19 : 0;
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
      if (!url.pathname.includes('/config/sources') && !url.pathname.endsWith('/definition-sync/sources')) return;
      started.set(request, performance.now());
      result.requests.push({ page: label, method: request.method(), path: url.pathname,
        headers: { gateway_id: request.headers()['x-backyard-target-gateway-id'], workspace_id: request.headers()['x-backyard-workspace-id'],
          connection_id: request.headers()['x-backyard-gateway-connection-id'] },
        body: request.postData() ? JSON.parse(request.postData()) : null });
    });
    page.on('response', response => {
      if (!started.has(response.request())) return;
      receiptTasks.push((async () => {
        const body = await response.json();
        assert.equal(body.request_id, response.headers()['x-request-id']);
        result.receipts.push({ bytes: (await response.body()).length, page: label, method: response.request().method(), path: new URL(response.url()).pathname,
          elapsedMs: performance.now() - started.get(response.request()), status: response.status(), request_id: response.headers()['x-request-id'], body });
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
  // Monaco 粘贴沿用原文换行，按各自文件构造期望值，保留对 HTTP 正文的精确核对。
  const sourceEol = value => value.includes('\r\n') ? '\r\n' : '\n';
  const remoteDraft = (JSON.stringify(remoteFixture, null, 2) + '\n// 远端 B 草稿切换导航后保存\n')
    .replaceAll('\n', sourceEol(remoteBefore.jsonc));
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
  const eol = sourceEol(baselineA.jsonc);
  const draftA = [baselineA.jsonc, '// Workspace A 已提交的共享来源', ''].join(eol);
  const draftB = [baselineB.jsonc, '// Workspace B 旧基线草稿必须完整保留', ''].join(eol);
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
  const checkSharedDepth = async container => {
    // 在同一帧读四行，弹出动画期间不能跨帧比较绝对坐标。
    const positions = await container.locator('.source-row').evaluateAll(rows =>
      Object.fromEntries(rows.map(row => [row.querySelector('.source-caption strong')?.textContent,
        row.getBoundingClientRect().left])));
    const base = positions['共享默认设置'];
    assert(Number.isFinite(base));
    assert.equal(positions['共享覆盖设置'], base);
    assert(positions['引用的配置文件'] > base);
    assert(positions['工作区专属设置'] > positions['引用的配置文件']);
  };
  const openSync = async cssClass => {
    await command(pageA, 'notifications.hideToasts');
    await form(pageA).getByRole('button', { name: '更多操作...', exact: true }).click();
    // 原生菜单打开后的 100 ms 忽略鼠标松开。按住至监听就绪，目录与预览计时起点不变。
    await pageA.locator('.monaco-menu-container:visible').getByText('从其他位置同步…', { exact: true }).click({ delay: 120 });
    await choose('选择配置来源服务器', input.remoteName);
    await choose('选择来源工作区', input.workspaceId);
    const picker = quick.locator('.source-picker');
    await expect(picker).toBeVisible({ timeout: 15000 });
    const next = picker.getByRole('button', { name: '选择配置…' });
    await expect(next).toBeDisabled();
    await expect(picker.getByRole('radio')).toHaveCount(5);
    await expect(picker.locator('footer')).toContainText('工作区专属设置 · .bkyd/workspace.jsonc');
    await expect(picker).not.toContainText('mutable_override');
    await expect(picker).not.toContainText('backyard://');
    await expect(picker).not.toContainText('source_');
    await expect(picker).toContainText('shared-parent.jsonc');
    await checkSharedDepth(picker);
    await picker.getByRole('radio', { name: /共享默认设置/ }).check();
    await expect(picker.getByText('已继承', { exact: true })).toHaveCount(1);
    await pageA.keyboard.press('ArrowDown');
    await expect(picker.getByRole('radio', { name: /共享覆盖设置/ })).toBeChecked();
    await expect(picker.getByText('已继承', { exact: true })).toHaveCount(2);
    await expect(picker.getByRole('radio', { name: /工作区专属设置/ })).not.toBeChecked();
    if (cssClass !== 'warm') {
      await quick.screenshot({ path: join(input.artifacts, `sync-source-${cssClass}.png`) });
      await measure(`source-${cssClass}`, '.quick-input-widget .backyard-react-surface >> .source-picker');
    }
    if (cssClass === 'vs') {
      const viewport = pageA.viewportSize();
      await pageA.setViewportSize({ width: 580, height: 740 });
      await expect.poll(() => picker.evaluate(element => element.clientWidth)).toBeLessThan(500);
      await checkSharedDepth(picker);
      assert(await picker.evaluate(element => element.scrollWidth <= element.clientWidth));
      assert(await picker.locator('footer button').evaluateAll(buttons => buttons[0].offsetTop === buttons[1].offsetTop));
      await quick.screenshot({ path: join(input.artifacts, 'sync-source-narrow.png') });
      await pageA.setViewportSize(viewport);
    }
    await picker.getByRole('radio', { name: /工作区专属设置/ }).check();
    await expect(picker.getByText('已继承', { exact: true })).toHaveCount(4);
    const catalogStart = performance.now();
    await next.click();
    await expect(quick.locator('.quick-input-title')).toHaveText('选择要导入的配置');
    await expect(quick.locator('.monaco-list-row.focused')).toContainText('Agent 管理');
    const catalogMs = performance.now() - catalogStart;
    // 列表只渲染可视行，分类定位到首个 Agent 后再搜索本次要导入的定义。
    await quick.locator('input:not([type=checkbox])').first().fill('远端同步 Agent');
    await quick.locator('.monaco-list-row').filter({ hasText: '远端同步 Agent' }).locator('label').click();
    const previewStart = performance.now();
    await quick.locator('.quick-input-action:visible .monaco-button').click();
    // 按浏览器绘制帧观察就绪，避免把断言轮询的退避时间混入交互耗时。预算仍计至全部断言通过。
    const addition = '新增 远端同步 Agent (remote-sync-agent)';
    const action = '加入草稿';
    await pageA.waitForFunction(({ selector, addition, action }) => {
      const dialog = document.querySelector(selector);
      return dialog?.innerText.includes(addition) && [...dialog.querySelectorAll('[role="button"],button')].some(
        button => button.innerText.includes(action) && button.checkVisibility() && !button.matches(':disabled,[aria-disabled="true"]'));
    }, { selector: modalSelector, addition, action });
    const frameMs = performance.now() - previewStart;
    await expect(modal(pageA)).toContainText(addition);
    const apply = modal(pageA).getByRole('button', { name: action });
    await expect(apply).toBeVisible();
    await expect(apply).toBeEnabled();
    result.importSamples.push({ cssClass, catalogMs, frameMs, previewMs: performance.now() - previewStart });
    await expect(modal(pageA)).toContainText('工作区专属设置 · .bkyd/workspace.jsonc');
    await expect(modal(pageA)).not.toContainText('mutable_override');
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
  const measure = async (cssClass, selector = '.monaco-dialog-box') => {
    if (!profile) return;
    const [port] = (await readFile(join(profile, 'DevToolsActivePort'), 'utf8')).split('\n');
    const { stdout, stderr } = await promisify(execFile)('bun', ['run', 'check:theme-contrast', '--', pageA.url(),
      '--cdp', `http://127.0.0.1:${port}`, '--selector', selector], { timeout: 25_000 });
    await writeFile(join(input.artifacts, `configuration-sync-contrast-${cssClass}.log`), stdout + stderr);
    expect(stdout + stderr).not.toContain('[低对比度]');
  };
  await themeContrast('Dark Modern', 'vs-dark');
  const header = pageA.locator('.settings-editor:visible .settings-context-label');
  const inspectTree = async cssClass => {
    await header.locator('summary').first().click();
    const tree = header.locator('.configuration-source-inheritance .source-tree');
    await tree.locator('summary').first().click();
    await expect(tree.locator('[aria-current=true]')).toHaveText(/工作区专属设置.*当前来源/);
    await expect(tree).not.toContainText('mutable_override');
    await expect(tree).toContainText('shared-parent.jsonc');
    await checkSharedDepth(tree);
    const profiles = tree.locator('details');
    await expect(profiles.getByRole('button')).toHaveCount(0);
    await tree.scrollIntoViewIfNeeded();
    await tree.screenshot({ path: join(input.artifacts, `inheritance-${cssClass}.png`) });
    await measure(`tree-${cssClass}`, '.settings-context-label .backyard-react-surface >> .configuration-source-inheritance .source-tree');
    await profiles.locator('summary').click();
    await expect(profiles.getByRole('button').first()).toBeVisible();
    await profiles.locator('summary').click();
    await tree.locator('summary').first().click();
    await header.locator('summary').first().click();
  };
  await inspectTree('vs-dark');
  await openSync('vs-dark');
  await pageA.screenshot({ path: `${input.artifacts}/configuration-sync-preview.png` });
  await measure('vs-dark');
  await pageA.keyboard.press('Escape');
  await expect(modal(pageA)).toBeHidden();
  assert.equal((await api(pageA, rootPath, ownerA)).jsonc, localBefore.jsonc);
  for (let iteration = 0; iteration < repeats; iteration++) {
    await openSync('warm');
    await pageA.keyboard.press('Escape');
    await expect(modal(pageA)).toBeHidden();
  }
  if (profile) {
    await themeContrast('Dark High Contrast', 'hc-black');
    await inspectTree('hc-black');
    await openSync('hc-black');
    await measure('hc-black');
    await pageA.keyboard.press('Escape');
    await expect(modal(pageA)).toBeHidden();
  }
  await themeContrast('Light Modern', 'vs');
  await inspectTree('vs');
  await openSync('vs');
  await measure('vs');
  await modal(pageA).getByRole('button', { name: '加入草稿' }).click();
  await expect(form(pageA).getByText('远端同步 Agent', { exact: true })).toBeVisible();
  assert.equal((await api(pageA, rootPath, ownerA)).jsonc, localBefore.jsonc);
  // 草稿已归目标。撤销装具创建的唯一来源连接，保存不得回访来源或另投。
  const accepted = result.requests.length;
  await pageA.evaluate(async connection => {
    const credential = (await (await fetch('/api/gateway/auth/local-credential')).json()).data.token;
    const response = await fetch(`/api/gateway/remote-gateways/${encodeURIComponent(connection)}`, {
      method: 'DELETE', headers: { 'X-Local-Token': credential },
    });
    const body = await response.json();
    if (!response.ok || body.code !== 0 || body.request_id !== response.headers.get('X-Request-ID')) throw new Error(JSON.stringify(body));
  }, input.connectionId);
  const saved = pageA.waitForResponse(response => response.request().method() === 'PUT'
    && new URL(response.url()).pathname === rootPath);
  await form(pageA).getByRole('button', { name: '保存来源', exact: true }).click();
  assert.equal((await saved).status(), 200);
  expect((await api(pageA, rootPath, ownerA)).jsonc).toContain('remote-sync-agent');
  const syncRequests = result.requests.slice(beforeSync);
  assert(syncRequests.some(item => item.method === 'GET' && item.path.endsWith('/definition-sync')
    && item.headers.gateway_id === input.gatewayB && item.headers.connection_id === input.connectionId));
  const fromOrigin = syncRequests.filter(item => item.headers.gateway_id === input.gatewayB);
  const previews = 2 + repeats + Number(contrast);
  assert.equal(fromOrigin.filter(item => item.path.endsWith('/definition-sync/sources')).length, previews);
  assert.equal(fromOrigin.filter(item => item.method === 'GET' && item.path.endsWith('/definition-sync')).length, 2 * previews + 1);
  assert(fromOrigin.every(item => item.method === 'GET' && item.path.includes('/definition-sync')));
  assert.equal(syncRequests.filter(item => item.method === 'PUT').length, 1);
  assert.equal(syncRequests.find(item => item.method === 'PUT').headers.gateway_id, input.gatewayA);
  assert(!result.requests.slice(accepted).some(item => item.path.includes('/definition-sync')));
  result.definitionSync = { cancelWithoutWrite: true, draftBeforeSave: true, savedAfterUnbind: true };
  await Promise.all(receiptTasks);
  assert.deepEqual(result.responseErrors, []);
  if (repeats) {
    const count = result.requests.length;
    await pageA.waitForTimeout(2000);
    assert(!result.requests.slice(count).some(item => item.path.includes('/definition-sync')));
    const warm = result.importSamples.slice(1).filter(sample => sample.cssClass !== 'hc-black');
    assert.equal(warm.length, 20);
    result.budget = {};
    for (const name of ['catalogMs', 'previewMs']) {
      const samples = warm.map(sample => sample[name]).sort((a, b) => a - b);
      result.budget[name] = { first: result.importSamples[0][name], p50: samples[9], p95: samples[18], max: samples[19] };
    }
    for (const value of Object.values(result.budget)) {
      assert(value.first <= 3000 && value.p95 <= 500 && value.max <= 1500, JSON.stringify(result.budget));
    }
  }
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
