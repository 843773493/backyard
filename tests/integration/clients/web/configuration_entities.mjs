import assert from 'node:assert/strict';
import { execFile } from 'node:child_process';
import { randomUUID } from 'node:crypto';
import { mkdtemp, readFile, writeFile } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import path from 'node:path';
import { promisify } from 'node:util';
import { parse } from 'jsonc-parser';
import { chromium } from 'playwright';
import { expect } from 'playwright/test';

import { chooseConfigurationScope, localModelOptions } from '../../../support/workbench/settings.mjs';

const fixture = JSON.parse(process.env.BACKYARD_ENTITIES_FIXTURE);
const artifacts = process.env.BACKYARD_BROWSER_ARTIFACTS;
assert(artifacts, '必须设置正式测试产物目录');
const result = { phase: 'initialization', pageErrors: [], consoleErrors: [], writes: [], saves: [], secretOperations: [], modelRequests: [], initialization: [], restoredSourceReads: [] };
let browser, page;
const secret = 'integration-secret-' + randomUUID();
const safe = value => typeof value === 'string' ? value.replaceAll(secret, '[test-secret-redacted]') : JSON.parse(JSON.stringify(value).replaceAll(secret, '[test-secret-redacted]'));
try {
  const profile = await mkdtemp(path.join(tmpdir(), 'configuration-entities-'));
  browser = await chromium.launchPersistentContext(profile, {
    executablePath: process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH, headless: true,
    viewport: { width: 1400, height: 950 }, ignoreDefaultArgs: ['--hide-scrollbars'],
    args: ['--remote-debugging-port=0'],
  });
  page = browser.pages()[0];
  page.setDefaultTimeout(15000);
  page.on('pageerror', error => result.pageErrors.push(error.message));
  page.on('console', message => { if (message.type() === 'error') result.consoleErrors.push(message.text()); });
  page.on('request', request => {
    if (request.method() === 'PUT' && request.url().includes('/config/sources/')) result.writes.push(safe(request.postDataJSON()));
    if (new URL(request.url()).pathname.startsWith('/api/gateway/secrets') && request.method() !== 'GET') {
      result.secretOperations.push({ method: request.method(), path: new URL(request.url()).pathname });
    }
    if (/\/messages(?:\?|$)|\/chat\/completions|\/responses(?:\?|$)/.test(new URL(request.url()).pathname)) result.modelRequests.push(request.url());
  });
  page.on('response', response => {
    const resource = new URL(response.url()).pathname;
    if (result.phase === 'settings-menu-after-source-restore' && resource.includes('/config/sources')) {
      result.restoredSourceReads.push({ path: resource, status: response.status() });
    }
  });

  const openDetails = async details => { if (!(await details.evaluate(element => element.open))) await details.locator(':scope > summary').click(); };
  const command = async (id, ...args) => {
    const value = await page.evaluate(({ id, args }) => globalThis.workbench.commands.executeCommand(id, ...args), { id, args });
    if (id === 'backyard.settings.modelsProviders') {
      const connection = page.locator('.configuration-entity-content .configuration-provider-connection');
      await expect(connection).toBeVisible();
      if (!(await connection.evaluate(element => element.open))) await connection.locator(':scope > summary').click();
    }
    return value;
  };
  const api = (url, owner, init = {}) => page.evaluate(async ({ url, owner, init }) => {
    const started = performance.now();
    const credential = (await (await fetch('/api/gateway/auth/local-credential')).json()).data;
    const response = await fetch(url, { ...init, headers: { 'Content-Type': 'application/json', 'X-Local-Token': credential.token, 'X-Backyard-Target-Gateway-Id': owner.gatewayId,
      'X-Backyard-Workspace-Id': owner.workspaceId } });
    const raw = await response.text(), envelope = JSON.parse(raw);
    if (!response.ok || envelope.request_id !== response.headers.get('X-Request-ID')) throw new Error(JSON.stringify(envelope));
    return { status: response.status, requestId: envelope.request_id, data: envelope.data,
      bytes: new TextEncoder().encode(raw).byteLength, elapsedMs: performance.now() - started };
  }, { url, owner, init });
  await page.goto(fixture.baseUrl, { waitUntil: 'domcontentloaded' });
  await expect(page.locator('#workbench .monaco-workbench')).toBeVisible({ timeout: 30000 });
  await page.waitForFunction(() => !!globalThis.workbench?.commands?.executeCommand);
  for (const url of ['/api/gateway/health', '/api/gateway/workspaces', '/api/v1/workspace']) result.initialization.push(await api(url, fixture));
  const location = { version: 2, gateway_id: fixture.gatewayId, workspace_id: fixture.workspaceId,
    source_key: 'workspace_root_mutable_override', name: '定义管理工作区' };
  const sourceUrl = '/api/v1/config/sources/' + location.source_key;
  const original = (await api(sourceUrl, fixture)).data;
  const replayProviderId = 'mcp-plugin-replay';
  const quick = page.locator('.quick-input-widget');
  const dropdown = page.locator('.backyard-search-dropdown:visible');
  const modal = page.locator('.monaco-dialog-box[role="dialog"]');
  const form = kind => page.locator(`.configuration-entities[data-definition-kind="${kind}"]`);
  const input = async value => {
    await expect(quick).toBeVisible();
    const control = quick.locator('input').first();
    await expect(control).toBeFocused(); await control.fill(value); await control.press('Enter');
  };
  const more = async (kind, label) => {
    await command('notifications.hideToasts');
    await form(kind).getByRole('button', { name: '更多操作...', exact: true }).click();
    await page.locator('.monaco-menu-container:visible').getByText(label, { exact: true }).click({ delay: 150 });
  };
  const checkContrast = async (name, selector) => {
    if (process.env.BACKYARD_ENTITIES_CONTRAST !== '1') return;
    const [port] = (await readFile(path.join(profile, 'DevToolsActivePort'), 'utf8')).split('\n');
    await page.waitForFunction(() => performance.getEntriesByName('code/didHandleExtensionPoint/themes', 'mark').length > 0);
    for (const [theme, cssClass] of [['Dark Modern', 'vs-dark'], ['Light Modern', 'vs']]) {
      const selecting = command('workbench.action.selectTheme');
      await quick.locator('input').fill(theme);
      await quick.locator('.monaco-list-row').filter({ hasText: theme }).first().click();
      await selecting;
      await expect(page.locator('.monaco-workbench').first()).toHaveClass(new RegExp(`(?:^| )${cssClass}(?: |$)`));
      if (name === 'agent-derived-tasks') {
        await idle.scrollIntoViewIfNeeded();
        await page.screenshot({ path: path.join(artifacts, `agent-derived-tasks-${cssClass}.png`) });
      }
      const { stdout, stderr } = await promisify(execFile)('bun', ['run', 'check:theme-contrast', '--', page.url(),
        '--cdp', `http://127.0.0.1:${port}`, '--selector', `.backyard-react-surface >> ${selector}`], { timeout: 25_000 });
      await writeFile(path.join(artifacts, `contrast-${name}-${cssClass}.log`), stdout + stderr);
      expect(stdout + stderr).not.toContain('[低对比度]');
    }
  };
  const save = async kind => {
    await command('notifications.hideToasts');
    const response = page.waitForResponse(response => response.request().method() === 'PUT' && new URL(response.url()).pathname === sourceUrl);
    await form(kind).getByRole('button', { name: '保存来源', exact: true }).click();
    const saved = await response;
    assert.equal(saved.status(), 200, await saved.text());
    const receipt = await saved.json(); assert(receipt.data.edit.source_saved); assert.equal(receipt.request_id, saved.headers()['x-request-id']);
    result.saves.push({ kind, edit: receipt.data.edit, status: receipt.data.status, requestId: receipt.request_id });
    await expect(page.locator('.tabs-container .tab.active')).not.toHaveClass(/\bdirty\b/);
  };
  const removeDefinition = async (kind, name, id, action) => {
    await form(kind).getByRole('button', { name: `配置操作 · ${name}`, exact: true }).click();
    await page.getByRole('menuitem', { name: action, exact: true }).click({ delay: 150 });
    await expect(modal).toContainText(id);
    await modal.getByRole('button', { name: action, exact: true }).click();
    await save(kind);
  };
  result.phase = 'settings-menu-after-source-restore';
  const openProvidersFromMenu = async () => {
    await page.getByRole('button', { name: '管理', exact: true }).click();
    await page.locator('.monaco-menu-container:visible').getByText('设置', { exact: true }).click();
    await page.locator('.settings-toc-container').getByText('模型与 Provider', { exact: true }).click();
    await expect(form('providers')).toBeVisible();
  };
  await command('backyard.settings.openSource', { location: { ...location, source_key: 'workspace_mutable_override' } });
  await expect(page.locator('.tabs-container .tab.active:visible').last()).toContainText('workspace_mutable_override.jsonc');
  const restoredSourceText = page.locator('.editor-instance:visible .monaco-editor .view-lines').last();
  await expect(restoredSourceText).toBeVisible();
  await restoredSourceText.click();
  await page.keyboard.press('Control+End');
  await page.keyboard.type('\n// source-restore-menu-regression\n');
  await expect(page.locator('.tabs-container .tab.active:visible').last()).toHaveClass(/\bdirty\b/);
  // 原工作副本在编辑后防抖 1 秒生成热退出备份；本场景验证已落盘备份的恢复。
  await page.waitForTimeout(1500);
  await page.evaluate(() => globalThis.backyardWorkbenchLifecycle.prepareToClose());
  page.once('dialog', dialog => dialog.accept());
  await page.reload({ waitUntil: 'domcontentloaded' });
  await expect(page.locator('.tabs-container .tab.active:visible').last()).toHaveClass(/\bdirty\b/, { timeout: 30000 });
  await restoredSourceText.click();
  await page.keyboard.press('Control+End');
  await expect(restoredSourceText).toContainText('source-restore-menu-regression', { timeout: 30000 });
  await openProvidersFromMenu();
  await expect(page.locator('.notification-list-item-message').filter({ hasText: '配置来源尚未读取' })).toHaveCount(0);
  assert(result.restoredSourceReads.length > 0);
  assert(result.restoredSourceReads.every(response => response.status === 200 && !response.path.endsWith('/workspace_schema')),
    JSON.stringify(result.restoredSourceReads));
  assert(!result.consoleErrors.some(message => message.includes('/config/sources/workspace_schema') || message.includes('配置来源尚未读取')));
  const restoredSourceTab = page.locator('.tabs-container .tab[data-resource-name="workspace_mutable_override.jsonc"]');
  await expect(restoredSourceTab).toHaveClass(/\bdirty\b/);
  await page.screenshot({ path: path.join(artifacts, 'restored-source-settings-menu.png') });
  // 回到原 JSONC 后执行还原，避免把原生文件命令发送到设置浮层。
  await command('workbench.action.closeModalEditor');
  await expect(restoredSourceTab).toHaveAttribute('aria-selected', 'true');
  await command('workbench.action.files.revert');
  await expect(restoredSourceTab).not.toHaveClass(/\bdirty\b/);
  assert.equal(result.writes.length, 0, '恢复和切换设置不能保存草稿');
  result.settingsMenuAfterSourceRestore = true;

  result.phase = 'settings-hierarchy';
  await openProvidersFromMenu();
  const settings = page.locator('.settings-editor.backyard-settings:visible');
  const toc = settings.locator('.settings-toc-container');
  const selectedCategory = toc.locator('.monaco-list-row.selected .settings-toc-entry');
  const row = label => toc.locator('.monaco-list-row').filter({ has: page.getByText(label, { exact: true }) });
  const target = settings.locator('.settings-category-context .management-target-control button');
  const scope = settings.getByRole('button', { name: '配置范围', exact: true });
  const scopeText = () => scope.textContent();
  const chooseScope = label => chooseConfigurationScope(page, scope, label);
  const selectedContext = async () => [await target.textContent(), await scopeText()];
  const contextBefore = await selectedContext();
  const previousScope = await scopeText();
  const agentRow = row('Agent 管理');
  await agentRow.locator('.monaco-tl-twistie').click();
  await expect(selectedCategory).toHaveText('模型与 Provider');
  await expect(form('providers')).toBeVisible();
  await agentRow.locator('.monaco-tl-twistie').click();
  await expect(selectedCategory).toHaveText('模型与 Provider');

  await toc.getByText('Agent 管理', { exact: true }).click();
  await expect(selectedCategory).toHaveText('Agent 列表');
  await expect(form('agents').locator('.configuration-agent-defaults')).toBeVisible();
  await expect(toc.getByText('默认 Agent', { exact: true })).toHaveCount(0);
  await toc.getByText('Agent 列表', { exact: true }).click();
  await expect(form('agents').locator('.configuration-agent-defaults')).toBeVisible();
  await expect(selectedCategory).toHaveText('Agent 列表');
  assert.deepEqual(await selectedContext(), contextBefore);

  await toc.getByText('界面与编辑器', { exact: true }).click();
  await expect(selectedCategory).toHaveText('外观');
  const appearance = settings.locator('.appearance-settings:visible');
  await expect(appearance.getByRole('heading', { name: '主题', exact: true })).toBeVisible();
  await expect(appearance.getByRole('heading', { name: '背景', exact: true })).toBeVisible();
  await expect(settings.locator('.settings-target-container')).toBeHidden();
  await expect(settings.locator('.settings-management-actions:visible').getByRole('button')).toHaveCount(0);
  assert.deepEqual(await selectedContext(), contextBefore);
  await page.screenshot({ path: path.join(artifacts, 'appearance-integrated.png') });
  const editorRow = toc.getByText('编辑器与文件', { exact: true });
  await editorRow.click();
  await expect(selectedCategory).toHaveText('编辑器与文件');
  await expect(settings.locator('[data-key="editor.fontSize"]')).toBeVisible();
  await expect(settings.locator('.settings-target-container')).toBeHidden();
  await expect(appearance).toBeHidden();
  await toc.getByText('全部编辑器设置', { exact: true }).click();
  await expect(selectedCategory).toHaveText('全部编辑器设置');
  await expect(settings.locator('[data-key="editor.fontSize"]').first()).toBeVisible();
  await toc.getByText('外观', { exact: true }).click();
  const advanced = appearance.locator('details.appearance-advanced');
  await expect(advanced).not.toHaveAttribute('open', '');
  await command('backyard.appearance.open', true);
  await expect(advanced).toHaveAttribute('open', '');
  await expect(advanced.getByRole('button', { name: '在 JSONC 中编辑外观' })).toBeVisible();
  await expect(settings.locator('.search-container .view-lines')).not.toContainText('@id:backyard.appearance');
  await page.setViewportSize({ width: 560, height: 840 });
  await expect(settings.locator('.settings-compact-navigation select')).toBeVisible();
  assert.equal(await appearance.evaluate(element => element.scrollWidth <= element.clientWidth), true);
  await page.screenshot({ path: path.join(artifacts, 'appearance-integrated-narrow.png') });
  await page.setViewportSize({ width: 1400, height: 950 });
  await command('settings.action.search');
  await page.keyboard.insertText('editor.fontSize');
  await expect(appearance).toBeHidden();
  await expect(settings.locator('[data-key="editor.fontSize"]').first()).toBeVisible();
  await toc.getByText('外观', { exact: true }).click();
  await expect(appearance).toBeVisible();
  await expect(settings.locator('.search-container .view-lines')).toContainText('editor.fontSize');
  await command('settings.action.search');
  await page.keyboard.press('Control+a');
  await page.keyboard.press('Backspace');
  await toc.getByText('模型与 Provider', { exact: true }).click();
  await expect(form('providers')).toBeVisible();
  assert.deepEqual(await selectedContext(), contextBefore);

  const directoryState = () => toc.locator('.monaco-list-row').evaluateAll(items => items.map(item =>
    [item.textContent, item.getAttribute('aria-expanded'), item.getAttribute('aria-selected')]));
  const beforeScopeChange = await directoryState();
  await chooseScope('Gateway 设置');
  await expect(settings.getByText('此分类不适用于当前范围。请选择要编辑的配置。')).toBeVisible();
  await expect(selectedCategory).toHaveText('模型与 Provider');
  assert.deepEqual(await directoryState(), beforeScopeChange);
  await chooseScope(previousScope);
  await expect(form('providers')).toBeVisible();
  await expect(selectedCategory).toHaveText('模型与 Provider');

  await command('settings.action.search');
  await page.keyboard.insertText('@id:backyard.appearance');
  const searchInput = settings.locator('.search-container .view-lines');
  await expect(searchInput).toContainText('@id:backyard.appearance');
  await expect(form('providers')).toBeHidden();
  await toc.getByText('模型与 Provider', { exact: true }).click();
  await expect(form('providers')).toBeVisible();
  await expect(searchInput).toContainText('@id:backyard.appearance');
  await expect(form('providers').locator('.settings-group-title-label')).toHaveText('模型与 Provider');
  assert.deepEqual(await selectedContext(), contextBefore);
  await page.screenshot({ path: path.join(artifacts, 'settings-hierarchy.png') });
  await page.setViewportSize({ width: 560, height: 840 });
  await expect(settings.locator('.settings-compact-navigation select')).toBeVisible();
  await expect(scope).toBeVisible();
  await expect(toc).toBeHidden();
  await page.screenshot({ path: path.join(artifacts, 'settings-hierarchy-narrow.png') });
  await page.setViewportSize({ width: 1400, height: 950 });
  await expect(selectedCategory).toHaveText('模型与 Provider');
  await command('workbench.action.closeModalEditor');
  result.settingsHierarchy = true;
  result.appearanceIntegrated = true;

  result.phase = 'provider-create';
  const started = performance.now();
  await command('backyard.settings.modelsProviders', location);
  await expect(form('providers')).toBeVisible();
  result.firstAvailableMs = performance.now() - started;
  assert(result.firstAvailableMs <= 3000, `定义管理首次可用 ${result.firstAvailableMs}ms`);
  await form('providers').getByRole('button', { name: '添加模型服务', exact: true }).click();
  await expect(quick).not.toBeVisible();
  const providerId = await form('providers').locator('article[data-definition-id]').getAttribute('data-definition-id');
  assert(providerId);
  const adapter = form('providers').getByRole('combobox', { name: '输入或选择服务适配器，如 openai', exact: true });
  await form('providers').getByRole('button', { name: '输入或选择服务适配器，如 openai', exact: true }).click();
  const adapters = page.getByRole('listbox', { name: '输入或选择服务适配器，如 openai', exact: true });
  const anthropic = adapters.getByRole('option', { name: /^anthropic\s/ });
  await expect(anthropic).toBeVisible();
  const popup = page.locator('.configuration-catalog-popup');
  const optionLayout = () => anthropic.evaluate(option => {
    const label = option.firstElementChild;
    const [name, detail] = label.children;
    const bottom = label.getBoundingClientRect().bottom;
    return { nameFits: name.getBoundingClientRect().bottom <= bottom && name.scrollWidth === name.clientWidth,
      detailFits: detail.getBoundingClientRect().bottom <= bottom, detailClipped: detail.getBoundingClientRect().top >= bottom };
  });
  await expect.poll(optionLayout).toMatchObject({ nameFits: true, detailFits: true });
  await popup.screenshot({ path: path.join(artifacts, 'provider-adapters.png') });
  await popup.evaluate(element => { element.style.maxWidth = '105px'; });
  await expect.poll(optionLayout).toMatchObject({ nameFits: true, detailClipped: true });
  await popup.screenshot({ path: path.join(artifacts, 'provider-adapters-narrow.png') });
  await popup.evaluate(element => { element.style.removeProperty('max-width'); });
  const track = await adapters.evaluate(list => {
    const rect = list.getBoundingClientRect();
    return { x: rect.left + (list.clientWidth + rect.width) / 2, y: rect.top, height: rect.height,
      scrollbarWidth: rect.width - list.clientWidth, scrollable: list.scrollHeight > list.clientHeight };
  });
  assert(track.scrollable && track.scrollbarWidth > 0, JSON.stringify(track));
  await page.mouse.move(track.x, track.y + 8);
  await page.mouse.down();
  await page.mouse.move(track.x, track.y + track.height / 2, { steps: 8 });
  await expect(adapters).toBeVisible();
  await expect.poll(() => adapters.evaluate(list => list.scrollTop)).toBeGreaterThan(track.height);
  await page.mouse.up();
  await expect(adapter).toBeFocused();
  await adapter.fill('openai');
  await adapter.press('Enter');
  await form('providers').getByRole('combobox', { name: '协议', exact: true }).first().selectOption('chat_completions');
  const capabilitySection = within => within.locator('.configuration-option-section')
    .filter({ has: page.getByText('能力与输入容量', { exact: true }) });
  const serviceOptions = form('providers').locator('.configuration-provider-connection');
  await openDetails(capabilitySection(serviceOptions));
  await serviceOptions.getByRole('combobox', { name: '音频输入', exact: true }).selectOption('false');
  await form('providers').getByRole('textbox', { name: '显示名', exact: true }).fill('entities-provider');
  await openDetails(form('providers').locator('.configuration-probe-more'));
  await form('providers').getByRole('checkbox', { name: '连接编辑结束后自动获取一次模型', exact: true }).uncheck();
  await form('providers').getByRole('textbox', { name: /^API 地址/ }).first().fill('https://entities.example/v1');
  await form('providers').getByRole('button', { name: '设置 API 密钥', exact: true }).first().click();
  await quick.locator('.monaco-list-row').filter({ hasText: '使用环境变量' }).click();
  await input('${ENTITIES_MISSING_KEY}');
  await expect(form('providers').locator(`[data-definition-id="${providerId}"]`)).toBeVisible();
  assert.equal(result.writes.length, 0, '编辑表单不能自动保存');
  await save('providers');
  const connectionSaved = parse((await api(sourceUrl, fixture)).data.jsonc).settings.workspace.llm.providers[providerId];
  assert.deepEqual(connectionSaved.models, {}, '连接应可在没有模型时保存');
  result.phase = 'provider-reload';
  await page.reload({ waitUntil: 'domcontentloaded' });
  await expect(page.getByTestId(`workspace-node-${JSON.stringify([fixture.gatewayId, fixture.workspaceId])}`)).toBeVisible({ timeout: 30000 });
  await page.waitForFunction(() => !!globalThis.workbench?.commands?.executeCommand);
  await command('backyard.settings.modelsProviders', location, providerId);
  await expect(form('providers').getByRole('textbox', { name: /^API 地址/ }).first()).toHaveValue('https://entities.example/v1');
  await expect(form('providers').getByText('尚未添加模型。', { exact: false })).toBeVisible();
  await form('providers').getByRole('button', { name: '添加模型…', exact: true }).click();
  await form('providers').getByRole('combobox', { name: '输入模型名称，或从目录选择', exact: true }).fill('entities-model');
  await form('providers').getByRole('button', { name: '添加模型', exact: true }).click();
  await form('providers').getByRole('button', { name: '添加模型…', exact: true }).click();
  await form('providers').getByRole('combobox', { name: '输入模型名称，或从目录选择', exact: true }).fill('entities-backup');
  await form('providers').getByRole('button', { name: '添加模型', exact: true }).click();
  result.phase = 'model-capability-defaults';
  await form('providers').getByRole('button', { name: '添加模型…', exact: true }).click();
  const modelCatalog = form('providers').getByRole('combobox', { name: '输入模型名称，或从目录选择', exact: true });
  await modelCatalog.fill('gpt-6-lun');
  await expect(page.getByRole('option', { name: /^gpt-6-luna\s/ }).first()).toBeVisible();
  await modelCatalog.press('ArrowDown');
  await expect(page.getByRole('option', { name: /^gpt-6-luna\s/ }).first()).toHaveAttribute('aria-selected', 'true');
  await modelCatalog.press('Tab');
  await expect(modelCatalog).toBeFocused();
  await expect(modelCatalog).toHaveValue('gpt-6-luna');
  await form('providers').getByRole('button', { name: '添加模型', exact: true }).click();
  const luna = form('providers').locator('[data-model-id="gpt-6-luna"]');
  await openDetails(luna.locator('.configuration-model-overrides'));
  const modelAddress = luna.getByRole('textbox', { name: 'API 地址', exact: true });
  await expect(modelAddress).toHaveAttribute('placeholder', 'https://entities.example/v1');
  await expect(modelAddress).toHaveValue('');
  await expect(luna.getByText('按 Tab 补全', { exact: true }).first()).toBeVisible();
  const writesBeforeAccept = result.writes.length;
  await modelAddress.press('Shift+Tab');
  await expect(modelAddress).not.toBeFocused();
  await expect(modelAddress).toHaveValue('');
  await modelAddress.focus();
  await page.screenshot({ path: path.join(artifacts, 'model-address-tab-completion.png') });
  await modelAddress.press('Tab');
  await expect(modelAddress).toBeFocused();
  await expect(modelAddress).toHaveValue('https://entities.example/v1');
  await modelAddress.press('Tab');
  await expect(modelAddress).not.toBeFocused();
  await expect(luna.locator(':focus')).toBeVisible();
  await modelAddress.fill('https://entities.example/v2');
  assert.equal(result.writes.length, writesBeforeAccept, '补全与编辑地址只改草稿');
  await openDetails(capabilitySection(luna));
  const capacity = luna.getByRole('textbox', { name: '最大输入容量（tokens）', exact: true });
  await expect(capacity).toHaveAttribute('placeholder', '922,000');
  await expect(capacity).toHaveValue('');
  await expect(luna.getByRole('textbox', { name: '总上下文窗口（输入＋输出，tokens）', exact: true })).not.toHaveAttribute('placeholder');
  const vision = luna.getByRole('combobox', { name: '图片理解', exact: true });
  await expect(vision.locator('option:checked')).toHaveText('默认 · 支持（LiteLLM）');
  await expect(vision).toHaveCSS('max-width', '100%');
  await expect(luna.getByRole('combobox', { name: '音频输入', exact: true }).locator('option:checked')).toHaveText('默认 · 不支持（服务默认）');
  const reasoningStatus = luna.locator('[data-search-key="api_mode.model_info.supports_reasoning"] output');
  await expect(reasoningStatus).toHaveText('不支持');
  await expect(luna.getByRole('combobox', { name: '思考能力', exact: true })).toHaveCount(0);
  const reasoningSection = luna.locator('.configuration-option-section')
    .filter({ has: page.getByText('推理格式', { exact: true }) });
  await openDetails(reasoningSection);
  await reasoningSection.getByRole('textbox', { name: '推理格式', exact: true }).fill('{"reasoning_content": true}');
  await reasoningSection.getByRole('button', { name: '应用', exact: true }).click();
  await expect(reasoningStatus).toHaveText('支持');
  await page.screenshot({ path: path.join(artifacts, 'model-capability-defaults.png') });
  await capacity.press('Tab');
  await expect(capacity).toBeFocused();
  await expect(capacity).toHaveValue('922,000');
  assert.equal(result.writes.length, writesBeforeAccept, '采用建议只改草稿');
  result.phase = 'model-capacity-feedback-layout';
  const status = capabilitySection(luna).locator('.feedback-row-status');
  const loading = capabilitySection(luna).locator('.codicon-loading');
  const failure = status.getByRole('button');
  const matchesPreflight = url => url.pathname === sourceUrl + '/preflight'
    && url.searchParams.get('provider_id') === providerId && url.searchParams.get('model_id') === 'gpt-6-luna';
  await expect(loading).toHaveCount(0);
  result.capacityFeedbackLayout = [];
  for (const [width, reject] of [[1400, false], [560, true]]) {
    await page.setViewportSize({ width, height: 840 });
    const release = Promise.withResolvers();
    const preflight = async route => {
      await release.promise;
      if (reject) await route.fulfill({ status: 422, json: { detail: '容量预检失败测试' } });
      else await route.continue();
    };
    await page.route(matchesPreflight, preflight);
    try {
      await Promise.all([
        page.waitForRequest(request => matchesPreflight(new URL(request.url()))),
        capacity.fill(reject ? '920000' : '921000'),
      ]);
      await expect(loading).toBeVisible();
      // 延迟所选模型的预检，逐帧检查完整一圈图标动画期间的真实滚动尺寸。
      const metrics = await loading.evaluate(icon => new Promise(resolve => {
        const panel = icon.closest('.configuration-entity-content');
        const started = performance.now();
        let maxOverflow = 0, frames = 0;
        const sample = now => {
          frames++;
          maxOverflow = Math.max(maxOverflow, panel.scrollWidth - panel.clientWidth);
          if (now - started < 1050) requestAnimationFrame(sample);
          else resolve({ frames, maxOverflow, panelWidth: panel.clientWidth,
            verticalOverflow: panel.scrollHeight - panel.clientHeight });
        };
        requestAnimationFrame(sample);
      }));
      result.capacityFeedbackLayout.push({ width, preflight: reject ? 'injected-422' : 'delayed-real', ...metrics });
      assert(metrics.frames > 1 && metrics.verticalOverflow > 0, JSON.stringify(metrics));
      assert.equal(metrics.maxOverflow, 0, '预检状态不能让设置滚动区横向溢出');
      await page.screenshot({ path: path.join(artifacts, `model-capacity-loading-${width}.png`) });
      release.resolve();
      await expect(loading).toHaveCount(0);
      if (reject) {
        await failure.click();
        const detail = page.getByRole('dialog').filter({ hasText: '容量预检失败测试' });
        await expect(detail).toBeVisible();
        await detail.getByRole('button', { name: '关闭', exact: true }).click();
      }
    } finally {
      release.resolve();
      await page.unroute(matchesPreflight, preflight);
    }
  }
  await page.setViewportSize({ width: 1400, height: 950 });
  await capacity.fill('922000');
  await expect(failure).toHaveCount(0);
  await expect(loading).toHaveCount(0);
  await checkContrast('provider-capability-feedback', '[data-model-id="gpt-6-luna"] .feedback-row');
  await form('providers').getByRole('navigation', { name: '模型列表', exact: true }).getByText('entities-model', { exact: true }).click();
  result.emptyProviderSavedAndRestored = true;
  result.phase = 'same-jsonc-model';
  await more('providers', '打开来源 JSONC');
  await expect(page.locator('.tabs-container .tab.active')).toContainText(location.source_key + '.jsonc');
  const sourceEditor = page.locator('.editor-instance:visible .monaco-editor').last();
  await expect(sourceEditor).toBeVisible();
  await page.keyboard.press('Control+f');
  await sourceEditor.locator('.find-widget.visible .find-part textarea').fill(providerId);
  await expect(sourceEditor.locator('.view-lines')).toContainText(providerId);
  await page.keyboard.press('Escape');
  await command('backyard.settings.modelsProviders', location, providerId);
  await expect(form('providers').locator(`[data-definition-id="${providerId}"]`)).toBeVisible();
  await form('providers').locator('[data-model-id="entities-model"]').getByRole('textbox', { name: /^模型名称/ }).fill('entities-model-edited');
  await save('providers');
  const providerSaved = (await api(sourceUrl, fixture)).data;
  const savedProvider = parse(providerSaved.jsonc).settings.workspace.llm.providers[providerId];
  assert.equal(savedProvider.models['entities-model'].model, 'entities-model-edited');
  assert.equal(savedProvider.models['entities-backup'].model, 'entities-backup');
  assert.deepEqual(localModelOptions(parse(providerSaved.jsonc), providerId, 'gpt-6-luna'),
    { endpoint: 'https://entities.example/v2', api_mode: { model_info: { max_input_tokens: 922000 }, supports_reasoning: { reasoning_content: true } } });
  assert.equal(localModelOptions(parse(providerSaved.jsonc), providerId).endpoint, 'https://entities.example/v1');
  result.multipleModelsShareConnection = true;
  await page.screenshot({ path: path.join(artifacts, 'provider-simple-form.png') });
  assert.equal(localModelOptions(parse(result.writes.at(-1).jsonc), providerId).api_key, '${ENTITIES_MISSING_KEY}');
  assert.equal(localModelOptions(parse(providerSaved.jsonc), providerId).api_key, '${ENTITIES_MISSING_KEY}', '公开来源保留引用，不能展开凭据');
  const providers = form('providers');
  const providerSearch = providers.getByRole('searchbox', { name: '搜索已配置的服务' });
  await providerSearch.fill(replayProviderId);
  const filteredProviders = providers.locator('.configuration-definition-selector nav').getByRole('button');
  await expect(filteredProviders).toHaveCount(1);
  await filteredProviders.click();
  await expect(providers.locator('article[data-definition-id]')).toHaveAttribute('data-definition-id', replayProviderId);
  await providerSearch.clear();
  result.phase = 'model-plan-create-replace-fallback-and-delete';
  await command('backyard.settings.modelPlans', location);
  const plansForm = form('modelPlans');
  const planName = '仅输入显示名的方案';
  await plansForm.getByRole('button', { name: '新建方案', exact: true }).click();
  await input(planName);
  await expect(quick).toBeHidden();
  await expect(plansForm.getByRole('heading', { name: planName, exact: true })).toBeVisible();
  const primary = plansForm.getByRole('button', { name: '主模型', exact: true });
  await expect(primary).toHaveText('选择主模型');
  await plansForm.screenshot({ path: path.join(artifacts, 'model-plan-name-only.png') });
  const pickModel = async (label, search, modelName) => {
    await plansForm.getByRole('button', { name: label, exact: true }).click();
    const picker = plansForm.getByRole('dialog', { name: label, exact: true });
    await picker.getByRole('searchbox', { name: '搜索模型或服务' }).fill(search);
    await picker.getByRole('button').filter({ hasText: modelName }).click();
  };
  await pickModel('主模型', 'mcp-plugin-model', 'mcp-plugin-model');
  await pickModel('添加备用模型', 'entities-provider entities-model-edited', 'entities-model-edited');
  await pickModel('添加备用模型', 'entities-provider entities-backup', 'entities-backup');
  await pickModel(/^entities-backup(?: · |$)/, 'entities-provider gpt-6-luna', 'gpt-6-luna');
  await expect(plansForm.locator('ol li').getByRole('button', { name: /^entities-model-edited(?: · |$)/ })).toBeVisible();
  await expect(plansForm.locator('ol li').getByRole('button', { name: /^gpt-6-luna(?: · |$)/ })).toBeVisible();
  const memberSummary = plansForm.locator('summary').filter({ hasText: '模型请求覆盖' }).first();
  const memberDetails = memberSummary.locator('..');
  await memberSummary.press('Space');
  await expect(memberDetails).toHaveAttribute('open', '');
  await memberSummary.screenshot({ path: path.join(artifacts, 'model-plan-request-overrides.png') });
  await checkContrast('plan-member-feedback', '.configuration-member-summary .feedback-row');
  await memberSummary.press('Space');
  await expect(memberDetails).not.toHaveAttribute('open');
  await save('modelPlans');
  const savedPlans = (await api(sourceUrl, fixture)).data.source_effective.llm.model_plans;
  const createdPlan = Object.entries(savedPlans).find(([, plan]) => plan.name === planName);
  assert(createdPlan);
  assert.deepEqual(createdPlan[1].primary, { provider_id: replayProviderId, model_id: 'default' });
  assert.deepEqual(createdPlan[1].fallbacks, [
    { provider_id: providerId, model_id: 'entities-model' },
    { provider_id: providerId, model_id: 'gpt-6-luna' },
  ]);
  const deletePlan = plansForm.getByRole('button', { name: '删除方案…', exact: true });
  await deletePlan.click();
  await expect(modal).toContainText(planName);
  await modal.getByRole('button', { name: '取消', exact: true }).click();
  await expect(deletePlan).toBeVisible();
  await deletePlan.click();
  await modal.getByRole('button', { name: '删除方案…', exact: true }).click();
  await expect(plansForm.getByText(planName, { exact: true })).toHaveCount(0);
  await save('modelPlans');
  const remainingPlans = (await api(sourceUrl, fixture)).data.source_effective.llm.model_plans;
  assert.equal(remainingPlans[createdPlan[0]], undefined);
  result.modelPlanCreatedAndDeleted = true;

  await command('backyard.settings.modelsProviders', location, providerId);
  result.phase = 'secret-cancel';
  const setSecret = () => form('providers').getByRole('button', { name: '设置 API 密钥', exact: true }).first().click();
  let writeCount = result.writes.length;
  await setSecret();
  await quick.locator('.monaco-list-row').filter({ hasText: '新建凭据' }).click();
  await input('取消的密钥');
  await expect(quick.locator('input[type="password"]')).toBeFocused();
  await quick.locator('input[type="password"]').fill(secret);
  await quick.locator('input[type="password"]').press('Escape');
  await expect(quick).not.toBeVisible();
  assert.equal(result.writes.length, writeCount);
  await setSecret();
  await quick.locator('.monaco-list-row').filter({ hasText: '新建凭据' }).click();
  await input('可复用的测试密钥');
  const createReceipt = page.waitForResponse(response => response.request().method() === 'POST' && new URL(response.url()).pathname === '/api/gateway/secrets');
  await input(secret);
  const createdResponse = await createReceipt;
  const createdKey = await createdResponse.json();
  assert.equal(createdKey.request_id, createdResponse.headers()['x-request-id']);
  const secretId = createdKey.data.item.id, secretRef = 'secret:' + secretId;
  assert(!JSON.stringify(createdKey).includes(secret));
  const chooseSavedKey = async () => {
    await expect(quick).toBeVisible();
    await quick.getByText(createdKey.data.item.name, { exact: true }).click();
  };
  assert.equal(result.writes.length, writeCount, '新建密钥只编辑引用，不保存来源');

  result.phase = 'secret-external-conflict';
  const externalSource = (await api(sourceUrl, fixture)).data;
  const external = { gateway_id: fixture.gatewayId, workspace_id: fixture.workspaceId, source_key: location.source_key,
    jsonc: externalSource.jsonc + '\n// 另一个配置编辑者的真实提交\n', base_file_digest: externalSource.file_digest,
    base_layer_revision: externalSource.layer_revision, base_layer_digest: externalSource.layer_digest,
    expected_active_revision: externalSource.active_revision, expected_active_digest: externalSource.active_digest, idempotency_key: randomUUID() };
  await api(sourceUrl + '/preflight', fixture, { method: 'POST', body: JSON.stringify(external) });
  await api(sourceUrl, fixture, { method: 'PUT', body: JSON.stringify(external) });
  writeCount = result.writes.length;
  await command('notifications.hideToasts');
  await Promise.all([
    page.waitForResponse(response => response.request().method() === 'POST'
      && new URL(response.url()).pathname === sourceUrl + '/preflight' && response.status() === 409),
    form('providers').getByRole('button', { name: '保存来源', exact: true }).click(),
  ]);
  await expect(page.locator('.notification-list-item-message').filter({ hasText: '草稿已保留' })).toBeVisible();
  assert.equal(result.writes.length, writeCount, '密码预检冲突不能发PUT');
  // 冲突保留原引用草稿；用户明确放弃该草稿、重读后才接受新基线。
  await more('providers', '打开来源 JSONC');
  await command('workbench.action.files.revert');
  await command('backyard.settings.modelsProviders', location, providerId);
  result.phase = 'secret-unknown-reload';
  let savedSecret, failedQueries = 0, dropQuery = true;
  const sourceRoute = async route => {
    const request = route.request(), url = new URL(request.url());
    if (url.pathname !== sourceUrl) return route.continue();
    if (request.method() === 'PUT') {
      const response = await route.fetch();
      assert.equal(response.status(), 200);
      const envelope = await response.json();
      savedSecret = envelope.data.edit;
      assert(savedSecret.source_saved);
      assert(!JSON.stringify(envelope).includes(secret), '真实保存回执不能包含密码');
      return route.abort('failed');
    }
    if (request.method() === 'GET' && url.searchParams.has('idempotency_key') && dropQuery) {
      failedQueries++;
      return route.abort('failed');
    }
    return route.continue();
  };
  await page.route('**/api/v1/config/sources/**', sourceRoute);
  await setSecret(); await chooseSavedKey();
  await form('providers').getByRole('button', { name: '保存来源', exact: true }).click();
  await expect.poll(() => failedQueries).toBeGreaterThan(0);
  await expect(form('providers').getByRole('button', { name: '查询原提交', exact: true })).toBeVisible();
  assert(savedSecret?.idempotency_key);
  assert.equal(result.writes.length, writeCount + 1);
  // 提交身份在PUT前已持久保存；重载时只让真实原键查询通过，不重放写入。
  dropQuery = false;
  await page.reload({ waitUntil: 'domcontentloaded' });
  await expect(page.getByTestId(`workspace-node-${JSON.stringify([fixture.gatewayId, fixture.workspaceId])}`)).toBeVisible({ timeout: 30000 });
  await page.waitForFunction(() => !!globalThis.workbench?.commands?.executeCommand);
  await command('backyard.settings.modelsProviders', location, providerId);
  const originalQuery = form('providers').getByRole('button', { name: '查询原提交', exact: true });
  await expect(originalQuery).toBeVisible();
  const [reconciled] = await Promise.all([
    page.waitForResponse(response => response.request().method() === 'GET'
      && new URL(response.url()).pathname === sourceUrl
      && new URL(response.url()).searchParams.get('idempotency_key') === savedSecret.idempotency_key),
    originalQuery.click(),
  ]);
  const envelope = await reconciled.json();
  assert.equal(reconciled.status(), 200);
  assert.equal(envelope.request_id, reconciled.headers()['x-request-id']);
  assert.equal(envelope.data.edit.idempotency_key, savedSecret.idempotency_key);
  assert.equal(envelope.data.edit.source_saved, true);
  assert.equal(envelope.data.edit.file_digest, envelope.data.file_digest);
  await expect(originalQuery).toBeHidden();
  assert.equal(result.writes.length, writeCount + 1, '重开只查询，不重放密码PUT');
  assert(!(await page.locator('body').innerText()).includes(secret));
  await page.unroute('**/api/v1/config/sources/**', sourceRoute);
  // 打开同一来源正文，再撤销；密码不能被放入原文本模型或撤销历史。
  await more('providers', '打开来源 JSONC');
  await expect(page.locator('.tabs-container .tab.active:visible').last()).toContainText('workspace_root_mutable_override.jsonc');
  const sourceText = page.locator('.editor-instance:visible .monaco-editor .view-lines').last();
  await expect(sourceText).toContainText(providerId);
  assert(!(await sourceText.innerText()).includes(secret));
  await command('undo');
  assert(!(await sourceText.innerText()).includes(secret));
  await command('redo');
  // 查询只确认原提交；继续编辑前，由用户显式重读来源取得新的 CAS 基线。
  await command('workbench.action.files.revert');
  await command('backyard.settings.modelsProviders', location, providerId);
  await expect(form('providers').getByRole('button', { name: '设置 API 密钥', exact: true }).first()).toBeEnabled();
  // 原Workbench存储与热退出备份只允许非秘密查询身份，不存密码正文。
  await command('backyard.flushViewState');
  const leaked = await page.evaluate(async needle => {
    if (Object.values(localStorage).some(value => value.includes(needle))) return true;
    for (const { name } of await indexedDB.databases()) {
      if (!name) continue;
      const database = await new Promise((resolve, reject) => { const request = indexedDB.open(name); request.onsuccess = () => resolve(request.result); request.onerror = () => reject(request.error); });
      try {
        for (const storeName of database.objectStoreNames) {
          const transaction = database.transaction(storeName, 'readonly');
          const values = await new Promise((resolve, reject) => { const request = transaction.objectStore(storeName).getAll(); request.onsuccess = () => resolve(request.result); request.onerror = () => reject(request.error); });
          for (const value of values) {
            const text = value instanceof ArrayBuffer ? new TextDecoder().decode(value)
              : ArrayBuffer.isView(value) ? new TextDecoder().decode(value) : JSON.stringify(value);
            if (text?.includes(needle)) return true;
          }
        }
      } finally { database.close(); }
    }
    return false;
  }, secret);
  assert.equal(leaked, false, '本机工作台存储不能包含密码');
  const referenced = localModelOptions(parse((await api(sourceUrl, fixture)).data.jsonc), providerId);
  assert.equal(referenced.api_key, secretRef, '原来源只保存命名引用');
  assert(result.writes.every(write => !write.jsonc.includes(secret)), '密钥值不得进入来源 writer');
  result.secret = { cancelledBeforeInputSubmit: true, cancelledAfterPreflight: true, externalConflictRecovered: true,
    unknownRecoveredByOriginalKey: savedSecret.idempotency_key, puts: result.writes.length - writeCount, requestId: envelope.request_id };
  result.phase = 'named-secret-reuse-and-management';
  await form('providers').getByRole('button', { name: '添加模型服务', exact: true }).click();
  await expect(quick).not.toBeVisible();
  const sharedProviderId = await form('providers').locator('article[data-definition-id]').getAttribute('data-definition-id');
  assert(sharedProviderId);
  await form('providers').getByRole('combobox', { name: '输入或选择服务适配器，如 openai', exact: true }).fill('openai');
  await form('providers').getByRole('combobox', { name: '输入或选择服务适配器，如 openai', exact: true }).press('Enter');
  await form('providers').getByRole('combobox', { name: '协议', exact: true }).first().selectOption('chat_completions');
  await form('providers').getByRole('textbox', { name: '显示名', exact: true }).fill('entities-provider-shared');
  await openDetails(form('providers').locator('.configuration-probe-more'));
  await form('providers').getByRole('checkbox', { name: '连接编辑结束后自动获取一次模型', exact: true }).uncheck();
  await form('providers').getByRole('textbox', { name: /^API 地址/ }).first().fill('https://entities.example/v1');
  await form('providers').getByRole('button', { name: '添加模型…', exact: true }).click();
  await form('providers').getByRole('combobox', { name: '输入模型名称，或从目录选择', exact: true }).fill('shared-model');
  await form('providers').getByRole('button', { name: '添加模型', exact: true }).click();
  await setSecret(); await chooseSavedKey();
  const bind = quick.locator('.monaco-list-row').filter({ hasText: '绑定到此目标' });
  await expect(bind).toContainText('https://entities.example/v1');
  await bind.click();
  await save('providers');
  const sharedDefinitions = parse((await api(sourceUrl, fixture)).data.jsonc);
  assert.equal(localModelOptions(sharedDefinitions, sharedProviderId).api_key, secretRef);
  assert.equal(localModelOptions(sharedDefinitions, providerId).api_key, secretRef);
  await page.locator('.configuration-entities .monaco-toolbar').getByRole('button', { name: /更多/ }).click();
  await page.getByRole('menuitem', { name: '管理凭据', exact: true }).click();
  await quick.locator('.monaco-list-row').filter({ hasText: secretRef }).click();
  await quick.locator('.monaco-list-row').filter({ hasText: '重命名密钥' }).click();
  await input('已重命名的共享密钥');
  await expect(quick.locator('.monaco-list-row').filter({ hasText: '已重命名的共享密钥' })).toBeVisible();
  await quick.locator('.monaco-list-row').filter({ hasText: secretRef }).click();
  await quick.locator('.monaco-list-row').filter({ hasText: '更换凭据值' }).click();
  await input(secret + '-rotated');
  await expect(quick.locator('.monaco-list-row').filter({ hasText: secretRef })).toContainText('版本 4');
  await page.screenshot({ path: path.join(artifacts, 'named-secrets.png'), animations: 'disabled' });
  result.phase = 'named-secret-creation-response-lost';
  // 只丢弃真实写入后的回执；刷新后仅按原 ID 读取，不能重新创建。
  const beforeCreation = result.secretOperations.filter(item => item.method === 'POST').length;
  let lostCreation;
  const secretRoute = '**/api/gateway/secrets**';
  const dropCreation = async route => {
    if (route.request().method() !== 'POST') return route.continue();
    const response = await route.fetch();
    assert.equal(response.status(), 200);
    lostCreation = (await response.json()).data.item;
    assert.equal(lostCreation.id, route.request().postDataJSON().id);
    return route.abort('failed');
  };
  await page.route(secretRoute, dropCreation);
  await quick.locator('.monaco-list-row').filter({ hasText: '新建凭据 · 模型服务' }).click();
  await input('待恢复的临时密钥'); await input(secret + '-disposable');
  await expect(page.locator('.notification-list-item-message').filter({ hasText: '密钥创建结果未知' })).toBeVisible();
  assert(lostCreation?.id);
  await page.unroute(secretRoute, dropCreation);
  await page.reload({ waitUntil: 'domcontentloaded' });
  await expect(page.getByTestId(`workspace-node-${JSON.stringify([fixture.gatewayId, fixture.workspaceId])}`)).toBeVisible({ timeout: 30000 });
  await page.waitForFunction(() => !!globalThis.workbench?.commands?.executeCommand);
  await command('backyard.settings.modelsProviders', location, sharedProviderId);
  await more('providers', '管理凭据');
  await quick.locator('.monaco-list-row').filter({ hasText: '查询未确认的创建' }).filter({ hasText: lostCreation.id }).click();
  await expect(quick).toContainText('已确认密钥资源存在');
  const recoveredKey = quick.locator('.monaco-list-row').filter({ hasText: lostCreation.id });
  await expect(recoveredKey).toContainText('版本 1');
  await recoveredKey.click();
  await expect(quick.locator('.monaco-list-row').filter({ hasText: '查询未确认的创建' })).toHaveCount(0);
  assert.equal(result.secretOperations.filter(item => item.method === 'POST').length, beforeCreation + 1);

  result.phase = 'named-secret-update-response-lost';
  const secretPath = '/api/gateway/secrets/' + lostCreation.id;
  const beforeUpdate = result.secretOperations.filter(item => item.method === 'PUT' && item.path === secretPath).length;
  let dropUpdate = true;
  const loseUpdate = async route => {
    if (route.request().method() !== 'PUT' || new URL(route.request().url()).pathname !== secretPath || !dropUpdate) return route.continue();
    dropUpdate = false;
    const response = await route.fetch();
    assert.equal(response.status(), 200);
    const updated = (await response.json()).data.items.find(item => item.id === lostCreation.id);
    assert.equal(updated.revision, 2);
    // 另一窗口的真实 CAS 更新不能作为原操作成功的证明。
    await api(secretPath, fixture, { method: 'PUT', body: JSON.stringify({ expected_revision: 2, name: '并发修改的密钥' }) });
    return route.abort('failed');
  };
  await page.route(secretRoute, loseUpdate);
  await quick.locator('.monaco-list-row').filter({ hasText: lostCreation.id }).click();
  await quick.locator('.monaco-list-row').filter({ hasText: '重命名密钥' }).click();
  await input('原操作的重命名');
  const unknownUpdate = page.locator('.notification-list-item-message').filter({ hasText: '原密钥操作未确认成功' });
  await expect(unknownUpdate).toContainText('版本 3');
  assert.equal(result.secretOperations.filter(item => item.method === 'PUT' && item.path === secretPath).length, beforeUpdate + 2);
  await page.unroute(secretRoute, loseUpdate);

  result.phase = 'named-secret-delete-response-lost';
  const beforeDelete = result.secretOperations.filter(item => item.method === 'DELETE' && item.path === secretPath).length;
  const loseDelete = async route => {
    if (route.request().method() !== 'DELETE' || new URL(route.request().url()).pathname !== secretPath) return route.continue();
    const response = await route.fetch();
    assert.equal(response.status(), 200);
    return route.abort('failed');
  };
  await more('providers', '管理凭据');
  await page.route(secretRoute, loseDelete);
  await quick.locator('.monaco-list-row').filter({ hasText: lostCreation.id }).click();
  await quick.locator('.monaco-list-row').filter({ hasText: '删除密钥' }).click();
  await expect(modal).toContainText('并发修改的密钥');
  await modal.getByRole('button', { name: '删除密钥', exact: true }).click();
  await expect(page.locator('.notification-list-item-message').filter({ hasText: '原密钥操作未确认成功' })).toContainText('当前不存在');
  assert.equal(result.secretOperations.filter(item => item.method === 'DELETE' && item.path === secretPath).length, beforeDelete + 1);
  await page.unroute(secretRoute, loseDelete);
  const keys = (await api('/api/gateway/secrets', fixture)).data;
  assert(!keys.items.some(item => item.id === lostCreation.id));
  result.secretRecovery = { id: lostCreation.id, createdOnce: true, recoveredAfterReload: true,
    concurrentRevision: 3, updateRemainedUnknown: true, deleteRemainedUnknown: true,
    interception: '仅丢弃真实密钥写入回执；并发修改沿同一真实 CAS API' };
  result.namedSecret = keys.items.find(item => item.id === secretId);
  assert.equal(result.namedSecret.name, '已重命名的共享密钥');
  assert.equal(result.namedSecret.revision, 4);
  assert(keys.items.every(item => !Object.hasOwn(item, 'value') && !Object.hasOwn(item, 'ciphertext')));
  result.phase = 'agent-create';
  await page.locator('.settings-toc-container').getByText('Agent 管理', { exact: true }).click();
  await expect(form('agents')).toBeVisible();
  const agent = form('agents');
  await form('agents').getByRole('button', { name: '新增 Agent', exact: true }).click();
  await input('定义管理 Agent');
  await quick.getByText('默认方案', { exact: true }).click();
  await input('此提示词来自真实管理表单');
  const agentName = agent.getByRole('textbox', { name: '显示名', exact: true });
  await expect(agentName).toHaveValue('定义管理 Agent');
  const derived = agent.locator('details').filter({ has: page.getByText('派生任务', { exact: true }) });
  await openDetails(derived);
  await derived.getByRole('checkbox', { name: '在改名时生成建议', exact: true }).check();
  const idle = derived.locator('.configuration-option-section').filter({ has: page.getByRole('checkbox', { name: '静默后压缩上下文' }) });
  await idle.getByRole('checkbox', { name: '静默后压缩上下文' }).check();
  await expect(idle).toContainText('使用 Agent 默认');
  await expect(idle).toContainText('默认方案');
  const quietAfter = derived.getByRole('textbox', { name: '静默时长', exact: true });
  await expect(quietAfter).toHaveAttribute('placeholder', '00:01:00');
  await quietAfter.fill('00:24:00');
  await expect(quietAfter).toHaveAttribute('aria-invalid', 'true');
  await quietAfter.fill('');
  const recommendation = derived.getByRole('button', { name: '使用 00:01:00', exact: true });
  await recommendation.scrollIntoViewIfNeeded();
  const touchTarget = await recommendation.boundingBox();
  assert(touchTarget);
  const cdp = await browser.newCDPSession(page);
  try {
    await cdp.send('Input.dispatchTouchEvent', { type: 'touchStart', touchPoints: [{
      x: touchTarget.x + touchTarget.width / 2, y: touchTarget.y + touchTarget.height / 2,
    }] });
    await cdp.send('Input.dispatchTouchEvent', { type: 'touchEnd', touchPoints: [] });
    await expect(quietAfter).toHaveValue('00:01:00');
  } finally {
    await cdp.detach();
  }
  await quietAfter.fill('');
  await quietAfter.press('Tab');
  await expect(quietAfter).toHaveValue('00:01:00');
  await expect(quietAfter).toHaveAttribute('aria-invalid', 'false');
  await expect(derived.getByRole('button', { name: '压缩时机', exact: true })).toBeFocused();
  result.idleDuration = { acceptedBy: ['touch', 'Tab'], value: await quietAfter.inputValue() };
  await checkContrast('agent-derived-tasks', '.configuration-agents .configuration-definition-details[open]');
  const advancedAgent = agent.locator('details').filter({ has: page.getByText('高级设置与来源', { exact: true }) });
  await openDetails(advancedAgent);
  await expect(advancedAgent.getByRole('button', { name: '打开来源 JSONC' })).toBeVisible();
  const agentId = await advancedAgent.locator('code').innerText();
  assert.match(agentId, /^agent-[0-9a-f-]+$/);
  await agentName.fill('修改后的显示名');
  await save('agents');
  const created = (await api(sourceUrl, fixture)).data;
  assert.equal(parse(created.jsonc).settings.workspace.agents[agentId].name, '修改后的显示名');
  assert.equal(created.source_effective.agents[agentId].instructions.system_prompt, '此提示词来自真实管理表单');
  assert.equal(created.source_effective.agents[agentId].model_plan_id, 'default');
  assert.deepEqual(parse(created.jsonc).settings.workspace.agents[agentId].derived_tasks, {
    session_naming: { suggestion: { enabled: true } },
    context_compaction: { idle: { enabled: true, quiet_after: '00:01:00' } },
  });
  // 来源保存与运行应用分开断言，不能把待重启的候选冒充当前生效值。
  if (created.status.restart_required) {
    assert.equal(created.effective.agents[agentId], undefined);
    await expect(agent).toContainText('该 Agent 生效后即可管理工具');
    await expect(page.locator('.settings-context-label')).toContainText('需要重启');
  } else {
    assert.equal(created.effective.agents[agentId].model_plan_id, 'default');
  }
  result.phase = 'agent-reload-remove';
  await page.reload({ waitUntil: 'domcontentloaded' });
  await expect(page.getByTestId(`workspace-node-${JSON.stringify([fixture.gatewayId, fixture.workspaceId])}`)).toBeVisible({ timeout: 30000 });
  await command('backyard.settings.agents', location, agentId);
  await expect(agentName).toHaveValue('修改后的显示名');
  await removeDefinition('agents', '修改后的显示名', agentId, '移除 Agent…');
  const removed = (await api(sourceUrl, fixture)).data;
  assert.equal(removed.source_effective.agents[agentId], undefined);
  await command('backyard.settings.agents', location, agentId);
  await expect(agent.locator('article h2')).toHaveCount(0);
  result.phase = 'session-selection-links';
  const session = (await api('/api/v1/sessions', fixture, { method: 'POST', body: JSON.stringify({ title: '定义管理返回会话', agent_id: 'default' }) })).data;
  const mainThread = (await api(`/api/v1/sessions/${session.session_id}/main-thread`, fixture)).data;
  await page.getByTestId(`catalog-node-${JSON.stringify([fixture.gatewayId, fixture.workspaceId])}-${session.session_id}`)
    .locator(`button[data-session-id="${session.session_id}"]`).dblclick();
  const thread = page.locator(`section.backyard-thread[data-workspace-id="${fixture.workspaceId}"][data-session-id="${session.session_id}"][data-thread-id="${mainThread.thread_id}"]`);
  await expect(thread.locator('.composer-model-pill')).toBeVisible({ timeout: 30000 });
  await thread.locator('.composer-model-pill').click();
  const planSourceRead = page.waitForResponse(response => response.request().method() === 'GET' && new URL(response.url()).pathname === sourceUrl);
  await dropdown.getByRole('button', { name: '管理模型方案', exact: true }).click();
  const planSourceResponse = await planSourceRead, planSourceDocument = await planSourceResponse.json();
  assert.equal(planSourceResponse.status(), 200);
  assert.equal(planSourceDocument.data.gateway_id, fixture.gatewayId);
  assert.equal(planSourceDocument.data.workspace_id, fixture.workspaceId);
  assert.equal(planSourceDocument.data.source_key, location.source_key);
  assert.equal(planSourceDocument.request_id, planSourceResponse.headers()['x-request-id']);
  await expect(form('modelPlans')).toBeVisible();
  await page.locator('.settings-toc-container').getByText('模型与 Provider', { exact: true }).click();
  await expect(form('providers')).toBeVisible();
  await more('providers', '前往会话选择 Agent／模型');
  await expect(quick).toBeVisible();
  await quick.locator('.monaco-list-row').filter({ hasText: '定义管理返回会话' }).click();
  await expect(thread.locator('.composer-model-pill')).toBeFocused();
  await thread.locator('.composer-model-pill').press('Escape');
  await thread.locator('.composer-agent-button').click();
  const agentSourceRead = page.waitForResponse(response => response.request().method() === 'GET' && new URL(response.url()).pathname === sourceUrl);
  await thread.getByRole('button', { name: '管理 Agent 定义', exact: true }).click();
  const agentSourceResponse = await agentSourceRead, agentSourceDocument = await agentSourceResponse.json();
  assert.equal(agentSourceResponse.status(), 200);
  assert.equal(agentSourceDocument.data.gateway_id, fixture.gatewayId);
  assert.equal(agentSourceDocument.data.workspace_id, fixture.workspaceId);
  assert.equal(agentSourceDocument.data.source_key, location.source_key);
  assert.equal(agentSourceDocument.request_id, agentSourceResponse.headers()['x-request-id']);
  await expect(form('agents')).toBeVisible();
  await more('agents', '前往会话选择 Agent／模型');
  await expect(quick).toBeVisible();
  await quick.locator('.monaco-list-row').filter({ hasText: '定义管理返回会话' }).click();
  await expect(thread.locator('.composer-agent-button')).toBeFocused();
  result.sessionSelection = { sessionId: session.session_id, threadId: mainThread.thread_id };
  await checkContrast('composer-agent', '.composer-agent-button');
  result.phase = 'workspace-session-defaults';
  const settingsOptions = dropdown.getByRole('listbox');
  await command('backyard.settings.agents', location, 'coder');
  await expect(form('agents')).toBeVisible();
  const beforeDefaults = (await api(sourceUrl, fixture)).data;
  const selectionPath = `/api/v1/sessions/${session.session_id}/threads/${mainThread.thread_id}/selection`;
  const beforeSelection = (await api(selectionPath, fixture)).data;
  const activeAgents = (await api('/api/v1/agents', fixture)).data;
  const coder = activeAgents.find(agent => agent.agent_id === 'coder');
  assert(coder && !coder.workspace_default, 'fixture必须提供与原默认值不同的 coder');
  const planId = coder.default_model_plan_id;
  // 来源 default_agent 保留为未保存草稿；会话默认值仍使用当前 active 定义和独立 owner。
  await agent.getByRole('button', { name: '配置中的默认 Agent', exact: true }).click();
  await settingsOptions.getByText(coder.name, { exact: true }).click();
  await expect(page.locator('.tabs-container .tab.active')).toHaveClass(/\bdirty\b/);
  const sourceWritesBeforeDefaults = result.writes.length;
  const defaultsWrites = [];
  page.on('request', request => {
    if (request.method() === 'PUT' && /\/api\/v1\/agents\/(?:workspace-default|[^/]+\/workspace-default-model-plan)$/.test(new URL(request.url()).pathname)) {
      const headers = request.headers();
      defaultsWrites.push({ path: new URL(request.url()).pathname, body: request.postDataJSON(), headers: {
        'x-backyard-target-gateway-id': headers['x-backyard-target-gateway-id'],
        'x-backyard-workspace-id': headers['x-backyard-workspace-id'],
      } });
    }
  });
  const openDefaults = () => agent.getByRole('button', { name: '此工作区实际使用的默认 Agent', exact: true }).click();
  await openDefaults();
  await expect(settingsOptions).toBeFocused();
  await page.keyboard.press('Escape');
  await expect(settingsOptions).toBeHidden();
  assert.equal(defaultsWrites.length, 0, '取消默认值选择必须零 PUT');
  await openDefaults();
  const agentDefaultResponse = page.waitForResponse(response => response.request().method() === 'PUT'
    && new URL(response.url()).pathname === '/api/v1/agents/workspace-default');
  await settingsOptions.getByText(coder.name, { exact: true }).click();
  const changedAgent = await agentDefaultResponse, changedAgentEnvelope = await changedAgent.json();
  assert.equal(changedAgent.status(), 200);
  assert.equal(changedAgentEnvelope.request_id, changedAgent.headers()['x-request-id']);
  assert.equal(changedAgentEnvelope.data.length, activeAgents.length);
  assert.equal(changedAgentEnvelope.data.find(agent => agent.workspace_default).agent_id, 'coder');
  const planDefaultResponse = page.waitForResponse(response => response.request().method() === 'PUT'
    && new URL(response.url()).pathname === '/api/v1/agents/coder/workspace-default-model-plan');
  const plans = (await api(`/api/v1/workspaces/${fixture.workspaceId}/model-plans`, fixture)).data.plans;
  const plan = plans.find(item => item.model_plan_id === planId);
  assert(plan);
  await agent.getByRole('button', { name: '工作区有效默认方案', exact: true }).click();
  await settingsOptions.getByText(plan.name, { exact: true }).click();
  const changedPlan = await planDefaultResponse, changedPlanEnvelope = await changedPlan.json();
  assert.equal(changedPlan.status(), 200);
  assert.equal(changedPlanEnvelope.request_id, changedPlan.headers()['x-request-id']);
  assert.equal(changedPlanEnvelope.data.length, activeAgents.length);
  assert.equal(changedPlanEnvelope.data.find(agent => agent.agent_id === 'coder').workspace_default_model_plan_id, planId);
  assert.equal(defaultsWrites.length, 2);
  assert.deepEqual(defaultsWrites.map(write => write.body), [
    { agent_id: coder.agent_id }, { model_plan_id: planId },
  ]);
  assert(defaultsWrites.every(write => write.headers['x-backyard-target-gateway-id'] === fixture.gatewayId
    && write.headers['x-backyard-workspace-id'] === fixture.workspaceId));
  assert.equal(result.writes.length, sourceWritesBeforeDefaults, 'SessionDefaults 不能提交未保存的来源');
  const afterDefaults = (await api(sourceUrl, fixture)).data;
  assert.equal(afterDefaults.file_digest, beforeDefaults.file_digest);
  assert.equal(afterDefaults.jsonc, beforeDefaults.jsonc);
  await expect(page.locator('.tabs-container .tab.active')).toHaveClass(/\bdirty\b/);
  const preserved = (await api(selectionPath, fixture)).data;
  assert.deepEqual(preserved, beforeSelection);
  const nextSession = (await api('/api/v1/sessions', fixture, { method: 'POST', body: JSON.stringify({ title: '采用新默认值的会话' }) })).data;
  assert.equal(nextSession.initial_thread_selection.agent_id, 'coder');
  assert.equal(nextSession.initial_thread_selection.model_plan_id, planId);
  result.sessionDefaults = { cancelled: true, writes: defaultsWrites, agentReceipt: changedAgentEnvelope,
    planReceipt: changedPlanEnvelope, originalSessionId: session.session_id, newSessionId: nextSession.session_id };
  // 本切片只采一个实际复用的列表 API；保存来源详情仍沿已有领域证据。
  const samples = [];
  for (let index = 0; index < 21; index++) {
    const sample = await api('/api/v1/agents', fixture);
    samples.push({ elapsedMs: sample.elapsedMs, bytes: sample.bytes, requestId: sample.requestId, count: sample.data.length });
  }
  const warm = samples.slice(1).map(sample => sample.elapsedMs).sort((a, b) => a - b);
  result.defaultsMeasurements = { population: activeAgents.length, first: samples[0], samples,
    p50: warm[Math.ceil(warm.length * .50) - 1], p95: warm[Math.ceil(warm.length * .95) - 1], max: warm.at(-1) };
  assert(result.defaultsMeasurements.p95 <= 500, 'Agent列表暖p95超过500ms');
  assert(result.defaultsMeasurements.max <= 1500, 'Agent列表暖最大值超过1500ms');

  result.phase = 'seed-lower-layer';
  // 上一场景故意保留的默认 Agent 草稿已验证。清掉该草稿，再让下一场景读取更新后的父层。
  await more('agents', '打开来源 JSONC');
  const rootSourceTab = page.locator('.tabs-container .tab.active:visible').last();
  await expect(rootSourceTab).toContainText('workspace_root_mutable_override.jsonc');
  await expect(rootSourceTab).toHaveClass(/\bdirty\b/);
  await command('workbench.action.files.revert');
  await expect(rootSourceTab).not.toHaveClass(/\bdirty\b/);
  assert.equal(result.writes.length, sourceWritesBeforeDefaults);
  const lowerKey = 'workspace_mutable_override';
  const lowerUrl = '/api/v1/config/sources/' + lowerKey;
  const lowerBefore = (await api(lowerUrl, fixture)).data;
  const lowerJsonc = parse(lowerBefore.jsonc);
  const lowerOptions = { endpoint: 'https://inherited.example/v1',
    api_key: '${INHERITED_MISSING_KEY}', custom_llm_provider: 'openai',
    api_mode: { protocol: 'chat_completions', model_info: { supports_function_calling: true, supports_reasoning: false },
      supports_reasoning: {} } };
  const lowerProvider = { config_ref: '#/profiles/lower-provider', models: { default: {
    model: 'inherited-model', config_ref: `context:provider/${replayProviderId}` } } };
  lowerJsonc.profiles ??= {};
  lowerJsonc.profiles['lower-provider'] = { extends: 'context:workspace', settings: { model_options: lowerOptions } };
  lowerJsonc.settings.workspace ??= {};
  lowerJsonc.settings.workspace.llm ??= {};
  lowerJsonc.settings.workspace.llm.providers ??= {};
  lowerJsonc.settings.workspace.llm.providers[replayProviderId] = lowerProvider;
  lowerJsonc.settings.workspace.llm.model_plans ??= {};
  lowerJsonc.settings.workspace.llm.model_plans.default = {
    name: '下层模型方案', primary: { provider_id: replayProviderId, model_id: 'default' },
  };
  lowerJsonc.settings.workspace.agents ??= {};
  lowerJsonc.settings.workspace.agents['inherited-agent'] = { name: '下层 Agent', instructions: { system_prompt: '提示词来自下层来源' },
    model_plan_id: 'default' };
  const lowerIntent = { gateway_id: fixture.gatewayId, workspace_id: fixture.workspaceId, source_key: lowerKey,
    jsonc: JSON.stringify(lowerJsonc, null, 2), base_file_digest: lowerBefore.file_digest,
    base_layer_revision: lowerBefore.layer_revision, base_layer_digest: lowerBefore.layer_digest,
    expected_active_revision: lowerBefore.active_revision, expected_active_digest: lowerBefore.active_digest, idempotency_key: randomUUID() };
  await api(lowerUrl + '/preflight', fixture, { method: 'POST', body: JSON.stringify(lowerIntent) });
  await api(lowerUrl, fixture, { method: 'PUT', body: JSON.stringify(lowerIntent) });
  const writesBeforeInheritance = result.writes.length;
  result.seededSourceWrite = true;
  await page.reload({ waitUntil: 'domcontentloaded' });
  await expect(page.getByTestId(`workspace-node-${JSON.stringify([fixture.gatewayId, fixture.workspaceId])}`)).toBeVisible({ timeout: 30000 });
  await page.waitForFunction(() => !!globalThis.workbench?.commands?.executeCommand);
  await command('backyard.settings.agents', location, 'inherited-agent');
  await expect(agentName).toHaveValue('下层 Agent');
  await agentName.fill('本层覆盖 Agent');
  await openDetails(agent.locator('details').filter({ has: page.getByText('指令', { exact: true }) }));
  const systemPrompt = agent.getByRole('textbox', { name: '系统提示词', exact: true });
  await expect(systemPrompt).toHaveValue('提示词来自下层来源');
  await systemPrompt.fill('提示词来自本层覆盖');
  await save('agents');
  const agentOverride = (await api(sourceUrl, fixture)).data;
  assert.equal(parse(agentOverride.jsonc).settings.workspace.agents['inherited-agent'].name, '本层覆盖 Agent');
  assert.equal(agentOverride.source_effective.agents['inherited-agent'].instructions.system_prompt, '提示词来自本层覆盖');
  await removeDefinition('agents', '本层覆盖 Agent', 'inherited-agent', '移除 Agent…');
  const agentRestored = (await api(sourceUrl, fixture)).data;
  assert.equal(parse(agentRestored.jsonc).settings.workspace.agents?.['inherited-agent'], undefined);
  assert.equal(agentRestored.source_effective.agents['inherited-agent'].name, '下层 Agent');
  assert.equal(agentRestored.source_effective.agents['inherited-agent'].instructions.system_prompt, '提示词来自下层来源');
  await command('backyard.settings.agents', location, 'inherited-agent');
  await expect(agentName).toHaveValue('下层 Agent');

  result.phase = 'provider-remove-and-restore-inheritance';
  await page.locator('.settings-toc-container').getByText('模型与 Provider', { exact: true }).click();
  await form('providers').locator('nav').getByText('entities-provider', { exact: true }).click();
  await removeDefinition('providers', 'entities-provider', providerId, '移除 Provider…');
  const providerRemoved = (await api(sourceUrl, fixture)).data;
  assert.equal(providerRemoved.source_effective.llm.providers[providerId], undefined);
  await more('providers', '恢复整组 Provider 继承');
  await expect(modal).toContainText('恢复整组 Provider 继承');
  await modal.getByRole('button', { name: '恢复整组 Provider 继承', exact: true }).click();
  await save('providers');
  const providerRestored = (await api(sourceUrl, fixture)).data;
  const lowerAfterRestore = (await api(lowerUrl, fixture)).data;
  assert.equal(parse(providerRestored.jsonc).settings.workspace.llm?.providers, undefined, '仅移除当前层 Provider 对象，恢复下层定义');
  assert.deepEqual(providerRestored.source_effective.llm.providers, lowerAfterRestore.source_effective.llm.providers);
  assert.equal(providerRestored.source_effective.llm.providers[replayProviderId].models.default.model, lowerProvider.models.default.model);
  assert.equal(result.writes.length, writesBeforeInheritance + 4, '仅Agent覆盖/删除及Provider删除/整组恢复写入本层');
  result.inheritance = { agentId: 'inherited-agent', providerId: replayProviderId, lowerSource: lowerKey };
  assert.equal(result.modelRequests.length, 0);
  assert(result.writes.every(write => write.gateway_id === fixture.gatewayId && write.workspace_id === fixture.workspaceId));
  assert.deepEqual(result.pageErrors, []);
  await page.screenshot({ path: path.join(artifacts, 'agent-definitions.png') });
  result.phase = 'completed';
} catch (error) {
  result.error = safe(String(error?.stack ?? error)); process.exitCode = 1;
  console.error(result.error);
  if (page) { await page.screenshot({ path: path.join(artifacts, 'failure.png') }); result.body = safe(await page.locator('body').innerText()); }
} finally {
  await writeFile(path.join(artifacts, 'result.json'), JSON.stringify(result, null, 2));
  await browser?.close();
}
