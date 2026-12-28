import { afterAll, expect, mock, spyOn, test } from 'bun:test';
import { writeFile } from 'node:fs/promises';
import { join, resolve } from 'node:path';
import { pathToFileURL } from 'node:url';
import { build } from '../../../../support/workbench/build.mjs';
import { buildSourcePlugin, pinnedUpstreamCommit, sourceTransform } from '../../../../../src/clients/workbench/scripts/sourceTransform.mjs';
import { TestRunContext } from '../../../../harness/js/run-context.mjs';

const run = await TestRunContext.fromTestFile('tests/integration/clients/web/quick_access/change_documents.test.mjs').prepare();
const root = resolve('src/clients/workbench'), bundle = join(run.artifactsDir, 'change-documents.fixture.mjs');
const upstream = './src/clients/workbench/upstream/src/vs/';
await build({ stdin: { contents: `
import './tests/harness/js/workbench-locale.ts';
export { GitComparisonDocuments, gitComparisonUri, gitComparisonSource } from './src/clients/workbench/src/resources/gitComparisonDocuments.js';
export { SourceDocuments, sourceDocumentUri } from './src/clients/workbench/src/resources/sourceDocuments.js';
export { normalizeReadonlyInput, ReadonlyDocumentSerializer, UnavailableReadonlyDocumentInput } from './src/clients/workbench/src/resources/readonlyDocuments.js';
export { ThreadInput, ThreadSerializer, UnavailableThreadInput } from './src/clients/workbench/src/sessions/threadInput.js';
export { setLocaleResources } from './src/clients/shared/core/i18n/index.js';
export { default as english } from './src/clients/shared/core/i18n/messages/en.json';
export { default as chinese } from './src/clients/shared/core/i18n/messages/zh-cn.json';
export { TextResourceEditorInput } from '${upstream}workbench/common/editor/textResourceEditorInput.js';
export { EditorGroupModel } from '${upstream}workbench/common/editor/editorGroupModel.js';
export { EditorExtensions, EditorsOrder } from '${upstream}workbench/common/editor.js';
export { Registry } from '${upstream}platform/registry/common/platform.js';
export { ITextEditorService } from '${upstream}workbench/services/textfile/common/textEditorService.js';
export { gateway } from './src/clients/workbench/src/workspace/agentApi.js';
export { workspaceContext } from './src/clients/workbench/src/workspace/workspaceContext.js';
export { installWorkspaceStartupWait, invalidateGatewayToken } from './src/clients/web/src/api/http.js';
export { installSessionApiFetchMock, unwrapSessionApiFetch } from './src/clients/web/src/api/session/sessionApiFetchMock.js';
export { TextModelResolverService } from '${upstream}workbench/services/textmodelResolver/common/textModelResolverService.js';
export { ITextFileService } from '${upstream}workbench/services/textfile/common/textfiles.js';
export { IFileService } from '${upstream}platform/files/common/files.js';
export { ILanguageDetectionService } from '${upstream}workbench/services/languageDetection/common/languageDetectionWorkerService.js';
export { IAccessibilityService } from '${upstream}platform/accessibility/common/accessibility.js';
export { ILanguageService } from '${upstream}editor/common/languages/language.js';
export { IModelService } from '${upstream}editor/common/services/model.js';
export { InstantiationService } from '${upstream}platform/instantiation/common/instantiationService.js';
export { ServiceCollection } from '${upstream}platform/instantiation/common/serviceCollection.js';
export { URI } from '${upstream}base/common/uri.js';
export { Event, Emitter } from '${upstream}base/common/event.js';
`, resolveDir: resolve('.') }, outfile: bundle, bundle: true, format: 'esm', platform: 'browser', target: 'es2024',
  plugins: [buildSourcePlugin(root, sourceTransform(root, { commit: pinnedUpstreamCommit }, []))],
  tsconfig: join(root, 'tsconfig.jsonc'), logLevel: 'silent' });
