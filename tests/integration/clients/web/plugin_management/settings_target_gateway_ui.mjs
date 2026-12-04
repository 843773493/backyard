import assert from 'node:assert/strict';
import { writeFile } from 'node:fs/promises';
import { chromium } from 'playwright';
import { expect } from 'playwright/test';

const input = JSON.parse(process.env.BOXTEAM_SETTINGS_TARGET_UI_FIXTURE);
const artifacts = process.env.BOXTEAM_BROWSER_ARTIFACTS;
assert(artifacts, '必须设置正式测试产物目录');
const result = { phase: 'initialization', pageErrors: [], externalRequests: [], sourceReads: [] };
let browser, page;
try {
  browser = await chromium.launch({ executablePath: process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH, headless: true });
  page = await browser.newPage({ viewport: { width: 1500, height: 950 } });
  page.setDefaultTimeout(15_000);
  page.on('pageerror', error => result.pageErrors.push(error.message));
  page.on('request', request => {
    const url = new URL(request.url());
    if (url.origin !== new URL(input.baseUrl).origin) result.externalRequests.push(request.url());
    if (request.method() === 'GET' && url.pathname.startsWith('/api/v1/config/sources')) {
      const headers = request.headers();
      result.sourceReads.push({ path: url.pathname, gateway_id: headers['x-boxteam-target-gateway-id'],
        workspace_id: headers['x-boxteam-workspace-id'] });
    }
  });
  await page.goto(input.baseUrl, { waitUntil: 'domcontentloaded' });
  await expect(page.locator('#workbench')).toBeVisible();
  await page.waitForFunction(() => !!globalThis.workbench?.commands?.executeCommand, undefined, { timeout: 30_000 });
  const credential = await page.evaluate(async () => (await (await fetch('/api/gateway/auth/local-credential')).json()).data.token);
  const api = path => page.evaluate(async ({ path, token }) => {
    const response = await fetch(path, { headers: { 'X-Local-Token': token } });
    const body = await response.json();
    if (!response.ok || response.headers.get('X-Request-ID') !== body.request_id) throw new Error(JSON.stringify(body));
    return body.data;
  }, { path, token: credential });
  assert.equal((await api('/api/gateway/health')).gateway_id, input.gatewayA);
  assert.equal((await api('/api/v1/workspace')).workspace_id, input.workspaceId);
  const directory = await api('/api/gateway/workspaces');
  const active = directory.active_workspace;
  assert.equal(active.gateway_id, input.gatewayA);
  assert.equal(active.workspace_id, input.workspaceId);
  await expect(page.getByTestId(`workspace-node-${JSON.stringify([input.gatewayA, input.workspaceId])}`)).toBeVisible();

  const quick = page.locator('.quick-input-widget');
  const openAgentManagement = async (fromSettings = false) => {
    if (fromSettings) {
      await page.evaluate(async () => { await globalThis.workbench.commands.executeCommand('workbench.action.openSettings'); });
      await page.locator('.settings-toc-entry').filter({ hasText: /^Agent 管理$/ }).click();
    } else {
      await page.evaluate(() => globalThis.workbench.commands.executeCommand('boxteam.settings.agents'));
    }
    await expect(quick).toBeHidden();
    const form = page.locator('.editor-group-container.active .configuration-entities[data-definition-kind="agents"]');
    await expect(form).toBeVisible();
    return page.locator('.editor-group-container.active .settings-context-label');
  };
  const header = await openAgentManagement(true);
  const selectTheme = async (name, selector) => {
    const pending = page.evaluate(() => globalThis.workbench.commands.executeCommand('workbench.action.selectTheme'));
    await quick.locator('input').first().fill(name);
    await quick.locator('.monaco-list-row').filter({ hasText: name }).first().click();
    await pending;
    await expect(page.locator(selector)).toBeVisible();
  };
  const settings = page.locator('.settings-editor:visible');
  const targetButton = settings.getByRole('button', { name: /^运行目标 · / });
  const targetMenu = page.locator('.monaco-menu-container:visible').getByRole('menu');
  const targetOption = name => targetMenu.getByRole('menuitemcheckbox')
    .filter({ has: page.getByText(name, { exact: true }) });
  const menuColor = () => page.locator('.monaco-menu-container:visible .monaco-scrollable-element').first()
    .evaluate(node => getComputedStyle(node).backgroundColor);
  const scope = settings.getByRole('combobox', { name: '配置范围', exact: true });
  const dropdown = page.locator('.monaco-select-box-dropdown-container.visible');
  const workspaceName = gatewayId => directory.items.find(item => item.gateway_id === gatewayId && item.workspace_id === input.workspaceId).name;
  const selectWorkspace = async gatewayId => {
    await scope.click();
    await dropdown.getByRole('option', { name: `${workspaceName(gatewayId)}. 工作区`, exact: true }).click({ delay: 150 });
    await expect(dropdown).toBeHidden();
  };
  const openTargetMenu = async (keyboard = false) => {
    if (keyboard) await targetButton.press('Enter');
    else await targetButton.click();
    await expect(targetMenu).toBeVisible();
    await expect(targetButton).toHaveAttribute('aria-expanded', 'true');
    await expect(quick).toBeHidden();
  };
  const selectTarget = async name => {
    await openTargetMenu();
    await targetOption(name).click({ delay: 150 });
    await expect(targetMenu).toBeHidden();
  };
  await expect(header).toContainText(input.gatewayA);
  await expect(header).toContainText(input.workspaceId);
  const localRead = result.sourceReads.find(read => read.gateway_id === input.gatewayA && read.workspace_id === input.workspaceId);
  assert(localRead, '首次 Agent 管理必须读取本地 Gateway 的首个工作区');
  await selectTheme('Dark Modern', '.monaco-workbench.vs-dark');
  await openTargetMenu(true);
  await expect(targetOption('本地')).toHaveAttribute('aria-checked', 'true');
  const [triggerBounds, menuBounds] = await Promise.all([targetButton.boundingBox(), targetMenu.boundingBox()]);
  assert(Math.abs(triggerBounds.x - menuBounds.x) < 12
    && Math.abs(triggerBounds.y + triggerBounds.height - menuBounds.y) < 12, '菜单应贴在运行目标按钮下方');
  const darkMenuColor = await menuColor();
  await page.screenshot({ path: `${artifacts}/settings-target-menu-dark.png` });
  await page.keyboard.press('Escape');
  await expect(targetMenu).toBeHidden();
  await expect(targetButton).toHaveAttribute('aria-expanded', 'false');
  await expect(targetButton).toBeFocused();
  await selectWorkspace(input.gatewayA);
  await expect(scope).toHaveValue(workspaceName(input.gatewayA));
  const tabCount = await page.locator('.tabs-container .tab').count();

  result.phase = 'explicit-remote';
  const readsBeforeRemote = result.sourceReads.length;
  await selectTarget(input.remoteName);
  await expect(settings.getByRole('status').filter({ hasText: '选择一个已有工作区' })).toBeVisible();
  await expect(header).toBeHidden();
  assert(!result.sourceReads.slice(readsBeforeRemote).some(read => read.gateway_id === input.gatewayB),
    '未选工作区时不得读取远端配置');
  await page.setViewportSize({ width: 680, height: 900 });
  await expect.poll(() => settings.evaluate(element => element.getBoundingClientRect().width)).toBeLessThan(600);
  const [targetRect, scopeRect] = await Promise.all([targetButton.boundingBox(), scope.boundingBox()]);
  assert(targetRect.x + targetRect.width <= scopeRect.x, '长目标名不能遮挡后面的范围选择器');
  const label = targetButton.locator('.monaco-button-mdlabel');
  assert(await label.evaluate(node => node.scrollWidth > node.clientWidth), '窄屏应截断长目标名');
  await targetButton.hover();
  const hover = page.locator('.monaco-hover:visible').filter({ hasText: input.remoteName });
  await expect(hover.getByText(input.remoteName, { exact: true })).toBeVisible();
  await expect(hover).toHaveCSS('opacity', '1');
  await page.screenshot({ path: `${artifacts}/settings-target-narrow.png` });
  await selectWorkspace(input.gatewayB);
  await expect(header).toContainText(input.gatewayB);
  await expect(header).toContainText(input.workspaceId);
  await expect.poll(() => result.sourceReads.slice(readsBeforeRemote).some(read =>
    read.gateway_id === input.gatewayB && read.workspace_id === input.workspaceId)).toBe(true);
  const remoteRead = result.sourceReads.slice(readsBeforeRemote).find(read =>
    read.gateway_id === input.gatewayB && read.workspace_id === input.workspaceId);
  assert(remoteRead, '显式选择后 Settings 必须真实读取 Gateway B 的 Workspace 来源');

  result.phase = 'switch-back-local';
  const readsBeforeLocal = result.sourceReads.length;
  await selectTarget('本地');
  await expect(header).toContainText(input.gatewayA);
  await expect(header).toContainText(input.workspaceId);
  await expect.poll(() => result.sourceReads.slice(readsBeforeLocal).some(read =>
    read.gateway_id === input.gatewayA && read.workspace_id === input.workspaceId)).toBe(true);
  const returnedLocalRead = result.sourceReads.slice(readsBeforeLocal).find(read =>
    read.gateway_id === input.gatewayA && read.workspace_id === input.workspaceId);
  assert(returnedLocalRead, '切回本地后设置来源读取必须回到 Gateway A');
  await expect(scope).toHaveValue(workspaceName(input.gatewayA));
  await selectTarget(input.remoteName);
  await expect(header).toContainText(input.gatewayB);
  await expect(scope).toHaveValue(workspaceName(input.gatewayB));
  await selectTheme('Light Modern', '.monaco-workbench.vs');
  await openTargetMenu();
  assert.notEqual(await menuColor(), darkMenuColor, '运行目标菜单应跟随 Workbench 明暗主题');
  await page.screenshot({ path: `${artifacts}/settings-target-light.png` });
  await page.keyboard.press('Escape');
  await selectTarget('本地');
  await expect(header).toContainText(input.gatewayA);
  assert.equal(await page.locator('.tabs-container .tab').count(), tabCount, '目标及范围切换应留在同一个设置页');

  result.phase = 'remembered-global-agent-entry';
  const readsBeforeEntry = result.sourceReads.length;
  await openAgentManagement();
  await expect.poll(() => result.sourceReads.slice(readsBeforeEntry).some(read =>
    read.gateway_id === input.gatewayA && read.workspace_id === input.workspaceId)).toBe(true);
  assert(!result.sourceReads.slice(readsBeforeEntry).some(read => read.gateway_id === input.gatewayB),
    '重新打开 Agent 管理入口不能恢复远端 Gateway 目标');
  const finalActive = (await api('/api/gateway/workspaces')).active_workspace;
  assert.deepEqual(finalActive, active, '设置目标切换不能激活或创建工作区');
  result.settingsTargetRoundTrip = { startupDefault: input.gatewayA, selectedRemote: remoteRead.gateway_id,
    switchedBack: returnedLocalRead.gateway_id, rememberedAgentEntry: input.gatewayA, activeWorkspaceUnchanged: true,
    sourceReads: result.sourceReads };
  result.phase = 'complete';
} catch (error) {
  result.error = error instanceof Error ? error.stack : String(error);
  throw error;
} finally {
  if (page && result.phase !== 'complete') {
    try { result.screenshotPath = `${artifacts}/settings-target-gateway-failure.png`;
      await page.screenshot({ path: result.screenshotPath, fullPage: true }); }
    catch (error) { result.screenshotError = error instanceof Error ? error.message : String(error); }
  }
  if (browser) await browser.close();
  await writeFile(`${artifacts}/settings-target-gateway-result.json`, `${JSON.stringify(result, null, 2)}\n`);
}
