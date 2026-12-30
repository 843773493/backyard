import { describe, expect, test, spyOn, mock } from 'bun:test';
import { URI } from '../../upstream/src/vs/base/common/uri.js';
import type { ITextModel } from '../../upstream/src/vs/editor/common/model.js';
import type { ILanguageService, ILanguageSelection } from '../../upstream/src/vs/editor/common/languages/language.js';
import type { IModelService } from '../../upstream/src/vs/editor/common/services/model.js';
import type { ITextModelService, ITextModelContentProvider } from '../../upstream/src/vs/editor/common/services/resolverService.js';
import { gateway } from '../../src/workspace/agentApi.js';
import { SourceDocuments, sourceDocumentUri, sourceDocumentSource } from '../../src/resources/sourceDocuments.js';
import { ResourceOpener } from '../../src/resources/resourceOpener.js';
import { workspaceContext } from '../../src/workspace/workspaceContext.js';
import { withWorkspaceFileConnection } from '../../src/workspace/workspaceFiles.js';
import { captureSearchOwner } from '../../src/search/target.js';
import { gatewayWorkspaceKey, workspaceRequestKey } from '../../../web/src/api/workspaceIdentity.js';
import type { IOpenerService } from '../../upstream/src/vs/platform/opener/common/opener.js';
import { SIDE_GROUP } from '../../upstream/src/vs/workbench/services/editor/common/editorService.js';
import type { IEditorService } from '../../upstream/src/vs/workbench/services/editor/common/editorService.js';
import type { IEditorResolverService } from '../../upstream/src/vs/workbench/services/editor/common/editorResolverService.js';
import type { IEditorGroupsService } from '../../upstream/src/vs/workbench/services/editor/common/editorGroupsService.js';
import type { ICommandService } from '../../upstream/src/vs/platform/commands/common/commands.js';

const owner = { gatewayId: 'gateway-source', workspaceId: 'workspace-source' };
const uri = `backyard://${owner.gatewayId}/workspace/${owner.workspaceId}/resources/skills/skill-a/中文%20%25.md`;
const resource = sourceDocumentUri(owner, uri);
const result = { node: { uri, resource_shape: 'file' }, content: '# 原来源', content_encoding: 'utf-8', media_type: 'text', truncated: false };
const sessionSource = `backyard://${owner.gatewayId}/workspace/${owner.workspaceId}/resources/session/ses_00000000400070008000000000000000`;
const sources = [{ name: 'Skill', uri, kind: 'skills' },
  { name: '工具结果', uri: `${sessionSource}/tool-results/tool_${'a'.repeat(24)}.txt`, kind: 'session' },
  { name: 'Session 文本附件', uri: `${sessionSource}/attachments/att_${'b'.repeat(32)}`, kind: 'session' }];

function setup(resource = sourceDocumentUri(owner, uri)) {
  let provider: ITextModelContentProvider | undefined;
  const model = { uri: resource } as ITextModel;
  const created: { content: string; uri: URI }[] = [];
  const documents = new SourceDocuments({ registerTextModelContentProvider(scheme: string, content: ITextModelContentProvider) {
    expect(scheme).toBe('backyard-source');
    provider = content;
    return { dispose() { provider = undefined; } };
  } } as unknown as ITextModelService, {
    getModel() { return null; },
    createModel(content: string, _language: ILanguageSelection, uri: URI) { created.push({ content, uri }); return model; },
  } as unknown as IModelService, {
    createByFilepathOrFirstLine() { return {}; },
  } as unknown as ILanguageService);
  return { documents, model, created, read: () => provider!.provideTextContent(resource) };
}