const m = await import(pathToFileURL(bundle).href);
m.setLocaleResources('zh-cn', m.chinese);
const owner = { gatewayId: 'gateway_aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa', workspaceId: '019a0000-0000-7000-8000-000000000001', sessionId: 'session-change' };
const otherGateway = 'gateway_bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb', otherWorkspace = '019a0000-0000-7000-8000-000000000002';
const ownerKey = `${owner.gatewayId}/${owner.workspaceId}`;
const filePath = 'nested/中文 %.txt';
const rootUri = `backyard://workspace/${owner.workspaceId}/resources/files/root/`;
const fileUri = rootUri + filePath.split('/').map(encodeURIComponent).join('/');
const gitSpec = { gatewayId: owner.gatewayId, workspaceId: owner.workspaceId, repositoryId: 'a'.repeat(64), repositoryRoot: rootUri.slice(0, -1), path: fileUri, group: 'unstaged' };
const uri = (spec = gitSpec, side = 'modified') => m.gitComparisonUri(spec, side);
const receipt = { boundary: '真实内容Provider、TextModelResolverService及TextResourceEditorModel；仅HTTP、路由、底层文本存取为计数装具', checks: [] };

async function fixture(callback) {
  const texts = new Map(), created = [], destroyed = [], calls = [], refs = [];
  const state = { diff: 'current patch', fail: false, paused: undefined, routePaused: undefined, responseWorkspace: owner.workspaceId };
  const models = {
    onModelRemoved: m.Event.None,
    getModel(resource) { return texts.get(resource.toString()) ?? null; },
    createModel(content, _language, resource) {
      if (texts.has(resource.toString())) throw new Error('重复创建同一文本模型');
      const disposing = new m.Emitter();
      const model = { uri: resource, getValue: () => content, setValue: value => { content = value; },
        isDisposed: () => !texts.has(resource.toString()), onWillDispose: disposing.event,
        dispose() { disposing.fire(); disposing.dispose(); } };
      texts.set(resource.toString(), model); created.push(resource.toString());
      return model;
    },
    destroyModel(resource) {
      const model = texts.get(resource.toString());
      if (model) { texts.delete(resource.toString()); destroyed.push(resource.toString()); model.dispose(); }
    },
  };
  const files = { hasProvider: () => false, async activateProvider() { throw new Error('只读快照不应激活文件Provider'); } };
  const languages = { createByFilepathOrFirstLine: () => ({}), createById: () => ({}) };
  const services = new m.ServiceCollection([m.IModelService, models], [m.ILanguageService, languages], [m.IFileService, files],
    [m.ITextFileService, { files: { resolve() { throw new Error('只读快照不应走文件stat/raw链'); } } }],
    [m.ILanguageDetectionService, {}], [m.IAccessibilityService, {}]);
  const instantiation = new m.InstantiationService(services, true);
  const resolver = new m.TextModelResolverService(instantiation, files, { getElements: () => ({ past: [], future: [] }) },
    models, { asCanonicalUri: resource => resource });
  const documents = new m.GitComparisonDocuments(resolver, models, languages, {
    getValue(key) { expect(key).toBe('git.similarityThreshold'); return 50; },
  });
  const sources = new m.SourceDocuments(resolver, models, languages);
  const routes = mock(async target => {
    expect(target).toMatchObject({ gateway_id: owner.gatewayId, workspace_id: owner.workspaceId });
    if (state.routePaused) await state.routePaused.promise;
  });
  const release = m.installWorkspaceStartupWait(routes);
  m.installSessionApiFetchMock(async ({ path, url, init }) => {
    const headers = new Headers(init.headers), gatewayId = headers.get('X-Backyard-Target-Gateway-Id'), workspaceId = headers.get('X-Backyard-Workspace-Id');
    const target = `${gatewayId}/${workspaceId}`;
    calls.push({ path, gatewayId, workspaceId });
    if (state.paused) await state.paused.promise;
    if (state.fail) throw new Error('原更改读取失败');
    if (path === '/api/v1/resources/navigation') return Response.json({ code: 0, message: 'ok', request_id: 'source-' + calls.length,
      data: { node: { uri: JSON.parse(init.body).uri, resource_shape: 'file' }, content: target + ' source',
        media_type: 'text', content_encoding: 'utf-8', truncated: false } });
    return Response.json({ code: 0, message: 'ok', request_id: 'changes-' + calls.length,
      data: { workspace_id: state.responseWorkspace, repository_id: gitSpec.repositoryId, comparison: gitSpec.group,
        path: new URL(url, 'http://127.0.0.1').searchParams.get('path'),
        original_repository_path: new URL(url, 'http://127.0.0.1').searchParams.get('original_repository_path'), original: 'before',
        modified: target + ' ' + state.diff },
    }, { headers: { 'X-Request-ID': 'changes-' + calls.length } });
  });
  const read = async resource => { const ref = await resolver.createModelReference(resource); refs.push(ref); return ref; };
  try { await callback({ read, state, calls, texts, created, destroyed, routes, documents }); }
  finally {
    state.paused?.resolve();
    state.routePaused?.resolve();
    for (const ref of refs) ref.dispose();
    await Promise.resolve(); await Promise.resolve();
    documents.dispose(); sources.dispose(); resolver.dispose(); instantiation.dispose();
    release(); m.unwrapSessionApiFetch();
  }
}

