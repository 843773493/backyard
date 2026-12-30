import { t } from '../../../../src/clients/shared/core/i18n/index.js';
import { errorMessage } from '../../../../src/clients/web/src/utils/errorMessage.js';
import { afterAll, expect, test } from 'bun:test';
import { createHash } from 'node:crypto';
import { readFile, writeFile } from 'node:fs/promises';
import { join } from 'node:path';
import ts from '../../../../src/clients/workbench/node_modules/typescript/lib/typescript.js';
import { parse, parseTree } from '../../../../src/clients/workbench/upstream/src/vs/base/common/json.js';
import { applyEdits, setProperty } from '../../../../src/clients/workbench/upstream/src/vs/base/common/jsonEdit.js';
import { TestRunContext } from '../../../harness/js/run-context.mjs';

// 实际声明依赖同一产品翻译入口。
const localizedFunction = (...parts) => new Function('t', ...parts).bind(undefined, t);

const run = await TestRunContext.fromTestFile('tests/integration/clients/web/settings_private_parameter_location.test.mjs').prepare();
const path = 'src/clients/workbench/src/settings/sources/pluginConfiguration.ts';
const source = await readFile(path, 'utf8');
const parsed = ts.createSourceFile(path, source, ts.ScriptTarget.Latest, true);
const ownerPath = 'src/clients/workbench/src/settings/sources/sourceOwner.ts';
const ownerSource = await readFile(ownerPath, 'utf8');
const ownerParsed = ts.createSourceFile(ownerPath, ownerSource, ts.ScriptTarget.Latest, true);
const sourceDocumentPathNode = ownerParsed.statements.find(item => item.name?.text === 'sourceDocumentPath');
if (!sourceDocumentPathNode) throw new Error('实际源码缺少 sourceDocumentPath');
const sourceDocumentPathCode = ts.transpile(ts.createPrinter().printNode(ts.EmitHint.Unspecified, sourceDocumentPathNode, ownerParsed).replace(/^export /gm, ''),
  { target: ts.ScriptTarget.ES2022, module: ts.ModuleKind.None });
const sourceDocumentPath = new Function(`${sourceDocumentPathCode}\nreturn sourceDocumentPath;`)();
const names = ['privateParameterLocation', 'updateJsonc', 'containsWriteOnly', 'writeOnlyFields', 'sourceBindings', 'bindingsAt', 'bindingSource', 'bindingJsonc'];
const code = names.map(name => {
  const node = parsed.statements.find(item => item.name?.text === name);
  if (!node) throw new Error(`实际源码缺少 ${name}`);
  return ts.createPrinter().printNode(ts.EmitHint.Unspecified, node, parsed).replace(/^export /gm, '');
}).join('\n');
const factory = localizedFunction('parse', 'parseTree', 'applyEdits', 'setProperty', 'sameBinding', 'sourceDocumentPath',
  `${ts.transpile(code, { target: ts.ScriptTarget.ES2022, module: ts.ModuleKind.None })}\nreturn { privateParameterLocation, updateJsonc, writeOnlyFields, bindingJsonc };`);
const { privateParameterLocation, updateJsonc, writeOnlyFields, bindingJsonc } = factory(parse, parseTree, applyEdits, setProperty,
  (a, b) => a.package_id === b.package_id && a.plugin_id === b.plugin_id, sourceDocumentPath);
afterAll(() => writeFile(join(run.artifactsDir, 'source-fingerprint.json'), JSON.stringify({ files: [
  { path, sha256: createHash('sha256').update(source).digest('hex') },
  { path: ownerPath, sha256: createHash('sha256').update(ownerSource).digest('hex') },
] }, null, 2) + '\n'));

const binding = { package_id: 'probe.package', plugin_id: 'probe', package_version: '1.0.0' };
const wrap = value => ({ plugins: { configuration: { values: { [binding.package_id]: { [binding.plugin_id]: value } } } } });
const sourceDocument = (domain, payload, sourceEffective = payload) => ({ gateway_id: 'gateway-a',
  ...(domain === 'workspace' ? { workspace_id: 'workspace-a' } : {}),
  source_key: 'source', origins: ['runtime', 'workspace_defaults'].filter(key => sourceEffective.plugins?.[key]?.entries)
    .map(key => ({ path: `/plugins/${key}/entries`, source_key: 'source' })),
  jsonc: JSON.stringify({ config_version: domain === 'workspace' ? 7 : 6, settings: { [domain]: payload } }), source_effective: sourceEffective });
