import assert from 'node:assert/strict';
import { writeFile } from 'node:fs/promises';
import path from 'node:path';
import { expect } from 'playwright/test';
import { TestRunContext } from '../../../harness/js/run-context.mjs';
import { selectPluginScope, waitForPluginWorkbench } from '../../../support/workbench/service_plugin_controls.mjs';
import { launchElectron } from './launch.mjs';

const artifacts = process.env.BACKYARD_ELECTRON_ARTIFACTS;
const run = TestRunContext.fromTestFile('tests/integration/clients/electron/test_plugin_presentation.py');
const result = { boundary: '真实插件说明、键盘展开截图和未配置的 Skill 入口', pageErrors: [] };
let page;
try {
  const host = await launchElectron({ run, result, usePage(value) {
    page = value;
    page.on('pageerror', error => result.pageErrors.push(error.message));
  } });
  await waitForPluginWorkbench(page);
  await page.evaluate(() => globalThis.workbench.commands.executeCommand('workbench.view.extensions'));
  await selectPluginScope(page, 'gateway');
  await page.locator('.service-plugin-packages-view').getByRole('listitem', { name: 'Guide gateway', exact: true }).click();
  const guide = page.locator('.plugin-presentation:visible');
  await expect(guide.getByRole('button', { name: '在对话中开始配置' })).toBeDisabled();
  const screenshot = page.waitForResponse(response =>
    new URL(response.url()).pathname.endsWith('/presentation-image') && response.request().postDataJSON().image === 'example.png');
  await guide.locator('summary').press('Enter');
  const image = await screenshot;
  assert.equal(image.status(), 200);
  assert.equal(image.request().postDataJSON().gateway_id, process.env.BACKYARD_ELECTRON_GATEWAY_ID);
  assert.ok(image.headers()['x-request-id']);
  await expect.poll(() => guide.locator('img').evaluate(node => node.naturalWidth)).toBe(42);
  result.pluginPreview = { requestId: image.headers()['x-request-id'], gatewayId: process.env.BACKYARD_ELECTRON_GATEWAY_ID };
  await guide.screenshot({ path: path.join(artifacts, 'plugin-preview.png') });
  await host.leave();
  assert.deepEqual(result.pageErrors, []);
} finally {
  try { await run.close(); }
  finally { await writeFile(path.join(artifacts, 'plugin-presentation.json'), JSON.stringify(result, null, 2)); }
}