test('原生双栏的引用保留精确工作区、文件、比较组和侧', () => {
  for (const file of [fileUri, rootUri + '%252e%252e.txt', rootUri + 'folder/file%3F%23.txt']) {
    const spec = { ...gitSpec, path: file };
    for (const side of ['original', 'modified']) {
      const persisted = m.URI.parse(uri(spec, side).toString()).toJSON();
      expect(m.gitComparisonSource(m.URI.revive(persisted))).toEqual({ ...spec, side });
    }
  }
  expect(uri(gitSpec, 'original').toString()).not.toBe(uri().toString());
  expect(uri({ ...gitSpec, group: 'staged' }).toString()).not.toBe(uri().toString());
  const rename = { ...gitSpec, group: 'staged', originalRepositoryPath: 'old/原文件 #.txt' };
  expect(m.gitComparisonSource(m.URI.parse(uri(rename, 'original').toString()))).toEqual({ ...rename, side: 'original' });
  expect(uri(rename).toString()).not.toBe(uri({ ...rename, originalRepositoryPath: 'another.txt' }).toString());
  expect(() => m.gitComparisonSource(uri().with({ query: 'route=old' }))).toThrow('Git 比较引用无效');
});

test('损坏引用保留原件且重复恢复不嵌套，不调用文件／路由服务', () => {
  const serializer = new m.ReadonlyDocumentSerializer();
  const records = [
    ['{"version":1,', 'JSON 损坏'], ['null', '必须是对象'], ['[]', '必须是对象'],
    [JSON.stringify({ version: 9, name: '未来版本' }), '不支持的只读文档恢复版本'],
    [JSON.stringify({ version: 1 }), '缺少资源身份'],
    [JSON.stringify({ version: 1, resource: { scheme: 'backyard-source', path: '/missing-owner' } }), '缺少完整归属'],
    [JSON.stringify({ version: 1, resource: uri().with({ path: '/bad-change' }).toJSON() }), 'Git 比较引用无效'],
    [JSON.stringify({ version: 1, resource: uri().with({ path: '/%FF' }).toJSON() }), 'Git 比较引用无效'],
  ];
  for (const [serialized, reason] of records) {
    let input = serializer.deserialize({}, serialized);
    const original = serialized === '{"version":1,' ? serialized : JSON.parse(serialized);
    for (let round = 0; round < 3; round++) {
      expect(input).toBeInstanceOf(m.UnavailableReadonlyDocumentInput);
      expect(input.resource).toBeUndefined(); expect(input.stored).toEqual(original);
      expect(input.reason).toContain(reason); expect(input.getName()).toBeTruthy();
      expect(serializer.canSerialize(input)).toBe(true);
      input = serializer.deserialize({}, serializer.serialize(input));
    }
  }
  receipt.checks.push('坏JSON／未知版本／无owner／非法编码的原件保留、三次恢复不嵌套、无服务访问');
});

