import { spawnSync } from 'node:child_process';
import { writeFile } from 'node:fs/promises';
import { join } from 'node:path';
import { chromium } from 'playwright';
import { expect } from 'playwright/test';
import { TestRunContext } from '../../../harness/js/run-context.mjs';
import { planChatCalls, testControl } from '../../../support/e2e_control/browser_client.mjs';

const baseURL = process.env.BACKYARD_BROWSER_BASE_URL;
const cdpPort = process.env.BACKYARD_BROWSER_CDP_PORT;
const artifact = name => join(process.env.BACKYARD_BROWSER_ARTIFACT_ROOT, name);
const run = TestRunContext.fromTestFile('tests/integration/clients/web/test_assisted_settings.py');
const evidence = { phase: 'launch', sessions: [], operations: [], approvalPosts: 0, planned: [], errors: [] };
let page, failure;
try {
  const browser = await chromium.launch({ executablePath: process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH,
    args: ['--no-sandbox', '--disable-dev-shm-usage', `--remote-debugging-port=${cdpPort}`] });
  run.addCleanup('Chromium', () => browser.close());
  page = await browser.newPage({ viewport: { width: 1280, height: 860 } });
  page.on('pageerror', error => evidence.errors.push(String(error)));
  await page.goto(baseURL, { waitUntil: 'domcontentloaded' });
  await expect(page.locator('.native-session-navigation')).toBeVisible({ timeout: 30_000 });

  const command = (id, ...args) => page.evaluate(({ id, args }) => globalThis.workbench.commands.executeCommand(id, ...args), { id, args });
  const api = (path, body, headers = {}, target = page, method = body === undefined ? 'GET' : 'POST') => target.evaluate(async ({ path, body, headers, method }) => {
    const token = (await (await fetch('/api/gateway/auth/local-credential')).json()).data.token;
    const started = performance.now();
    const response = await fetch(path, {
      method,
      headers: { 'Content-Type': 'application/json', 'X-Local-Token': token, ...headers },
      body: body === undefined ? undefined : JSON.stringify(body),
    });
    const raw = await response.text();
    const envelope = JSON.parse(raw);
    if (!response.ok || envelope.code !== 0) throw new Error(JSON.stringify({ path, status: response.status, envelope }));
    return { data: envelope.data, elapsedMs: performance.now() - started, bytes: new TextEncoder().encode(raw).length,
      requestId: response.headers.get('X-Request-ID') };
  }, { path, body, headers, method });
  const { data: { active_workspace: owner } } = await api('/api/gateway/workspaces');
  const headers = { 'X-Backyard-Target-Gateway-Id': owner.gateway_id, 'X-Backyard-Workspace-Id': owner.workspace_id };
  const chooseTheme = async (name, scheme) => {
    const operation = command('workbench.action.selectTheme');
    await page.locator('.quick-input-widget input').fill(name);
    await page.locator('.quick-input-list .monaco-list-row').filter({ hasText: name }).first().click();
    await operation;
    await expect(page.locator('.monaco-workbench')).toHaveClass(new RegExp(`(?:^| )${scheme}(?: |$)`));
  };
  const checkContrast = async (name, selector = '.backyard-react-surface >> .composer-tool-approvals .settings-approval') => {
    await page.mouse.move(4, 4);
    const contrast = spawnSync('bun', ['run', 'check:theme-contrast', '--', page.url(), '--cdp',
      `http://127.0.0.1:${cdpPort}`, '--selector', selector], {
      encoding: 'utf8', timeout: 18_000, stdio: ['ignore', 'pipe', 'pipe'],
    });
    await writeFile(artifact(`contrast-${name}.log`), contrast.stdout + contrast.stderr);
    expect(contrast.status).toBe(0);
    expect(contrast.stdout).toMatch(/已判定 [1-9]\d* 项，警告 0 项/);
    await page.screenshot({ path: artifact(`${name}.png`) });
  };

  const source = async () => (await api('/api/v1/config/sources/workspace_root_mutable_override', undefined, headers)).data;
  const second = process.env.BACKYARD_BROWSER_SCENARIO === 'new-provider';
  const explicit = process.env.BACKYARD_BROWSER_SCENARIO === 'explicit-approval';
  page.on('request', request => {
    if (request.method() === 'POST' && new URL(request.url()).pathname.endsWith('/approvals')) evidence.approvalPosts++;
  });
  const plan = second ? 'daily' : 'naming';
  const location = { version: 2, gateway_id: owner.gateway_id,
    workspace_id: owner.workspace_id, source_key: 'workspace_root_mutable_override', name: '设置验收' };
  let original = await source();
  const model = 'browser-chat-tool-loop-stub';
  const url = process.env.BACKYARD_BROWSER_MODEL_ENDPOINT;
  const send = async (question, responses) => {
    const { data: session } = await api('/api/v1/sessions', { agent_id: 'default' }, headers);
    const { session_id: sessionId, thread_id: threadId } = session;
    evidence.sessions.push(sessionId);
    const planned = await planChatCalls(sessionId, threadId, responses, model, url);
    evidence.planned.push(...planned);
    await command('_workbench.open', 'backyard://' + owner.gateway_id + '/workspace/' + owner.workspace_id
      + '/resources/session/' + sessionId + '/threads/' + threadId);
    const thread = page.locator('.backyard-thread[data-thread-id="' + threadId + '"]');
    const input = thread.getByTestId('composer-input');
    await expect(input).toBeEditable({ timeout: 30000 });
    await input.fill(question);
    const accepted = page.waitForResponse(response => response.url().endsWith('/threads/' + threadId + '/messages')
      && response.request().method() === 'POST');
    await thread.getByTestId('composer-send').click();
    const receipt = await accepted;
    expect(receipt.ok()).toBe(true);
    if (second) expect(receipt.request().headers()['x-backyard-client-channel']).toMatch(/^[a-f0-9]{64}$/);
    return { thread, planned, job: (await receipt.json()).data.job_id };
  };
  const steps = second ? ['provider', 'credential', 'apply'] : explicit ? ['reject', 'approve'] : ['apply'];
  for (const step of steps) {
    const creating = step === 'provider';
    const binding = step === 'credential';
    const activate = step === 'apply' || step === 'approve';
    evidence.phase = step;
    // 受控回放使用正式身份工厂的下一次预览 ID，审批和配置服务仍绑定真实调用。
    const previewId = await testControl({ action: 'next_uuid', namespace: 'settings_preview' });
    const tool = (id, name, args) => ({ label: id, calls: [{ id, name: 'invoke_extension_tool',
      arguments: { tool_name: name, arguments: args } }] });
    const preview = 'preview-' + step;
    const reply = binding ? '请本人在服务商设置中选择凭据。' : step === 'reject' ? '已取消设置变更。' : '设置提交已结算。';
    const change = binding ? { model_action: { action: 'credential', provider_id: 'secondary' } } : creating ? {
      fields: {
        '/profiles/secondary': { extends: 'context:workspace', settings: { model_options: {
          endpoint: url.replace('/chat/completions', ''), api_key: '', custom_llm_provider: 'openai', api_mode: { protocol: 'chat_completions' },
        } } },
        '/llm/providers/secondary': { name: '第二服务', config_ref: '#/profiles/secondary',
          models: { small: { model: 'secondary-naming', config_ref: 'context:provider/secondary' } } },
        '/llm/model_plans/daily': { name: '日常方案', primary: { provider_id: 'secondary', model_id: 'small' } },
      },
    } : { fields: { '/agents/default/derived_tasks/session_naming/automatic/enabled': true,
      '/agents/default/derived_tasks/session_naming/automatic/model_plan_id': plan } };
    const { thread, planned, job } = await send(binding ? '请为第二服务绑定凭据。' : creating ? '建立第二服务和日常方案，等我绑定密钥。'
      : '只为当前工作区开启后台自动命名，选择方案 ' + plan, [
      tool(preview, 'preview_settings', change),
      tool('apply-' + step, 'apply_settings', { preview_id: previewId }),
      ...(activate ? [tool('read-after-apply', 'read_settings', { domain: 'task', identity: 'automatic' })] : []),
      { label: 'result-' + step, text: reply },
    ]);
    if (activate) evidence.readbackRequest = planned.at(-1);
    evidence.operations.push({ step, previewId, preview, apply: planned[1], result: planned[2] });
    if (explicit) {
      const decision = step;
      const trigger = thread.locator('.composer [data-status-section="approval"]');
      await expect(trigger).toBeVisible({ timeout: 60000 });
      await trigger.press('Enter');
      const form = thread.locator('.composer-tool-approvals');
      const fields = form.locator('.settings-approval dd');
      await expect(fields).toHaveCount(6, { timeout: 30000 });
      await expect(fields.nth(0)).toContainText(owner.workspace_id);
      await expect(fields.nth(2)).toContainText('automatic');
      await expect(fields.nth(3)).toContainText(plan);
      await expect(fields.nth(4)).toContainText('最新用户消息');
      await expect(fields.nth(4)).toContainText(new URL(url).origin);
      const select = form.getByLabel('操作决定');
      expect(await select.locator('option').evaluateAll(options => options.map(option => option.value))).toEqual(['', 'approve', 'reject']);
      expect((await source()).jsonc).toBe(original.jsonc);
      if (decision === 'approve') {
        for (const [theme, scheme, width] of [['Dark Modern', 'vs-dark', 1280], ['Light Modern', 'vs', 840]]) {
          await chooseTheme(theme, scheme);
          await page.setViewportSize({ width, height: 860 });
          if (!(await form.isVisible())) await trigger.click();
          await expect(fields.first()).toBeVisible();
          await checkContrast(scheme);
          expect(await form.evaluate(node => node.scrollWidth <= node.clientWidth + 1)).toBe(true);
        }
      }
      await select.press('ArrowDown');
      if (decision === 'reject') await page.keyboard.press('ArrowDown');
      await expect(select).toHaveValue(decision);
      await page.keyboard.press('Tab');
      if (decision === 'reject') {
        await expect(form.getByRole('textbox')).toBeFocused();
        await page.keyboard.press('Tab');
      }
      await expect(form.getByRole('button', { name: '提交审批决定', exact: true })).toBeFocused();
      const submitted = page.waitForResponse(response => response.url().endsWith('/jobs/' + job + '/approvals')
          && response.request().method() === 'POST');
      await page.keyboard.press('Enter');
      const response = await submitted;
      expect(response.status()).toBe(200);
      expect(response.request().postDataJSON().responses[0].decisions[0].type).toBe(decision);
    }
    await expect(thread.getByText(reply, { exact: true })).toBeVisible({ timeout: 30000 });
    if (step === 'reject' || binding) expect((await source()).jsonc).toBe(original.jsonc);
    if (creating) original = await source();
    if (binding) {
      const quick = page.locator('.quick-input-widget');
      await expect(quick).not.toBeVisible();
      await expect(page.locator('.monaco-dialog-box')).not.toBeVisible();
      evidence.phase = 'manual-credential';
      await command('backyard.settings.modelsProviders', location, 'secondary');
      const form = page.locator('.configuration-entities[data-definition-kind="providers"]');
      const connection = form.locator('.configuration-provider-connection');
      await expect(connection).toBeVisible();
      if (!(await connection.evaluate(node => node.open))) await connection.locator(':scope > summary').click();
      const setKey = form.getByRole('button', { name: '设置 API 密钥', exact: true }).first();
      await setKey.click();
      await quick.locator('.monaco-list-row').filter({ hasText: '新建凭据' }).click();
      const name = quick.locator('input').first();
      await expect(name).toBeFocused();
      await name.fill('命名验收密钥');
      await name.press('Enter');
      const password = quick.locator('input[type="password"]');
      await expect(password).toBeFocused();
      const created = page.waitForResponse(response => response.request().method() === 'POST'
        && new URL(response.url()).pathname === '/api/gateway/secrets');
      await password.fill('test-secret-secondary-naming');
      await password.press('Enter');
      const key = (await (await created).json()).data.item;
      expect(key.bindings).toContainEqual(expect.objectContaining({ purpose: 'model', provider_id: 'secondary',
        target: url.replace('/chat/completions', '') }));
      expect((await source()).jsonc).toBe(original.jsonc);
      const write = page.waitForResponse(response => response.request().method() === 'PUT'
        && new URL(response.url()).pathname === '/api/v1/config/sources/' + location.source_key);
      await form.getByRole('button', { name: '保存来源', exact: true }).click();
      const saved = await write;
      expect(saved.status()).toBe(200);
      expect((await saved.json()).data.edit.source_saved).toBe(true);
      original = await source();
      expect(original.jsonc).toContain('secret:' + key.id);
      expect(original.jsonc).not.toContain('test-secret-secondary-naming');
      const endpoint = '/api/v1/config/sources/' + location.source_key + '/definition-sync';
      const catalog = await api(endpoint, undefined, headers);
      const exported = await api(endpoint + '?item=providers/secondary&source_revision=' + catalog.data.source_revision, undefined, headers);
      expect(exported.data.definitions.providers.secondary.models.small.model).toBe('secondary-naming');
      expect(JSON.stringify(exported.data)).not.toContain(key.id);
      expect(JSON.stringify(exported.data)).not.toContain('test-secret-secondary-naming');
      expect(original.effective.llm.model_plans.daily.primary).toMatchObject({ provider_id: 'secondary', model_id: 'small' });
    }
  }
  expect(evidence.approvalPosts).toBe(explicit ? 2 : 0);
  evidence.phase = 'effective';
  const saved = await source();
  const expected = structuredClone(original.effective);
  expected.agents.default.derived_tasks ??= {};
  expected.agents.default.derived_tasks.session_naming ??= {};
  expected.agents.default.derived_tasks.session_naming.automatic = { enabled: true, model_plan_id: plan };
  expect(saved.effective).toEqual(expected);
  evidence.revision = saved.active_revision;
  const title = '隔离目录检查';
  const { thread } = await send('请检查隔离目录', [
    { label: 'automatic-name', origin: 'internal', text: title, model: second ? 'secondary-naming' : model },
    { label: 'normal-chat', origin: 'turn', text: '目录检查完毕。' },
  ]);
  await expect(thread.getByText('目录检查完毕。', { exact: true })).toBeVisible({ timeout: 30000 });
  await expect(page.locator('.native-session-navigation').getByText(title, { exact: true })).toBeVisible();
  evidence.phase = 'settings';
  await command('backyard.settings.agents', location, 'default');
  const agent = page.locator('.configuration-entities[data-definition-kind="agents"]');
  const derived = agent.locator('details').filter({ has: page.getByText('派生任务', { exact: true }) });
  await expect(derived).toBeVisible();
  if (!(await derived.evaluate(element => element.open))) await derived.locator('summary').first().click();
  await expect(derived.getByRole('checkbox', { name: '自动命名新会话', exact: true })).toBeChecked();
  await expect(derived.getByRole('checkbox', { name: '在改名时生成建议', exact: true })).not.toBeChecked();
  await expect(derived).toContainText(second ? '日常方案' : '专用命名方案');
  evidence.phase = 'done';
  expect(evidence.errors).toEqual([]);
} catch (error) {
  failure = error;
  if (page && !page.isClosed()) await page.screenshot({ path: artifact('failed.png') });
} finally {
  await writeFile(artifact('browser-result.json'), JSON.stringify(evidence, null, 2));
  await run.close();
}
if (failure) throw failure;
