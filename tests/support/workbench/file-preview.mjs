import { expect } from 'playwright/test';

/** 用 Thread 内的预览槽定位原版编辑器在 light DOM 中的投影。 */
export async function filePreviewEditor(page, thread, fileUri) {
  const slot = thread.locator(`.workspace-preview-text-editor-shell[data-path=${JSON.stringify(fileUri)}] slot`);
  const name = await slot.getAttribute('name');
  const editor = page.locator(`[slot=${JSON.stringify(name)}] .monaco-editor`);
  await expect(editor).toBeVisible();
  return editor;
}

export async function readFilePreviewText(editor) {
  return (await editor.locator('.view-line').allTextContents())
    .map(line => line === '\u00a0' ? '' : line.replaceAll('\u00a0', ' ')).join('\n');
}

/** 通过 Monaco 的剪贴板入口替换正文，保留原文本的括号与空白。 */
export async function pasteEditorText(page, editor, text) {
  await page.context().grantPermissions(['clipboard-read', 'clipboard-write']);
  await editor.locator('.view-line').first().click();
  await page.keyboard.press('ControlOrMeta+A');
  await page.evaluate(value => navigator.clipboard.writeText(value), text);
  await page.keyboard.press('ControlOrMeta+V');
  await expect.poll(() => readFilePreviewText(editor)).toBe(text);
}

export async function replaceFilePreviewText(page, thread, editor, text) {
  await thread.getByRole('button', { name: '编辑文件', exact: true }).click();
  await editor.getByRole('textbox').press('ControlOrMeta+A');
  await page.keyboard.insertText(text);
  await expect.poll(() => readFilePreviewText(editor)).toBe(text);
}