test('原编辑器组保留坏记录及相邻Thread，移除一条后其余顺序和原件仍能恢复', () => {
  const instantiation = new m.InstantiationService(new m.ServiceCollection(), true);
  const registry = m.Registry.as(m.EditorExtensions.EditorFactory);
  const registrations = [registry.registerEditorSerializer(m.TextResourceEditorInput.ID, m.ReadonlyDocumentSerializer),
    registry.registerEditorSerializer(m.ThreadInput.ID, m.ThreadSerializer)];
  instantiation.invokeFunction(accessor => registry.start(accessor));
  const configuration = { onDidChangeConfiguration: m.Event.None, getValue: key => key.endsWith('openPositioning') ? 'right' : true };
  const thread = new m.ThreadInput({ ...owner, workspaceKey: '', threadId: 'exact-child', title: '正常Thread' });
  const stored = { id: 17, editors: [
    { id: m.TextResourceEditorInput.ID, value: '{"version":1,' },
    { id: thread.typeId, value: new m.ThreadSerializer().serialize(thread) },
    { id: m.TextResourceEditorInput.ID, value: JSON.stringify({ version: 9, name: '未来只读文档' }) },
  ], mru: [0, 1, 2], sticky: 0 };
  const group = new m.EditorGroupModel(stored, instantiation, configuration);
  let restored;
  try {
    expect(group.count).toBe(3); expect(group.activeEditor).toBeInstanceOf(m.UnavailableReadonlyDocumentInput);
    const inputs = group.getEditors(m.EditorsOrder.SEQUENTIAL);
    expect(inputs[1].owner).toMatchObject({ ...owner, threadId: 'exact-child' });
    expect(inputs[2].getName()).toBe('未来只读文档');
    expect(group.serialize().editors).toHaveLength(3);
    group.closeEditor(inputs[0]);
    restored = new m.EditorGroupModel(group.serialize(), instantiation, configuration);
    expect(restored.count).toBe(2);
    expect(restored.getEditors(m.EditorsOrder.SEQUENTIAL).map(input => input.getName())).toEqual(['正常Thread', '未来只读文档']);
    expect(restored.getEditors(m.EditorsOrder.SEQUENTIAL)[1].stored).toEqual({ version: 9, name: '未来只读文档' });
    receipt.checks.push('真实EditorGroupModel恢复3条含坏记录；关闭仅移除指定展示记录，余项及精确child保留');
  } finally {
    restored?.dispose(); group.dispose(); thread.dispose();
    for (const registration of registrations) registration.dispose();
    instantiation.dispose();
  }
});

