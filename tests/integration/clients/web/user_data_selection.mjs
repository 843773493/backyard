import { expect } from 'playwright/test';

export function userDataSelection(page) {
  const form = page.locator('.settings-editor:visible .settings-user-data');
  const selection = form.getByRole('button', { name: '用户数据来源', exact: true });
  const choose = async name => {
    await expect(form.getByRole('status')).toContainText(/已生效|当前生效来源/);
    await selection.click();
    await page.locator('.backyard-search-dropdown:visible').getByRole('option').filter({ hasText: name }).click();
    await expect(selection).toHaveText(name);
  };
  const applied = async name => {
    await expect(selection).toHaveText(name);
    await expect(form.getByRole('status')).toHaveText('已生效');
  };
  return { selection, choose, applied };
}
