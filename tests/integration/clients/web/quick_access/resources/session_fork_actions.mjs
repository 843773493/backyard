// Integration：真实 Gateway／Backend、正式 Workbench、目录 Provider 和 fork writer。
import { execFile } from 'node:child_process';
import { mkdtemp, readFile, writeFile } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { dirname, join } from 'node:path';
import { promisify } from 'node:util';
import { chromium } from 'playwright';
import { expect } from 'playwright/test';
import { TestRunContext } from '../../../../../harness/js/run-context.mjs';
import { testControl } from '../../../../../support/e2e_control/browser_client.mjs';
import { newOperationId } from '../../../../../support/operation_ids.mjs';

const required = name => {
  if (!process.env[name]) throw new Error(`Session 分支验收缺少 ${name}`);
  return process.env[name];
};
const base = required('BACKYARD_BROWSER_BASE_URL');
const output = required('BACKYARD_BROWSER_RESULT_PATH');
const screenshot = required('BACKYARD_BROWSER_SCREENSHOT_PATH');
const run = TestRunContext.fromTestFile('tests/integration/clients/web/quick_access/resources/test_session_fork_actions.py');
const result = { classification: 'Integration', phase: 'initialize', pageErrors: [], requests: [], sourcePointReceipts: [],
  forkWrites: [], messageWrites: [], threadCandidateCancel: false, sessionCandidateCancel: false, navigationCancel: false,
  fullRolloutCopy: false, childThreadF1UsesExactSource: false,
  boundary: '真实 Gateway／Backend／Workbench 和目录 writer；仅由 model_stream 回放准备包含并行工具的来源历史' };
const pendingReceipts = [], receiptErrors = [], requestRecords = new WeakMap();
let page, browser, failure;