const workspaceSource = (payload, sourceEffective) => sourceDocument('workspace', payload, sourceEffective);
const document = value => workspaceSource(wrap(value));

test('数组秘密引用按原 JSONC 数字索引保存和清除，保留兄弟及转义字段名', () => {
  const doc = document({ entries: [{ 'a/b~c': 'old-reference', label: 'first' }, { label: 'sibling' }] });
  const location = privateParameterLocation(doc, binding, '/entries/0/a~1b~0c');
  expect(location.path.slice(-3)).toEqual(['entries', 0, 'a/b~c']);
  expect(location.current).toBe('old-reference');
  const reference = { kind: 'plugin_secret', parameter_pointer: '/entries/0/a~1b~0c', version: 'new' };
  const saved = parse(updateJsonc(doc.jsonc, location.path, reference));
  const value = saved.settings.workspace.plugins.configuration.values[binding.package_id][binding.plugin_id];
  expect(value.entries).toEqual([{ 'a/b~c': reference, label: 'first' }, { label: 'sibling' }]);
  const cleared = parse(updateJsonc(JSON.stringify(saved), location.path, undefined));
  expect(cleared.settings.workspace.plugins.configuration.values[binding.package_id][binding.plugin_id].entries)
    .toEqual([{ label: 'first' }, { label: 'sibling' }]);
});

test('Gateway 和 Workspace 将插件绑定和秘密写入各自的 settings 节点', () => {
  const current = { ...binding, enabled: true };
  const payload = { plugins: { runtime: { entries: [current] }, configuration: { values: {
    [binding.package_id]: { [binding.plugin_id]: { token: 'old', sibling: true } },
  } } } };
  const doc = { ...sourceDocument('gateway', payload), jsonc: JSON.stringify({ config_version: 6, extends: 'base',
    settings: { gateway: payload }, profiles: { base: { settings: { network: {} } } } }), source_effective: payload };
  const saved = parse(bindingJsonc(doc, ['plugins', 'runtime', 'entries'], { ...binding, enabled: false }, false));
  expect(saved.settings.gateway.plugins.runtime.entries).toEqual([{ ...binding, enabled: false }]);
  expect(saved.extends).toBe('base');
  expect(saved.profiles).toEqual({ base: { settings: { network: {} } } });
  const secret = privateParameterLocation(doc, binding, '/token');
  expect(secret.path).toEqual(['settings', 'gateway', 'plugins', 'configuration', 'values', binding.package_id, binding.plugin_id, 'token']);
  expect(secret.current).toBe('old');
  const updated = parse(updateJsonc(doc.jsonc, secret.path, 'new'));
  expect(updated.settings.gateway.plugins.configuration.values[binding.package_id][binding.plugin_id]).toEqual({ token: 'new', sibling: true });
  expect(updated.plugins).toBeUndefined();
  const workspace = workspaceSource(payload);
  const workspaceSaved = parse(bindingJsonc(workspace, ['plugins', 'runtime', 'entries'], { ...binding, enabled: false }, false));
  expect(workspaceSaved.settings.workspace.plugins.runtime.entries).toEqual([{ ...binding, enabled: false }]);
  const workspaceSecret = privateParameterLocation(workspace, binding, '/token');
  expect(workspaceSecret.path).toEqual(['settings', 'workspace', 'plugins', 'configuration', 'values', binding.package_id, binding.plugin_id, 'token']);
  expect(workspaceSecret.current).toBe('old');
});

