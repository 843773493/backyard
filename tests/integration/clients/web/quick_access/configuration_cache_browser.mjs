import { writeFile } from 'node:fs/promises';
import { chromium } from 'playwright';
import { expect } from 'playwright/test';
import { TestRunContext } from '../../../../harness/js/run-context.mjs';

function check(value, message) { if (!value) throw new Error(message); }
function required(name) { const value = process.env[name]; check(value, `缺少环境变量 ${name}`); return value; }

async function runBrowser() {
  const fixture = JSON.parse(required('BACKYARD_BROWSER_FIXTURE'));
  const base = required('BACKYARD_BROWSER_BASE_URL');
  const result = { classification: 'Integration', phase: 'prepare',
    boundary: '正式 Workbench、真实 Gateway 与原生 Profile；只预备旧虚拟文件原件',
    pageErrors: [], consoleErrors: [], network: [], closes: [], profileObservations: [] };
  const run = TestRunContext.fromTestFile('tests/integration/clients/web/quick_access/test_configuration_cache.py');
  let page, failure;
  const profileName = 'Configuration Cache Profile B';
  const legacyPath = '/Workspace/.vscode/settings.json';
  const legacyText = '{ "editor.fontSize": 43, "editor.lineHeight": 72 }\n';
  const localSettingsCommand = 'workbench.action.openSettingsJson';
  const projectSettingsCommand = 'workbench.action.openWorkspaceSettingsFile';
  async function command(id, ...args) {
    await page.waitForFunction(() => typeof globalThis.workbench?.commands?.executeCommand === 'function');
    await page.evaluate(async ({ id, args }) => {
      await globalThis.workbench.commands.executeCommand(id, ...args);
    }, { id, args });
  }
  const api = (path, owner) => page.evaluate(async ({ path, owner }) => {
    const token = (await (await fetch('/api/gateway/auth/local-credential')).json()).data.token;
    const response = await fetch(path, { headers: { 'X-Local-Token': token,
      ...(owner ? { 'X-Backyard-Workspace-Id': owner.workspaceId, 'X-Backyard-Target-Gateway-Id': owner.gatewayId } : {}) } });
    const payload = await response.json();
    if (!response.ok || payload.request_id !== response.headers.get('X-Request-ID')) throw new Error(JSON.stringify({ path, payload }));
    return payload;
  }, { path, owner });
  async function readStore(databaseName, storeName) {
    return page.evaluate(async ({ databaseName, storeName }) => {
      const database = await new Promise((resolve, reject) => {
        const request = indexedDB.open(databaseName);
        request.onsuccess = () => resolve(request.result); request.onerror = () => reject(request.error);
        request.onupgradeneeded = () => request.transaction.abort();
      });
      try {
        return await new Promise((resolve, reject) => {
          const entries = [], transaction = database.transaction(storeName, 'readonly');
          const request = transaction.objectStore(storeName).openCursor();
          request.onsuccess = () => {
            if (!request.result) return;
            entries.push({ path: String(request.result.key), text: typeof request.result.value === 'string'
              ? request.result.value : new TextDecoder().decode(request.result.value) });
            request.result.continue();
          };
          transaction.oncomplete = () => resolve(entries);
          transaction.onerror = () => reject(transaction.error); transaction.onabort = () => reject(transaction.error);
        });
      } finally { database.close(); }
    }, { databaseName, storeName });
  }
  const userEntries = () => readStore('vscode-web-db', 'vscode-userdata-store');
  const folderCaches = async () => (await userEntries()).filter(entry => /\/CachedConfigurations\/folder\//.test(entry.path));
  async function protectedSettings() {
    return {
      user: (await userEntries()).filter(entry => /\/settings\.json$/.test(entry.path)),
      local: (await readStore('backyard-workbench-files', 'files')).filter(entry => entry.path === legacyPath),
    };
  }
  async function openSettings(id) {
    await command(id);
    const dialog = page.getByRole('dialog', { name: /settings\.json$/ });
    await expect(dialog).toBeVisible();
    await expect(dialog.locator('.view-lines')).toBeVisible();
    return dialog;
  }
  async function saveSettings(id, settings) {
    const dialog = await openSettings(id), editor = dialog.locator('.monaco-editor [role="textbox"]');
    await editor.focus(); await editor.press('ControlOrMeta+A');
    await page.context().grantPermissions(['clipboard-read', 'clipboard-write']);
    await page.evaluate(text => navigator.clipboard.writeText(text), JSON.stringify(settings, null, 2) + '\n');
    await editor.press('ControlOrMeta+V');
    await expect(dialog.locator('.view-lines')).toContainText(Object.keys(settings).at(-1));
    await command('workbench.action.files.save');
    await command('workbench.action.closeActiveEditor'); await expect(dialog).not.toBeVisible();
  }
  async function verifySettings(fontSize, lineHeight) {
    const dialog = await openSettings(localSettingsCommand);
    await expect(dialog.locator('.view-lines')).toContainText(`"editor.fontSize": ${fontSize}`);
    const line = dialog.locator('.view-line').first();
    await expect.poll(() => line.evaluate(element => getComputedStyle(element).fontSize)).toBe(`${fontSize}px`);
    await expect.poll(() => line.evaluate(element => getComputedStyle(element).lineHeight)).toBe(`${lineHeight}px`);
    await command('workbench.action.closeActiveEditor'); await expect(dialog).not.toBeVisible();
  }
  async function verifyScopeTabs(fontSize) {
    await command('workbench.action.openSettings2', { query: '@id:editor.fontSize' });
    const settings = page.locator('.settings-editor:visible');
    const size = settings.locator('[data-key="editor.fontSize"]').first().getByRole('spinbutton');
    await expect(size).toHaveValue(String(fontSize));
    await expect(settings.locator('.settings-target-container')).toBeHidden();
    await command('workbench.action.closeActiveEditor');
    await expect(settings).toBeHidden();
  }
  async function switchProfile(name) {
    const switched = command('workbench.profiles.actions.switchProfile');
    const quick = page.locator('.quick-input-widget'); await expect(quick).toBeVisible();
    await quick.getByText(name, { exact: true }).click(); await switched;
    await expect(quick).not.toBeVisible();
    result.profileObservations.push(await page.evaluate(() => ({
      profiles: JSON.parse(localStorage.getItem('userDataProfiles') || '[]'),
      associations: JSON.parse(localStorage.getItem('profileAssociations') || '{}'),
    })));
  }
  async function createProfile() {
    await command('workbench.profiles.actions.createProfile');
    await page.getByRole('textbox', { name: 'Profile Name', exact: true }).fill(profileName);
    await page.getByRole('button', { name: 'Create', exact: true }).click();
    await expect(page.getByRole('button', { name: 'Use this Profile for Current Window', exact: true })).toBeVisible();
    const stored = await page.evaluate(name => JSON.parse(localStorage.getItem('userDataProfiles') || '[]').find(profile => profile.name === name), profileName);
    check(stored?.location?.path, 'Profile 持久化记录必须包含原资源 location');
    result.namedProfile = stored;
    await command('workbench.action.closeActiveEditor');
    await switchProfile(profileName);
    const profileId = stored.location.path.split('/').at(-1);
    const associations = result.profileObservations.at(-1).associations;
    const windowIds = Object.keys(associations.emptyWindows ?? {}).filter(id => associations.emptyWindows[id] === profileId);
    expect(windowIds).toHaveLength(1);
    expect(associations.workspaces?.['workbench:/Workspace']).toBeUndefined();
    result.namedProfile = { ...stored, id: profileId, windowId: windowIds[0] };
  }
  const ownedContent = owner => api('/api/v1/workspace/files/content?' + new URLSearchParams({
    scope: 'workspace', path: owner.root + '/.vscode/settings.json',
  }), owner);
  function attachPage(next) {
    next.on('pageerror', error => result.pageErrors.push(String(error)));
    next.on('console', message => { if (message.type() === 'error') result.consoleErrors.push({ phase: result.phase, text: message.text() }); });
    return next;
  }
  const folderUrl = folder => { const url = new URL('/', base); if (folder) url.searchParams.set('folder', folder); return url.href; };
  async function navigate(folder) {
    await page.goto(folderUrl(folder), { waitUntil: 'domcontentloaded' });
    await expect(page.locator('#workbench .monaco-workbench')).toBeVisible({ timeout: 30_000 });
    await expect(page.getByTestId("workspace-navigation-root-drop-target")).toBeVisible({ timeout: 30_000 });
    expect(new URL(page.url()).searchParams.has('folder')).toBe(false);
  }
  async function closeReopen(context, folder) {
    const closing = page;
    const record = { phase: result.phase, url: closing.url(), mode: 'page.close(runBeforeUnload: true)' };
    result.closes.push(record);
    await Promise.all([closing.waitForEvent('close'), closing.close({ runBeforeUnload: true })]);
    record.closed = true;
    page = attachPage(await context.newPage()); await navigate(folder);
  }
  try {
    const browser = await chromium.launch({ executablePath: required('PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH'), headless: true,
      args: ['--no-sandbox', '--disable-dev-shm-usage'] });
    run.addCleanup('ConfigurationCache Chromium', () => browser.close());
    const context = await browser.newContext({ viewport: { width: 1600, height: 1000 } });
    run.addCleanup('ConfigurationCache context', () => context.close());
    // 本场景用英文原生控件名称定位 Profile 和通知，固定浏览器自己的语言偏好。
    await context.addInitScript(() => localStorage.setItem('vscode.nls.locale', 'en'));
    page = attachPage(await context.newPage()); await navigate();
    const health = await api('/api/gateway/health'), workspaces = await api('/api/gateway/workspaces');
    expect(health.data.gateway_id).toBe(fixture.owners.A.gatewayId);
    expect(workspaces.data.active_workspace.workspace_id).toBe(fixture.owners.A.workspaceId);
    result.initialization = { health, workspaces, metadata: await api('/api/v1/workspace', fixture.owners.A) };
    result.phase = 'local-settings-and-real-profile';
    await expect(command(projectSettingsCommand)).rejects.toThrow(/Native workspace projects are unavailable/);
    // 只注入旧版已经保存的文件原件，实际配置读取、保存和刷新继续走产品。
    await page.evaluate(async ({ path, text }) => {
      const db = await new Promise((resolve, reject) => {
        const request = indexedDB.open('backyard-workbench-files', 1);
        request.onupgradeneeded = () => request.result.createObjectStore('files');
        request.onsuccess = () => resolve(request.result);
        request.onerror = () => reject(request.error);
      });
      try {
        await new Promise((resolve, reject) => {
          const transaction = db.transaction('files', 'readwrite');
          transaction.objectStore('files').put(new TextEncoder().encode(text), path);
          transaction.oncomplete = resolve;
          transaction.onabort = () => reject(transaction.error);
        });
      } finally { db.close(); }
    }, { path: legacyPath, text: legacyText });
    await page.reload({ waitUntil: 'domcontentloaded' });
    await saveSettings(localSettingsCommand, { 'editor.fontSize': 15, 'editor.lineHeight': 31, 'files.autoSave': 'off' });
    await verifySettings(15, 31);
    await verifyScopeTabs(15);
    expect(await folderCaches()).toEqual([]);
    await createProfile();
    await saveSettings(localSettingsCommand, { 'editor.fontSize': 16, 'editor.lineHeight': 39, 'files.autoSave': 'off' });
    await verifySettings(16, 39);
    await switchProfile('Default'); await verifySettings(15, 31);
    const protectedBefore = await protectedSettings();
    expect(protectedBefore.local).toEqual([{ path: legacyPath, text: legacyText }]);
    const profileSettings = protectedBefore.user.filter(entry => entry.path.startsWith(result.namedProfile.location.path + '/'));
    expect(profileSettings).toHaveLength(1);
    expect(JSON.parse(profileSettings[0].text)['editor.lineHeight']).toBe(39);
    expect(protectedBefore.user).toHaveLength(2);
    expect(await folderCaches()).toEqual([]);
    result.localSettingsNotDuplicated = true; result.profileSettingsIsolated = true;
    const folders = {};
    for (const [label, owner] of Object.entries(fixture.owners)) folders[label] = await page.evaluate(owner =>
      globalThis.workbench.URI.from({ scheme: 'backyard-file', authority: owner.gatewayId,
        path: `/${owner.workspaceId}/${encodeURIComponent(owner.root)}` }).toString(), owner);
    result.folderUris = folders;
    result.phase = 'legacy-project-links-preserve-native-profile';
    await switchProfile(profileName);
    await navigate(folders.A);
    await verifySettings(16, 39);
    await verifyScopeTabs(16);
    await closeReopen(context, folders.B);
    await verifySettings(16, 39);
    await verifyScopeTabs(16);
    await page.reload({ waitUntil: 'domcontentloaded' });
    await verifySettings(16, 39);
    result.normalCloseReopened = true;
    const windowId = result.namedProfile.windowId;
    const storage = await page.evaluate(async () => ({
      associations: JSON.parse(localStorage.getItem('profileAssociations')),
      databases: (await indexedDB.databases()).map(database => database.name),
    }));
    expect(storage.associations.emptyWindows[windowId]).toBe(result.namedProfile.id);
    expect(storage.databases.some(name => name.includes(windowId))).toBe(true);
    result.sharedWindowBucket = true;
    for (const [label, expectedFontSize] of [['A', 17], ['B', 23]]) {
      const owner = fixture.owners[label];
      const response = await ownedContent(owner);
      expect(JSON.parse(response.data.content)['editor.fontSize']).toBe(expectedFontSize);
      result.network.push({ owner, requestId: response.request_id });
    }
    expect(await folderCaches()).toEqual([]);
    result.workspaceSettingsIgnored = true;
    expect(await protectedSettings()).toEqual(protectedBefore);
    result.protectedSettingsRetained = true;
    check(result.pageErrors.length === 0, `页面异常：${JSON.stringify(result.pageErrors)}`);
    const storageErrors = result.consoleErrors.filter(entry => /IndexedDB|database.*closed/i.test(entry.text));
    check(storageErrors.length === 0, `存储异常：${JSON.stringify(storageErrors)}`);
    result.phase = 'complete';
  } catch (error) {
    failure = error; result.error = String(error); throw error;
  } finally {
    const failures = [];
    if (page && !page.isClosed()) {
      try { result.pageText = await page.locator('body').innerText({ timeout: 5000 }); } catch (error) { failures.push(error); }
      try { await page.screenshot({ path: required('BACKYARD_BROWSER_SCREENSHOT_PATH'), fullPage: true, timeout: 5000 }); }
      catch (error) { failures.push(error); }
    }
    try { await run.close(); } catch (error) { failures.push(error); }
    result.diagnosticErrors = failures.map(String);
    try { await writeFile(required('BACKYARD_BROWSER_RESULT_PATH'), JSON.stringify(result, null, 2) + '\n'); }
    catch (error) { failures.push(error); }
    if (failures.length) throw new AggregateError(failure ? [failure, ...failures] : failures, '配置缓存场景、诊断或清理失败');
  }
}

await runBrowser();
