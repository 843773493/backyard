import { afterAll, beforeAll, expect, test } from 'bun:test';
import { join, resolve } from 'node:path';
import { chromium } from 'playwright';
import { build } from '../../../../support/workbench/build.mjs';
import { buildSourcePlugin, pinnedUpstreamCommit, sourceTransform } from '../../../../../src/clients/workbench/scripts/sourceTransform.mjs';
import { TestRunContext } from '../../../../harness/js/run-context.mjs';

const run = await TestRunContext.fromTestFile('tests/integration/clients/web/quick_access/session_actions.test.mjs').prepare();
const workbench = resolve('src/clients/workbench'), bundle = join(run.artifactsDir, 'session-actions.mjs');
await build({ entryPoints: [resolve('tests/integration/clients/web/quick_access/session_actions.fixture.mjs')],
  outfile: bundle, bundle: true, format: 'esm', platform: 'browser', target: 'es2024', tsconfig: join(workbench, 'tsconfig.jsonc'),
  plugins: [buildSourcePlugin(workbench, sourceTransform(workbench, { commit: pinnedUpstreamCommit }, []))], logLevel: 'silent' });
const server = Bun.serve({ hostname: '127.0.0.1', port: 0, fetch(request) {
  return new URL(request.url).pathname === '/' ? new Response('<!doctype html><title>会话动作合同</title>')
    : new Response(Bun.file(bundle), { headers: { 'content-type': 'text/javascript' } });
} });
run.addCleanup('会话动作合同静态服务', () => server.stop(true));
let browser;
beforeAll(async () => {
  browser = await chromium.launch({ executablePath: process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH ?? Bun.which('chromium'),
    headless: true, args: ['--no-sandbox', '--disable-dev-shm-usage'] });
  browser.on('disconnected', () => console.info('会话动作合同 Chromium 已断开'));
  run.addCleanup('会话动作合同 Chromium', () => browser.close());
});
afterAll(() => run.close());
async function exercise(mode, name = 'sessionActionContract') {
  console.info(`会话动作合同 ${mode}：创建页面`);
  const page = await browser.newPage(), errors = [];
  page.on('pageerror', cause => errors.push(String(cause)));
  page.on('crash', () => console.error(`会话动作合同 ${mode}：Chromium 页面崩溃`));
  try {
    await page.goto(server.url.href);
    console.info(`会话动作合同 ${mode}：执行真实命令或 Provider`);
    const result = await page.evaluate(({ mode, name }) => import('/session-actions.mjs').then(module => module[name](mode)), { mode, name });
    expect(errors).toEqual([]);
    return result;
  } finally { await page.close(); }
}
const key = letter => JSON.stringify([`gateway_${letter.repeat(32)}`, '019a0000-0000-7000-8000-000000000001']);
for (const mode of ['origin', 'explicit', 'rename', 'mutation']) test(`${mode} 冻结明确 Session，经原导航 writer 结算，不误用 child 标题或旧路由`, async () => {
  const result = await exercise(mode);
  expect(result.calls).toEqual([{ action: mode === 'rename' ? 'rename' : 'delete', sessionId: `ses_${'c'.repeat(32)}`,
    title: '权威会话标题', workspaceKey: key(mode === 'origin' ? 'b' : 'a') }]);
  expect(result.picks).toEqual([]); expect(result.errors).toEqual([]);
  expect(result.requests.map(item => [item.path, item.method])).toEqual([
    ['/api/gateway/workspaces', 'GET'], [`/api/v1/sessions/ses_${'c'.repeat(32)}`, 'GET'],
  ]);
  expect(result.requests[0].query).toBe('?check_health=false');
  expect(result.requests[1].gateway).toBe(`gateway_${(mode === 'origin' ? 'b' : 'a').repeat(32)}`);
});
test('没有发起 Session 时沿原有界 session Provider 只选择，接受不打开 Thread', async () => {
  const result = await exercise('pick-select');
  expect(result.picks).toHaveLength(1); expect(result.picks[0].value).toBe('session ');
  expect(result.picks[0].options.providerOptions).toEqual({ resourceSelection: 'session',
    searchOwners: [{ gatewayId: `gateway_${'a'.repeat(32)}`, workspaceId: '019a0000-0000-7000-8000-000000000001' }] });
  expect(result.calls[0].workspaceKey).toBe(key('a')); expect(result.errors).toEqual([]);
});
for (const mode of ['pick-cancel', 'scope-cancel']) test(`${mode} 取消不读取会话或写入业务`, async () => {
  const result = await exercise(mode);
  expect(result.calls).toEqual([]); expect(result.requests).toEqual([]); expect(result.errors).toEqual([]);
});
for (const [mode, reason] of [['pick-folder', '目录不能'], ['removed', '缺少唯一已登记'], ['deleted', '原会话已删除'],
  ['wrong-session', '归属不一致'], ['wrong-workspace', '归属不一致'], ['corrupt-origin', 'URI malformed'], ['offline', '明确启动或连接']]) test(`${mode} 明确拒绝，不改投同名目标`, async () => {
  const result = await exercise(mode);
  expect(result.calls).toEqual([]); expect(result.errors).toHaveLength(1); expect(result.errors[0]).toContain(reason);
  if (mode === 'offline') expect(result.requests.map(item => item.path)).toEqual(['/api/gateway/workspaces']);
});
for (const mode of ['late-token', 'late-gateway', 'late-view']) test(`${mode} 异步读取或挂载期间身份失效，拒绝尚未接受动作`, async () => {
  const result = await exercise(mode);
  expect(result.calls).toEqual([]); expect(result.errors).toHaveLength(1); expect(result.errors[0]).toContain('访问凭据已改变');
});
test('原 writer 已接受后不因凭据变化撤销或自动重放', async () => {
  const result = await exercise('accepted');
  expect(result.completedBeforeOwner).toBe(false); expect(result.calls).toHaveLength(1); expect(result.errors).toEqual([]);
});