test('Thread 双语恢复错误保留原件和诊断参数，已存原因与用户标题不随语言重写', () => {
  const serializer = new m.ThreadSerializer();
  const title = '用户标题 /home/alice/{0}', reason = '原始原因 C:\\work\\{0}';
  const original = { version: 9, title, message: '用户正文 /tmp/{0}' };
  const badJson = '{"title":"/home/alice/{0}",';
  try {
    for (const [locale, catalog, expectedTitle, expectedError] of [
      ['zh-cn', m.chinese, '无法恢复的 Thread', 'Thread 编辑器恢复 JSON 损坏：'],
      ['en', m.english, 'Unrestorable Thread', 'The Thread editor recovery JSON is corrupt: '],
    ]) {
      m.setLocaleResources(locale, catalog);
      const invalid = serializer.deserialize({}, badJson);
      expect(invalid).toBeInstanceOf(m.UnavailableThreadInput);
      expect(invalid.stored).toBe(badJson);
      expect(invalid.getName()).toBe(expectedTitle);
      expect(invalid.reason).toStartWith(expectedError);
      let syntaxMessage;
      try { JSON.parse(badJson); } catch (error) { syntaxMessage = error.message; }
      expect(invalid.reason.slice(expectedError.length)).toBe(syntaxMessage);
      const future = serializer.deserialize({}, JSON.stringify(original));
      expect(future.stored).toEqual(original);
      expect(future.getName()).toBe(title);
      expect(future.reason).toBe(locale === 'en'
        ? 'Unsupported Thread editor recovery version: 9' : '不支持的 Thread 编辑器恢复版本：9');
      const stored = serializer.deserialize({}, JSON.stringify({ version: 2, unavailable: original, title, reason }));
      const restored = serializer.deserialize({}, serializer.serialize(stored));
      expect(restored.stored).toEqual(original);
      expect(restored.reason).toBe(reason);
      expect(restored.getName()).toBe(title);
      expect(restored.resource).toBeUndefined();
    }
  } finally { m.setLocaleResources('zh-cn', m.chinese); }
  receipt.checks.push('真实ThreadSerializer双语错误／原JSON参数保留；用户标题和已存原因不翻译、不建立新恢复状态');
});

test('Thread 切换启动语言不改变精确身份、分屏展示态或有效序列化结构', () => {
  const serializer = new m.ThreadSerializer();
  const source = new m.ThreadInput({ ...owner, workspaceKey: 'native-route', threadId: 'child-exact', title: '标题 /tmp/{0}' });
  source.restoreViewState({ resourcesVisible: true, resourceTab: 'changes', resourceRatio: 0.35,
    filePreviewLayout: {}, fileTreeExpandedPaths: ['/tmp/{0}'] });
  const serialized = serializer.serialize(source);
  const restored = [];
  try {
    for (const [locale, catalog] of [['zh-cn', m.chinese], ['en', m.english]]) {
      m.setLocaleResources(locale, catalog);
      const input = serializer.deserialize({}, serialized);
      const split = input.copy();
      restored.push(input, split);
      expect(input).toBeInstanceOf(m.ThreadInput);
      expect(input.resource.toString()).toBe(source.resource.toString());
      expect(input.owner).toEqual({ ...source.owner, workspaceKey: '' });
      expect(serializer.serialize(input)).toBe(serialized);
      split.fileTreeExpandedPaths.push('/another');
      expect(input.fileTreeExpandedPaths).toEqual(['/tmp/{0}']);
      expect(split.owner).toEqual(input.owner);
      expect(split.getName()).toBe('标题 /tmp/{0}');
    }
  } finally {
    m.setLocaleResources('zh-cn', m.chinese);
    source.dispose();
    for (const input of restored) input.dispose();
  }
  receipt.checks.push('真实ThreadInput／serializer在两语保持同一稳定URI和JSON；copy独立展示态，用户内容不变');
});

