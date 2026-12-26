import { expect } from 'playwright/test';

export function workspaceDebugPane(page) {
  const tab = page.getByRole('tab', { name: /^运行和调试/ });
  const view = page.locator('.backyard-debug-configurations');
  const title = page.locator('.pane').filter({ has: view });
  const scope = view.getByRole('button', { name: /^调试工作区：/ });
  const row = name => view.getByRole('listitem').filter({ has: page.getByText(name, { exact: true }) });
  const menu = async (name, action) => {
    await row(name).getByRole('button', { name: '调试配置操作', exact: true }).click();
    // 原生菜单延迟 100ms 启用鼠标抬起处理，避免打开菜单时误触。
    await page.getByRole('menuitem', { name: action, exact: true }).click({ delay: 130 });
  };
  const form = async (name, script) => {
    const picker = page.locator('.quick-input-widget');
    await picker.getByText(script.endsWith('.py') ? 'python-default' : 'node-default', { exact: true }).click();
    const dialog = page.getByRole('dialog');
    await dialog.getByPlaceholder('配置名称', { exact: true }).fill(name);
    await dialog.getByPlaceholder('目标脚本', { exact: true }).fill(script);
    await dialog.getByRole('button', { name: '保存', exact: true }).click();
    await expect(row(name)).toBeVisible({ timeout: 10000 });
  };
  return {
    view, scope, row, menu, form,
    async open() {
      if (await tab.getAttribute('aria-selected') !== 'true') await tab.click();
      await expect(view).toBeVisible();
    },
    async switchTo(workspace) {
      await scope.click();
      await page.locator('.backyard-search-dropdown').getByText(workspace, { exact: true }).click();
      await expect(scope).toHaveAccessibleName(`调试工作区：${workspace}`);
    },
    refresh: () => title.getByRole('button', { name: '刷新调试配置', exact: true }).click(),
    async create(name, script) {
      await title.getByRole('button', { name: '新建调试配置…', exact: true }).click();
      await form(name, script);
    },
    async remove(name) {
      await menu(name, '删除配置');
      const dialog = page.getByRole('dialog');
      await expect(dialog).toContainText(name);
      await dialog.getByRole('button', { name: '删除配置', exact: true }).click();
      await expect(row(name)).not.toBeVisible();
    },
  };
}
