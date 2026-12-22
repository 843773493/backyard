import { afterAll, beforeAll, expect, test } from 'bun:test';
import { join, resolve } from 'node:path';
import { chromium } from 'playwright';
import { build } from '../../../../../support/workbench/build.mjs';
import { buildSourcePlugin, pinnedUpstreamCommit, sourceTransform } from '../../../../../../src/clients/workbench/scripts/sourceTransform.mjs';
import { TestRunContext } from '../../../../../harness/js/run-context.mjs';

const run = await TestRunContext.fromTestFile('tests/integration/clients/web/quick_access/resources/agent_spec.test.mjs').prepare();
const workbench = resolve('src/clients/workbench'), bundle = join(run.artifactsDir, 'agent-spec.mjs');
await build({ entryPoints: [resolve('tests/integration/clients/web/quick_access/resources/agent_spec.fixture.mjs')],
  outfile: bundle, bundle: true, format: 'esm', platform: 'browser', target: 'es2024', loader: { '.css': 'empty' }, tsconfig: join(workbench, 'tsconfig.jsonc'),
  plugins: [buildSourcePlugin(workbench, sourceTransform(workbench, { commit: pinnedUpstreamCommit }, []))], logLevel: 'silent' });
const server = Bun.serve({ hostname: '127.0.0.1', port: 0, fetch(request) {
  return new URL(request.url).pathname === '/' ? new Response('<!doctype html><title>来源合同</title>')
    : new Response(Bun.file(bundle), { headers: { 'content-type': 'text/javascript' } });
} });
run.addCleanup('来源合同静态服务', () => server.stop(true));
let browser;
beforeAll(async () => { browser = await chromium.launch({ executablePath: process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH ?? Bun.which('chromium'),
  headless: true, args: ['--no-sandbox', '--disable-dev-shm-usage'] }); run.addCleanup('Chromium', () => browser.close()); });
