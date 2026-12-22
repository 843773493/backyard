import assert from 'node:assert/strict';
import { expect } from 'playwright/test';
import { pasteEditorText } from './file-preview.mjs';

export async function chooseConfigurationScope(page, trigger, label) {
  await trigger.click();
  const list = page.locator('.backyard-search-dropdown').getByRole('listbox');
  await list.getByRole('option', { name: label, exact: true }).click();
  await expect(list).toBeHidden();
}

/** 只读实际存储，用于核对产品保存结果，不替设置服务写入。 */
export async function readSavedSettings(page) {
  return page.evaluate(async () => {
    const db = await new Promise((resolve, reject) => {
      const request = indexedDB.open('vscode-web-db');
      request.onsuccess = () => resolve(request.result); request.onerror = () => reject(request.error);
    });
    try {
      return await new Promise((resolve, reject) => {
        const transaction = db.transaction('vscode-userdata-store'), request = transaction.objectStore('vscode-userdata-store').openCursor(), settings = {};
        request.onsuccess = () => {
          const cursor = request.result;
          if (!cursor) return;
          if (String(cursor.key).endsWith('settings.json')) settings[cursor.key] = new TextDecoder().decode(cursor.value);
          cursor.continue();
        };
        transaction.oncomplete = () => resolve(settings);
        transaction.onerror = () => reject(transaction.error);
        transaction.onabort = () => reject(transaction.error);
      });
    } finally { db.close(); }
  });
}

export async function openSettingsFile({ page, command }, commandId) {
  await page.waitForFunction(() => typeof globalThis.workbench?.commands?.executeCommand === 'function', undefined, { timeout: 30_000 });
  await command(commandId);
  const dialog = page.getByRole('dialog', { name: /settings\.json$/ });
  await expect(dialog).toBeVisible();
  return dialog;
}

export function editSettingsFile(page, dialog, settings) {
  return pasteEditorText(page, dialog.locator('.monaco-editor'), JSON.stringify(settings, null, 2));
}

export async function writeUserSettings(context, settings) {
  const { page, command } = context;
  const dialog = await openSettingsFile(context, 'workbench.action.openSettingsJson');
  await editSettingsFile(page, dialog, settings);
  await command('workbench.action.files.save');
  await expect.poll(async () => JSON.parse((await readSavedSettings(page))['/User/settings.json'])).toEqual(settings);
  await command('workbench.action.closeModalEditor');
  await expect(dialog).not.toBeVisible();
}

// 断言原文中的私有节点；继承值由产品预检结果验证。
export const localModelOptions = (document, providerId, modelId) => {
  const provider = document.settings.workspace.llm.providers[providerId];
  let reference = modelId === undefined ? provider.config_ref : provider.models[modelId].config_ref;
  if (reference === `context:provider/${providerId}`) reference = provider.config_ref;
  assert(reference.startsWith('#/profiles/'), '本场景必须检查本来源的显式 profile');
  const name = decodeURIComponent(reference.slice('#/profiles/'.length)).replaceAll('~1', '/').replaceAll('~0', '~');
  return document.profiles[name].settings.model_options ?? {};
};
