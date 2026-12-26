import assert from 'node:assert/strict';
import { createHash } from 'node:crypto';
import { readFile, writeFile } from 'node:fs/promises';
import path from 'node:path';
import { parse } from 'jsonc-parser';
import { expect } from 'playwright/test';
import { TestRunContext } from '../../../harness/js/run-context.mjs';
import { localModelOptions } from '../../../support/workbench/settings.mjs';
import { launchElectron } from './launch.mjs';

const required = name => {
  const value = process.env[name];
  if (!value) throw new Error(`原生管理闭环缺少 ${name}`);
  return value;
};
const owner = JSON.parse(required('BACKYARD_ELECTRON_OWNER'));
const artifacts = required('BACKYARD_ELECTRON_ARTIFACTS');
const workspace = required('BACKYARD_NATIVE_MANAGEMENT_WORKSPACE');
const token = required('BACKYARD_ELECTRON_TOKEN');
const resultPath = path.join(artifacts, 'native-management.json');
const run = TestRunContext.fromTestFile('tests/integration/clients/electron/test_native_management_closure.py');
const result = { classification: 'Integration', phase: 'initialize', writes: [], backendValues: [], pageErrors: [],
  boundary: '真实 Gateway／Workspace 来源保存与 Provider 管理；复用不可变 development ASAR，不代表当前源码完整发行验收' };
let page, failure, closing = false;

async function readSource() {
  const response = await page.evaluate(async ({ owner, token }) => {
    const response = await fetch('/api/v1/config/sources/workspace_root_mutable_override', { headers: {
      'X-Local-Token': token, 'X-Backyard-Target-Gateway-Id': owner.gateway_id, 'X-Backyard-Workspace-Id': owner.workspace_id,
    } });
    const body = await response.json();
    if (!response.ok || body.request_id !== response.headers.get('X-Request-ID')) throw new Error(JSON.stringify(body));
    return body;
  }, { owner, token });
  return response;
}