try {
  const contrast = process.env.BACKYARD_FORK_CONTRAST === '1';
  const profile = await mkdtemp(join(tmpdir(), 'session-fork-'));
  browser = await chromium.launchPersistentContext(profile, {
    executablePath: required('PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH'), headless: true,
    viewport: { width: 1700, height: 1080 },
    args: ['--no-sandbox', '--disable-dev-shm-usage', ...(contrast ? ['--remote-debugging-port=0'] : [])],
  });
  run.addCleanup('Session 分支 Chromium', () => browser.close());
  page = browser.pages()[0];
  await page.context().grantPermissions(['clipboard-read', 'clipboard-write']);
  page.setDefaultTimeout(20_000);
  page.on('pageerror', cause => result.pageErrors.push(String(cause)));
  page.on('request', request => {
    const url = new URL(request.url()), path = url.pathname, method = request.method();
    if (!path.startsWith('/api/')) return;
    const record = { phase: result.phase, path, query: url.search, method,
      body: method === 'GET' ? undefined : request.postDataJSON() };
    result.requests.push(record);
    if (path === '/api/v1/session-catalog/children' && request.headers()['cache-control'] === 'no-cache'
      || /\/fork-source-point$/.test(path) || /\/fork-context$/.test(path) && method === 'POST') {
      requestRecords.set(request, record);
    }
    if (/\/fork-context$/.test(path) && method === 'POST') result.forkWrites.push(record);
    if (/\/threads\/[^/]+\/messages$/.test(path) && method === 'POST') result.messageWrites.push(record);
  });
  page.on('requestfinished', request => {
    const record = requestRecords.get(request);
    if (!record) return;
    pendingReceipts.push((async () => {
      const response = await request.response(), body = await response.json();
      record.receipt = { status: response.status(), requestId: body.request_id,
        header: response.headers()['x-request-id'], data: body.data, detail: body.detail, finishedAtMs: performance.now(),
        elapsedMs: request.timing().responseEnd };
      if (/\/fork-source-point$/.test(record.path)) result.sourcePointReceipts.push(record);
    })().catch(cause => receiptErrors.push(String(cause))));
  });

  await page.goto(base, { waitUntil: 'domcontentloaded' });
  await expect(page.locator('.native-session-navigation')).toBeVisible({ timeout: 30_000 });
  const api = (path, owner, body) => page.evaluate(async ({ path, owner, body }) => {
    const credential = await (await fetch('/api/gateway/auth/local-credential')).json();
    const response = await fetch(path, { method: body === undefined ? 'GET' : 'POST',
      body: body === undefined ? undefined : JSON.stringify(body),
      headers: { 'X-Local-Token': credential.data.token, 'Content-Type': 'application/json', ...(owner ? {
        'X-Backyard-Target-Gateway-Id': owner.gateway_id, 'X-Backyard-Workspace-Id': owner.workspace_id,
      } : {}) } });
    const payload = await response.json(), header = response.headers.get('X-Request-ID');
    if (!response.ok || !payload.request_id || payload.request_id !== header) {
      throw new Error(JSON.stringify({ path, status: response.status, payload, header }));
    }
    return payload.data;
  }, { path, owner, body });
  const command = (id, ...args) => page.evaluate(({ id, args }) =>
    globalThis.workbench.commands.executeCommand(id, ...args), { id, args });
  const health = await api('/api/gateway/health');
  const registered = await api('/api/gateway/workspaces?check_health=false');
  const owner = registered.active_workspace;
  expect(owner.gateway_id).toBe(health.gateway_id);
  expect((await api('/api/v1/workspace', owner)).workspace_id).toBe(owner.workspace_id);
  result.owner = owner;
  const interactions = JSON.parse(required('BACKYARD_THREAD_FORK_INTERACTIONS'));

  result.phase = 'create-sessions';
  const alpha = await api('/api/v1/sessions', owner, { title: 'Quick Session Alpha' });
  const beta = await api('/api/v1/sessions', owner, { title: 'Quick Session Beta' });
  const alphaMain = await api(`/api/v1/sessions/${alpha.session_id}/main-thread`, owner);
  const betaMain = await api(`/api/v1/sessions/${beta.session_id}/main-thread`, owner);
  result.alphaSessionId = alpha.session_id; result.betaSessionId = beta.session_id;
  result.alphaMainThreadId = alphaMain.thread_id; result.mainThreadId = betaMain.thread_id;
  const publicThreadUri = (sessionId, threadId) =>
    `backyard://${owner.gateway_id}/workspace/${owner.workspace_id}/resources/session/${sessionId}/threads/${threadId}`;
  result.phase = 'create-history';
  await testControl({ action: 'plan_model', session_id: beta.session_id,
    thread_id: betaMain.thread_id, interactions });
  const accepted = await api(`/api/v1/sessions/${beta.session_id}/threads/${betaMain.thread_id}/messages`, owner,
    { operation_id: newOperationId(), message: { content: '为 Session fork 验收创建真实来源消息。' }, run: {} });
  await expect.poll(async () => {
    const job = await api(`/api/v1/jobs/${accepted.job_id}`, owner);
    if (['failed', 'cancelled', 'timed_out', 'execution_lost'].includes(job.status)) throw new Error(JSON.stringify(job));
    return job.status;
  }, { timeout: 45_000 }).toBe('completed');
  result.modelJobId = accepted.job_id;
  const tasksPath = '/api/v1/persistent-tasks';
  const originalTask = await api(tasksPath, owner, {
    idempotency_key: newOperationId(),
    configuration: {
      name: '分支自动化验收',
      trigger: { type_id: 'builtin.execution_end', version: '1', timezone: 'UTC',
        source_uri: publicThreadUri(beta.session_id, betaMain.thread_id) },
      condition: { type_id: 'builtin.always', version: '1' },
      context: { type_id: 'builtin.literal', version: '1', mode: 'event', content: '分支验收上下文' },
      action: { type_id: 'builtin.runtime_source', version: '1', delivery_mode: 'context_only',
        queue_dispatch_policy: 'after_execution', target_uri: publicThreadUri(beta.session_id, betaMain.thread_id) },
    },
  });
  await command('_workbench.open', publicThreadUri(alpha.session_id, alphaMain.thread_id));
  await expect(page.locator(`section.backyard-thread[data-session-id="${alpha.session_id}"][data-thread-id="${alphaMain.thread_id}"] textarea[data-testid="composer-input"]`))
    .toBeEnabled({ timeout: 30_000 });

  const quick = page.locator('.quick-input-widget'), input = quick.locator('input').first();
  const dialog = page.getByRole('dialog', { name: '创建上下文分支', exact: true });
  const advanced = dialog.locator('details').filter({ hasText: '高级' });
  const treeRow = page.getByTestId(`catalog-node-${JSON.stringify([owner.gateway_id, owner.workspace_id])}-${beta.session_id}`);
  const forkReads = () => result.sourcePointReceipts.filter(item => item.phase === result.phase);
  const forkWrites = () => result.forkWrites.filter(item => item.phase === result.phase);
  const sourceUriIn = items => items.at(-1)?.receipt?.data?.source_uri;
  const sessionPick = async () => {
    await command('workbench.action.quickOpen', 'session Quick Session Beta');
    await expect(input).toHaveValue('session Quick Session Beta');
    const row = quick.getByRole('option', { name: /Quick Session Beta/ }).filter({ hasText: 'Quick Session Beta' });
    await expect(row).toBeVisible();
    await row.hover();
    return row;
  };
  const cancelDialog = async () => {
    await expect(dialog).toBeVisible();
    await dialog.getByRole('button', { name: '取消', exact: true }).click();
    await expect(dialog).toBeHidden();
  };

  const forkFromTree = async () => {
    await treeRow.click({ button: 'right' });
    await page.getByRole('menuitem', { name: '从上下文创建分支', exact: true }).click();
  };
  result.phase = 'navigation-cancel';
  await forkFromTree();
  await expect(dialog).toBeVisible();
  await expect.poll(() => forkReads().length).toBe(1);
  expect(forkReads()[0].path).toContain(beta.session_id);
  expect(new URLSearchParams(forkReads()[0].query).has('thread_id')).toBe(false);
  await expect(dialog.getByLabel('复制范围', { exact: true })).toBeEnabled();
  await expect(dialog.getByLabel('目标名称', { exact: true })).toHaveValue('Quick Session Beta-1');
  await expect(advanced).not.toHaveAttribute('open');
  await expect(dialog.locator('.fork-boundary')).toContainText('用于分支验收的来源消息');
  await page.screenshot({ path: join(dirname(output), 'session-fork-default.png') });
  const destination = dialog.locator('details').filter({ hasText: '选择位置' });
  const destinationReads = () => result.requests.filter(item => item.phase === result.phase
    && item.path === '/api/v1/session-catalog/children' && item.query === '?limit=100');
  expect(destinationReads()).toHaveLength(0);
  await destination.locator('summary').click();
  const workspaceTrigger = destination.getByRole('button', { name: /^工作区 · / });
  await workspaceTrigger.click();
  const workspaceMenu = dialog.locator('.backyard-search-dropdown');
  await expect(workspaceMenu.getByRole('listbox')).toBeFocused();
  await expect(workspaceMenu.getByRole('option', { selected: true })).toBeVisible();
  await page.screenshot({ path: join(dirname(output), 'session-fork-workspace-menu.png') });
  await page.keyboard.press('Escape');
  await expect(dialog).toBeVisible();
  await expect(workspaceTrigger).toBeFocused();
  await destination.getByRole('button', { name: 'Quick Session Beta', exact: true }).click();
  await expect.poll(() => destinationReads()[0]?.receipt?.data.sync.source).toBe('authoritative');
  expect(destinationReads()).toHaveLength(1);
  await expect(destination.locator('summary')).toContainText('Quick Session Beta');
  await cancelDialog();
  expect(forkWrites()).toEqual([]); result.navigationCancel = true;

  result.phase = 'full-rollout-copy';
  await page.setViewportSize({ width: 460, height: 660 });
  const sidebarToggle = page.getByRole('button', { name: /切换主侧栏/ });
  await expect(treeRow).toBeHidden();
  await sidebarToggle.click();
  await expect(treeRow).toBeVisible();
  await forkFromTree();
  await expect(dialog).toBeVisible();
  await expect(dialog.getByLabel('复制范围', { exact: true })).toBeEnabled();
  const taskSection = dialog.locator('details').filter({ hasText: '任务' });
  await expect(taskSection).not.toHaveAttribute('open');
  await expect(taskSection.locator('summary')).toContainText('不复制');
  await expect(dialog.getByText('所选历史位置：', { exact: false })).toBeHidden();
  expect(result.requests.filter(item => item.phase === result.phase && item.path === tasksPath)).toEqual([]);
  await taskSection.locator('summary').click();
  const taskChoice = dialog.getByRole('checkbox', { name: originalTask.configuration.name, exact: true });
  await expect(taskChoice).not.toBeChecked();
  await taskChoice.check();
  await expect(taskChoice).toBeChecked();
  await expect(dialog.getByRole('button', { name: '创建分支', exact: true })).toBeInViewport();
  await page.screenshot({ path: join(dirname(output), 'session-fork-compact.png') });
  await page.setViewportSize({ width: 1700, height: 1080 });
  await dialog.getByLabel('目标名称', { exact: true }).fill('Fork for progress check');
  await advanced.locator('summary').click();
  await dialog.getByRole('textbox', { name: /^分支补充说明/ }).fill('只分析进度。');
  await taskSection.locator('summary').click();
  const sourcePointCount = result.sourcePointReceipts.length;
  const copyRange = dialog.getByLabel('复制范围', { exact: true });
  await copyRange.selectOption('before_selected_message');
  await expect(copyRange).toHaveAttribute('title', /排除该条消息/);
  await expect.poll(() => forkReads().find(item => item.receipt?.data?.resource_anchor_mode === 'before')
    ?.receipt.data.resource_mode).toBe('view_prefix_fork');
  await copyRange.selectOption('full_rollout_copy');
  await expect.poll(() => result.sourcePointReceipts.filter(item => item.phase === result.phase
    && new URLSearchParams(item.query).get('mode') === 'full_rollout_copy').length).toBe(1);
  await expect(dialog.getByRole('button', { name: '创建分支', exact: true })).toBeEnabled();
  // 丢失已提交 fork 的响应，重试命中同一分支与任务副本。
  await page.route(`**/api/v1/sessions/${beta.session_id}/fork-context`, async route => {
    const response = await route.fetch();
    expect(response.status()).toBe(200);
    await route.abort('failed');
  }, { times: 1 });
  await dialog.getByRole('button', { name: '创建分支', exact: true }).click();
  const retryTasks = dialog.getByRole('button', { name: '重试原请求', exact: true });
  await expect(retryTasks).toBeEnabled({ timeout: 60_000 });
  await retryTasks.click();
  await expect(dialog).toBeHidden({ timeout: 60_000 });
  await expect.poll(() => forkWrites().length).toBe(2, { timeout: 60_000 });
  await expect.poll(() => forkWrites()[1]?.receipt?.status).toBe(200);
  const [firstWrite, committedWrite] = forkWrites();
  const child = committedWrite.receipt.data;
  expect(firstWrite.body).toEqual(committedWrite.body);
  expect(committedWrite.body).toMatchObject({ mode: 'full_rollout_copy', anchor_item_id: null,
    creation_kind: 'new_child_thread', source_view_id: expect.any(String), source_view_revision: expect.any(Number),
    branch_context: { instructions: '只分析进度。' },
    persistent_task_ids: [originalTask.task_id] });
  expect(committedWrite.body.source_uri).toContain(`/resources/session/${beta.session_id}/threads/${betaMain.thread_id}`);
  expect(committedWrite.receipt).toMatchObject({ status: 200, requestId: committedWrite.receipt.header });
  expect(child.session.session_id).toBe(beta.session_id);
  expect(child.thread_id).toBeTruthy();
  const copies = (await api(`${tasksPath}?session_id=${beta.session_id}`, owner)).items;
  expect(copies).toHaveLength(2);
  expect(copies.find(task => task.task_id === originalTask.task_id)).toMatchObject({
    lifecycle: 'active', configuration: { action: { target_uri: publicThreadUri(beta.session_id, betaMain.thread_id) } },
  });
  expect(copies.find(task => task.task_id !== originalTask.task_id)).toMatchObject({
    lifecycle: 'paused', tokens_used: 0, time_used_seconds: 0,
    configuration: { name: originalTask.configuration.name,
      trigger: { source_uri: publicThreadUri(beta.session_id, child.thread_id) },
      action: { target_uri: publicThreadUri(beta.session_id, child.thread_id) } },
  });
  const taskWrites = result.requests.filter(item => item.path === tasksPath && item.phase === result.phase && item.method === 'POST');
  expect(taskWrites).toHaveLength(0);
  result.childThreadId = child.thread_id;
  await expect(page.locator(`section.backyard-thread[data-session-id="${beta.session_id}"][data-thread-id="${child.thread_id}"] textarea[data-testid="composer-input"]`))
    .toBeEnabled({ timeout: 30_000 });
  await expect(page.getByRole('tab', { name: /Fork for progress check/ })).toBeVisible();
  expect(sourcePointCount).toBeGreaterThan(0);
  result.fullRolloutCopy = true;
  result.persistentTaskCopy = true;

  result.phase = 'thread-candidate-cancel';
  await command('workbench.action.quickOpen', 'thread Quick Session Beta');
  await expect(input).toHaveValue('thread Quick Session Beta');
  const unopenedMain = quick.getByRole('option', { name: new RegExp(betaMain.thread_id) });
  await expect(unopenedMain).toBeVisible();
  await unopenedMain.hover();
  await expect(unopenedMain.getByRole('button', { name: '从最近打开中移除', exact: true })).toHaveCount(0);
  await unopenedMain.getByRole('button', { name: '创建上下文分支', exact: true }).click();
  await expect(dialog).toBeVisible();
  await expect.poll(() => forkReads().length).toBe(1);
  expect(forkReads()[0].query).toContain(`thread_id=${betaMain.thread_id}`);
  expect(sourceUriIn(forkReads())).toContain(`/threads/${betaMain.thread_id}`);
  await cancelDialog();
  expect(forkWrites()).toEqual([]); result.threadCandidateCancel = true;

  result.phase = 'session-candidate-cancel';
  const row = await sessionPick();
  await row.getByRole('button', { name: '创建上下文分支', exact: true }).click();
  await expect(dialog).toBeVisible();
  await expect.poll(() => forkReads().length).toBe(1);
  expect(forkReads()[0].path).toContain(beta.session_id);
  expect(new URLSearchParams(forkReads()[0].query).has('thread_id')).toBe(false);
  expect(sourceUriIn(forkReads())).toContain(`/resources/session/${beta.session_id}/threads/${betaMain.thread_id}`);
  await cancelDialog();
  expect(forkWrites()).toEqual([]); result.sessionCandidateCancel = true;

  result.phase = 'child-thread-f1';
  await command('_workbench.open', publicThreadUri(beta.session_id, child.thread_id));
  await expect(page.locator(`section.backyard-thread[data-session-id="${beta.session_id}"][data-thread-id="${child.thread_id}"] textarea[data-testid="composer-input"]`))
    .toBeEnabled({ timeout: 30_000 });
  await command('workbench.action.showCommands');
  await input.fill('>创建上下文分支');
  const f1Action = quick.getByRole('option').filter({ hasText: '创建上下文分支…' });
  await expect(f1Action).toHaveCount(1);
  await f1Action.click();
  await expect(dialog).toBeVisible();
  await expect.poll(() => forkReads().length).toBe(1);
  expect(new URLSearchParams(forkReads()[0].query).get('thread_id')).toBe(child.thread_id);
  expect(sourceUriIn(forkReads())).toContain(`/threads/${child.thread_id}`);
  await expect(dialog.getByLabel('目标名称', { exact: true })).toHaveValue('Fork for progress check-1');
  await cancelDialog();
  expect(forkWrites()).toEqual([]);
  result.childThreadF1UsesExactSource = true;

  result.phase = 'jump-to-fork-source';
  await page.getByRole('button', { name: '跳转到来源', exact: true }).click();
  await expect(page.locator(`section.backyard-thread[data-session-id="${beta.session_id}"][data-thread-id="${betaMain.thread_id}"] textarea[data-testid="composer-input"]`))
    .toBeEnabled({ timeout: 30_000 });

  const sourcePane = page.locator(`section.backyard-thread[data-session-id="${beta.session_id}"][data-thread-id="${betaMain.thread_id}"]`);
  result.phase = 'code-toolbar';
  const codeBlock = sourcePane.locator('.chat-code-block');
  await expect(codeBlock).toContainText('python');
  const wrap = codeBlock.getByRole('button', { name: '自动换行', exact: true });
  await wrap.hover();
  await expect(page.getByRole('tooltip').filter({ hasText: '自动换行' })).toBeVisible();
  await wrap.click();
  await expect(codeBlock.locator('pre')).toHaveCSS('white-space', 'pre-wrap');
  await codeBlock.getByRole('button', { name: '复制代码', exact: true }).click();
  await expect.poll(() => page.evaluate(() => navigator.clipboard.readText())).toBe("print('branch')\n");

  const sourceMessage = '为 Session fork 验收创建真实来源消息。';
  const sourceBubble = sourcePane.locator('.chat-turn[data-root-logical-item-ordinal] .chat-user-bubble')
    .filter({ hasText: sourceMessage });
  result.phase = 'quick-child-thread';
  await sourceBubble.click({ button: 'right' });
  await page.getByRole('menuitem', { name: '分支到子线程', exact: true }).click({ delay: 120 });
  await expect.poll(() => forkWrites()[0]?.receipt?.status, { timeout: 60_000 }).toBe(200);
  const quickChild = forkWrites()[0].receipt.data;
  expect(forkWrites()[0].body.branch_context).toEqual({});
  expect(forkWrites()[0].body).not.toHaveProperty('relationship');
  expect(quickChild.creation_kind).toBe('new_child_thread');
  expect(quickChild.title).toBe('Quick Session Beta-2');
  expect(quickChild.session.session_id).toBe(beta.session_id);
  expect(quickChild.thread_id).not.toBe(betaMain.thread_id);
  await expect(page.locator(`section.backyard-thread[data-thread-id="${quickChild.thread_id}"]`)
    .getByTestId('composer-input')).toBeEditable();
  await command('_workbench.open', publicThreadUri(beta.session_id, betaMain.thread_id));
  await expect(sourcePane.getByTestId('composer-input')).toBeEditable();

  result.phase = 'quick-child-session';
  await sourceBubble.click({ button: 'right' });
  const confirmedAt = performance.now();
  await page.getByRole('menuitem', { name: '分支到子会话', exact: true }).click({ delay: 120 });
  await expect.poll(() => forkWrites()[0]?.receipt?.status, { timeout: 60_000 }).toBe(200);
  const childSession = forkWrites()[0].receipt.data;
  expect(forkWrites()[0].body.branch_context).toEqual({});
  expect(childSession.creation_kind).toBe('new_session_main');
  expect(childSession.session.title).toBe('Quick Session Beta-3');
  expect(childSession.session.session_id).not.toBe(beta.session_id);
  expect(childSession.session.parent_session_id).toBe(beta.session_id);
  const childSessionPane = page.locator(`section.backyard-thread[data-session-id="${childSession.session.session_id}"][data-thread-id="${childSession.thread_id}"]`);
  await expect(childSessionPane.getByTestId('composer-input')).toBeEditable();
  result.quickForkTiming = {
    confirmedToPublishedMs: forkWrites()[0].receipt.finishedAtMs - confirmedAt,
    publishedToEditableComposerMs: performance.now() - forkWrites()[0].receipt.finishedAtMs,
    preflight: forkReads()[0]?.receipt,
  };
  expect(result.quickForkTiming.confirmedToPublishedMs).toBeLessThanOrEqual(60_000);
  expect(result.quickForkTiming.publishedToEditableComposerMs).toBeLessThanOrEqual(2_000);
  await expect(childSessionPane).toContainText(sourceMessage);
  await expect(childSessionPane).not.toContainText('用于分支验收的来源消息。');
  await expect(dialog).toBeHidden();
  result.quickChildSessionId = childSession.session.session_id;

  result.phase = 'reset-fork-number';
  await forkFromTree();
  const targetTitle = dialog.getByLabel('目标名称', { exact: true });
  await expect(targetTitle).toHaveValue('Quick Session Beta-4');
  await expect(advanced).not.toHaveAttribute('open');
  await advanced.locator('summary').click();
  const independentCopy = dialog.getByRole('checkbox', { name: '创建独立副本' });
  await expect(independentCopy).not.toBeChecked();
  await independentCopy.check();
  await dialog.getByRole('checkbox', { name: '从 1 重新编号' }).check();
  await expect(targetTitle).toHaveValue('Quick Session Beta-1');
  await dialog.getByRole('button', { name: '创建分支', exact: true }).click();
  await expect(dialog).toBeHidden({ timeout: 60_000 });
  await expect.poll(() => forkWrites()[0]?.receipt?.data.title).toBe('Quick Session Beta-1');
  expect(forkWrites()[0].body.relationship).toBe('detached');
  await expect(page.getByRole('tab', { name: /Quick Session Beta-1/ })).toBeVisible();
  await forkFromTree();
  await expect(targetTitle).toHaveValue('Quick Session Beta-2');
  await cancelDialog();

  result.phase = 'exact-tool-result';
  await command('_workbench.open', publicThreadUri(beta.session_id, betaMain.thread_id));
  const activity = sourcePane.locator('.chat-thinking').last();
  const toggle = activity.locator(':scope > .chat-process-header > .chat-thinking-toggle');
  await expect(toggle).toBeVisible();
  if (await toggle.getAttribute('aria-expanded') === 'false') await toggle.click();
  for (const group of await activity.locator('.chat-activity-group > button[aria-expanded="false"]').all()) {
    await group.click();
  }
  const tools = activity.locator('.chat-tool-row.is-complete').filter({ hasText: 'search_tools' });
  await expect(tools).toHaveCount(2);
  const resultPoints = await tools.evaluateAll(rows => rows.map(row =>
    JSON.parse(row.dataset.responseSources).find(part => part.kind === 'tool_result')?.source));
  expect(resultPoints.every(point => point?.item_id && Number.isInteger(point.logical_item_ordinal))).toBe(true);
  const firstIndex = resultPoints[0].logical_item_ordinal < resultPoints[1].logical_item_ordinal ? 0 : 1;
  const firstResult = tools.nth(firstIndex);
  const selectedItemId = resultPoints[firstIndex].item_id;
  const create = dialog.getByRole('button', { name: '创建分支', exact: true });
  const openExactFork = async () => {
    await firstResult.click({ button: 'right' });
    await page.getByRole('menuitem', { name: '分支选项…', exact: true }).click({ delay: 120 });
    await expect(create).toBeEnabled();
  };
  if (contrast) {
    const [port] = (await readFile(join(profile, 'DevToolsActivePort'), 'utf8')).split('\n');
    await page.waitForFunction(() => performance.getEntriesByName('code/didHandleExtensionPoint/themes', 'mark').length > 0);
    for (const [themeName, themeClass] of [['Dark Modern', 'vs-dark'], ['Light Modern', 'vs']]) {
      result.phase = `contrast-${themeClass}`;
      const selectTheme = command('workbench.action.selectTheme');
      await expect(input).toBeVisible();
      await input.fill(themeName);
      await quick.locator('.monaco-list-row').filter({ hasText: themeName }).first().click();
      await selectTheme;
      await expect(page.locator('.monaco-workbench').first()).toHaveClass(new RegExp(`(?:^| )${themeClass}(?: |$)`));
      await openExactFork();
      await advanced.locator('summary').click();
      await expect(independentCopy).toBeVisible();
      await page.mouse.move(0, 0);
      const { stdout, stderr } = await promisify(execFile)('bun', ['run', 'check:theme-contrast', '--', page.url(),
        '--cdp', `http://127.0.0.1:${port}`, '--selector', '.monaco-workbench'],
      { timeout: 25_000 });
      await writeFile(join(dirname(output), `contrast-${themeClass}.log`), stdout + stderr);
      await dialog.screenshot({ path: join(dirname(output), `exact-tool-fork-${themeClass}.png`) });
      await cancelDialog();
    }
  }
  result.phase = 'exact-tool-result';
  await openExactFork();
  await expect.poll(() => forkReads()[0]?.receipt?.status).toBe(200);
  const point = forkReads()[0].receipt.data;
  expect(Object.fromEntries(new URLSearchParams(forkReads()[0].query))).toMatchObject({
    source_view_id: point.source_view_id, item_id: selectedItemId, thread_id: betaMain.thread_id,
  });
  expect(point.anchor_item_id).toBe(selectedItemId);
  expect(point.resource_mode).toBe('view_prefix_fork');
  expect(point.resource_anchor_mode).toBe('inclusive');
  expect(forkWrites()).toHaveLength(0);
  await create.click();
  await expect.poll(() => forkWrites()[0]?.receipt?.status, { timeout: 60_000 }).toBe(200);
  expect(forkWrites()[0].body).toMatchObject({
    source_view_id: point.source_view_id, anchor_item_id: selectedItemId, anchor_mode: 'inclusive',
  });
  expect(forkWrites()[0].body).not.toHaveProperty('relationship');
  const childId = forkWrites()[0].receipt.data.thread_id;
  const exactChild = page.locator(`section.backyard-thread[data-thread-id="${childId}"]`);
  await expect(exactChild.getByTestId('composer-input')).toBeEditable();
  await expect(exactChild).toContainText(sourceMessage);
  await expect(exactChild).not.toContainText('用于分支验收的来源消息。');
  const childHistory = await api(`/api/v1/sessions/${beta.session_id}/threads/${childId}/history`, owner,
    { direction: 'head', turns: 1, include: ['user', 'tool_call', 'tool_result'] });
  expect(childHistory.items[0].response_items.flatMap(part =>
    part.kind === 'tool_result' ? [part.source.item_id] : [])).toEqual([selectedItemId]);
  result.exactToolResultFork = true;

  await Promise.all(pendingReceipts);
  expect(receiptErrors).toEqual([]);
  expect(result.sourcePointReceipts.every(item => item.receipt?.status === 200
    && item.receipt.requestId === item.receipt.header)).toBe(true);
  expect(result.forkWrites).toHaveLength(6);
  expect(result.messageWrites).toHaveLength(1);
  expect(result.messageWrites[0].phase).toBe('create-history');
  expect(result.pageErrors).toEqual([]);
  result.phase = 'complete';
} catch (cause) {
  failure = cause;
  result.error = String(cause.stack ?? cause);
} finally {
  if (failure && page) await page.screenshot({ path: screenshot, fullPage: true }).catch(cause => {
    result.screenshotError = String(cause);
  });
  try { await writeFile(output, JSON.stringify(result, null, 2) + '\n'); }
  catch (cause) { failure = failure ? new AggregateError([failure, cause], '页面验收与结果保存均失败') : cause; }
  try { await run.close(); }
  catch (cause) { failure = failure ? new AggregateError([failure, cause], '页面验收与资源清理均失败') : cause; }
}
if (failure) throw failure;
console.log(JSON.stringify({ phase: result.phase, output }));
