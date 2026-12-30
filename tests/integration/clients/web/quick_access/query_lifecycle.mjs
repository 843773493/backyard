import { readFile, unlink, writeFile } from 'node:fs/promises';
import { availableParallelism, loadavg } from 'node:os';
import { resolve } from 'node:path';
import { chromium } from 'playwright';
import { expect } from 'playwright/test';
import { searchRequest, searchReceipt } from '../../../../support/workbench/search-observation.mjs';
import { searchFault } from './query_faults.mjs';
import { scrollQuickInput } from '../../../../support/workbench/quick-input.mjs';
import { TestRunContext } from '../../../../harness/js/run-context.mjs';

const base = process.env.BACKYARD_BROWSER_BASE_URL, output = process.env.BACKYARD_BROWSER_RESULT_PATH;
if (!base || !output || !process.env.BACKYARD_QUERY_WORKSPACE_A || !process.env.BACKYARD_QUERY_WORKSPACE_B || !process.env.BACKYARD_QUERY_WORKSPACE_C) throw new Error('查询验收缺少运行参数');
const run = TestRunContext.fromTestFile('tests/integration/clients/web/quick_access/test_query_lifecycle.py');
const result = { classification: 'Integration', phase: 'prepare', requests: [], receipts: [], cancelled: [], pageErrors: [], forbiddenWrites: [],
  apiReceipts: [], controlWrites: [], rawReads: [], diagnostics: [], searchResponses: [], warmWorkspaceReads: [],
  boundary: '正式 Workbench、真实 Gateway 和隔离 A/B/C；Session 由产品 API 创建；指定 Gateway 出站分支注入失败或延迟真实响应；身份负例由真实 Gateway 拒绝错误 token；正常延迟样本不注入故障，不替代匹配／调度／SSE 或业务状态' };
