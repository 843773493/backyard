import { resourceAppearanceColors } from '../../../../../src/shared/resourceAppearance.js';
import assert from 'node:assert/strict';
import { expect } from 'playwright/test';

const colors = ['focus-border', 'toolbar-active-background', 'text-disabled'];
const read = frame => frame.evaluate(names => names.map(role =>
  document.documentElement.style.getPropertyValue('--bkyd-' + role)), colors);
const requireColors = values => assert.ok(values.every(Boolean), '受管文档缺少必需角色');
const count = frame => frame.evaluate(() => window.updates.length);

export async function attachExample(page) {
  const loaded = page.waitForEvent('framenavigated', f => f.url().includes('/embedded.html'));
  await page.evaluate(() => {
    const frame = document.createElement('iframe');
    frame.src = '/embedded.html?embedded=1&terminalId=demo';
    frame.hidden = true;
    document.querySelector('.monaco-workbench').append(frame);
    window.appearanceBinding = window.bindResourceAppearance(frame, frame.src, 'terminal');
  });
  const frame = await loaded;
  await frame.waitForFunction(() => !!window.ready);
  return frame;
}

export async function verifyReady(page, frame, focus) {
  assert.equal(await count(frame), 0);
  assert.throws(() => requireColors(['', 'red', 'gray']), /缺少必需角色/);
  await frame.evaluate(() => window.ready());
  await expect.poll(() => count(frame)).toBe(1);
  const values = await read(frame);
  requireColors(values);
  assert.equal(values[0], focus);
  const previous = await frame.evaluate(() => window.updates[0]);
  assert.deepEqual(Object.keys(previous).sort(), ['colors', 'documentId', 'resourceId', 'scheme', 'terminal', 'terminalSearch', 'type']);
  assert.deepEqual(Object.keys(previous.colors), resourceAppearanceColors);
  assert.equal(previous.resourceId, 'demo');
  await page.evaluate(() => { window.appearanceBinding.refresh(); window.appearanceBinding.refresh(); });
  await frame.evaluate(() => window.ready());
  await expect.poll(() => read(frame)).toEqual(values);
  assert.equal(await count(frame), 1);
  return previous;
}

export async function verifyReload(page, frame, previous, focus) {
  await expect.poll(async () => (await read(frame))[0]).toBe(focus);
  const loaded = frame.waitForNavigation();
  await frame.evaluate(() => location.reload());
  await loaded;
  await frame.evaluate(() => window.ready());
  await expect.poll(() => count(frame)).toBe(1);
  const current = await frame.evaluate(() => window.updates[0]);
  assert.notEqual(current.documentId, previous.documentId);
  const actual = await read(frame);
  requireColors(actual);
  assert.equal(actual[0], focus);
  await page.evaluate(({ previous, current }) => {
    const target = document.querySelector('iframe[src*="embedded.html"]').contentWindow;
    target.postMessage(previous, location.origin);
    target.postMessage({ ...previous, documentId: current.documentId, resourceId: 'other' }, location.origin);
  }, { previous, current });
  // 同源但错误窗口发送，三条都到达后核验实际样式没有被覆盖。
  await frame.evaluate(message => window.postMessage(message, location.origin), { ...previous, documentId: current.documentId });
  await expect.poll(() => count(frame)).toBe(4);
  assert.deepEqual(await read(frame), actual);
  await page.evaluate(() => {
    window.appearanceBinding.dispose();
    const node = document.querySelector('iframe[src*="embedded.html"]');
    node.style.setProperty('--bkyd-focus-border', 'red');
    document.dispatchEvent(new Event('backyard.resource.appearance'));
    window.appearanceBinding.refresh();
  });
  await frame.evaluate(() => new Promise(resolve => requestAnimationFrame(() => resolve())));
  assert.equal(await count(frame), 4);
  await page.evaluate(() => document.querySelector('iframe[src*="embedded.html"]').remove());
  const standalone = await page.context().newPage();
  try {
    await standalone.goto(new URL('/embedded.html', page.url()).href);
    await standalone.evaluate(() => window.ready());
    await standalone.keyboard.press('Tab');
    await expect(standalone.getByRole('button')).toBeFocused();
    await expect(standalone.getByRole('button')).toHaveCSS('outline-style', 'solid');
    assert.deepEqual(await read(standalone), ['', '', '']);
  } finally { await standalone.close(); }
}
