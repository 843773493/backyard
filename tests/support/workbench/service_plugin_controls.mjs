import assert from 'node:assert/strict';

// 操作正式侧栏与原版菜单；菜单点击保留150ms按压，遵守原版打开后100ms的鼠标防误触保护。
export function waitForPluginWorkbench(page) {
  return page.locator('#workbench .monaco-workbench').waitFor({ state: 'visible', timeout: 30_000 });
}

export function pluginTargetSelector(page) {
  return page.locator('.service-plugin-packages-view').getByRole('button', { name: /^(运行目标|Runtime Target) · / });
}

export function pluginScopeSelector(page) {
  return page.locator('.service-plugin-packages-view').getByRole('button', { name: /^(配置范围|Configuration Scope) · / });
}

export async function selectPluginTarget(page, name) {
  await selectManagementTargetOption(page, pluginTargetSelector(page), name);
}

export async function selectManagementTargetOption(page, selector, name) {
  await selector.click();
  const list = page.locator('.backyard-search-dropdown').getByRole('listbox');
  await list.getByRole('option').filter({ has: page.getByText(name, { exact: true }) }).click();
  await list.waitFor({ state: 'hidden' });
}

export async function selectPluginScope(page, scope) {
  const label = { gateway: 'Gateway 配置', defaults: '新工作区模板' }[scope];
  if (!label) throw new Error(`请选择具体工作区: ${scope}`);
  await selectManagementTargetOption(page, pluginScopeSelector(page), label);
}

export async function pluginScopeAction(page, label) {
  await page.locator('.service-plugin-packages-view').getByRole('button', { name: '插件包操作', exact: true }).click();
  return page.getByRole('menuitem', { name: label, exact: true });
}

export async function pluginPackageAction(page, row, label) {
  await row.locator('h3').getByRole('button').click();
  return page.getByRole('menuitem', { name: label, exact: true });
}

export async function pluginDetailAction(page, editor, label) {
  await editor.locator('.service-plugin-detail-actions').getByRole('button', { name: /^管理 / }).click();
  return page.getByRole('menuitem', { name: label, exact: true });
}

export function pluginPackageGroup(page, name) {
  return page.locator('.service-plugin-packages-view .service-plugin-package').filter({
    has: page.getByRole('heading', { name, exact: true }),
  });
}

export function pluginQuickOption(page, label) {
  return page.locator('.quick-input-widget .monaco-list-row').filter({
    has: page.getByText(label, { exact: true }),
  });
}

export async function selectPluginSource(page, sourceKey) {
  // 标准工作区的唯一工作区层由产品自动选取。随后仍核对实际请求的来源。
  if (sourceKey === 'workspace_root_mutable_override') return;
  const labels = {
    gateway_mutable_override: 'Gateway 用户配置',
    gateway_local_mutable_override: '本机覆盖配置',
  };
  if (!labels[sourceKey]) throw new Error(`测试没有为配置来源指定可见名称: ${sourceKey}`);
  await pluginQuickOption(page, labels[sourceKey]).click();
}

export async function openInstalledPlugin(page, group, pluginName, version) {
  const row = group.getByRole('listitem', { name: pluginName, exact: true });
  await row.getByRole('button', { name: `管理 ${pluginName}`, exact: true }).click();
  const menu = page.locator('.monaco-menu-container').getByRole('menu');
  await menu.waitFor({ state: 'visible' });
  const picker = menu.getByRole('menuitem', { name: '已安装版本…', exact: true });
  if (await picker.isVisible()) {
    // 有多个版本时，始终显式选版本。配置更新可在点击期间重画当前绑定行。
    await picker.click({ delay: 150 });
    await pluginQuickOption(page, version).click();
    return;
  }
  await page.keyboard.press('Escape');
  await row.locator(`[data-plugin-runtime-row][data-package-version=${JSON.stringify(version)}]`).click();
}

export async function confirmPackageUninstall(page, group, version, { multipleVersions = false } = {}) {
  await (await pluginPackageAction(page, group, '卸载整个包')).click({ delay: 150 });
  if (multipleVersions) await pluginQuickOption(page, version).click();
  await pluginQuickOption(page, '卸载整包').click();
}

export async function selectPluginWorkspace(page, name) {
  await selectManagementTargetOption(page, pluginScopeSelector(page), name);
}

// 在隔离 Gateway 中按当前 Backend 代次模拟首次活动，使用正式活动交接入口。
export async function activatePluginWorkspace(baseUrl, api, active) {
  const directory = await api('/api/gateway/workspaces');
  const currentTarget = directory.items.find(item => item.gateway_id === active.gateway_id
    && item.workspace_id === active.workspace_id);
  assert(currentTarget?.backend_generation, '活动交接必须绑定当前 Backend 代次');
  const credential = await (await fetch(`${baseUrl}/api/gateway/auth/local-credential`)).json();
  const response = await fetch(`${baseUrl}/api/internal/service-plugins/workspaces/${active.workspace_id}/activity`, {
    method: 'POST', headers: { 'X-Local-Token': credential.data.token, 'Content-Type': 'application/json',
      'X-Backyard-Backend-Generation': currentTarget.backend_generation },
    body: JSON.stringify({ activity_revision: 2, active: true }),
  });
  const envelope = await response.json();
  assert.equal(response.status, 200, JSON.stringify(envelope));
  assert.equal(envelope.request_id, response.headers.get('X-Request-ID'));
  assert.equal(envelope.data, true);
}