test('Thread 在途owner解析共用读取，凭据或Gateway改变后拒绝迟到路由，重开重新解析', async () => {
  const before = m.workspaceContext.getSnapshot();
  try {
    for (const kind of ['credential', 'gateway', 'gateway-returned']) {
      m.workspaceContext.publish({ ...before, gatewayId: owner.gatewayId });
      const input = new m.ThreadInput({ ...owner, workspaceKey: 'old-route', threadId: 'exact-child', title: '原历史' });
      const pending = Promise.withResolvers();
      const routes = spyOn(m.gateway, 'workspaces').mockImplementation(() => pending.promise);
      try {
        const first = input.resolveOwner(), second = input.resolveOwner();
        const settled = Promise.allSettled([first, second]);
        expect(routes).toHaveBeenCalledTimes(1);
        if (kind === 'credential') m.invalidateGatewayToken(0);
        else {
          m.workspaceContext.publish({ ...before, gatewayId: otherGateway });
          if (kind === 'gateway-returned') m.workspaceContext.publish({ ...before, gatewayId: owner.gatewayId });
        }
        pending.resolve({ items: [{ gateway_id: owner.gatewayId, workspace_id: owner.workspaceId }] });
        const results = await settled;
        for (const result of results) {
          expect(result.status).toBe('rejected');
          expect(result.reason.message).toContain('Gateway 或访问凭据已改变');
        }
        expect(input.owner.workspaceKey).toBe('old-route');
        expect(routes.mock.calls[0][1].aborted).toBe(true);
        const current = { items: [{ gateway_id: owner.gatewayId, workspace_id: owner.workspaceId }] };
        routes.mockResolvedValue(current);
        const reopened = await input.resolveOwner();
        expect(reopened.owner).toBe(input.owner);
        expect(reopened.workspaces).toBe(current.items);
        expect(input.owner.workspaceKey).toBe(JSON.stringify([owner.gatewayId, owner.workspaceId]));
        expect(routes).toHaveBeenCalledTimes(2);
      } finally { pending.resolve({ items: [] }); routes.mockRestore(); input.dispose(); }
    }
  } finally { m.workspaceContext.publish(before); }
  receipt.checks.push('真实ThreadInput共用在途解析；凭据／Gateway／切回均拒绝迟到路由且不写owner；重开重新解析');
});

test('Thread 启动时首次Gateway发布及同身份登记更新仍沿原路由解析', async () => {
  const before = m.workspaceContext.getSnapshot();
  m.workspaceContext.publish({ ...before, gatewayId: null });
  const input = new m.ThreadInput({ ...owner, workspaceKey: '', threadId: 'exact-child', title: '恢复原记录' });
  const pending = Promise.withResolvers();
  const routes = spyOn(m.gateway, 'workspaces').mockImplementation(() => pending.promise);
  try {
    const resolving = input.resolveOwner();
    m.workspaceContext.publish({ ...before, gatewayId: owner.gatewayId });
    m.workspaceContext.publish({ ...before, gatewayId: owner.gatewayId, activeId: 'another-workspace' });
    const current = { items: [{ gateway_id: owner.gatewayId, workspace_id: owner.workspaceId }] };
    pending.resolve(current);
    const resolved = await resolving;
    expect(resolved.owner).toBe(input.owner);
    expect(resolved.workspaces).toBe(current.items);
    expect(input.owner.workspaceKey).toBe(JSON.stringify([owner.gatewayId, owner.workspaceId]));
    expect(routes).toHaveBeenCalledTimes(1);
    const serialized = new m.ThreadSerializer().serialize(input);
    expect(JSON.parse(serialized)).not.toHaveProperty('workspaces');
    expect(JSON.parse(serialized).target).toEqual({ ...owner, threadId: 'exact-child' });
  } finally { pending.resolve({ items: [] }); routes.mockRestore(); input.dispose(); m.workspaceContext.publish(before); }
  receipt.checks.push('初次Gateway发布和同身份登记更新不废弃恢复；实际新路由仍不进入序列化');
});

test('有效来源恢复只交原工厂，工厂本身失败保留原错误而不转为坏记录', () => {
  const serializer = new m.ReadonlyDocumentSerializer();
  const resource = m.URI.from({ scheme: 'backyard-source', authority: owner.gatewayId,
    path: `/${owner.workspaceId}/${encodeURIComponent(fileUri)}/说明.md` });
  const calls = [], restored = {};
  const instantiation = { invokeFunction: callback => callback({ get: service => {
    expect(service).toBe(m.ITextEditorService);
    return { createTextEditor: input => { calls.push(input); return restored; } };
  } }) };
  const serialized = JSON.stringify({ version: 1, resource: resource.toJSON(), name: '原来源', description: '原展示信息' });
  expect(serializer.deserialize(instantiation, serialized)).toBe(restored);
  expect(calls).toEqual([{ resource, label: '原来源', description: '原展示信息' }]);
  const original = new Error('原输入工厂故障');
  expect(() => serializer.deserialize({ invokeFunction() { throw original; } }, serialized)).toThrow(original);
  receipt.checks.push('有效引用交原TextEditorService；下游基础设施错误不被误判为恢复记录损坏');
});

