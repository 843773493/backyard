import { attachExample, verifyReady, verifyReload } from './embedded.mjs';
import { saveAppearanceSettings } from './appearanceSettings.mjs';
import { paneSample } from '../../../../support/workbench/scenarios/pane_appearance.mjs';
import { spawnSync } from 'node:child_process';
import assert from 'node:assert/strict';
import { writeFile } from 'node:fs/promises';
import path from 'node:path';
import { chromium } from 'playwright';
import { expect } from 'playwright/test';

const [baseUrl, artifacts, port] = process.argv.slice(2);
const browser = await chromium.launch({ executablePath: process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH,
  args: ['--remote-debugging-port=' + port] });
const context = await browser.newContext({ viewport: { width: 1600, height: 1000 } });
const page = await context.newPage();
page.setDefaultTimeout(10000);
const result = { errors: [], requests: [], samples: [], settingsEdits: [] };
page.on('pageerror', error => { result.errors.push(error.message); console.error(error); });
page.on('response', response => {
  const url = new URL(response.url());
  if (url.pathname.startsWith('/api/')) result.requests.push({ path: url.pathname, requestId: response.headers()['x-request-id'] });
});
const command = id => page.evaluate(id => globalThis.workbench.commands.executeCommand(id), id);
const title = page.locator('.part.panel > .title');
const form = page.getByRole('region', { name: '示例表单' });
const sample = async (locator, id) => result.samples.push(await paneSample(locator, artifacts, id));
const checkControls = async (root, id) => {
  const groups = root.locator('[data-controls] > div');
  const roles = await groups.evaluateAll(rows => rows.map(row => [...row.children].map(node => {
    const css = getComputedStyle(node);
    const role = { BUTTON: 'button-secondary', INPUT: 'input', SELECT: 'dropdown' }[node.tagName];
    const probe = document.createElement('span');
    probe.style.color = `var(--bkyd-${role}-foreground)`;
    probe.style.background = `var(--bkyd-${role}-background)`;
    row.append(probe);
    const expected = getComputedStyle(probe);
    const value = { color: css.color, background: css.backgroundColor, height: node.offsetHeight,
      foreground: expected.color, surface: expected.backgroundColor, layout: node.getAttribute('class') };
    probe.remove();
    return value;
  })));
  assert.deepEqual(roles.map(row => row[0].layout), [null, '', 'example-width']);
  for (const row of roles) for (const control of row) {
    assert.equal(control.color, control.foreground, id + JSON.stringify(control));
    assert.equal(control.background, control.surface, id + JSON.stringify(control));
    assert.ok(control.height >= 24);
  }
  (result.controls ??= {})[id] = roles;
  for (const tag of ['button', 'input', 'select']) {
    const node = groups.last().locator(tag);
    await sample(node, id + '-' + tag);
    await node.focus();
    await expect(node).toBeFocused();
  }
  const button = groups.last().locator('button');
  const state = node => {
    const { color, backgroundColor, outlineColor, minHeight } = getComputedStyle(node);
    return { color, backgroundColor, outlineColor, minHeight };
  };
  const states = [];
  for (const row of await groups.all()) {
    const action = row.locator('button');
    await action.hover();
    const hover = await action.evaluate(state);
    await page.mouse.down();
    let pressed;
    try { pressed = await action.evaluate(state); } finally { await page.mouse.up(); }
    await action.evaluate(node => { node.disabled = true; });
    await expect(action).toBeDisabled();
    const disabled = await action.evaluate(state);
    await action.evaluate(node => { node.disabled = false; });
    await expect(row.locator('input')).toHaveValue('输入');
    states.push({ hover, pressed, disabled });
  }
  assert.deepEqual(states[1], states[0]);
  assert.deepEqual(states[2], states[0]);
  (result.controlStates ??= {})[id] = states[0];
  const variants = await root.locator('[aria-checked=true], [aria-selected=true], [aria-pressed=true], [data-variant=delete]').evaluateAll(nodes =>
    nodes.map(node => {
      const probe = node.ownerDocument.createElement('span');
      const variant = node.hasAttribute('data-variant');
      probe.style.color = variant ? 'var(--bkyd-error-foreground)' : 'var(--bkyd-button-foreground)';
      probe.style.background = variant ? 'transparent' : 'var(--bkyd-button-background)';
      node.append(probe);
      const matches = ['color', 'backgroundColor'].every(k => getComputedStyle(node)[k] === getComputedStyle(probe)[k]);
      probe.remove();
      return matches;
    }));
  assert.deepEqual(variants, [true, true, true, true]);
  await expect(root.getByRole('radio')).toBeChecked();
  await expect(root.getByRole('slider')).toHaveValue('30');
  await expect(root.getByRole('checkbox')).toBeChecked();
  await expect(root.getByRole('switch')).toHaveAttribute('aria-checked', 'true');
  if (id === 'content') {
    // 白底黑字有高对比度，但不是当前主题的按钮角色。
    await button.evaluate(node => { node.style.cssText = 'background:white;color:black'; });
    const wrong = await paneSample(button, artifacts, 'readable-wrong-role');
    assert.notEqual(wrong.color, roles[2][0].foreground);
    await button.evaluate(node => node.removeAttribute('style'));
  }
};
const checkForm = async (root, id) => {
  const field = root.getByLabel('草稿');
  const save = root.getByLabel('保存示例');
  await field.fill('abc');
  await sample(save, id + '-save');
  await sample(field, id + '-field');
  await sample(root.getByRole('alert'), id + '-error');
  await page.keyboard.press('Tab');
  await expect(save).toBeFocused();
  await expect(save).toHaveCSS('outline-style', 'solid');
  await expect(root.getByLabel('禁用示例')).toBeDisabled();
  const menu = root.getByLabel('选择示例');
  await menu.click();
  const list = page.getByRole('listbox');
  await expect(list).toBeVisible();
  await sample(list.getByText('第二项'), id + '-choice');
  await page.getByRole('combobox').filter({ visible: true }).and(page.locator('.search-dropdown-input input')).fill('第二项');
  await expect(list.getByRole('option')).toHaveCount(1);
  await page.keyboard.press('Enter');
  await expect(menu).toContainText('第二项');
  await expect(menu).toBeFocused();
  await menu.click();
  await page.keyboard.press('Escape');
  await expect(menu).toBeFocused();
  await expect(menu).toContainText('第二项');
  await checkControls(root, id);
  await save.click();
  await save.evaluate(button => button.click());
  await expect(save.getByRole('status')).toBeVisible();
  await expect(save).toBeDisabled();
  await expect(root.locator('output')).toHaveText('1');
};
try {
  await page.goto(baseUrl, { waitUntil: 'domcontentloaded' });
  await page.waitForFunction(() => !!globalThis.workbench?.commands && performance.getEntriesByName('code/didRestoreEditors').length);
  const select = command('backyard.appearance.selectPluginTheme');
  await page.locator('.quick-input-widget').getByText('雪山湖泊 · Alpine Lake', { exact: true }).click();
  await select;
  const start = performance.now();
  await page.evaluate(() => globalThis.registerExamplePanel());
  await command('test.examplePanel');
  await expect(form).toBeVisible();
  result.firstMs = performance.now() - start;
  await title.screenshot({ path: path.join(artifacts, 'title.png') });
  const selected = title.locator('.composite-bar .action-item.checked > .action-label');
  await sample(selected, 'example-title');
  await assert.rejects(paneSample(title.locator('.missing-pane'), artifacts, 'missing'), /未唯一命中/);
  const original = await selected.evaluate(node => {
    const style = node.style.cssText;
    node.style.setProperty("background", "#fafafa", "important");
    node.style.setProperty("color", "#fff", "important");
    return style;
  });
  try {
    await assert.rejects(paneSample(selected, artifacts, 'broken-title'), /合成对比不足/);
    await sample(form.getByLabel('保存示例'), 'unaffected-content');
  } finally { await selected.evaluate((node, css) => { node.style.cssText = css; }, original); }
  await sample(selected, 'restored-title');
  await checkForm(form, 'content');
  await title.getByRole('button', { name: '新建示例' }).click();
  await checkForm(page.getByRole('region', { name: '浮层表单' }), 'portal');
  await page.keyboard.press('Escape');
  await expect(form.getByLabel('草稿')).toHaveValue('abc');
  const action = title.getByRole('button', { name: '新建示例' });
  const switchTo = async label => {
    const selection = command('backyard.appearance.selectPluginTheme');
    await page.locator('.quick-input-widget .quick-input-list').getByText(label, { exact: true }).click();
    await selection;
  };
  const capture = async id => {
    await sample(selected, id + '-selected');
    await action.hover();
    await sample(action, id + '-action');
    const other = title.locator('.composite-bar .action-item:not(.checked):not([aria-haspopup]) > .action-label').first();
    await other.hover();
    await sample(other, id + '-hover');
    await expect(form.getByLabel('草稿')).toHaveValue('abc');
    await page.screenshot({ path: path.join(artifacts, id + '.png') });
    const scan = spawnSync('bun', ['run', 'check:theme-contrast', '--', page.url(), '--cdp',
      'http://127.0.0.1:' + port, '--selector', '.monaco-workbench .part.panel > .title'],
      { timeout: 30000, encoding: 'utf8' });
    await writeFile(path.join(artifacts, id + '-contrast.log'), scan.stdout + scan.stderr);
    assert.equal(scan.status, 0, scan.stderr);
  };
  await capture('alpine');
  const root = page.locator('.monaco-workbench');
  const appliedFocus = () => form.getByLabel('草稿').evaluate(node => getComputedStyle(node).getPropertyValue('--bkyd-focus-border').trim());
  const originalFocus = await appliedFocus();
  const frame = await attachExample(page);
  const savedColor = await selected.evaluate(node => getComputedStyle(node).color);
  await saveAppearanceSettings(page, result, current => ({ ...current, overrides: { colors: {
    'panelTitle.activeForeground': '#ffefa6', focusBorder: '#ffe883',
  } } }));
  await expect(selected).toHaveCSS('color', 'rgb(255, 239, 166)');
  await form.getByLabel('草稿').focus();
  await expect(form.getByLabel('草稿')).toHaveCSS('outline-color', 'rgb(255, 232, 131)');
  await sample(selected, 'custom-title');
  const previous = await verifyReady(page, frame, await appliedFocus());
  await saveAppearanceSettings(page, result, current => ({ ...current, overrides: {} }), undefined,
    { 'workbench.experimental.modernUIEditorTabStyle': 'pill' });
  await expect.poll(appliedFocus).toBe(originalFocus);
  await verifyReload(page, frame, previous, originalFocus);
  await expect(root).not.toHaveClass(/modern-ui-connected-editor-tabs/);
  await capture('pill');
  await saveAppearanceSettings(page, result, current => current, undefined,
    { 'workbench.experimental.modernUIEditorTabStyle': 'connected' });
  await expect(root).toHaveClass(/modern-ui-connected-editor-tabs/);
  await expect(selected).toHaveCSS('color', savedColor);
  const warmed = result.warmMs = [], from = result.requests.length;
  const dialog = page.getByRole('dialog').filter({ has: page.getByLabel('浮层表单') });
  // 每次从原生动作触发计到第二个视图可操作并完成绘制，截图和分析不计入。
  for (let i = 0; i < 20; i++) {
    const started = performance.now();
    await action.click();
    await expect(dialog.getByLabel('草稿')).toBeEditable();
    await page.evaluate(() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(() => resolve()))));
    warmed.push(performance.now() - started);
    await page.keyboard.press('Escape');
    await expect(dialog).toBeHidden();
  }
  const sorted = [...warmed].sort((a, b) => a - b);
  result.timing = { count: warmed.length, p50Ms: sorted[9], p95Ms: sorted[18], maxMs: sorted.at(-1) };
  result.extraRequests = result.requests.slice(from);
  assert.deepEqual(result.extraRequests, []);
  assert.ok(result.firstMs <= 3000 && sorted[18] <= 500 && sorted.at(-1) <= 1500, JSON.stringify(result.timing));
  for (const label of ['端口', '通道']) {
    await title.getByText(label, { exact: true }).click();
    await expect(selected).toHaveText(label);
    await sample(selected, 'shared-' + label);
  }
  await command('test.examplePanel');
  await expect(form).toBeVisible();
  for (const region of ['sidebar', 'auxiliarybar', 'panel']) {
    await form.getByLabel('选择示例').click();
    await expect(page.locator('.backyard-search-dropdown')).toBeVisible();
    await command('test.examplePanel.' + region);
    await expect(page.locator('.backyard-search-dropdown')).toHaveCount(0);
    const area = page.locator('.part.' + region);
    const moved = area.getByRole('region', { name: '示例表单' });
    await expect(moved).toBeVisible();
    await expect(moved.getByLabel('草稿')).toHaveValue('abc');
    const movedAction = area.locator(':scope > .title').getByRole('button', { name: '新建示例' });
    await expect(movedAction).toHaveCount(1);
    await movedAction.hover();
    await sample(movedAction, 'moved-' + region);
    await movedAction.click();
    await expect(dialog).toHaveCount(1);
    await expect(dialog.getByLabel('草稿')).toBeEditable();
    await page.keyboard.press('Escape');
    await expect(dialog).toBeHidden();
    await area.screenshot({ path: path.join(artifacts, 'area-' + region + '.png') });
  }
  await switchTo('通透 · Clear');
  await capture('clear');
  await page.emulateMedia({ forcedColors: 'active' });
  await expect(page.locator('.monaco-workbench')).toHaveCSS('background-image', 'none');
  await capture('forced');
  await page.emulateMedia({ forcedColors: 'none' });
  await switchTo(/^(关闭插件主题|Disable Plugin Theme)$/);
  for (const [name, id] of [['Dark Modern', 'dark'], ['Dark High Contrast', 'hc'], ['Light Modern', 'light']]) {
    const selection = command('workbench.action.selectTheme');
    await page.locator('.quick-input-widget input').fill(name);
    await page.locator('.quick-input-list .monaco-list-row').filter({ hasText: name }).first().click();
    await selection;
    await capture(id);
    await checkControls(form, id);
    await action.click();
    await checkControls(dialog, id + '-portal');
    await page.keyboard.press('Escape');
    await expect(dialog).toBeHidden();
  }
  await page.setViewportSize({ width: 760, height: 900 });
  await expect(action).toBeVisible();
  await title.screenshot({ path: path.join(artifacts, 'narrow.png') });
  const overflow = title.locator('.composite-bar .action-item[aria-haspopup], .composite-bar .action-item:has(.codicon-more)').first();
  await overflow.click();
  await expect(page.getByRole('menu').last()).toBeVisible();
  await page.screenshot({ path: path.join(artifacts, 'overflow.png') });
  await page.keyboard.press('Escape');
  await expect(page.getByRole('menu')).toHaveCount(0);
  assert.deepEqual(result.errors, []);
} finally {
  await page.screenshot({ path: path.join(artifacts, 'panel.png') });
  await writeFile(path.join(artifacts, 'panel.json'), JSON.stringify(result, null, 2));
  await browser.close();
}