test('Gateway 插件参数入口向原来源提交 v6 信封，保留父来源和网络配置', async () => {
  const node = parsed.statements.find(item => item.name?.text === 'manageConfig');
  const manageCode = ts.transpile(ts.createPrinter().printNode(ts.EmitHint.Unspecified, node, parsed).replace(/^export /gm, ''),
    { target: ts.ScriptTarget.ES2022, module: ts.ModuleKind.None });
  const original = { config_version: 6, extends: 'parent', settings: { gateway: { plugins: { configuration: { values: {
    [binding.package_id]: { [binding.plugin_id]: { mode: 'old' } },
  } } } }, network: { proxy: { mode: 'direct' } } }, profiles: { parent: { settings: { network: {} } } } };
  const doc = { gateway_id: 'gateway-a', source_key: 'gateway_user', writable: true, jsonc: JSON.stringify(original),
    source_effective: { plugins: { runtime: { entries: [{ ...binding, enabled: true }] } } } };
  let submitted;
  const owner = { async list() { return { sources: [] }; }, async read() { return doc; },
    intent(_key, jsonc) { return { jsonc }; }, async preflight() { return { changed_paths: ['/plugins/configuration/values'] }; } };
  const manage = localizedFunction('ConfigurationSourceOwner', 'pluginEditDocument', 'bindingsAt', 'sameBinding', 'parse',
    'sourceDocumentPath', 'updateJsonc', 'sourceBaseline', 'saveSourceEdit',
    `${manageCode}\nreturn manageConfig;`)(class { constructor() { return owner; } }, async () => owner.read('gateway_user'),
    (value, keys) => keys.reduce((current, key) => current?.[key], value),
    (a, b) => a.package_id === b.package_id && a.plugin_id === b.plugin_id, parse,
    sourceDocumentPath, updateJsonc, () => ({}), async (_owner, intent) => {
      submitted = parse(intent.jsonc);
      return { document: { ...doc, edit: { source_saved: true, state: 'candidate_validated' } } };
    });
  let picks = 0;
  await manage('gateway', { gateway_id: 'gateway-a' }, undefined, {
    async pick() { return ++picks === 1 ? { remove: false } : { save: true }; },
    async input() { return '{"mode":"updated"}'; },
  }, { info() {}, error(message) { throw new Error(message); } }, binding, true, true, undefined,
  () => {}, {}, new AbortController().signal);
  expect(picks).toBe(2);
  expect(submitted).toMatchObject({ config_version: 6, extends: 'parent', profiles: original.profiles,
    settings: { gateway: { plugins: { configuration: { values: { [binding.package_id]: {
      [binding.plugin_id]: { mode: 'updated' },
    } } } } }, network: { proxy: { mode: 'direct' } } } });
  expect(submitted.plugins).toBeUndefined();
});

test('对象的数字键仍是字符串，数组只接受已有的规范索引', () => {
  expect(privateParameterLocation(document({ entries: { '01': {} } }), binding, '/entries/01/token').path.slice(-2))
    .toEqual(['01', 'token']);
  for (const index of ['01', '-1', '١', '2', '-']) {
    expect(() => privateParameterLocation(document({ entries: [{}, {}] }), binding, `/entries/${index}/token`))
      .toThrow('已有数组项');
  }
  for (const pointer of ['', 'entries/0/token', '/entries/0/~2']) {
    expect(() => privateParameterLocation(document({}), binding, pointer)).toThrow('JSON Pointer');
  }
});

test('下层数组必须由用户明确整体覆盖，不能误建对象并丢失兄弟项', () => {
  const doc = workspaceSource(wrap({}), wrap({ entries: [{ label: 'lower' }] }));
  expect(() => privateParameterLocation(doc, binding, '/entries/0/token')).toThrow('完整数组');
});

test('pending 数组结构沿来源合并解析，不借 active 的旧类型决定编辑路径', () => {
  const doc = { ...workspaceSource(wrap({}), wrap({ entries: [{}] })), effective: wrap({ entries: {} }) };
  expect(() => privateParameterLocation(doc, binding, '/entries/0/token')).toThrow('完整数组');
  const objectSource = { ...doc, source_effective: wrap({ entries: {} }), effective: wrap({ entries: [{}] }) };
  expect(privateParameterLocation(objectSource, binding, '/entries/0/token').path.slice(-3)).toEqual(['entries', '0', 'token']);
});

test('参数入口按来源期望版本校验，pending 换版与解绑不受旧 active 绑定阻挡', async () => {
  const node = parsed.statements.find(item => item.name?.text === 'manageConfig');
  const manageCode = ts.transpile(ts.createPrinter().printNode(ts.EmitHint.Unspecified, node, parsed).replace(/^export /gm, ''),
    { target: ts.ScriptTarget.ES2022, module: ts.ModuleKind.None });
  const payload = entries => ({ plugins: { runtime: { entries } } });
  const current = { ...binding, package_version: '2.0.0', enabled: false };
  const doc = { writable: true, source_effective: payload([current]),
    effective: payload([{ ...binding, enabled: true }]), jsonc: '{}' };
  let parameterPrompts = 0;
  const owner = { async list() { return { sources: [] }; }, async read() { return doc; } };
  const manage = localizedFunction('ConfigurationSourceOwner', 'pluginEditDocument', 'bindingsAt', 'sameBinding', 'parse', 'sourceDocumentPath',
    `${manageCode}\nreturn manageConfig;`)(class { constructor() { return owner; } }, async () => owner.read('workspace'),
    (value, keys) => keys.reduce((current, key) => current[key], value),
    (a, b) => a.package_id === b.package_id && a.plugin_id === b.plugin_id, parse, sourceDocumentPath);
  const edit = version => manage('workspace', { gateway_id: 'gateway-a' }, { gateway_id: 'gateway-a', workspace_id: 'workspace-a' },
    { async pick() { parameterPrompts++; return undefined; } }, {}, { ...binding, package_version: version },
    null, true, undefined, () => {}, {}, new AbortController().signal);
  await edit('2.0.0');
  expect(parameterPrompts).toBe(1);
  await expect(edit('1.0.0')).rejects.toThrow('当前绑定使用 2.0.0');
  expect(parameterPrompts).toBe(1);
  doc.source_effective = payload([]);
  await edit('2.0.0');
  expect(parameterPrompts).toBe(2);
});