describe('只读来源文档的原内容 Provider', () => {
  test('不透明引用往返保留 Unicode，归属与规范 URI 独立于临时 route', () => {
    expect(sourceDocumentSource(URI.parse(resource.toString()))).toEqual({ ...owner, uri });
    expect(resource.path.endsWith('/中文 %.md')).toBe(true);
    expect(sourceDocumentUri({ ...owner, gatewayId: 'other-gateway' }, uri).toString()).not.toBe(resource.toString());
    expect(() => sourceDocumentSource(resource.with({ query: 'route=old' }))).toThrow('完整归属');
  });

  for (const source of sources) {
    test(`${source.name} 的读取和编辑器发起的下一步使用同一显式连接`, async () => {
      const route = { ...owner, gatewayConnectionId: 'connection-2' };
      const resource = withWorkspaceFileConnection(sourceDocumentUri(owner, source.uri), route.gatewayConnectionId);
      const fixture = setup(resource);
      const resolve = spyOn(gateway, 'resolveWorkspaceTarget');
      const request = spyOn(gateway, 'request').mockResolvedValue({ ...result, node: { ...result.node, uri: source.uri } });
      try {
        expect(await fixture.read()).toBe(fixture.model);
        expect(resolve).not.toHaveBeenCalled();
        expect(request.mock.calls).toHaveLength(1);
        expect(request.mock.calls[0][0]).toBe('/api/v1/resources/navigation');
        expect(request.mock.calls[0][2]).toBe(workspaceRequestKey(route));
        expect(request.mock.calls[0][1]?.operation).toBeUndefined();
        expect(JSON.parse(String(request.mock.calls[0][1]?.body))).toMatchObject({ uri: source.uri, operation: 'read', read_format: 'auto' });
        expect(fixture.created).toEqual([{ content: '# 原来源', uri: resource }]);
        const editors = { activeEditor: { resource } } as IEditorService;
        expect(captureSearchOwner(editors)).toEqual(route);
      } finally { fixture.documents.dispose(); resolve.mockRestore(); request.mockRestore(); }
    });
  }

  test('截断／非文本／错误归属不伪装为完整来源模型', async () => {
    const fixture = setup();
    const request = spyOn(gateway, 'request');
    try {
      for (const [response, error] of [
        [{ ...result, node: undefined }, '未对应请求'],
        [{ ...result, truncated: true, truncation_reason: 'file_byte_limit' }, '未完整读取'],
        [{ ...result, content_encoding: 'base64', media_type: 'image' }, '不是文本'],
        [{ ...result, node: { uri: uri + '/other', resource_shape: 'file' } }, '未对应请求'],
      ] as const) {
        request.mockResolvedValueOnce(response);
        await expect(fixture.read()).rejects.toThrow(error);
      }
      expect(fixture.created).toEqual([]);
    } finally { fixture.documents.dispose(); request.mockRestore(); }
  });

  test('Gateway 拒绝读取不可用工作区时保留原错误，不产生模型或改投', async () => {
    const fixture = setup();
    const originalError = new Error('所选 Gateway 连接当前不可用');
    const request = spyOn(gateway, 'request').mockRejectedValue(originalError);
    try {
      await expect(fixture.read()).rejects.toBe(originalError);
      expect(request.mock.calls.map(([path, , selection]) => [path, selection]))
        .toEqual([['/api/v1/resources/navigation', gatewayWorkspaceKey(owner)]]);
      expect(fixture.created).toEqual([]);
    } finally { fixture.documents.dispose(); request.mockRestore(); }
  });
});

describe('来源打开沿原模型引用核验', () => {
  for (const source of sources) for (const scenario of ['success', 'read-failure', 'open-failure'] as const) {
    test(`原 Opener ${source.name} ${scenario} 沿来源能力核验，失败不改投或建组，完成后释放预读引用`, async () => {
      const snapshot = spyOn(workspaceContext, 'getSnapshot').mockReturnValue({ ...workspaceContext.getSnapshot(), gatewayId: owner.gatewayId });
      const request = spyOn(gateway, 'request').mockResolvedValue({ uri: source.uri, gateway_id: owner.gatewayId,
        scope: 'workspace', scope_id: owner.workspaceId, kind: source.kind });
      const resolve = spyOn(gateway, 'resolveWorkspaceTarget');
      const dispose = mock(() => {}), addGroup = mock(() => ({ id: 8 }));
      const openEditor = mock(async (_input: { resource: URI }) => { if (scenario === 'open-failure') throw new Error('打开失败'); });
      const createModelReference = mock(async (target: URI) => {
        expect(sourceDocumentSource(target)).toEqual({ ...owner, uri: source.uri });
        if (scenario === 'read-failure') throw new Error('读取失败');
        return { object: {}, dispose };
      });
      const getGroup = mock(() => ({ id: 7 }));
      const opener = new ResourceOpener({ registerOpener() { return { dispose() {} }; } } as unknown as IOpenerService,
        { openEditor } as unknown as IEditorService,
        { activeGroup: { id: 9 }, getGroup, findGroup: () => undefined, addGroup } as unknown as IEditorGroupsService,
        { createModelReference } as unknown as ITextModelService, {} as ICommandService,
        { getAssociationsForResource: () => [] } as unknown as IEditorResolverService);
      const options = { openToSide: true, editorOptions: { sourceGroup: 7, pinned: true, preserveFocus: true,
        selection: { startLineNumber: 4, startColumn: 2 } } };
      try {
        if (scenario === 'success') expect(await opener.open(source.uri, options)).toBe(true);
        else await expect(opener.open(source.uri, options)).rejects.toThrow(scenario === 'read-failure' ? '读取失败' : '打开失败');
        expect(createModelReference).toHaveBeenCalledTimes(1);
        expect(resolve).not.toHaveBeenCalled();
        expect(request).toHaveBeenCalledTimes(1);
        expect(request.mock.calls[0][0]).toBe('/api/gateway/resource-addresses/parse');
        expect(JSON.parse(String(request.mock.calls[0][1]?.body)).uri).toBe(source.uri);
        expect(addGroup).not.toHaveBeenCalled();
        expect(openEditor).toHaveBeenCalledTimes(scenario === 'read-failure' ? 0 : 1);
        expect(dispose).toHaveBeenCalledTimes(scenario === 'read-failure' ? 0 : 1);
        if (scenario !== 'read-failure') {
          expect(getGroup).toHaveBeenCalledWith(7);
          expect(openEditor.mock.calls[0][0].resource.toString()).toBe(sourceDocumentUri(owner, source.uri).toString());
          expect(openEditor).toHaveBeenCalledWith({ resource: expect.any(URI),
            description: `${owner.workspaceId} · ${source.kind}`, options: { ...options.editorOptions, sourceGroup: 7 } }, SIDE_GROUP);
        }
      } finally { opener.dispose(); snapshot.mockRestore(); request.mockRestore(); resolve.mockRestore(); }
    });
  }
});