try {
  const host = await launchElectron({ run, result, usePage(value) {
    page = value;
    const number = result.native.launches.length;
    page.setDefaultTimeout(30_000);
    page.on('pageerror', error => result.pageErrors.push({ launch: number, message: error.message }));
    page.on('console', message => { if (message.type() === 'error') result.pageErrors.push({ launch: number, console: message.text() }); });
    page.on('requestfailed', request => result.pageErrors.push({ launch: number, request: request.url(), failure: request.failure()?.errorText, closing }));
    page.on('request', request => {
      if (request.method() === 'PUT' && new URL(request.url()).pathname.startsWith('/api/v1/config/sources/')) {
        result.writes.push({ launch: number, url: request.url(), body: request.postDataJSON() });
      }
    });
  }, async observe(label, operation) {
    if (label !== 'electron.nativeClose') return operation();
    closing = true;
    try { return await operation(); } finally { closing = false; }
  } });
  await expect(page.getByTestId("workspace-navigation-root-drop-target")).toBeVisible({ timeout: 30_000 });
  result.phase = 'settings-source';
  const command = (id, ...args) => page.evaluate(({ id, args }) => globalThis.workbench.commands.executeCommand(id, ...args), { id, args });
  const location = { version: 2, gateway_id: owner.gateway_id, workspace_id: owner.workspace_id,
    source_key: 'workspace_root_mutable_override', name: 'Electron 管理工作区' };
  const sourceUrl = '/api/v1/config/sources/workspace_root_mutable_override';
  await command('backyard.settings.modelsProviders', location);
  const form = page.locator('.configuration-entities[data-definition-kind="providers"]');
  await expect(form).toBeVisible();
  await form.getByRole('button', { name: '添加模型服务', exact: true }).click();
  const quick = page.locator('.quick-input-widget');
  const input = async value => { await expect(quick).toBeVisible(); const field = quick.locator('input').first(); await field.fill(value); await field.press('Enter'); };
  await expect(quick).not.toBeVisible();
  const provider = form.locator('article[data-definition-id]');
  const providerId = await provider.getAttribute('data-definition-id');
  assert(providerId);
  // 在第一次提交连接字段之前关闭发现，隔离用例不会访问外部服务。
  const more = provider.locator('.configuration-probe-more');
  if (!(await more.evaluate(details => details.open))) await more.locator(':scope > summary').click();
  await form.getByRole('checkbox', { name: '连接编辑结束后自动获取一次模型', exact: true }).uncheck();
  const adapter = provider.getByRole('combobox', { name: '输入或选择服务适配器，如 openai', exact: true });
  await adapter.fill('openai');
  await adapter.press('Enter');
  await provider.getByRole('combobox', { name: '协议', exact: true }).first().selectOption('chat_completions');
  await provider.getByRole('textbox', { name: '显示名', exact: true }).fill('native-management-provider-12');
  await provider.getByRole('textbox', { name: /^API 地址/ }).first().fill('https://native-management.example/v1');
  await form.getByRole('button', { name: '设置 API 密钥', exact: true }).click();
  await quick.locator('.monaco-list-row').filter({ hasText: '使用环境变量' }).click();
  await input('${NATIVE_MANAGEMENT_KEY}');
  // 添加后会卸载选择器，先确认其本地目录已完整返回。
  const [catalog] = await Promise.all([
    page.waitForResponse(response => new URL(response.url()).pathname === '/api/v1/config/llm/catalog'
      && new URL(response.url()).searchParams.get('provider') === 'openai'),
    provider.getByRole('button', { name: '添加模型…', exact: true }).click(),
  ]);
  assert.equal(catalog.status(), 200);
  assert.equal((await catalog.json()).request_id, catalog.headers()['x-request-id']);
  await provider.getByRole('combobox', { name: '输入模型名称，或从目录选择', exact: true }).fill('native-management-model');
  await provider.getByRole('button', { name: '添加模型', exact: true }).click();
  const confirmation = page.locator('.monaco-dialog-box[role="dialog"]');
  // 重启会替换整个 Page，按保存的服务和模型身份在当前窗口重新定位。
  const model = () => page.locator(`article[data-definition-id="${providerId}"] [data-model-id="native-management-model"]`);
  const modelName = () => model().getByRole('textbox', { name: /^模型名称/ });
  await modelName().fill('native-management-model-saved');
  // 展开模型覆盖会读取本次草稿的默认选项，无需并发发起第二次预检。
  const [modelPreview] = await Promise.all([
    page.waitForResponse(response => {
      const url = new URL(response.url());
      return url.pathname === sourceUrl + '/preflight' && url.searchParams.get('provider_id') === providerId
        && url.searchParams.get('model_id') === 'native-management-model'
        && response.request().postData()?.includes('native-management-model-saved');
    }),
    model().locator('.configuration-model-overrides > summary').click(),
  ]);
  assert.equal(modelPreview.status(), 200);
  const inspection = (await modelPreview.json()).data.model_options;
  assert.deepEqual(inspection.model_ref, { provider_id: providerId, model_id: 'native-management-model' });
  assert.equal(inspection.model, 'native-management-model-saved');
  const tab = page.locator('.tabs-container .tab.active');
  await expect(tab).toHaveClass(/dirty/);
  assert.equal(result.writes.length, 0, '编辑来源不能自动保存');
  const savedResponse = page.waitForResponse(response => response.request().method() === 'PUT' && new URL(response.url()).pathname === sourceUrl);
  await form.getByRole('button', { name: '保存来源', exact: true }).click();
  const saved = await savedResponse, envelope = await saved.json();
  assert.equal(saved.status(), 200);
  await expect(confirmation).toBeHidden();
  assert.equal(envelope.data.edit.source_saved, true);
  assert.equal(envelope.request_id, saved.headers()['x-request-id']);
  await expect(tab).not.toHaveClass(/dirty/);
  const current = await readSource();
  const stored = current.data.source_effective.llm.providers[providerId];
  assert.equal(stored.models['native-management-model'].model, 'native-management-model-saved');
  const { api_key: apiKeyReference } = localModelOptions(parse(current.data.jsonc), providerId);
  assert.equal(apiKeyReference, '${NATIVE_MANAGEMENT_KEY}', '公开来源保留环境变量引用，不展开密钥');
  const sourceWrite = result.writes.at(-1).body;
  assert.equal(sourceWrite.gateway_id, owner.gateway_id);
  assert.equal(sourceWrite.workspace_id, owner.workspace_id);
  result.backendValues.push({ requestId: envelope.request_id, gatewayId: sourceWrite.gateway_id,
    workspaceId: sourceWrite.workspace_id, model: stored.models['native-management-model'].model, apiKeyReference, edit: envelope.data.edit });
  const physicalConfig = path.join(workspace, '.bkyd/workspace.jsonc');
  const physicalText = await readFile(physicalConfig, 'utf8');
  assert(physicalText.includes('native-management-model-saved'), `目标工作区配置文件未保存：${physicalConfig}`);
  result.physicalSource = { path: physicalConfig, sha256: createHash('sha256').update(physicalText).digest('hex') };
  result.phase = 'saved-clean';
  await host.reload();
  await expect(page.getByTestId("workspace-navigation-root-drop-target")).toBeVisible({ timeout: 30_000 });
  result.phase = 'reopened';
  await command('backyard.settings.modelsProviders', location, providerId, 'native-management-model');
  await expect(modelName()).toHaveValue('native-management-model-saved');
  const reloaded = await readSource();
  const reloadedProvider = reloaded.data.source_effective.llm.providers[providerId];
  assert.equal(reloadedProvider.models['native-management-model'].model, 'native-management-model-saved');
  result.backendValues.push({ requestId: reloaded.request_id, gatewayId: owner.gateway_id,
    workspaceId: owner.workspace_id, model: reloadedProvider.models['native-management-model'].model });
  result.recoveredOwner = owner;
  assert.equal(result.writes.length, 1, '保存仅一次提交，重启不能重放写入');
  await host.leave();
  result.phase = 'complete';
} catch (error) { failure = error; result.error = error?.stack ?? String(error); }
finally {
  try { await run.close(); }
  catch (error) { failure ??= error; result.closeError = error?.stack ?? String(error); }
  result.phase = failure ? 'failed' : result.phase;
  await writeFile(resultPath, JSON.stringify(result, null, 2) + '\n');
}
if (failure) throw failure;