let page, failure;
const responseReads = [], responseErrors = [];
const requestStarts = new Map();
let truncatedRequest;
try {
  const browser = await chromium.launch({ executablePath: process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH, headless: true,
    args: ['--no-sandbox', '--disable-dev-shm-usage'] });
  run.addCleanup('Chromium', () => browser.close());
  const context = await browser.newContext({ viewport: { width: 1400, height: 1200 }, permissions: ['clipboard-read', 'clipboard-write'] });
  run.addCleanup('BrowserContext', () => context.close());
  page = await context.newPage();
  page.on('pageerror', error => result.pageErrors.push(String(error)));
  page.on('request', request => {
    const path = new URL(request.url()).pathname;
    if (result.phase === 'normal-latency' && path === '/api/gateway/workspaces') result.warmWorkspaceReads.push({ url: request.url(), method: request.method() });
    const observed = searchRequest(request);
    if (observed) {
      requestStarts.set(request, performance.now());
      const headers = request.headers();
      result.requests.push({ ...observed, phase: result.phase, targetOwner: headers['x-backyard-workspace-id'] ? {
        gateway_id: headers['x-backyard-target-gateway-id'], workspace_id: headers['x-backyard-workspace-id'],
      } : undefined });
    }
    if (request.method() === 'POST' && /\/api\/gateway\/workspaces\/[^/]+\/(activate|runtime\/)/.test(path)) result.controlWrites.push({ phase: result.phase, path });
    if (path === '/api/v1/workspace/files/raw') result.rawReads.push({ phase: result.phase, uri: new URL(request.url()).searchParams.get('path') });
    if (request.method() !== 'GET' && /\/(messages|jobs)(\/|$)/.test(new URL(request.url()).pathname)) result.forbiddenWrites.push(request.url());
  });
  page.on('requestfailed', request => {
    const observed = searchRequest(request);
    if (observed) result.cancelled.push({ path: observed.path, query: observed.query, categories: observed.categories, body: observed.body,
      phase: result.phase, error: request.failure()?.errorText });
  });
  page.on('response', response => {
    const observed = searchRequest(response.request());
    if (observed?.path === '/api/gateway/search') result.searchResponses.push({ phase: result.phase, query: observed.query,
      body: observed.body, status: response.status(), requestId: response.headers()['x-request-id'] });
  });
  page.on('requestfinished', request => {
    if (!searchRequest(request) || request === truncatedRequest) return;
    const startedMs = requestStarts.get(request), elapsedMs = performance.now() - startedMs;
    responseReads.push(searchReceipt(request).then(async receipt => {
      const response = await request.response();
      result.receipts.push({ ...receipt, startedMs, elapsedMs, bytes: (await response.body()).length });
    }).catch(error => responseErrors.push(String(error))));
  });
  // 创建离线目标时不挂载工作台，否则自动激活的 C 会持有真实订阅，阻止停机。
  await page.goto(new URL('/api/gateway/health', base).href);
  const api = async (path, owner, data, method = data === undefined ? 'GET' : 'POST') => {
    const receipt = await page.evaluate(async ({ path, owner, data, method }) => {
      const started = performance.now();
      const credential = await (await fetch('/api/gateway/auth/local-credential')).json();
      const response = await fetch(path, { method, body: data === undefined ? undefined : JSON.stringify(data),
        headers: { 'X-Local-Token': credential.data.token, 'Content-Type': 'application/json', ...(owner ? {
          'X-Backyard-Workspace-Id': owner.workspace_id, 'X-Backyard-Target-Gateway-Id': owner.gateway_id,
        } : {}) } });
      const text = await response.text(), body = JSON.parse(text);
      if (!response.ok || body.request_id !== response.headers.get('X-Request-ID')) throw new Error(JSON.stringify({ path, status: response.status, body }));
      return { data: body.data, requestId: body.request_id, elapsedMs: performance.now() - started, bytes: new TextEncoder().encode(text).length };
    }, { path, owner, data, method });
    result.apiReceipts.push({ phase: result.phase, path, ...receipt, data: undefined });
    return receipt.data;
  };
  const command = (id, ...args) => page.evaluate(({ id, args }) => globalThis.workbench.commands.executeCommand(id, ...args), { id, args });
  const owner = ({ gateway_id, workspace_id }) => ({ gateway_id, workspace_id });
  const sameOwner = (left, right) => left.gateway_id === right.gateway_id && left.workspace_id === right.workspace_id;
  // 响应的可选字段是 null，原请求 JSON 省略它们；稳定分支字段仍逐项完整比较。
  const requestBranch = branch => Object.fromEntries(Object.entries(branch).filter(([, value]) => value !== null));
  const health = await api('/api/gateway/health'), initial = await api('/api/gateway/workspaces?check_health=false');
  const ownerA = initial.active_workspace;
  expect(ownerA.gateway_id).toBe(health.gateway_id);
  const register = async (path, name) => {
    await api('/api/gateway/managed-workspaces', undefined, { root_path: path, name });
    const target = (await api('/api/gateway/workspaces?check_health=false')).items.find(item => item.name === name);
    if (!target?.gateway_id || !target.workspace_id) throw new Error(`注册后缺少精确工作区身份：${name}`);
    return target;
  };
  const b = await register(process.env.BACKYARD_QUERY_WORKSPACE_B, '查询目标 B');
  const c = await register(process.env.BACKYARD_QUERY_WORKSPACE_C, '查询目标 C');
  // 注册会选择新工作区。先恢复 A 的活动身份，避免重载时把 C 当活动工作区重新启动。
  await api(`/api/gateway/workspaces/${ownerA.workspace_id}/activate`, ownerA, {});
  const stopped = await api(`/api/gateway/workspaces/${c.workspace_id}/runtime/stop`, owner(c), undefined, 'POST');
  expect(stopped.status, JSON.stringify(stopped.blockers)).toBe('stopped');
  expect(stopped.affected_workspace_ids).toEqual([c.workspace_id]);
  const a = initial.items.find(item => sameOwner(item, ownerA)), owners = [a, b];
  for (const target of owners) {
    for (const title of ['branchscope', 'slowcancel', 'allfailure', 'streamdiagnostic']) await api('/api/v1/sessions', owner(target), { title: `${title} ${target === a ? 'A' : 'B'}` });
  }
  // 经过真实 Gateway 验证总期限，不以浏览器取消或故障替身冒充服务端拒绝。
  result.deadlineRejection = await page.evaluate(async owner => {
    const credential = await (await fetch('/api/gateway/auth/local-credential')).json();
    const receipts = [];
    for (const path of ['/api/v1/session-catalog/search', '/api/v1/session-threads/search']) {
      const response = await fetch(`${path}?query=budgetcontract`, { headers: {
        'X-Local-Token': credential.data.token, 'X-Backyard-Workspace-Id': owner.workspace_id,
        'X-Backyard-Target-Gateway-Id': owner.gateway_id,
        'X-Backyard-Name-Search-Deadline': '1',
      } });
      receipts.push({ path, status: response.status, header: response.headers.get('X-Request-ID'), body: await response.json() });
    }
    return receipts;
  }, ownerA);
  for (const receipt of result.deadlineRejection) {
    expect(receipt.status).toBe(409);
    expect(receipt.body.request_id).toBe(receipt.header);
    expect(JSON.stringify(receipt.body)).toContain('总执行期限');
  }
  await page.goto(base, { waitUntil: 'domcontentloaded' });
  await expect(page.getByTestId(`workspace-node-${JSON.stringify([a.gateway_id, a.workspace_id])}`))
    .toBeVisible({ timeout: 30_000 });
  const reloaded = await api('/api/gateway/workspaces?check_health=false');
  expect(reloaded.active_workspace).toEqual(owner(a));
  expect(reloaded.items.find(item => sameOwner(item, c)).status).toBe('offline');
  const quick = page.locator('.quick-input-widget'), input = quick.locator('input').first();
  const key = target => `${target.gateway_id}/${target.workspace_id}`;
  const status = (target, category) => quick.locator(`[data-quick-input-id="status-${key(target)}/${category}"]`);
  const showStatus = async (target, category) => {
    // 原列表会随渐进结果重新虚拟化；每次观察都通过原导航到对应区域。
    await command(category === '文件' ? 'quickInput.last' : 'quickInput.first');
    return status(target, category);
  };
  const expectStatus = async (target, category, text, options) => {
    await expect.poll(async () => (await showStatus(target, category)).evaluateAll(nodes => nodes[0]?.textContent ?? ''), options).toContain(text);
  };
  const expectDiagnostic = async (target, category, requestId, visibleRow) => {
    const row = visibleRow ?? await showStatus(target, category);
    await row.hover();
    await page.evaluate(() => navigator.clipboard.writeText('query-lifecycle-awaiting-diagnostic'));
    await row.getByRole('button', { name: '复制安全诊断', exact: true }).click();
    await expect.poll(() => page.evaluate(() => navigator.clipboard.readText())).toContain(`request_id: ${requestId}`);
    const text = await page.evaluate(() => navigator.clipboard.readText());
    result.diagnostics.push({ phase: result.phase, owner: owner(target), category, requestId, text });
    return text;
  };
  const queries = query => result.requests.filter(item => item.query === query);
  const requestOwners = item => item.body.scope.mode === 'resume' ? item.body.scope.scope.owners : item.body.scope.owners;
  const inactive = () => expect(quick.locator('.monaco-progress-container.active')).toHaveCount(0);
  const choose = async targets => {
    await quick.getByRole('button', { name: '选择搜索范围', exact: true }).click();
    await expect(quick).toContainText('选择快速访问搜索范围');
    for (const target of targets) await quick.locator('.monaco-list-row').filter({ hasText: target.gateway_id })
      .filter({ hasText: target.workspace_id }).getByRole('checkbox').check();
    await quick.getByRole('button', { name: '确定', exact: true }).click();
  };
  result.phase = 'typing-and-shared-roots';
  await command('workbench.action.quickOpen', '');
  await expect(input).toBeFocused();
  await input.evaluate(element => {
    const samples = [];
    const observe = () => {
      samples.push({ value: element.value, at: performance.now() });
      if (samples.length === 2) element.removeEventListener('input', observe);
    };
    element.addEventListener('input', observe);
    globalThis.__quickAccessTypingSamples = samples;
  });
  const beforeTyping = result.requests.length;
  // 两次真实文本输入必须落在原 200ms 合并窗口内；逐字协议往返可能产生真实停顿。
  await page.keyboard.insertText('typing');
  await page.keyboard.insertText('probe');
  result.typingInputs = await page.evaluate(() => {
    const samples = globalThis.__quickAccessTypingSamples;
    delete globalThis.__quickAccessTypingSamples;
    return samples;
  });
  expect(result.typingInputs.map(sample => sample.value)).toEqual(['typing', 'typingprobe']);
  expect(result.typingInputs[1].at - result.typingInputs[0].at).toBeLessThan(200);
  await expectStatus(a, '文件', '本次查询完成'); await inactive();
  const typed = result.requests.slice(beforeTyping).filter(item => item.path === '/api/gateway/search');
  expect(typed).toHaveLength(2); expect(typed.every(item => item.query === 'typingprobe')).toBe(true);
  const rootReads = () => result.requests.filter(item => item.path === '/api/v1/workspace/files/roots').length;
  const firstRootReads = rootReads();
  expect(firstRootReads).toBe(1);
  await input.fill('typingprobe src');
  await expectStatus(a, '文件', '本次查询完成'); await inactive();
  await expect(quick.locator('[data-quick-input-id$="/src/typingprobe.ts"]')).toHaveCount(1);
  await expect(quick.locator('[data-quick-input-id$="/tests/typingprobe.ts"]')).toHaveCount(0);
  expect(rootReads()).toBe(firstRootReads);
  result.typingCoalescesAndReusesRoots = true;
  await input.fill('branchscope');
  await expectStatus(a, '文件', '本次查询完成');
  expect(queries('branchscope').filter(item => item.path === '/api/gateway/search' && !item.categories.includes('file')).map(requestOwners)).toEqual([[owner(a)]]);
  expect(queries('branchscope').filter(item => item.categories?.includes('file')).map(requestOwners)).toEqual([[owner(a)]]);
  await choose([b]);
  await expectStatus(b, '文件', '本次查询完成');
  await expectStatus(b, 'Thread', '本次查询完成');
  await inactive();
  expect(queries('branchscope').filter(item => item.path === '/api/gateway/search' && !item.categories.includes('file')).map(requestOwners)).toEqual([[owner(a)], owners.map(owner)]);
  expect(queries('branchscope').filter(item => item.categories?.includes('file')).map(requestOwners)).toEqual([[owner(a)], owners.map(owner)]);
  expect(new Set(result.requests.filter(item => item.path === '/api/v1/workspace/files/roots').map(item => JSON.stringify(item.targetOwner))))
    .toEqual(new Set(owners.map(target => JSON.stringify(owner(target)))));
  expect(queries('branchscope').filter(item => item.query).every(item => Number(item.deadline) > item.issuedAt && Number(item.deadline) <= item.issuedAt + 15)).toBe(true);
  result.serverBudget = true;
  await Promise.all(responseReads);
  for (const target of owners) for (const category of ['会话', 'Thread', '文件']) {
    const receipt = result.receipts.findLast(item => item.query === 'branchscope' && item.summary?.branches.some(state =>
      sameOwner(state.branch.owner, target) && state.branch.category === { '会话': 'catalog', 'Thread': 'thread', '文件': 'file' }[category]));
    expect(receipt?.requestId).toBeTruthy();
    await expectDiagnostic(target, category, receipt.requestId);
    await expectStatus(target, category, '不代表全局快照');
  }
  result.onlySelectedOwners = true;

  result.phase = 'disconnect-before-scope';
  const searchPattern = '**/api/gateway/search';
  const truncateBeforeScope = async route => {
    const observed = searchRequest(route.request());
    if (truncatedRequest || observed.query !== 'streamdiagnostic' || observed.categories.includes('file')) return route.continue();
    truncatedRequest = route.request();
    // 明确的浏览器 HTTP 故障：原请求仍经真实 Gateway 完成，仅交付空正文，保留原响应头。
    const response = await route.fetch(), original = await response.body();
    expect(response.status()).toBe(200);
    expect(response.headers()['content-type']).toContain('text/event-stream');
    const requestId = response.headers()['x-request-id'];
    expect(requestId).toBeTruthy(); expect(original.length).toBeGreaterThan(0);
    result.disconnectedResponse = { requestId, headers: response.headers(), status: response.status(), originalBytes: original.length, deliveredBytes: 0,
      query: observed.body, boundary: '仅原浏览器HTTP响应正文被截为空；原Gateway响应头及请求身份保留' };
    await route.fulfill({ response, body: '' });
  };
  await page.route(searchPattern, truncateBeforeScope);
  try {
    await input.fill('streamdiagnostic');
    for (const target of owners) for (const category of ['会话', 'Thread']) {
      await expectStatus(target, category, '未收到完整终态');
      await expectDiagnostic(target, category, result.disconnectedResponse.requestId);
    }
    await expectStatus(b, '文件', '本次查询完成'); await inactive();
    const names = queries('streamdiagnostic').filter(item => !item.categories.includes('file'));
    expect(names).toHaveLength(1);
    const fileReceipts = () => result.receipts.filter(item => item.query === 'streamdiagnostic'
      && item.summary.branches.every(state => state.branch.category === 'file'));
    await expect.poll(() => fileReceipts().length).toBe(1);
    const fileReceipt = fileReceipts()[0];
    expect(fileReceipt.scope.owners).toEqual(names[0].body.scope.owners);
    result.disconnectedResponse.scopeSource = { requestId: fileReceipt.requestId, header: fileReceipt.header, scope: fileReceipt.scope };
    await (await showStatus(a, 'Thread')).hover();
    await status(a, 'Thread').getByRole('button', { name: '重新查询此类别', exact: true }).click();
    await expectStatus(a, 'Thread', '本次查询完成');
    for (const target of owners) for (const category of ['会话', 'Thread']) {
      if (sameOwner(target, a) && category === 'Thread') continue;
      await expectStatus(target, category, '未收到完整终态');
      await expectDiagnostic(target, category, result.disconnectedResponse.requestId);
    }
    await expectStatus(b, '文件', '本次查询完成');
    await inactive();
    const repeated = queries('streamdiagnostic').filter(item => !item.categories.includes('file'));
    expect(repeated).toHaveLength(2);
    expect(repeated[1].body.scope).toEqual({ mode: 'resume', scope: fileReceipt.scope, owners: [] });
    expect(repeated[1].body.queries).toEqual(repeated[0].body.queries.filter(query => query.category === 'thread'));
    expect(repeated[1].body.continuations).toEqual([{ branch: { owner: owner(a), category: 'thread', operation: 'name' } }]);
    result.disconnectedRetry = { scopeSourceRequestId: fileReceipt.requestId, query: repeated[1].body };
    result.disconnectPreservesRequestIdentity = true;
  } finally { await page.unroute(searchPattern, truncateBeforeScope); }

  result.phase = 'cancel-gateway-queue';
  await searchFault(page, 'slowcancel', 'delay');
  await input.fill('slowcancel');
  await expect.poll(async () => (await searchFault(page, 'slowcancel')).reads.filter(read => read.received).length).toBe(3);
  expect(queries('slowcancel').filter(item => item.path === '/api/gateway/search' && !item.categories.includes('file'))).toHaveLength(1);
  await input.fill('branchscope');
  await expectStatus(b, '文件', '本次查询完成');
  await inactive();
  await expect.poll(async () => (await searchFault(page, 'slowcancel')).reads.filter(read => read.cancelled && read.settled).length).toBe(3);
  result.cancelledReads = (await searchFault(page, 'slowcancel')).reads;
  expect(result.cancelledReads).toHaveLength(3); // 第四个名称分支未越过 Gateway 队列。
  await searchFault(page, 'slowcancel', 'release');
  await expect.poll(() => result.cancelled.filter(item => item.path === '/api/gateway/search' && item.query === 'slowcancel' && !item.categories.includes('file')).length).toBe(1);
  await expect(quick).not.toContainText('slowcancel');
  result.cancelledQueueAndLateResponses = true;

  result.phase = 'real-timeout-and-other-branches';
  await searchFault(page, 'branchscope', 'delay', ['catalog']);
  try {
    const before = queries('branchscope').length;
    await input.fill('branchscope');
    await page.waitForTimeout(250);
    expect(queries('branchscope').length).toBe(before);
    await input.fill('branchscope nomatchzzzz');
    await expectStatus(a, '文件', '没有匹配的资源');
    await input.fill('branchscope');
    await expect.poll(async () => (await searchFault(page, 'branchscope')).reads.filter(read => read.category === 'catalog' && read.received).length).toBe(2);
    await expectStatus(b, 'Thread', '本次查询完成');
    await expectStatus(a, '文件', '本次查询完成');
    // 文件已结束，但两个 catalog 仍等待，不能提前隐藏总 busy。
    await expect(quick.locator('.monaco-progress-container.active')).toHaveCount(1);
    await expectStatus(a, '会话', '查询超时', { timeout: 18_000 });
    await expectStatus(b, '会话', '查询超时');
    await expectStatus(b, '文件', '本次查询完成');
    await inactive();
    await expect.poll(async () => (await searchFault(page, 'branchscope')).reads.filter(read => read.category === 'catalog' && read.cancelled).length).toBe(2);
    result.timeoutReads = (await searchFault(page, 'branchscope')).reads;
  } finally { await searchFault(page, 'branchscope', 'release'); }
  await expectStatus(a, '会话', '查询超时');
  result.timeoutKeepsOtherBranches = true;

  result.phase = 'all-failed-and-single-branch-retry';
  await searchFault(page, 'allfailure', 'fail', ['catalog', 'thread', 'file']);
  try {
    await input.fill('allfailure');
    for (const target of owners) for (const category of ['会话', 'Thread', '文件']) {
      await expectStatus(target, category, '查询失败');
    }
    await inactive();
    result.failedReads = (await searchFault(page, 'allfailure')).reads;
    expect(result.failedReads).toHaveLength(6);
    expect(new Set(result.failedReads.filter(read => read.category !== 'file').map(read => read.request_id)).size).toBe(1);
    expect(new Set(result.failedReads.filter(read => read.category === 'file').map(read => read.request_id)).size).toBe(1);
    for (const target of owners) for (const category of ['会话', 'Thread', '文件']) await expectDiagnostic(target, category,
      result.failedReads.find(read => read.category === (category === '文件' ? 'file' : 'catalog')).request_id);
    await expect(quick).not.toContainText('没有匹配的资源');
    result.allFailuresRemainFailures = true;
  } finally { await searchFault(page, 'allfailure', 'release'); }
  const beforeRetry = result.requests.length;
  await (await showStatus(a, 'Thread')).hover();
  await status(a, 'Thread').getByRole('button', { name: '重新查询此类别', exact: true }).click();
  await expectStatus(a, 'Thread', '本次查询完成');
  await expectStatus(b, 'Thread', '查询失败');
  await expectDiagnostic(b, 'Thread', result.failedReads.find(read => read.category === 'catalog').request_id);
  await inactive();
  const retried = result.requests.slice(beforeRetry);
  expect(retried).toHaveLength(1);
  expect(retried[0].path).toBe('/api/gateway/search');
  expect(retried[0].query).toBe('allfailure');
  expect(retried[0].body.scope.mode).toBe('resume');
  expect(retried[0].body.continuations).toEqual([{ branch: { owner: owner(a), category: 'thread', operation: 'name' } }]);
  expect(Number(retried[0].deadline)).toBeGreaterThan(retried[0].issuedAt);
  expect(Number(retried[0].deadline)).toBeLessThanOrEqual(retried[0].issuedAt + 15);
  result.retriedReads = (await searchFault(page, 'allfailure')).reads;
  expect(result.retriedReads).toHaveLength(7);
  expect(result.retriedReads.at(-1).workspace_id).toBe(a.workspace_id);
  expect(result.retriedReads.at(-1).category).toBe('thread');
  expect(result.retriedReads.at(-1).request_id).not.toBe(result.failedReads.find(read => read.category === 'catalog').request_id);
  result.retryOnlyFailedBranch = true;

  result.phase = 'offline-scope';
  await choose([c]);
  await expectStatus(c, '会话', '查询失败');
  await inactive();
  expect(result.requests.every(item => !item.targetOwner || !sameOwner(item.targetOwner, c))).toBe(true);
  expect((await searchFault(page, 'allfailure')).reads.every(read => read.workspace_id !== c.workspace_id)).toBe(true);
  result.offlineHasNoBusinessQuery = true;

  result.phase = 'identity-recovery-revokes-picks';
  const expire = async route => {
    if (searchRequest(route.request())?.query !== 'identityfail') { await route.continue(); return; }
    expect(route.request().headers()['x-local-token']).toBeTruthy();
    await route.continue({ headers: { ...route.request().headers(), 'x-local-token': `revoked-${crypto.randomUUID()}` } });
  };
  const identityPattern = '**/api/gateway/search';
  await page.route(identityPattern, expire);
  try {
    await input.fill('identityfail');
    await expect(quick).toContainText('Gateway 或访问凭据已改变，请重新打开快速访问');
    await inactive();
    const before = result.requests.length;
    await input.fill('branchscope');
    await page.waitForTimeout(300);
    expect(result.requests).toHaveLength(before);
    expect(await quick.locator('[data-quick-input-id^="backyard-"]').count()).toBe(0);
    result.identityRevokesCandidates = true;
  } finally { await page.unroute(identityPattern, expire); }
  await page.keyboard.press('Escape');

  result.phase = 'normal-latency';
  result.normalLatency = { scale: { matchingFiles: 55, pageLimit: 50, workspaces: 3 }, samples: [],
    environment: { platform: process.platform, availableParallelism: availableParallelism() },
    boundary: '本机回环、原页读取与原 Quick Access；前21次均无故障，首次新查询单列，之后20次暖读；续页和原文件打开分别记录' };
  const summary = values => {
    const ordered = [...values].sort((left, right) => left - right);
    return { count: ordered.length, p50: ordered[Math.ceil(ordered.length * 0.5) - 1],
      p95: ordered[Math.ceil(ordered.length * 0.95) - 1], max: ordered.at(-1) };
  };
  for (let index = 0; index <= 20; index++) {
    const environment = { at: new Date().toISOString(), loadAverage: loadavg() };
    const started = performance.now(), before = result.requests.length;
    const receiptCount = result.receipts.filter(item => item.query === 'latencyprobe').length;
    // 在同一个浏览器时钟和渲染循环中观察可用及结算，避免两次 Playwright 往返插在终点之间。
    const { commandMs, firstActionableMs, finalMs } = await page.evaluate(async () => {
      const started = performance.now();
      const command = globalThis.workbench.commands.executeCommand('workbench.action.quickOpen', 'latencyprobe')
        .then(() => performance.now() - started);
      let firstActionableMs;
      while (performance.now() - started < 5000) {
        await new Promise(requestAnimationFrame);
        const quick = document.querySelector('.quick-input-widget');
        if (!quick?.getClientRects().length || !quick.querySelector('[data-quick-input-id^="backyard-file:"]')?.getClientRects().length) continue;
        const elapsedMs = performance.now() - started;
        firstActionableMs ??= elapsedMs;
        if (!quick.querySelector('.monaco-progress-container.active'))
          return { commandMs: await command, firstActionableMs, finalMs: elapsedMs };
      }
      await command;
      throw new Error('正常查询未在观察期限内交付并结算文件候选');
    });
    await expect.poll(() => result.receipts.filter(item => item.query === 'latencyprobe').length).toBe(receiptCount + 2);
    await Promise.all(responseReads);
    const sent = result.requests.slice(before).filter(item => item.path === '/api/gateway/search');
    expect(sent).toHaveLength(2);
    expect(sent.every(item => requestOwners(item).length === 1 && sameOwner(requestOwners(item)[0], a))).toBe(true);
    const completed = result.receipts.filter(item => item.query === 'latencyprobe').slice(-2);
    const firstPage = completed.find(item => item.pages?.some(page => page.page.files));
    const branch = firstPage.summary.branches.find(state => state.branch.category === 'file');
    expect(branch.state).toBe('limited'); expect(branch.cursor).toBeTruthy();
    expect(firstPage.pages.flatMap(page => page.page.files?.entries ?? [])).toHaveLength(50);
    await (await showStatus(a, '文件')).hover();
    const continuationStarted = performance.now();
    await status(a, '文件').getByRole('button', { name: '继续查询此类别', exact: true }).click();
    // 实际点击到续页可用计入操作和渲染，避免断言库默认 100、250、500 ms 退避主导测量。
    await expectStatus(a, '文件', '本次查询完成', { intervals: [16] }); await inactive();
    const continuationMs = performance.now() - continuationStarted;
    await expect.poll(() => result.receipts.filter(item => item.query === 'latencyprobe').length).toBe(receiptCount + 3);
    await Promise.all(responseReads);
    const continuation = result.requests.slice(before).filter(item => item.path === '/api/gateway/search').at(-1);
    expect(continuation.body.continuations).toEqual([{ branch: requestBranch(branch.branch), cursor: branch.cursor }]);
    const nextPage = result.receipts.filter(item => item.query === 'latencyprobe').at(-1);
    const entries = [firstPage, nextPage].flatMap(receipt => receipt.pages.flatMap(page => page.page.files?.entries ?? []));
    expect(entries).toHaveLength(55); expect(new Set(entries.map(item => item.uri)).size).toBe(55);
    await api('/api/gateway/search/workspaces?query=&include_folders=false&limit=2');
    const read = result.apiReceipts.at(-1);
    const sample = { index, startedMs: started, environment: { ...environment, afterLoadAverage: loadavg() },
      commandMs, firstActionableMs, finalMs, continuationMs, pageRead: read,
      driverDispatchToFileRequestMs: firstPage.startedMs - started,
      firstPage: { elapsedMs: firstPage.elapsedMs, bytes: firstPage.bytes, requestId: firstPage.requestId },
      nextPage: { elapsedMs: nextPage.elapsedMs, bytes: nextPage.bytes, requestId: nextPage.requestId },
      requestIds: [...completed, nextPage].map(receipt => receipt.requestId), rows: await quick.locator('.monaco-list-row').count() };
    result.normalLatency.samples.push(sample);
    await page.keyboard.press('Escape');
  }
  result.normalLatency.first = result.normalLatency.samples[0];
  const warm = result.normalLatency.samples.slice(1);
  for (const field of ['firstActionableMs', 'finalMs', 'continuationMs']) result.normalLatency[field] = summary(warm.map(sample => sample[field]));
  result.normalLatency.pageRead = summary(warm.map(sample => sample.pageRead.elapsedMs));
  for (const field of ['firstPage', 'nextPage']) {
    result.normalLatency[field] = summary(warm.map(sample => sample[field].elapsedMs));
  }
  const roots = await api('/api/v1/workspace/files/roots', owner(a));
  const fileUri = name => page.evaluate(({ target, root, name }) => globalThis.workbench.URI.from({ scheme: 'backyard-file',
    authority: target.gateway_id, path: `/${target.workspace_id}/${encodeURIComponent(root)}/${name}` }).toString(),
  { target: owner(a), root: roots.workspace_uri, name });
  result.normalLatency.opens = [];
  result.phase = 'temporary-continuation-and-owner-cursor-rejection';
  result.continuationRecovery = { boundary: '原15秒期限与Gateway具名出站等待；仅删除隔离A里生成的单个已交付文件，原件finally还原；B候选及原请求身份保持' };
  await command('workbench.action.quickOpen', 'latencyprobe');
  await expectStatus(a, '文件', '本次查询覆盖受限'); await inactive();
  await choose([b]);
  await expectStatus(b, '文件', '本次查询完成'); await inactive();
  await Promise.all(responseReads);
  const firstFilePage = result.receipts.findLast(receipt => receipt.query === 'latencyprobe' && receipt.scope?.owners.length === 2
    && receipt.pages?.some(event => event.page.files));
  const firstFileBranch = firstFilePage.summary.branches.find(state => state.branch.category === 'file' && sameOwner(state.branch.owner, a));
  expect(firstFileBranch.state).toBe('limited'); expect(firstFileBranch.cursor).toBeTruthy();
  const aPage = receipt => receipt.pages.filter(event => sameOwner(event.branch.branch.owner, a)).flatMap(event => event.page.files.entries);
  const originalEntries = aPage(firstFilePage);
  expect(originalEntries).toHaveLength(50);
  const siblingByName = quick.locator('[data-quick-input-id^="backyard-file:"][data-quick-input-id$="/latencyprobe-sibling.txt"]');
  await expect(siblingByName).toHaveCount(1);
  const siblingId = await siblingByName.getAttribute('data-quick-input-id');
  await command('quickInput.last'); await command('quickInput.previous');
  await expect(quick.locator('.monaco-list-row.focused [data-quick-input-id]')).toHaveAttribute('data-quick-input-id', siblingId);
  const continuationStatus = async () => {
    const row = status(a, '文件');
    if (!await row.isVisible()) await scrollQuickInput(page, quick, true);
    await expect(row).toBeVisible(); await row.hover();
    return row;
  };
  await searchFault(page, 'latencyprobe', 'delay', ['file'], [a.workspace_id]);
  try {
    const before = result.requests.length, receiptCount = result.receipts.filter(receipt => receipt.query === 'latencyprobe').length;
    await (await continuationStatus()).getByRole('button', { name: '继续查询此类别', exact: true }).click();
    await expect(status(a, '文件')).toContainText('查询超时', { timeout: 18_000 }); await inactive();
    await expect(status(a, '文件')).toContainText('本次读取 50 项');
    await expect(quick.locator('.monaco-list-row.focused [data-quick-input-id]')).toHaveAttribute('data-quick-input-id', siblingId);
    expect(result.requests.slice(before)).toHaveLength(1);
    expect(result.requests.at(-1).body.continuations).toEqual([{ branch: requestBranch(firstFileBranch.branch), cursor: firstFileBranch.cursor }]);
    const response = result.searchResponses.at(-1);
    expect(response).toMatchObject({ query: 'latencyprobe', status: 200, body: result.requests.at(-1).body });
    expect(response.requestId).toBeTruthy();
    const matchingCancellation = item => item.query === 'latencyprobe' && item.body?.continuations[0]?.cursor === firstFileBranch.cursor;
    await expect.poll(() => result.receipts.some(receipt => receipt.requestId === response.requestId)
      || result.cancelled.some(matchingCancellation)).toBe(true);
    const failed = result.receipts.find(receipt => receipt.requestId === response.requestId);
    // 同一总期限可能由客户端先结束；只以真实收到的终态或实际取消证明，不补造 SSE 回执。
    if (failed) {
      expect(failed.summary.branches).toHaveLength(1);
      expect(failed.summary.branches[0]).toMatchObject({ branch: firstFileBranch.branch, state: 'failed', code: 'deadline', retryable: true, cursor: firstFileBranch.cursor });
    } else {
      expect(result.cancelled.filter(matchingCancellation)).toEqual([expect.objectContaining({ error: 'net::ERR_ABORTED' })]);
      expect(result.receipts.filter(receipt => receipt.query === 'latencyprobe')).toHaveLength(receiptCount);
    }
    const diagnostic = await expectDiagnostic(a, '文件', response.requestId, status(a, '文件'));
    expect(diagnostic).toContain('code: deadline'); expect(diagnostic).not.toContain('http_status:');
    await expect.poll(async () => (await searchFault(page, 'latencyprobe')).reads.filter(read => read.cancelled && read.settled).length).toBe(1);
    const timedOutReads = (await searchFault(page, 'latencyprobe')).reads;
    expect(timedOutReads).toHaveLength(1);
    expect(timedOutReads[0]).toMatchObject({ workspace_id: a.workspace_id, category: 'file', request_id: response.requestId, received: true, cancelled: true, settled: true });
    await expect(siblingByName).toHaveAttribute('data-quick-input-id', siblingId);
    await searchFault(page, 'latencyprobe', 'release');
    const retryBefore = result.requests.length, settledReceipts = result.receipts.filter(receipt => receipt.query === 'latencyprobe').length;
    await (await continuationStatus()).getByRole('button', { name: '重新查询此类别', exact: true }).click();
    await expect.poll(() => result.receipts.filter(receipt => receipt.query === 'latencyprobe').length).toBe(settledReceipts + 1);
    await inactive();
    // A 追加五项后，虚拟列表可能移动其状态行。滚动查看并保留 B 的活动候选。
    await scrollQuickInput(page, quick, true);
    await expect(status(a, '文件')).toContainText('本次查询完成');
    await expect(quick.locator('.monaco-list-row.focused [data-quick-input-id]')).toHaveAttribute('data-quick-input-id', siblingId);
    expect(result.requests.slice(retryBefore)).toHaveLength(1);
    expect(result.requests.at(-1).body).toEqual(expect.objectContaining({ scope: result.requests[before].body.scope,
      continuations: [{ branch: requestBranch(firstFileBranch.branch), cursor: firstFileBranch.cursor }] }));
    const retried = result.receipts.filter(receipt => receipt.query === 'latencyprobe').at(-1);
    const merged = [...originalEntries, ...aPage(retried)];
    expect(merged).toHaveLength(55); expect(new Set(merged.map(entry => entry.uri)).size).toBe(55);
    await expect(siblingByName).toHaveAttribute('data-quick-input-id', siblingId);
    result.continuationRecovery.sameCursorRetry = true;
    result.continuationRecovery.temporary = { cursor: firstFileBranch.cursor, branch: firstFileBranch.branch,
      firstRequestId: firstFilePage.requestId, failedRequestId: response.requestId, failureBoundary: failed ? 'gateway-terminal' : 'client-total-deadline',
      retryRequestId: retried.requestId, timedOutReads, siblingId };
  } finally { await searchFault(page, 'latencyprobe', 'release'); }
  await page.keyboard.press('Escape');
  result.phase = 'owner-rejects-stale-continuation';
  await command('workbench.action.quickOpen', 'latencyprobe');
  await choose([b]); await expectStatus(b, '文件', '本次查询完成'); await inactive();
  await Promise.all(responseReads);
  const staleFirst = result.receipts.findLast(receipt => receipt.query === 'latencyprobe' && receipt.scope?.owners.length === 2
    && receipt.pages?.some(event => event.page.files));
  const staleBranch = staleFirst.summary.branches.find(state => state.branch.category === 'file' && sameOwner(state.branch.owner, a));
  expect(staleBranch.state).toBe('limited');
  await command('quickInput.last');
  for (let index = 0; index < 3; index++) await command('quickInput.previous');
  const activeFileId = await quick.locator('.monaco-list-row.focused [data-quick-input-id]').getAttribute('data-quick-input-id');
  expect(activeFileId).toContain(`/${a.workspace_id}/`);
  const name = decodeURIComponent(new URL(activeFileId).pathname.split('/').at(-1));
  expect(name).toMatch(/^latencyprobe-\d{3}\.txt$/);
  const removed = aPage(staleFirst).find(entry => entry.uri.endsWith('/' + name));
  expect(removed).toBeTruthy();
  const removedPath = resolve(process.env.BACKYARD_QUERY_WORKSPACE_A, name), original = await readFile(removedPath);
  await unlink(removedPath);
  try {
    const before = result.requests.length, receiptCount = result.receipts.filter(receipt => receipt.query === 'latencyprobe').length;
    await (await continuationStatus()).getByRole('button', { name: '继续查询此类别', exact: true }).click();
    await expect(status(a, '文件')).toContainText('查询失败'); await inactive();
    await expect(status(a, '文件')).toContainText('本次读取 0 项');
    await expect.poll(() => result.receipts.filter(receipt => receipt.query === 'latencyprobe').length).toBe(receiptCount + 1);
    const rejected = result.receipts.filter(receipt => receipt.query === 'latencyprobe').at(-1);
    expect(result.requests.slice(before)).toHaveLength(1);
    expect(result.requests.at(-1).body.continuations).toEqual([{ branch: requestBranch(staleBranch.branch), cursor: staleBranch.cursor }]);
    expect(rejected.pages).toEqual([]);
    expect(rejected.summary.branches).toHaveLength(1);
    expect(rejected.summary.branches[0]).toMatchObject({ state: 'failed', branch: staleBranch.branch,
      code: 'execution_failed', error_owner: 'resource_file_operations', reason: 'stale_cursor', http_status: 400,
      cursor: staleBranch.cursor, requery: true, retryable: false });
    await expect(quick.locator('.monaco-list-row.focused')).toHaveCount(0);
    expect(await quick.locator('[data-quick-input-id^="backyard-file:"]').evaluateAll(nodes => nodes.map(node => node.dataset.quickInputId))).toEqual([siblingId]);
    const requeryBefore = result.requests.length;
    await (await continuationStatus()).getByRole('button', { name: '从首屏重新查询此类别', exact: true }).click();
    await expectStatus(a, '文件', '本次查询覆盖受限'); await inactive();
    await expect.poll(() => result.receipts.filter(receipt => receipt.query === 'latencyprobe').length).toBe(receiptCount + 2);
    expect(result.requests.slice(requeryBefore)).toHaveLength(1);
    expect(result.requests.at(-1).body.continuations).toEqual([{ branch: requestBranch(staleBranch.branch) }]);
    const refreshed = result.receipts.filter(receipt => receipt.query === 'latencyprobe').at(-1);
    expect(aPage(refreshed)).toHaveLength(50);
    expect(aPage(refreshed).some(entry => entry.uri === removed.uri)).toBe(false);
    await expect(siblingByName).toHaveAttribute('data-quick-input-id', siblingId);
    result.continuationRecovery.staleCursorRequery = true;
    result.continuationRecovery.stale = { removedUri: removed.uri, originalCursor: staleBranch.cursor,
      firstRequestId: staleFirst.requestId, rejectedRequestId: rejected.requestId, requeryRequestId: refreshed.requestId, siblingId };
  } finally { await writeFile(removedPath, original); }
  await page.keyboard.press('Escape');

  result.phase = 'navigation-revision-rejects-discovery-cursor';
  const discoveryPath = '/api/gateway/search/workspaces?query=&include_folders=false&limit=2';
  const discovery = await api(discoveryPath);
  expect(discovery.complete).toBe(false); expect(discovery.cursor).toBeTruthy();
  const folderName = `cursor-navigation-${crypto.randomUUID()}`;
  const navigation = await api('/api/gateway/workspace-navigation/folders', undefined, { name: folderName });
  const folder = navigation.nodes.find(node => node.name === folderName);
  expect(folder?.node_id).toBeTruthy();
  try {
    const rejected = await page.evaluate(async path => {
      const credential = await (await fetch('/api/gateway/auth/local-credential')).json();
      const response = await fetch(path, { headers: { 'X-Local-Token': credential.data.token } });
      return { status: response.status, requestId: response.headers.get('X-Request-ID'), body: await response.json() };
    }, discoveryPath + '&cursor=' + encodeURIComponent(discovery.cursor));
    expect(rejected.status).toBe(409); expect(rejected.requestId).toBeTruthy(); expect(rejected.body.request_id).toBe(rejected.requestId);
    expect(rejected.body.detail).toMatchObject({ owner: 'workspace_discovery', code: 'stale_workspace_discovery_cursor',
      reason: 'navigation_revision', retryable: false, requery: true, message: '工作区发现 cursor 与查询、Gateway 或登记导航版本不符，请重新发现' });
    const refreshed = await api(discoveryPath);
    expect(refreshed.items.map(item => item.owner)).toEqual(discovery.items.map(item => item.owner));
    expect(refreshed.cursor).not.toBe(discovery.cursor);
    result.navigationCursorRecovery = { requeryFromFirstPage: true, rejected, firstCursor: discovery.cursor,
      nextCursor: refreshed.cursor, requeryRequestId: result.apiReceipts.at(-1).requestId };
  } finally { await api(`/api/gateway/workspace-navigation/folders/${folder.node_id}`, undefined, undefined, 'DELETE'); }

  result.phase = 'normal-file-open';
  for (let index = 0; index < 6; index++) {
    const name = `latencyprobe-${String(index).padStart(3, '0')}.txt`;
    const started = performance.now();
    await command('workbench.action.quickOpen', name);
    const candidate = quick.getByRole('option', { name: new RegExp(`^${name.replaceAll('.', '\\.')} `) });
    await expect(candidate).toBeVisible();
    const [response] = await Promise.all([
      page.waitForResponse(response => response.request().method() === 'GET' && new URL(response.url()).pathname === '/api/v1/workspace/files/raw'
        && new URL(response.url()).searchParams.get('path')?.endsWith('/' + name)),
      candidate.click(),
    ]);
    await expect(quick).not.toBeVisible();
    await expect(page.locator('.editor-group-container.active .view-lines')).toContainText(`LATENCY FILE ${String(index).padStart(3, '0')}`);
    const elapsedMs = performance.now() - started, bytes = (await response.body()).length;
    const headers = response.request().headers();
    expect(headers['x-backyard-workspace-id']).toBe(a.workspace_id); expect(headers['x-backyard-target-gateway-id']).toBe(a.gateway_id);
    expect(response.status()).toBe(200); expect(response.headers()['x-request-id']).toBeTruthy(); expect(bytes).toBeGreaterThan(0);
    result.normalLatency.opens.push({ name, elapsedMs, bytes, owner: owner(a), requestId: response.headers()['x-request-id'] });
  }

  // 身份撤销沿真实 Gateway 401 和原 requestJson 广播；只修改具名请求的错误 token。
  const revoke = async label => {
    let denied;
    const pattern = '**/api/gateway/workspaces?check_health=false';
    const expireToken = async route => {
      if (denied) return route.continue();
      // 原请求可能在收到 401 后立即被撤销。交付前保留真实 Gateway 的响应体。
      denied = route.fetch({ headers: { ...route.request().headers(), 'x-local-token': `revoked-${crypto.randomUUID()}` } });
      await route.fulfill({ response: await denied });
    };
    const writes = result.controlWrites.length;
    await page.route(pattern, expireToken);
    try {
      const responsePromise = page.waitForResponse(response => response.url().endsWith('/api/gateway/workspaces?check_health=false') && response.status() === 401);
      const outcome = await command('backyard.workspace.activate', { gatewayId: a.gateway_id, workspaceId: a.workspace_id })
        .then(() => ({ resolved: true }), error => ({ error: String(error) }));
      const response = await responsePromise, receipt = await denied, body = await receipt.json();
      expect(receipt.status()).toBe(401); expect(outcome.error).toContain('Gateway 或访问凭据已改变');
      expect(body.request_id).toBe(response.headers()['x-request-id']); expect(body.request_id).toBeTruthy();
      expect(result.controlWrites).toHaveLength(writes);
      (result.revocations ??= []).push({ label, status: response.status(), requestId: body.request_id, outcome });
    } finally { await page.unroute(pattern, expireToken); }
  };
  result.phase = 'secondary-quick-input';
  result.secondaryInput = [];
  for (const kind of ['scope', 'content', 'workspace']) for (const action of ['cancel', 'takeover', 'identity']) {
    await command('workbench.action.quickOpen', kind === 'content' ? 'content lifecycle-check'
      : kind === 'workspace' ? 'workspace 查询目标 B' : 'branchscope');
    if (kind === 'scope') {
      await expectStatus(a, '文件', '本次查询完成'); await inactive();
      await command('quickInput.first');
      await expect(quick.locator('.monaco-list-row.focused [data-quick-input-id]')).toHaveAttribute('data-quick-input-id', /^session:/);
    }
    if (kind === 'workspace') await expect(quick.locator('.monaco-list-row').filter({ hasText: b.workspace_id })).toBeVisible();
    const value = await input.inputValue();
    const activeId = await quick.locator('.monaco-list-row.focused [data-quick-input-id]').getAttribute('data-quick-input-id');
    if (kind === 'workspace') await input.press('Enter');
    else await quick.getByRole('button', { name: kind === 'content' ? '选择正文类别' : '选择搜索范围', exact: true }).click();
    await expect(quick.locator('.quick-input-title')).toHaveText(kind === 'content' ? '选择正文类别'
      : kind === 'workspace' ? '工作区动作 · 查询目标 B' : '选择快速访问搜索范围');
    const writes = result.controlWrites.length;
    if (action === 'cancel') {
      await page.keyboard.press('Escape');
      await expect(input).toHaveValue(value);
      await expect(quick.locator('.monaco-list-row.focused [data-quick-input-id]')).toHaveAttribute('data-quick-input-id', activeId);
      await page.keyboard.press('Escape');
    } else if (action === 'takeover') {
      await command('workbench.action.showCommands');
      await expect(input).toHaveValue('>');
      await page.keyboard.press('Escape');
    } else await revoke(kind);
    await expect(quick).not.toBeVisible();
    await page.waitForTimeout(250);
    await expect(quick).not.toBeVisible();
    expect(result.controlWrites).toHaveLength(writes);
    result.secondaryInput.push({ kind, action, value, activeId, hiddenAfterSettle: true });
  }

  result.phase = 'accept-after-hide-original-group';
  await command('_workbench.open', await fileUri('split-seed-a.txt'), [undefined, { pinned: true }]);
  await command('workbench.action.splitEditorRight');
  await command('_workbench.open', await fileUri('split-seed-b.txt'), [undefined, { pinned: true }]);
  const groups = page.locator('.editor-group-container');
  await expect(groups).toHaveCount(2);
  result.acceptedActions = [];
  for (const action of ['focus', 'identity', 'closed-group']) {
    await command('workbench.action.focusFirstEditorGroup');
    const name = `late-open-${action}.txt`;
    let release, held = false, original;
    const barrier = new Promise(resolve => { release = resolve; });
    const pattern = '**/api/gateway/resource-addresses/parse';
    const delay = async route => {
      if (!route.request().postDataJSON().uri.endsWith('/' + name)) return route.continue();
      const response = await route.fetch();
      expect(response.status()).toBe(200);
      original = { requestId: response.headers()['x-request-id'], bytes: (await response.body()).length };
      expect(original.requestId).toBeTruthy(); held = true;
      await barrier;
      await route.fulfill({ response });
    };
    await page.route(pattern, delay);
    try {
      await command('workbench.action.quickOpen', name + ':2:3');
      await quick.getByRole('option', { name: new RegExp(`^${name.replaceAll('.', '\\.')} `) }).click();
      await expect(quick).not.toBeVisible();
      await expect.poll(() => held).toBe(true);
      if (action === 'focus') await command('workbench.action.focusSecondEditorGroup');
      else if (action === 'identity') await revoke('accepted-after-hide');
      else {
        await command('workbench.action.closeEditorsAndGroup');
        await expect(groups).toHaveCount(1);
      }
      release();
      if (action === 'focus') {
        await expect(groups.first().locator('.view-lines')).toContainText('LATE OPEN focus');
        await expect(groups.nth(1).locator('.view-lines')).toContainText('SPLIT SEED B');
        await expect(page.locator('[id="status.editor.selection"]')).toContainText('行 2，列 3');
      } else {
        await expect(page.locator('.notification-list-item-message').filter({ hasText: action === 'identity' ? 'Gateway 或访问凭据已改变' : '编辑器组' }).last()).toBeVisible();
        await expect(page.getByRole('tab', { name: new RegExp(name.replaceAll('.', '\\.')) })).toHaveCount(0);
      }
      result.acceptedActions.push({ action, name, hiddenBeforeResponse: true, ...original });
    } finally { release(); await page.unroute(pattern, delay); }
  }
  for (const field of ['pageRead', 'firstPage', 'nextPage']) {
    expect(result.normalLatency.first[field].elapsedMs).toBeLessThanOrEqual(3000);
    expect(result.normalLatency[field].p95).toBeLessThanOrEqual(500);
    expect(result.normalLatency[field].max).toBeLessThanOrEqual(1500);
    expect(Math.max(...warm.map(sample => sample[field].bytes))).toBeLessThanOrEqual(512 * 1024);
  }
  // 以页面首次可操作、分支结算及点击续查后的可用状态为终点，保留完整交互成本。
  for (const field of ['firstActionableMs', 'finalMs', 'continuationMs']) {
    expect(result.normalLatency.first[field]).toBeLessThanOrEqual(3000);
    expect(result.normalLatency[field].p95).toBeLessThanOrEqual(500);
    expect(result.normalLatency[field].max).toBeLessThanOrEqual(1500);
  }
  expect(result.warmWorkspaceReads).toEqual([]);
  expect(Math.max(...result.normalLatency.opens.map(sample => sample.elapsedMs))).toBeLessThanOrEqual(2000);
  await Promise.all(responseReads);
  expect(responseErrors).toEqual([]);
  expect(result.requests.filter(item => ['/api/v1/session-catalog/search', '/api/v1/session-threads/search', '/api/v1/resources/navigation'].includes(item.path) && item.query !== 'budgetcontract')).toEqual([]);
  expect(result.forbiddenWrites).toEqual([]);
  expect(result.pageErrors).toEqual([]);
  result.phase = 'complete';
} catch (error) { failure = error; }
finally {
  try { if (failure && page) await page.screenshot({ path: output.replace(/\.json$/, '.failure.png'), fullPage: true }); }
  catch (error) { failure = new AggregateError([failure, error], '场景与截图均失败'); }
  if (failure) result.error = String(failure.stack ?? failure);
  await writeFile(output, JSON.stringify(result, null, 2) + '\n');
  await run.close();
}
if (failure) throw failure;
console.log(JSON.stringify({ phase: result.phase, output }));
