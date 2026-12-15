import { expect } from 'playwright/test';

/** 通过发起编辑器组的会话资源标签打开指定资源页，不切换会话树或编辑器组。 */
async function openSessionPanel(page, { workspaceId, sessionId }, name, selector) {
  const thread = page.locator('.editor-group-container.active')
    .locator(`section.boxteam-thread[data-workspace-id="${workspaceId}"][data-session-id="${sessionId}"]`);
  await expect(thread).toBeVisible();
  const toggle = thread.getByRole('button', { name: '切换会话资源', exact: true });
  if (await toggle.getAttribute('aria-expanded') !== 'true') {
    await toggle.click();
  }
  await thread.getByRole('tab', { name, exact: true }).click();
  const panel = thread.getByRole('tabpanel', { name, exact: true }).locator(selector);
  await expect(panel).toBeVisible();
  return panel;
}

export function openSessionThreads(page, owner) {
  return openSessionPanel(page, owner, 'Thread', '.child-thread-panel');
}

export function openSessionTeams(page, owner) {
  return openSessionPanel(page, owner, '团队', '.session-team-panel');
}
