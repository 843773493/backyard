import { expect, test } from 'bun:test';
import { join, resolve } from 'node:path';
import { pathToFileURL } from 'node:url';
import { build } from '../../../../support/workbench/build.mjs';
import { buildSourcePlugin, pinnedUpstreamCommit, sourceTransform } from '../../../../../src/clients/workbench/scripts/sourceTransform.mjs';
import { TestRunContext } from '../../../../harness/js/run-context.mjs';

const run = await TestRunContext.fromTestFile('tests/integration/clients/web/quick_access/file_open_menu.test.mjs').prepare();
const root = resolve('src/clients/workbench'), bundle = join(run.artifactsDir, 'file-open-menu.fixture.mjs');
await build({ stdin: { contents: `
import './tests/harness/js/workbench-locale.ts';
export { showFileTreeMenu } from './src/clients/workbench/src/resources/fileOpenMenu.js';
export { workspaceFileSource } from './src/clients/workbench/src/workspace/workspaceFiles.js';
export { IEditorGroupsService, GroupDirection } from './src/clients/workbench/upstream/src/vs/workbench/services/editor/common/editorGroupsService.js';
export { findGroup } from './src/clients/workbench/upstream/src/vs/workbench/services/editor/common/editorGroupFinder.js';
export { ACTIVE_GROUP, SIDE_GROUP } from './src/clients/workbench/upstream/src/vs/workbench/services/editor/common/editorService.js';
export { EditorActivation } from './src/clients/workbench/upstream/src/vs/platform/editor/common/editor.js';
export { IConfigurationService } from './src/clients/workbench/upstream/src/vs/platform/configuration/common/configuration.js';
`, resolveDir: resolve('.') }, outfile: bundle, bundle: true, format: 'esm', platform: 'browser', target: 'es2024',
  plugins: [buildSourcePlugin(root, sourceTransform(root, { commit: pinnedUpstreamCommit }, []))],
  tsconfig: join(root, 'tsconfig.jsonc'), logLevel: 'silent' });
const m = await import(pathToFileURL(bundle).href);
const owner = { gatewayId: 'gateway_aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa', workspaceId: '019a0000-0000-7000-8000-000000000001', sessionId: 'file-menu' };
const rootUri = `backyard://${owner.gatewayId}/workspace/${owner.workspaceId}/resources/files/root`;
const path = `${rootUri}/file.txt`;

// 执行真实菜单 Action；仅组服务、编辑器 writer 和打开方式选择结果为边界装具。
function fixture(direction = 'right', existing = true, kind = 'file') {
  const makeGroup = id => ({ id, editors: [], isLocked: false, isActive: () => false });
  const source = makeGroup(1), other = makeGroup(2), side = makeGroup(3), live = new Map([[1, source], [2, other]]);
  const opened = [], located = [], added = [], picking = Promise.withResolvers();
  let menu;
  const groups = { activeGroup: source, getPart: group => { expect(group).toBe(source); return groups; }, getGroup: id => live.get(id),
    getGroups: () => [...live.values()],
    findGroup(location, from) { located.push({ location, from }); return existing ? side : undefined; },
    addGroup(from, direction) { added.push({ from, direction }); live.set(side.id, side); return side; } };
  const configuration = { getValue: key => key === 'workbench.editor.openSideBySideDirection' ? direction
    : key === 'workbench.editor.useModal' ? 'off' : false };
  const accessor = { get: service => service === m.IEditorGroupsService ? groups : configuration };
  const instantiation = { createInstance: () => ({ pick: () => picking.promise }) };
  const created = [];
  const request = { path, kind, anchor: { x: 3, y: 5 }, source: { focus() {} }, onHide() {},
    groups: [[{ id: 'createFile', label: '新建文件', run: () => created.push(path) }]] };
  m.showFileTreeMenu(request, owner, { showContextMenu: value => { menu = value; } },
    { openEditor: async (input, preferred) => {
      const [target, activation] = await m.findGroup(accessor, input, preferred);
      opened.push({ input, target: target.id, preferred, activation });
    } }, groups, instantiation, source);
  groups.activeGroup = other;
  return { source, side, other, groups, configuration, accessor, live, opened, located, added, picking, created,
    actions: menu.getActions(),
    action: name => menu.getActions().find(action => action.id === `backyard.file.${name}`),
    dispose: () => menu.onHide() };
}

test('文件编辑和文件操作同级展示，目录提供复制 URI 与文件操作', async () => {
  const file = fixture();
  const directory = fixture('right', true, 'directory');
  try {
    const ids = file.actions.map(action => action.id);
    expect(ids).toContain('backyard.file.openWith');
    expect(ids).toContain('backyard.fileTree.createFile');
    expect(directory.actions.map(action => action.id)).toEqual(['backyard.resource.copyUri', 'vs.actions.separator', 'backyard.fileTree.createFile']);
    await file.actions.find(action => action.id === 'backyard.fileTree.createFile').run();
    expect(file.created).toEqual([path]);
  } finally { file.dispose(); directory.dispose(); }
});

for (const [name, pinned] of [['open', true], ['preview', false]]) test(`${name}保留右键发起组和预览选项`, async () => {
  const f = fixture();
  try {
    await f.action(name).run();
    expect(f.opened).toHaveLength(1); expect(f.opened[0].target).toBe(f.source.id);
    expect(f.opened[0].input.options).toEqual({ pinned, sourceGroup: f.source.id });
    expect(m.workspaceFileSource(f.opened[0].input.resource)).toEqual({ gatewayId: owner.gatewayId, workspaceId: owner.workspaceId, path, root: rootUri });
    expect(f.located).toEqual([]);
  } finally { f.dispose(); }
});

