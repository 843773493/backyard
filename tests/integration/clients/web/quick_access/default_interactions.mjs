import { expect } from 'playwright/test';
import { scrollQuickInput } from '../../../../support/workbench/quick-input.mjs';

/** 正文逐类入口只预勾；实际类别集合经原多选浮层确认。 */
export async function confirmContentCategories(quick, categories) {
  await expect(quick.locator('.quick-input-title')).toHaveText('选择正文类别');
  for (const category of categories) {
    await quick.locator(`.monaco-list-row:has([data-quick-input-id="content-category-${category}"])`).getByRole('checkbox').check();
  }
  await quick.getByRole('button', { name: '确定', exact: true }).click();
}

/** 用真实滚轮访问末尾状态，避免滚动条鼠标按下清空列表焦点。 */
export async function expectLastSearchStatus({ page, quick, label }) {
  const list = quick.getByRole('listbox');
  await expect.poll(async () => {
    await scrollQuickInput(page, quick, true);
    return list.innerText();
  }).toContain(label);
  await expect.poll(async () => {
    await scrollQuickInput(page, quick, false);
    const thumb = await list.locator('.scrollbar.vertical .slider').boundingBox();
    const track = await list.locator('.scrollbar.vertical').boundingBox();
    return !thumb || thumb.y - track.y < 1;
  }).toBe(true);
}

/** 检查原列表的实际展示，不以 Provider 返回字段代替渲染证据。 */
export async function verifyResourcePresentation({ quick, sessionId }) {
  // 原列表复用节点时只隐藏旧 detail；先按真实候选身份限定，避免匹配隐藏旧文案。
  const session = quick.locator('[data-quick-input-id^="session:"]').filter({ hasText: `会话 · ${sessionId}` });
  const thread = quick.locator('[data-quick-input-id^="backyard-thread:"]').filter({ hasText: `main Thread · ${sessionId} /` });
  const file = quick.locator('[data-quick-input-id^="backyard-file:"]').filter({ hasText: 'quickdiscover-file.txt' });
  const rows = [session, thread, file];
  for (const [index, row] of rows.entries()) {
    await expect(row).toHaveCount(1);
    await expect(row.locator('.quick-input-list-row').first().locator('.label-name')).toContainText(index === 2 ? 'quickdiscover-file.txt' : 'quickdiscover A 会话');
    await expect(row.locator('.label-description')).toContainText('home');
    await expect(row.locator('.quick-input-list-label-meta')).toContainText(index === 2 ? 'quickdiscover-file.txt' : sessionId);
    await expect(row.locator(`.quick-input-list-icon.codicon-${index === 2 ? 'file' : 'comment-discussion'}`)).toBeVisible();
    await expect.poll(async () => (await row.locator('.quick-input-list-row').first().locator('.label-name .highlight').allTextContents()).join('')).toBe('quickdiscover');
    await row.hover();
    await expect(row.getByRole('button', { name: '在侧边打开', exact: true })).toHaveCount(1);
  }
  return Promise.all(rows.map(row => row.evaluate(element => ({
    name: element.querySelector('.quick-input-list-row .label-name')?.textContent,
    description: element.querySelector('.label-description')?.textContent,
    detail: element.querySelector('.quick-input-list-label-meta')?.textContent,
    icon: element.querySelector('.quick-input-list-icon')?.className,
    highlights: [...element.querySelectorAll('.quick-input-list-row:first-child .label-name .highlight')].map(span => span.textContent),
  }))));
}

/** 侧边按钮经键盘触发；后台接受继续输入，移除历史不关闭标签或删除业务对象。 */
export async function verifyResourceOpenActions({ page, command, api, result, owner, session }) {
  result.phase = 'default-quick-access-open-actions';
  const quick = page.locator('.quick-input-widget'), input = quick.locator('input').first();
  const groups = page.locator('.editor-group-container');
  await expect(groups).toHaveCount(1);
  const original = groups.first();
  const originalThread = original.locator(`section.backyard-thread[data-workspace-id="${owner.workspaceId}"][data-session-id="${session.session_id}"]`);
  await expect(originalThread).toBeVisible();

  await command('workbench.action.quickOpen', 'quickdiscover-file.txt');
  const file = quick.getByRole('option', { name: /^quickdiscover-file\.txt / });
  await expect(file).toHaveCount(1);
  await expect(file).toHaveClass(/focused/);
  const side = file.getByRole('button', { name: '在侧边打开', exact: true });
  await side.hover();
  await expect(page.getByRole('tooltip')).toContainText('在侧边打开');
  await input.click();
  for (let step = 0; step < 6 && !await side.evaluate(element => element === document.activeElement); step++) await page.keyboard.press('Tab');
  await expect(side).toBeFocused();
  await page.keyboard.press('Enter');
  await expect(quick).not.toBeVisible();
  await expect(groups).toHaveCount(2);
  await expect(originalThread).toBeVisible();
  const opened = groups.nth(1);
  await expect(opened).toHaveClass(/\bactive\b/);
  await expect(opened.locator('.editor-instance .view-lines')).toContainText('discover A line one');
  await expect(opened.getByRole('tab', { name: /quickdiscover-file\.txt/ }).locator('.monaco-icon-label')).toHaveClass(/italic/);

  await command('workbench.action.quickOpen', 'quickdiscover-dir/deep-file');
  const nested = quick.getByRole('option', { name: /^deep-file\.txt / });
  await expect(nested).toHaveClass(/focused/);
  await input.press('End');
  await input.press('ArrowRight');
  await expect(quick).toBeVisible();
  await expect(input).toBeFocused();
  await expect(opened.locator('.editor-instance .view-lines')).toContainText('nested discover A');
  await expect(opened.getByRole('tab', { name: /deep-file\.txt/ }).locator('.monaco-icon-label')).not.toHaveClass(/italic/);
  await expect(originalThread).toBeVisible();
  // 第二次接受验证浮层仍可继续操作，目标组保持发起组。
  await input.fill('quick-scope.txt');
  await expect(quick.getByRole('option', { name: /^quick-scope\.txt / })).toHaveClass(/focused/);
  await input.press('End');
  await input.press('ArrowRight');
  await expect(input).toBeFocused();
  await expect(opened.locator('.editor-instance .view-lines')).toContainText('diskword quickscope');
  await expect(opened.getByRole('tab', { name: /deep-file\.txt/ })).toBeVisible();
  await page.keyboard.press('Escape');
  await command('workbench.action.focusFirstEditorGroup');
  await command('workbench.action.closeEditorsInOtherGroups');
  await expect(groups).toHaveCount(1);
  await expect(originalThread).toBeVisible();

  await command('workbench.action.quickOpen', '');
  const history = quick.getByRole('option', { name: /^quickdiscover A 会话 / });
  await expect(history).toHaveCount(1);
  await history.hover();
  await history.getByRole('button', { name: '从最近打开中移除', exact: true }).click();
  await expect(history).toHaveCount(0);
  await expect(quick).toBeVisible();
  await expect(original.getByRole('tab', { name: /quickdiscover A 会话/ })).toBeVisible();
  const retained = (await api(`/api/v1/sessions/${session.session_id}`, { headers: { 'X-Backyard-Workspace-Id': owner.workspaceId } })).data;
  expect(retained.session_id).toBe(session.session_id);
  await page.keyboard.press('Escape');
  result.defaultOpenActions = { keyboardSideButton: true, sidePreview: true, continuousBackground: true,
    backgroundPinned: true, sourceGroupPreserved: true, historyRemovalKeepsTabAndSession: true };
}
