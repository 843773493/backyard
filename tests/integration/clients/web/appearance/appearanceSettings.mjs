import assert from 'node:assert/strict';
import { parse as parseJsonc, modify, applyEdits } from 'jsonc-parser';
import { expect } from 'playwright/test';
import { readSavedSettings } from '../../../../support/workbench/settings.mjs';

export async function saveAppearanceSettings(page, result, update, settingsEditor, nativeSettings = {}) {
  const read = async () => (await readSavedSettings(page))['/User/settings.json'];
  const original = await read();
  assert.equal(typeof original, 'string', '缺少用户设置正文');
  await page.evaluate(async () => { await globalThis.workbench.commands.executeCommand('workbench.action.openSettingsJson'); });
  const editor = page.locator('.editor-group-container.active .monaco-editor:visible').last();
  await editor.locator('.view-lines').click();
  await page.context().grantPermissions(['clipboard-read', 'clipboard-write']);
  const current = parseJsonc(original)['backyard.appearance'] ?? {};
  let edited = applyEdits(original, modify(original, ['backyard.appearance'], update(current), {}));
  if (settingsEditor !== undefined) edited = applyEdits(edited, modify(edited, ['workbench.settings.editor'], settingsEditor, {}));
  for (const [key, value] of Object.entries(nativeSettings)) edited = applyEdits(edited, modify(edited, [key], value, {}));
  const marker = `theme-settings-edit-${result.settingsEdits.length + 1}`;
  edited += `\n// ${marker}\n`;
  const evidence = { original, edited };
  result.settingsEdits.push(evidence);
  // 走原生粘贴，避免合成键入触发 JSON 编辑器的自动补括号。
  await page.evaluate(value => navigator.clipboard.writeText(value), edited);
  await page.keyboard.press('ControlOrMeta+A');
  await page.keyboard.press('ControlOrMeta+V');
  await expect(editor.locator('.view-lines')).toContainText(marker);
  await page.evaluate(async () => { await globalThis.workbench.commands.executeCommand('workbench.action.files.save'); });
  // 以实际保存的原文为证据，不为每次编辑再复制两遍剪贴板。
  await expect.poll(async () => (evidence.actual = await read())?.replaceAll('\r\n', '\n'))
    .toBe(edited.replaceAll('\r\n', '\n'));
  await page.evaluate(async () => { await globalThis.workbench.commands.executeCommand('workbench.action.closeActiveEditor'); });
}