afterAll(() => run.close());
async function exercise(mode, contract = 'agentSpecContract') {
  const page = await browser.newPage(), errors = [];
  page.on('pageerror', cause => errors.push(String(cause)));
  try {
    await page.goto(server.url.href);
    const result = await page.evaluate(({ mode, contract }) => import('/agent-spec.mjs').then(module => module[contract](mode)), { mode, contract });
    expect(errors).toEqual([]); return result;
  } finally { await page.close(); }
}
const parses = result => result.requests.filter(item => item.path.endsWith('/parse'));
test('来源候选直接复制原规范引用，不打开、不读正文且保留选择器', async () => {
  const result = await exercise('copy');
  expect(result.errors).toEqual([]);
  expect(result.rows.every(row => row.copy)).toBe(true);
  expect(parses(result)).toHaveLength(1);
  expect(parses(result)[0].body.resource_gateway_id).toBe(`gateway_${'b'.repeat(32)}`);
  expect(result.copied).toEqual([`backyard://gateway_${'b'.repeat(32)}/workspace/019a0000-0000-7000-8000-000000000001/resources/agent-spec/root/AGENTS.md`]);
  expect(result.hidden).toBe(false); expect(result.opened).toEqual([]); expect(result.references).toEqual([]);
});
for (const mode of ['copy-mismatch', 'copy-identity', 'copy-gateway', 'copy-gateway-returned']) test(`${mode}拒绝把错误或迟到的引用写入剪贴板`, async () => {
  const result = await exercise(mode);
  expect(result.errors.join('')).toMatch(/归属不匹配|身份|凭据/);
  expect(result.copied).toEqual([]); expect(result.references).toEqual([]); expect(result.opened).toEqual([]);
  expect(parses(result)).toHaveLength(1);
});
test('同名来源按完整owner区分，候选／高亮零正文读取与激活', async () => {
  const result = await exercise('browse');
  expect(result.rows).toHaveLength(2); expect(result.rows[0].id).not.toBe(result.rows[1].id);
  expect(result.rows.every(row => row.selectable && row.highlights.label.length)).toBe(true);
  expect(result.requests.every(item => item.method === 'GET')).toBe(true);
  expect(result.references).toEqual([]); expect(result.opened).toEqual([]);
});
for (const mode of ['close', 'identity']) test(`${mode}取消真实读取且不发布迟到来源`, async () => {
  const result = await exercise(mode);
  expect(result.aborted).toBe(true); expect(parses(result)).toEqual([]); expect(result.references).toEqual([]);
  if (mode === 'close') expect(result.rows.map(item => item.id)).toEqual(result.rowsBeforeCancel);
  else expect(result.rows.map(item => item.id)).toEqual(['source-access-invalidated']);
});
test('范围取消保留原owner与发起组，且零打开', async () => {
  const result = await exercise('scope-cancel');
  expect(result.shows).toHaveLength(1); expect(result.shows[0].options.providerOptions.searchGroup).toBe(7);
  expect(result.shows[0].options.providerOptions.searchOwners).toHaveLength(2);
  expect(parses(result)).toEqual([]); expect(result.references).toEqual([]);
});
test('二级范围选择期间Gateway离开后切回仍拒绝重新打开旧来源', async () => {
  const result = await exercise('scope-gateway-returned');
  expect(result.errors.join('')).toContain('凭据已改变'); expect(result.shows).toEqual([]);
  expect(result.choices).toHaveLength(1); expect(parses(result)).toEqual([]); expect(result.opened).toEqual([]);
});
for (const mode of ['focus-cancel', 'focus-many-cancel']) test(`${mode}首次真实候选自动聚焦，原Controller取消仍零交付`, async () => {
  const result = await exercise(mode);
  expect(result.errors).toEqual([]);
  expect(result.focus.initialActive).toEqual([result.focus.firstId]);
  expect(result.focus.finalActive).toEqual([result.focus.firstId]);
  expect(result.focus.activeObjectRefreshed).toBe(true);
  expect(result.focus.initialSelected).toEqual([]); expect(result.focus.finalSelected).toEqual([]);
  expect(result.focus.cancelled).toEqual([]); expect(parses(result)).toEqual([]); expect(result.opened).toEqual([]);
});
test('已聚焦来源消失后新候选不替代原目标，取消零交付', async () => {
  const result = await exercise('focus-removed');
  expect(result.errors).toEqual([]); expect(result.focus.initialActive).toEqual([result.focus.firstId]);
  expect(result.focus.hasReplacement).toBe(true); expect(result.focus.finalActive).toEqual([]);
  expect(result.focus.finalSelected).toEqual([]); expect(result.focus.cancelled).toEqual([]);
  expect(parses(result)).toEqual([]); expect(result.opened).toEqual([]);
});
for (const mode of ['stopped', 'unsupported', 'no-owner']) test(`${mode}明确能力错误且不伪造可打开候选`, async () => {
  const result = await exercise(mode); expect(parses(result)).toEqual([]); expect(result.opened).toEqual([]);
  if (mode === 'stopped') { expect(result.rows[1].selectable).toBe(false); expect(result.rows[1].label).toContain('stopped'); }
  else expect(result.rows.every(item => !item.selectable)).toBe(true);
  if (mode === 'no-owner') expect(result.requests).toEqual([]);
});
for (const mode of ['open', 'side', 'pinned', 'background', 'no-preview', 'freeze']) test(`${mode}复用原Opener并固定远端来源、编辑器组及修饰键`, async () => {
  const result = await exercise(mode);
  expect(result.errors).toEqual([]); expect(parses(result)).toHaveLength(1);
  expect(parses(result)[0].body.resource_gateway_id).toBe(`gateway_${'b'.repeat(32)}`);
  expect(result.references).toHaveLength(1); expect(result.released).toBe(1); expect(result.opened).toHaveLength(1);
  expect(result.opened[0].source.gatewayId).toBe(`gateway_${'b'.repeat(32)}`);
  expect(result.opened[0].group).toBe(mode === 'side' ? -2 : -1);
  expect(result.opened[0].options.sourceGroup).toBe(7);
  expect(result.opened[0].options.preserveFocus).toBe(mode === 'background');
  expect(result.opened[0].options.pinned).toBe(['pinned', 'background', 'no-preview'].includes(mode));
});
test('parse归属不匹配时不读取、不打开替代来源', async () => {
  const result = await exercise('mismatch');
  expect(parses(result)).toHaveLength(1); expect(result.errors.join('')).toContain('归属不匹配');
  expect(result.references).toEqual([]); expect(result.opened).toEqual([]);
});
test('发起编辑器组关闭时释放原引用且不创建空分屏', async () => {
  const result = await exercise('closed-group');
  expect(result.errors.join('')).toContain('编辑器组已关闭'); expect(result.released).toBe(1);
  expect(result.opened).toEqual([]); expect(result.addedGroups).toBe(0);
});
for (const mode of ['open-parse-identity', 'open-model-identity', 'open-model-gateway', 'open-parse-gateway-returned', 'open-model-gateway-returned']) test(`${mode}拒绝身份改变后的迟到打开并释放引用`, async () => {
  const result = await exercise(mode);
  expect(result.errors).toHaveLength(1); expect(result.errors[0]).toContain('Gateway 或访问凭据已改变');
  expect(result.opened).toEqual([]); expect(result.addedGroups).toBe(0);
  expect(result.references).toHaveLength(mode.startsWith('open-parse-') ? 0 : 1);
  expect(result.released).toBe(mode.startsWith('open-parse-') ? 0 : 1);
});
for (const mode of ['file', 'thread', 'session']) test(`${mode}规范URI沿原目标与编辑器选项打开`, async () => {
  const result = await exercise(mode, 'resourceOpenTargetContract');
  expect(result.errors).toEqual([]); expect(result.addedGroups).toBe(0); expect(result.opened).toHaveLength(1);
  expect(result.opened[0].group).toBe(-2); expect(result.opened[0].options).toEqual({ pinned: true, sourceGroup: 7 });
  if (mode === 'file') expect(result.opened[0].source).toMatchObject(result.owner);
  else expect(result.opened[0].owner).toMatchObject({ ...result.owner, threadId: result.threadId });
  expect(result.requests.filter(item => item.path.endsWith('/main-thread'))).toHaveLength(mode === 'session' ? 1 : 0);
});
for (const mode of ['file-route-identity', 'thread-route-identity', 'session-route-identity', 'session-main-identity', 'session-main-gateway',
  'file-route-gateway-returned', 'thread-route-gateway-returned', 'session-route-gateway-returned', 'session-main-gateway-returned']) test(`${mode}重解路由与main期间身份改变不继续打开`, async () => {
  const result = await exercise(mode, 'resourceOpenTargetContract');
  expect(result.errors).toHaveLength(1); expect(result.errors[0]).toContain('Gateway 或访问凭据已改变');
  expect(result.opened).toEqual([]); expect(result.addedGroups).toBe(0);
  expect(result.subscriptionsAfterOpen).toBe(0);
  expect(result.requests.filter(item => item.path.endsWith('/main-thread'))).toHaveLength(mode.includes('-main-') ? 1 : 0);
});
for (const mode of ['item', 'item-with-turn']) test(`${mode}规范URI只核验位置并打开原Thread`, async () => {
  const result = await exercise(mode, 'resourceOpenTargetContract');
  expect(result.errors).toEqual([]); expect(result.opened).toHaveLength(1);
  expect(result.opened[0].owner).toMatchObject({ ...result.owner, threadId: result.threadId });
  expect(result.opened[0].group).toBe(-2);
  expect(result.subscriptionsAfterOpen).toBe(1);
  expect(result.opened[0].options).toEqual({ pinned: true, sourceGroup: 7, backyardMessage: result.location });
  expect(result.requests.filter(item => item.path.endsWith('/items/inspect')).map(item => item.body))
    .toEqual([{ item_id: 'internal-item', operation: 'location' }]);
  expect(result.requests.filter(item => item.path.endsWith('/main-thread'))).toEqual([]);
});
for (const mode of ['item-location-missing', 'item-identity']) test(`${mode}拒绝无定位或失效身份，不降级打开原文`, async () => {
  const result = await exercise(mode, 'resourceOpenTargetContract');
  expect(result.errors).toHaveLength(1);
  expect(result.errors[0]).toContain(mode === 'item-identity' ? 'Gateway 或访问凭据已改变' : '未返回已核验的定位信息');
  expect(result.opened).toEqual([]); expect(result.addedGroups).toBe(0);
  expect(result.subscriptionsAfterOpen).toBe(0);
  expect(result.requests.filter(item => item.path.endsWith('/items/inspect'))).toHaveLength(1);
});