test('复杂 schema 只给具名位置入口，前端不解析分支或建立第二份 schema', () => {
  const schema = { type: 'object', properties: { direct: { type: 'string', writeOnly: true },
    entries: { type: 'array', items: { $ref: '#/$defs/entry' } } },
  $defs: { entry: { allOf: [{ properties: { token: { type: 'integer', writeOnly: true } } }] } } };
  expect(writeOnlyFields(schema)).toEqual([{ pointer: '/direct', schema: schema.properties.direct }, { pointer: '', schema: {} }]);
  expect(writeOnlyFields({ properties: { ordinary: { type: 'string' } } })).toEqual([]);
});

test('显式切版只修改所选来源，保留本层开关及兄弟，不物化其它层', () => {
  for (const [domain, bindingGroup] of [['workspace', 'runtime'], ['gateway', 'runtime'], ['gateway', 'workspace_defaults']]) {
    const path = ['plugins', bindingGroup, 'entries'];
    for (const enabled of [false, true]) {
      const sibling = { ...binding, plugin_id: 'sibling', package_version: '4.0.0', enabled: true };
      const payload = entries => ({ plugins: { [bindingGroup]: { entries } } });
      const doc = sourceDocument(domain, payload([{ ...binding, package_version: '1.0.0', enabled }, sibling]),
        payload([{ ...binding, package_version: '9.0.0', enabled: !enabled }]));
      const value = parse(bindingJsonc(doc, path, { ...binding, package_version: '2.0.0', enabled: true }, 'preserve'));
      expect(value.settings[domain].plugins[bindingGroup].entries).toEqual([{ ...binding, package_version: '2.0.0', enabled }, sibling]);
      expect(() => bindingJsonc(sourceDocument(domain, payload([sibling]), doc.source_effective), path, binding, 'preserve'))
        .toThrow('所选来源没有此插件绑定');
    }
  }
  expect(() => bindingJsonc({ workspace_id: 'workspace-a', jsonc: '{}', source_effective: {} }, ['plugins', 'runtime', 'entries'], binding, 'preserve'))
    .toThrow('所选来源没有此插件绑定');
});

test('单插件开关和解绑不能覆盖选择来源期间已经切换的版本', () => {
  for (const [domain, bindingGroup] of [['workspace', 'runtime'], ['gateway', 'runtime'], ['gateway', 'workspace_defaults']]) {
    const path = ['plugins', bindingGroup, 'entries'];
    const changed = { ...binding, package_version: '3.0.0', enabled: true };
    const payload = { plugins: { [bindingGroup]: { entries: [changed] } } };
    const doc = sourceDocument(domain, payload);
    for (const enabled of [true, false, null]) {
      expect(() => bindingJsonc(doc, path, binding, enabled)).toThrow('插件绑定版本已变化');
    }
    const value = parse(bindingJsonc(doc, path, { ...binding, package_version: '2.0.0' }, 'preserve'));
    expect(value.settings[domain].plugins[bindingGroup].entries).toEqual([{ ...binding, package_version: '2.0.0', enabled: true }]);
  }
});


test('Gateway 批量启停中途来源改变时，不在旧层另建列表遮蔽已有插件', () => {
  const doc = sourceDocument('gateway', {}, { plugins: { runtime: { entries: [{ ...binding, enabled: true }] } } });
  doc.origins[0].source_key = 'other-source';
  expect(() => bindingJsonc(doc, ['plugins', 'runtime', 'entries'], { ...binding, plugin_id: 'new' }, true))
    .toThrow(t('plugins.bindingSourceMissing'));
});

