import assert from 'node:assert/strict';
import { writeFile } from 'node:fs/promises';
import { join } from 'node:path';
import { parse } from 'jsonc-parser';
import { chromium } from 'playwright';
import { expect } from 'playwright/test';
import { localModelOptions } from '../../../support/workbench/settings.mjs';

const { baseUrl, gatewayId, workspaceId } = JSON.parse(process.env.BACKYARD_ENTITIES_FIXTURE);
const artifacts = process.env.BACKYARD_BROWSER_ARTIFACTS;
const browser = await chromium.launch({ executablePath: process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH });
const page = await browser.newPage({ viewport: { width: 1400, height: 950 } });
page.setDefaultTimeout(15_000);
const result = { phase: 'setup', pageErrors: [], discoveries: [] };
page.on('pageerror', error => result.pageErrors.push(error.message));
page.on('request', request => {
  if (new URL(request.url()).pathname === '/api/v1/config/llm/discover') result.discoveries.push(request.url());
});
try {
  await page.goto(baseUrl, { waitUntil: 'domcontentloaded' });
  await page.waitForFunction(() => Boolean(globalThis.workbench?.commands?.executeCommand));
  const location = { version: 2, gateway_id: gatewayId, workspace_id: workspaceId,
    source_key: 'workspace_root_mutable_override', name: '定义管理工作区' };
  await page.evaluate(location => globalThis.workbench.commands.executeCommand('backyard.settings.modelsProviders', location), location);
  const form = page.locator('.configuration-entities[data-definition-kind="providers"]');
  await form.getByRole('button', { name: '添加模型服务', exact: true }).click();
  const providerId = await form.locator('article[data-definition-id]').getAttribute('data-definition-id');
  assert(providerId);
  const adapter = form.getByRole('combobox', { name: /输入或选择服务适配器/ });

  result.phase = 'codex-template';
  await adapter.fill('codex');
  await page.getByRole('option', { name: /^Codex（auth\.json）/ }).click();
  await expect(form.locator('.configuration-credential[data-credential-scope="provider"]').getByText('Codex（auth.json）', { exact: true })).toBeVisible();
  const connection = form.locator('.configuration-provider-connection');
  await connection.locator(':scope > summary').click();
  await expect(connection.getByRole('combobox', { name: '协议', exact: true })).toHaveValue('responses');
  await connection.locator(':scope > summary').click();
  await expect(form.getByRole('button', { name: '获取上游模型', exact: true })).toHaveCount(0);

  result.phase = 'codex-models';
  const model = form.getByRole('combobox', { name: '输入模型名称，或从目录选择', exact: true });
  const addModel = form.getByRole('button', { name: '添加模型', exact: true });
  await model.fill('gpt-6-lun');
  await page.getByRole('option', { name: /^gpt-6-luna\s/ }).click();
  await addModel.click();
  await model.fill('codex-account-model');
  await addModel.click();

  result.phase = 'codex-save';
  const sourcePath = '/api/v1/config/sources/' + location.source_key;
  const saved = page.waitForResponse(response => response.request().method() === 'PUT' && new URL(response.url()).pathname === sourcePath);
  await form.getByRole('button', { name: '保存来源', exact: true }).click();
  const response = await saved;
  assert.equal(response.status(), 200, await response.text());
  assert((await response.json()).data.edit.source_saved);
  const savedSource = await page.evaluate(async ({ sourcePath, gatewayId, workspaceId }) => {
    const { data: credential } = await (await fetch('/api/gateway/auth/local-credential')).json();
    const source = await fetch(sourcePath, { headers: { 'X-Local-Token': credential.token,
      'X-Backyard-Target-Gateway-Id': gatewayId, 'X-Backyard-Workspace-Id': workspaceId } });
    if (!source.ok) throw new Error(`读取保存来源失败 HTTP ${source.status}`);
    return (await source.json()).data.jsonc;
  }, { sourcePath, gatewayId, workspaceId });
  const config = parse(savedSource);
  const options = localModelOptions(config, providerId);
  assert.deepEqual(options.auth, { type: 'oauth', method: 'chatgpt' });
  assert.equal(options.endpoint, 'https://chatgpt.com/backend-api/codex');
  assert.equal(options.custom_llm_provider, 'chatgpt');
  assert.deepEqual(options.api_mode, { protocol: 'responses', streaming: true });
  for (const model of ['gpt-6-luna', 'codex-account-model']) {
    assert.equal(config.settings.workspace.llm.providers[providerId].models[model].model, model);
  }
  assert.deepEqual(result.discoveries, []);
  result.phase = 'completed';
} catch (error) {
  console.error(error);
  process.exitCode = 1;
  await page.screenshot({ path: join(artifacts, 'failure.png') });
} finally {
  await writeFile(join(artifacts, 'result.json'), JSON.stringify(result, null, 2));
  await browser.close();
}
