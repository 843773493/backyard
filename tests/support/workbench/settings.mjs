import assert from 'node:assert/strict';
import { expect } from 'playwright/test';
import { pasteEditorText } from './file-preview.mjs';

/** 只读实际存储，用于核对产品保存结果，不替设置服务写入。 */
export async function readSavedSettings(page, database = { name: 'boxteam-workbench-files', version: 1, store: 'files' }) {
  return page.evaluate(async database => {
    const db = await new Promise((resolve, reject) => {
      const request = indexedDB.open(database.name, database.version);
      request.onsuccess = () => resolve(request.result); request.onerror = () => reject(request.error);
    });
    try {
      return await new Promise((resolve, reject) => {
        const transaction = db.transaction(database.store), request = transaction.objectStore(database.store).openCursor(), settings = {};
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
  }, database);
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

async function writeSettingsFile(context, settings, target) {
  const { page, command } = context;
  const dialog = await openSettingsFile(context, target.command);
  await editSettingsFile(page, dialog, settings);
  await command('workbench.action.files.save');
  await expect.poll(async () => JSON.parse((await readSavedSettings(page, target.database))[target.key])).toEqual(settings);
  await command('workbench.action.closeModalEditor');
  await expect(dialog).not.toBeVisible();
}

export function writeWorkspaceSettings(context, settings) {
  return writeSettingsFile(context, settings, { command: 'workbench.action.openWorkspaceSettingsFile', key: '/Workspace/.vscode/settings.json' });
}

/** Application scope 只能沿用户设置生效，不能写入工作区后把保存成功当成已应用。 */
export function writeUserSettings(context, settings) {
  return writeSettingsFile(context, settings, { command: 'workbench.action.openSettingsJson', key: '/User/settings.json',
    database: { name: 'vscode-web-db', version: 3, store: 'vscode-userdata-store' } });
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