for (const direction of ['right', 'down']) for (const existing of [true, false]) test(`侧开按${direction}配置从原组${existing ? '查找' : '新建'}，不随活动组`, async () => {
  const f = fixture(direction, existing);
  try {
    await f.action('openSide').run();
    const expected = direction === 'down' ? m.GroupDirection.DOWN : m.GroupDirection.RIGHT;
    expect(f.located).toEqual([{ location: { direction: expected }, from: f.source }]);
    expect(f.added).toEqual(existing ? [] : [{ from: f.source, direction: expected }]);
    expect(f.opened[0].target).toBe(f.side.id); expect(f.opened[0].input.options.pinned).toBe(true);
  } finally { f.dispose(); }
});

test('下方打开固定原组并忽略侧开方向设置', async () => {
  const f = fixture();
  try {
    await f.action('openBelow').run();
    expect(f.located).toEqual([{ location: { direction: m.GroupDirection.DOWN }, from: f.source }]);
    expect(f.added).toEqual([]);
    expect(f.opened[0].target).toBe(f.side.id);
  } finally { f.dispose(); }
});

for (const name of ['open', 'preview', 'openSide', 'openBelow', 'openWith']) test(`${name}在发起组关闭后拒绝改投且不新建组`, async () => {
  const f = fixture();
  try {
    const pending = Promise.resolve().then(() => f.action(name).run());
    if (name === 'openWith') await Promise.resolve();
    f.live.delete(f.source.id); f.picking.resolve({ override: 'test-editor', preserveFocus: true });
    await expect(pending).rejects.toThrow('发起打开的编辑器组已关闭');
    expect(f.opened).toEqual([]); expect(f.located).toEqual([]); expect(f.added).toEqual([]);
  } finally { f.picking.resolve(); f.dispose(); }
});

test('打开方式取消零打开，确认后保留原组、编辑器选择和后台选项', async () => {
  for (const options of [undefined, { override: 'test-editor', preserveFocus: true }]) {
    const f = fixture();
    try {
      const pending = f.action('openWith').run(); f.picking.resolve(options); await pending;
      expect(f.opened).toHaveLength(options ? 1 : 0);
      if (options) expect(f.opened[0]).toMatchObject({ target: f.source.id, input: { options: { ...options, pinned: true, sourceGroup: f.source.id } } });
    } finally { f.picking.resolve(); f.dispose(); }
  }
});


test('普通打开避开锁定发起组，原生复用已打开编辑器', async () => {
  const f = fixture();
  try {
    f.source.isLocked = true;
    await f.action('open').run();
    expect(f.opened[0].target).toBe(f.other.id);
    expect(f.opened[0].preferred).toBe(m.ACTIVE_GROUP);
    f.configuration.getValue = key => key === 'workbench.editor.revealIfOpen' ? true : 'off';
    f.side.editors = [{ matches: () => true, hasCapability: () => false }];
    f.live.set(f.side.id, f.side);
    await f.action('open').run();
    expect(f.opened[1].target).toBe(f.side.id);
    expect(f.added).toEqual([]);
  } finally { f.dispose(); }
});

test('锁定相邻组不接收新文件；已有文件可在锁定相邻组后台侧开', async () => {
  const f = fixture();
  try {
    f.side.isLocked = true;
    await f.action('openSide').run();
    expect(f.added).toEqual([{ from: f.source, direction: m.GroupDirection.RIGHT }]);
    expect(f.opened[0].preferred).toBe(m.SIDE_GROUP);
    f.side.editors = [{ matches: () => true, hasCapability: () => false }];
    f.added.length = 0;
    const [group, activation] = await m.findGroup(f.accessor, { resource: {}, options: { sourceGroup: 1, preserveFocus: true } }, m.SIDE_GROUP);
    expect(group).toBe(f.side); expect(activation).toBeUndefined(); expect(f.added).toEqual([]);
  } finally { f.dispose(); }
});

test('明确目标可进入锁定组；未传发起组保持原活动组行为，失效发起组零建组', async () => {
  const f = fixture();
  try {
    f.source.isLocked = true;
    expect((await m.findGroup(f.accessor, { resource: {} }, f.source.id))[0]).toBe(f.source);
    expect((await m.findGroup(f.accessor, { resource: {} }, m.ACTIVE_GROUP))[0]).toBe(f.other);
    f.live.delete(f.source.id);
    expect(() => m.findGroup(f.accessor, { resource: {}, options: { sourceGroup: 1 } }, m.SIDE_GROUP)).toThrow('closed');
    expect(f.added).toEqual([]); expect(f.located).toEqual([]);
  } finally { f.dispose(); }
});


test('普通后台打开沿原激活规则，全组锁定时只在发起组旁创建一次', async () => {
  const f = fixture();
  try {
    const [, activation] = await m.findGroup(f.accessor, { resource: {}, options: { sourceGroup: 1, preserveFocus: true } }, m.ACTIVE_GROUP);
    expect(activation).toBe(m.EditorActivation.ACTIVATE);
    f.source.isLocked = f.other.isLocked = true;
    const [created] = await m.findGroup(f.accessor, { resource: {}, options: { sourceGroup: 1 } }, m.ACTIVE_GROUP);
    expect(created).toBe(f.side); expect(f.added).toEqual([{ from: f.source, direction: m.GroupDirection.RIGHT }]);
    f.source.editors = [{ matches: () => true, hasCapability: () => false }];
    expect((await m.findGroup(f.accessor, { resource: {}, options: { sourceGroup: 1 } }, m.ACTIVE_GROUP))[0]).toBe(f.source);
  } finally { f.dispose(); }
});