test('只读来源与更改向原历史交付稳定引用而无模型正文，其他文本输入保持原行为', () => {
  const resources = [uri(), m.URI.from({ scheme: 'backyard-source', authority: owner.gatewayId,
    path: `/${owner.workspaceId}/${encodeURIComponent(fileUri)}/说明.md` }), m.URI.parse('unrelated:/original')];
  for (const resource of resources) {
    const input = new m.TextResourceEditorInput(resource, '历史标签', '原来源', undefined, '不应进入历史的正文', {}, {}, {},
      { onDidChangeFileSystemProviderRegistrations: m.Event.None, onDidChangeFileSystemProviderCapabilities: m.Event.None },
      { onDidChangeFormatters: m.Event.None }, { onDidChangeReadonly: m.Event.None }, {}, { onDidChange: m.Event.None });
    try {
      const untyped = input.toUntyped();
      if (resource.scheme === 'unrelated') expect(untyped).toBeUndefined();
      else {
        expect(untyped).toEqual({ resource, label: '历史标签', description: '原来源', options: { override: input.editorId } });
        expect(JSON.stringify(untyped)).not.toContain('不应进入历史的正文');
      }
    } finally { input.dispose(); }
  }
  receipt.checks.push('原输入公开toUntyped只交项目稳定引用；不序列化正文、不改变其它scheme');
});

test('分屏共享只读模型，显式重开读取当前内容，最后引用释放后可从 Git 重新加载', async () => {
  await fixture(async f => {
    const [first, split] = await Promise.all([f.read(uri()), f.read(uri())]);
    expect(first.object).toBe(split.object);
    expect(first.object.isReadonly()).toBe(true);
    expect(f.calls).toHaveLength(1);
    f.state.diff = 'updated patch';
    await f.documents.openInput(gitSpec, '变更', false);
    expect(split.object.textEditorModel.getValue()).toBe(ownerKey + ' updated patch');
    first.dispose(); split.dispose(); await Promise.resolve(); await Promise.resolve();
    expect(f.texts.size).toBe(0);
    await f.read(uri());
    expect(f.calls).toHaveLength(3);
  });
});

for (const kind of ['change', 'source']) for (const phase of ['route', 'read']) for (const invalidation of ['credential', 'gateway-returned']) {
  test(`只读恢复${kind}在${phase}中${invalidation}后，迟到正文不创建模型且可重新读取`, async () => {
    const previous = m.workspaceContext.getSnapshot();
    m.workspaceContext.publish({ ...previous, gatewayId: owner.gatewayId });
    try { await fixture(async f => {
      const barrier = Promise.withResolvers();
      f.state[phase === 'route' ? 'routePaused' : 'paused'] = barrier;
      const resource = kind === 'change' ? uri() : m.sourceDocumentUri(owner,
        `backyard://${owner.gatewayId}/workspace/${owner.workspaceId}/resources/skills/skill-a/source.md`);
      const pending = f.read(resource).then(() => ({ resolved: true }), error => ({ error: String(error) }));
      await new Promise(resolve => setTimeout(resolve, 0));
      expect(f.routes.mock.calls).toHaveLength(1); expect(f.calls).toHaveLength(phase === 'read' ? 1 : 0);
      if (invalidation === 'credential') m.invalidateGatewayToken(0);
      else {
        m.workspaceContext.publish({ ...previous, gatewayId: otherGateway });
        m.workspaceContext.publish({ ...previous, gatewayId: owner.gatewayId });
      }
      barrier.resolve();
      const result = await pending;
      expect(result).not.toHaveProperty('resolved');
      expect(result.error).toContain('Gateway 或访问凭据已改变');
      expect(f.texts.size).toBe(0); expect(f.created).toEqual([]);
      expect(f.calls).toHaveLength(phase === 'read' ? 1 : 0);
      f.state.routePaused = f.state.paused = undefined;
      if (invalidation === 'credential') m.workspaceContext.publish({ ...previous, gatewayId: owner.gatewayId });
      const current = await f.read(resource);
      expect(current.object.textEditorModel.getValue()).toContain(ownerKey);
      expect(f.created).toHaveLength(1);
    }); } finally { m.workspaceContext.publish(previous); }
  });
}