test('批量开关读取来源后拒绝已换版项，继续提交未变化的兄弟且不隐式切版', async () => {
  const node = parsed.statements.find(item => item.name?.text === 'setPluginBindings');
  const batchCode = ts.transpile(ts.createPrinter().printNode(ts.EmitHint.Unspecified, node, parsed).replace(/^export /gm, ''),
    { target: ts.ScriptTarget.ES2022, module: ts.ModuleKind.None });
  for (const scope of ['gateway', 'workspace', 'defaults']) {
    const path = ['plugins', scope === 'defaults' ? 'workspace_defaults' : 'runtime', 'entries'];
    const changed = { ...binding, package_version: '3.0.0', enabled: true };
    const sibling = { ...binding, plugin_id: 'sibling', package_version: '2.0.0', enabled: true };
    const payload = { plugins: { [path[1]]: { entries: [changed, sibling] } } };
    const domain = scope === 'workspace' ? 'workspace' : 'gateway';
    const document = { ...sourceDocument(domain, payload), writable: true };
    const submitted = [], preflights = [];
    const owner = { async list() { return { sources: [] }; }, async read() { return document; },
      intent(_key, jsonc) { return { jsonc }; }, async preflight(intent) { preflights.push(intent); } };
    const batch = localizedFunction('ConfigurationSourceOwner', 'pluginEditDocument', 'bindingJsonc', 'sourceBaseline', 'saveSourceEdit', 'sourceStatus', 'errorMessage',
      `${batchCode}\nreturn setPluginBindings;`)(class { constructor() { return owner; } }, async () => owner.read('source'),
      bindingJsonc, () => ({}), async (_owner, intent) => { submitted.push(parse(intent.jsonc)); return { document }; },
      () => 'active', errorMessage);
    const target = { gateway_id: 'gateway-a' }, workspace = scope === 'workspace' ? { ...target, workspace_id: 'workspace-a' } : undefined;
    const results = await batch(scope, target, workspace, {}, [binding, sibling], false, () => {}, {}, new AbortController().signal);
    expect(results[0].configuration).toBeInstanceOf(Error);
    expect(results[0].configuration.message).toContain('未提交');
    expect(results[0].configuration.cause.message).toContain('版本已变化');
    expect(results[1].configuration).toBe('active');
    expect(preflights).toHaveLength(1); expect(submitted).toHaveLength(1);
    const submittedPayload = submitted[0].settings[domain];
    expect(submittedPayload.plugins[path[1]].entries).toEqual([changed, { ...sibling, enabled: false }]);
  }
});

test('更新全部一次提交同范围的版本切换，保留原启停状态', async () => {
  const node = parsed.statements.find(item => item.name?.text === 'setPluginBindings');
  const batchCode = ts.transpile(ts.createPrinter().printNode(ts.EmitHint.Unspecified, node, parsed).replace(/^export /gm, ''),
    { target: ts.ScriptTarget.ES2022, module: ts.ModuleKind.None });
  const before = [{ ...binding, enabled: true }, { ...binding, plugin_id: 'sibling', enabled: false }];
  const expected = before.map(entry => ({ ...entry, package_version: '2.0.0' }));
  const document = { ...sourceDocument('workspace', { plugins: { runtime: { entries: before } } }), writable: true };
  const committed = [];
  const owner = { async list() { return { sources: [] }; }, async read() { return document; },
    intent(_key, jsonc) { return { jsonc }; }, async preflight(intent) {
      const entries = parse(intent.jsonc).settings.workspace.plugins.runtime.entries;
      if (entries.some(entry => entry.package_version !== '2.0.0')) throw new Error('候选仍包含不兼容的旧版');
    } };
  const batch = localizedFunction('ConfigurationSourceOwner', 'pluginEditDocument', 'bindingJsonc', 'sourceBaseline', 'saveSourceEdit', 'sourceStatus', 'errorMessage',
    `${batchCode}\nreturn setPluginBindings;`)(class { constructor() { return owner; } }, async () => owner.read('source'),
    bindingJsonc, () => ({}), async (_owner, intent) => { committed.push(parse(intent.jsonc)); return { document }; },
    () => 'active', errorMessage);
  const target = { gateway_id: 'gateway-a' };
  const results = await batch('workspace', target, { ...target, workspace_id: 'workspace-a' }, {},
    expected.map((entry, index) => ({ ...entry, fromVersion: before[index].package_version })),
    'preserve', () => {}, {}, new AbortController().signal);
  expect(results.map(item => item.configuration)).toEqual(['active', 'active']);
  expect(committed).toHaveLength(1);
  expect(committed[0].settings.workspace.plugins.runtime.entries).toEqual(expected);
});