for (const mode of ['session-selection', 'session-rename', 'session-fork', 'session-delete']) test(`${mode} 沿真实Provider保持同名跨Gateway身份和原按钮`, async () => {
  const result = await exercise(mode, 'sessionPickerContract');
  expect(result.errors).toEqual([]); expect(result.requests).toHaveLength(1);
  expect(result.requests[0].queries.map(query => query.category)).toEqual(['catalog']);
  expect(result.candidates).toHaveLength(2);
  const target = { owner: { gatewayId: `gateway_${'b'.repeat(32)}`, workspaceId: '019a0000-0000-7000-8000-000000000001' }, sessionId: 'same-session' };
  expect(result.candidates[1].target).toEqual(target);
  if (mode === 'session-selection') {
    expect(result.commands).toEqual([]); expect(result.candidates.every(item => item.buttons.length === 0)).toBe(true);
    expect(result.folder).toEqual({ hasAccept: false, pickable: false });
  } else {
    expect(result.commands).toEqual([{ id: `boxteam.session.${mode === 'session-delete' ? 'delete' : mode === 'session-fork' ? 'fork' : 'rename'}`, target }]);
    expect(result.candidates[1].buttons).toEqual(['在侧边打开', '重命名会话', '创建上下文分支', '永久删除会话']);
    expect(result.folder.hasAccept).toBe(true);
  }
});

for (const mode of ['fork-origin', 'fork-explicit']) test(`${mode} 分支命令保持精确child和显式展示快照`, async () => {
  const result = await exercise(mode);
  expect(result.errors).toEqual([]); expect(result.picks).toEqual([]);
  expect(result.calls).toEqual([{ action: 'fork', sessionId: `ses_${'c'.repeat(32)}`, title: '权威会话标题',
    workspaceKey: key(mode === 'fork-origin' ? 'b' : 'a'),
    source: mode === 'fork-origin' ? { threadId: `thr_${'d'.repeat(32)}` }
      : { threadId: 'explicit-child', itemId: 'explicit-item', sourceViewId: 'explicit-view', sourceViewRevision: 7 } }]);
  expect(result.requests.map(item => item.path)).toEqual(['/api/gateway/workspaces', `/api/v1/sessions/ses_${'c'.repeat(32)}`]);
});

test('只选择未打开Thread保留精确child，确认不打开、不复制或创建分支', async () => {
  const result = await exercise('thread-selection', 'threadPickerContract');
  expect(result.errors).toEqual([]); expect(result.commands).toEqual([]); expect(result.calls).toEqual(['hide']);
  expect(result.requests).toHaveLength(1);
  expect(result.requests[0].queries.map(query => query.category)).toEqual(['thread']);
  expect(result.candidates).toHaveLength(2);
  expect(result.candidates.every(item => item.buttons.length === 0)).toBe(true);
  expect(result.candidates[1].resource).toContain(`gateway_${'b'.repeat(32)}`);
  expect(result.candidates[1].resource).toContain('/same-child-2');
});

for (const mode of ['thread-fork', 'thread-recent-fork']) test(`${mode} 同名跨Gateway候选只从指定child创建分支，不打开编辑器`, async () => {
  const result = await exercise(mode, 'threadPickerContract');
  expect(result.errors).toEqual([]); expect(result.requests).toHaveLength(1);
  expect(result.requests[0].queries.map(query => query.category)).toEqual(['thread']);
  expect(result.threadReads).toEqual(mode === 'thread-recent-fork' ? [{
    owner: { gateway_id: `gateway_${'b'.repeat(32)}`, workspace_id: '019a0000-0000-7000-8000-000000000001' },
    parameters: { limit: '1', scope: 'active', recent: 'same-child-2' },
  }] : []);
  expect(result.candidates).toHaveLength(2);
  expect(result.commands).toEqual([{ id: 'boxteam.session.fork', target: {
    owner: { gatewayId: `gateway_${'b'.repeat(32)}`, workspaceId: '019a0000-0000-7000-8000-000000000001' },
    sessionId: 'same-session', source: { threadId: 'same-child-2' },
  } }]);
  const target = result.candidates.find(item => item.resource.includes(`gateway_${'b'.repeat(32)}`));
  expect(target.buttons).toEqual(['在侧边打开', ...(mode === 'thread-recent-fork' ? ['从最近打开中移除'] : []), '复制资源 URI', '创建上下文分支']);
  expect(result.calls).toEqual(['hide']);
});