for (const kind of ['change', 'source']) test(`只读恢复${kind}允许首次Gateway发布与同Gateway活动工作区切换，已加载模型继续复用`, async () => {
  const previous = m.workspaceContext.getSnapshot();
  m.workspaceContext.publish({ ...previous, gatewayId: null });
  try { await fixture(async f => {
    f.state.routePaused = Promise.withResolvers();
    const resource = kind === 'change' ? uri() : m.sourceDocumentUri(owner,
      `backyard://${owner.gatewayId}/workspace/${owner.workspaceId}/resources/skills/skill-a/source.md`);
    const pending = f.read(resource);
    await new Promise(resolve => setTimeout(resolve, 0));
    m.workspaceContext.publish({ ...previous, gatewayId: owner.gatewayId });
    m.workspaceContext.publish({ ...previous, gatewayId: owner.gatewayId, activeId: 'another-workspace' });
    f.state.routePaused.resolve();
    const first = await pending;
    m.invalidateGatewayToken(0);
    const loaded = await f.read(resource);
    expect(loaded.object).toBe(first.object); expect(f.created).toHaveLength(1); expect(f.calls).toHaveLength(1);
  }); } finally { m.workspaceContext.publish(previous); }
});

test('工作区准入受阻不读取，错误工作区响应不创建模型，原原因继续传播', async () => {
  await fixture(async f => {
    f.routes.mockRejectedValueOnce(new Error('工作区当前不可用'));
    await expect(f.read(uri())).rejects.toThrow('工作区当前不可用');
    expect(f.calls).toHaveLength(0);
    f.state.responseWorkspace = otherWorkspace;
    await expect(f.read(uri())).rejects.toThrow('Git 响应与请求的工作区或比较项不匹配');
    expect(f.texts.size).toBe(0);
    receipt.checks.push('工作区准入拒绝时零读取，错误工作区不产生模型');
  });
});

test('英文只读恢复与更改失败使用产品摘要，服务原错和记录原件保持', async () => {
  m.setLocaleResources('en', m.english);
  try {
    await fixture(async f => {
      f.state.fail = true;
      await expect(f.read(uri())).rejects.toThrow('原更改读取失败');
      expect(f.texts.size).toBe(0);
      f.state.fail = false;
      await f.read(uri());
      expect(f.calls).toHaveLength(2);
    });
    const stored = { version: 99, name: '用户来源 {0}', resource: uri().toJSON() };
    const unavailable = new m.ReadonlyDocumentSerializer().deserialize({}, JSON.stringify(stored));
    expect(unavailable.reason).toBe('Unsupported read-only document restore version: 99');
    expect(unavailable.getName()).toBe('用户来源 {0}');
    expect(unavailable.stored).toEqual(stored);
    unavailable.dispose();
    receipt.checks.push('英文产品摘要；未知服务原错、用户标题和坏记录原件保留，零错误模型');
  } finally { m.setLocaleResources('zh-cn', m.chinese); }
});

afterAll(async () => { await writeFile(join(run.artifactsDir, 'change-documents.json'), JSON.stringify(receipt, null, 2) + '\n'); });
