import { URI } from '../../upstream/src/vs/base/common/uri.js';
import { t } from '../../../shared/core/i18n/index.js';
import { Sequencer } from '../../upstream/src/vs/base/common/async.js';
import { sha256 } from '@noble/hashes/sha2.js';
import { encodeHex, VSBuffer } from '../../upstream/src/vs/base/common/buffer.js';
import { CancellationToken } from '../../upstream/src/vs/base/common/cancellation.js';
import { CancellationError } from '../../upstream/src/vs/base/common/errors.js';
import { getMediaMime } from '../../upstream/src/vs/base/common/mime.js';
import { extname } from '../../upstream/src/vs/base/common/resources.js';
import { Event, Emitter } from '../../upstream/src/vs/base/common/event.js';
import { toDisposable, IDisposable } from '../../upstream/src/vs/base/common/lifecycle.js';
import type { IUriIdentityService } from '../../upstream/src/vs/platform/uriIdentity/common/uriIdentity.js';
import type { IQuickInputService } from '../../upstream/src/vs/platform/quickinput/common/quickInput.js';
import type { IUntypedEditorInput } from '../../upstream/src/vs/workbench/common/editor.js';
import type { EditorInput } from '../../upstream/src/vs/workbench/common/editor/editorInput.js';
import type { IEditorGroup } from '../../upstream/src/vs/workbench/services/editor/common/editorGroupsService.js';
import type { IEditorResolverService } from '../../upstream/src/vs/workbench/services/editor/common/editorResolverService.js';
import type { IWorkingCopyBackupService } from '../../upstream/src/vs/workbench/services/workingCopy/common/workingCopyBackup.js';
import { newWriteableStream, ReadableStreamEvents } from '../../upstream/src/vs/base/common/stream.js';
import { IFileService, FileSystemProviderCapabilities, IFileSystemProviderWithFileReadWriteCapability, IFileSystemProviderWithFileReadStreamCapability, IFileReadStreamOptions, IFileWriteOptions, IStat, FileType, IFileChange, FileChangeType, createFileSystemProviderError, FileSystemProviderErrorCode, FileOperationError, FileOperationResult, toFileSystemProviderErrorCode } from '../../upstream/src/vs/platform/files/common/files.js';
import type { WorkspaceDirectoryRevisionDTO, WorkspaceFileContentDTO, WorkspaceFileReferencesDTO } from '../../../web/src/types/protocol_generated/backyard/workspace/v2/public.js';
import type { ResourceNavigationResultDTO } from '../../../web/src/types/protocol_generated/backyard/workspace/v2/public.js';
import type { WorkspaceOwner, WorkspaceRouteOwner } from '../../../web/src/api/workspaceIdentity.js';
import { AUDIO_PREVIEW_EDITOR_ID, IMAGE_PREVIEW_EDITOR_ID, VIDEO_PREVIEW_EDITOR_ID } from '../../upstream/src/vs/workbench/contrib/mediaPreview/common/mediaPreview.js';
import { gatewayWorkspaceKey, workspaceRequestKey } from '../../../web/src/api/workspaceIdentity.js';
import { streamWorkspaceFileEvents } from '../../../web/src/api/stream/workspaceFileEvents.js';
import { decodeFileTreePath, getWorkspaceFileRoots, getWorkspaceFiles, readWorkspaceRawFile, getWorkspaceRawFileMimeType } from '../../../web/src/api/workspaceFilesystem.js';
import { onGatewayTokenInvalidated } from '../../../web/src/api/http.js';
import { resourceFileRootUri } from '../../../web/src/utils/workspaceFileReferences.js';
import { gateway, GatewayRequestError } from './agentApi.js';
import { workspaceContext } from './workspaceContext.js';
import { openWorkspaceFileIntentStore } from '../../../web/src/state/workspaceFiles/intentStore.js';
import { waitForWorkspaceFileOperation, WorkspaceFileIntentRejectedError } from '../../../web/src/state/workspaceFiles/dispatcher.js';

const scheme = 'backyard-file';
const routedSchemes = new Set([scheme, 'backyard-git-comparison', 'backyard-item-content', 'backyard-source']);
// 文件和 SCM 共用浏览选择；单独打开的原生编辑器可持有自己的显式连接。
const fileConnections = new Map<string, string>();
export interface FileRoute { entry: string | null; connectionId?: string }
const openRoutes = new WeakMap<URI, FileRoute & { restoring?: true }>();
const editorRoutes = new Map<string, FileRoute & { inputs: number }>();
const routedInputs = new WeakSet<EditorInput>();
let fileEntryGateway = workspaceContext.getSnapshot().gatewayId;
workspaceContext.subscribe(() => {
  const entry = workspaceContext.getSnapshot().gatewayId;
  if (entry !== fileEntryGateway) { fileConnections.clear(); fileEntryGateway = entry; }
});

export function setWorkspaceFileConnection(owner: WorkspaceOwner, connectionId?: string): void {
  const key = gatewayWorkspaceKey(owner);
  if (connectionId) fileConnections.set(key, connectionId);
  else fileConnections.delete(key);
}

/** 路由随原打开参数传递，搜索、SCM 刷新和其它未打开结果不会改变现有编辑器。 */
export function withWorkspaceFileConnection(resource: URI, connectionId?: string): URI {
  const candidate = URI.from(resource);
  openRoutes.set(candidate, { entry: workspaceContext.getSnapshot().gatewayId, connectionId });
  return candidate;
}

/** 原文件选择器派生子路径时沿用本次选择的工作区和连接。 */
export function workspaceFileDialogResource(defaultUri: URI | undefined, resource: URI): URI {
  if (!defaultUri || defaultUri.scheme !== scheme || resource.scheme !== scheme) return resource;
  const route = openRoutes.get(defaultUri);
  if (!route) return resource;
  const rootPath = defaultUri.path.split('/').slice(0, 3).join('/');
  if (resource.authority !== defaultUri.authority || (resource.path !== rootPath && !resource.path.startsWith(rootPath + '/'))) {
    throw new Error(t('workbench.files.dialogOutsideRoot'));
  }
  if (route.entry !== workspaceContext.getSnapshot().gatewayId) throw new Error(t('quickAccess.resource.identityChanged'));
  const existing = editorRoutes.get(editorRouteKey(resource));
  if (existing && existing.connectionId !== route.connectionId) throw new Error(t('workbench.files.closeComparison'));
  openRoutes.set(resource, route);
  return resource;
}

export function canonicalWorkspaceModelResource(resource: URI, canonical: URI): URI {
  const captured = openRoutes.get(resource);
  if (!captured || resource === canonical) return canonical;
  // 原 URI identity 服务可能返回跨打开操作共享的 URI，连接只附着于本次读取。
  const candidate = URI.from(canonical);
  openRoutes.set(candidate, captured);
  return candidate;
}

function editorRouteKey(resource: URI): string {
  return resource.scheme === scheme ? resource.with({ query: '', fragment: '' }).toString() : resource.toString();
}

function fileRoute(owner: WorkspaceRouteOwner, resource?: URI): FileRoute {
  const snapshot = workspaceContext.getSnapshot();
  const editorRoute = resource && editorRoutes.get(editorRouteKey(resource));
  const captured = editorRoute || (resource && openRoutes.get(resource));
  if (captured?.entry && captured.entry !== snapshot.gatewayId) throw new Error(t('quickAccess.resource.identityChanged'));
  if (editorRoute) return editorRoute;
  const selected = captured ? captured.connectionId : owner.gatewayConnectionId ?? (!resource ? fileConnections.get(gatewayWorkspaceKey(owner)) : undefined);
  const connections = selected ? [] : snapshot.workspaces.find(workspace =>
    workspace.gateway_id === owner.gatewayId && workspace.workspace_id === owner.workspaceId)?.remote_gateways;
  return { entry: snapshot.gatewayId, connectionId: selected ?? (connections?.length === 1 ? connections[0].gateway_connection_id : undefined) };
}

/** 在原编辑器输入创建时冻结目标，沿输入的原释放事件清除。 */
export function holdWorkspaceFileConnection(input: EditorInput, requested: URI): void {
  const resource = input.resource;
  if (routedInputs.has(input) || !resource || !routedSchemes.has(resource.scheme) || openRoutes.get(requested)?.restoring) return;
  const key = editorRouteKey(resource);
  const route = editorRoutes.get(key) ?? {
    ...fileRoute({ gatewayId: resource.authority, workspaceId: resource.path.split('/')[1] }, requested), inputs: 0,
  };
  routedInputs.add(input);
  route.inputs++;
  editorRoutes.set(key, route);
  Event.once(input.onWillDispose)(() => { if (--route.inputs === 0) editorRoutes.delete(key); });
}

export function workspaceFileRequestKey(owner: WorkspaceRouteOwner, resource?: URI): string {
  return workspaceRequestKey({ ...owner, gatewayConnectionId: workspaceFileConnection(owner, resource) });
}

export function workspaceFileConnection(owner: WorkspaceRouteOwner, resource?: URI): string | undefined {
  return fileRoute(owner, resource).connectionId;
}

export function workspaceFileRestoreRoute(resource: URI): FileRoute | undefined {
  const route = resource.scheme === scheme && (editorRoutes.get(editorRouteKey(resource)) ?? openRoutes.get(resource));
  return route ? { entry: route.entry, connectionId: route.connectionId } : undefined;
}

export function prepareWorkspaceFileRestore(resource: URI, route?: FileRoute): void {
  if (resource.scheme === scheme) openRoutes.set(resource, { entry: route?.entry ?? null, connectionId: route?.connectionId, restoring: true });
}

/** 原比较共用已打开的工作副本；已有比较侧冲突时先走原关闭流程。 */
export function workspaceComparisonResources(owner: WorkspaceRouteOwner, resources: URI[]): URI[] {
  const bound = resources.filter(resource => editorRoutes.has(editorRouteKey(resource)))
    .map(resource => fileRoute(owner, resource).connectionId);
  if (bound.some(connection => connection !== bound[0])) throw new Error(t('workbench.files.closeComparison'));
  const connection = bound.length ? bound[0] : owner.gatewayConnectionId;
  return resources.map(resource => withWorkspaceFileConnection(resource, connection));
}

interface FileWatch {
  controller: AbortController;
  resources: Map<string, { resource: URI; references: number }>;
}
/** 根引用作为不透明路径段保存；子路径可直接使用原版 joinPath／relativePath。 */
export function workspaceFileUri(owner: WorkspaceRouteOwner, path: string, rootPath: string): URI {
  if (path !== rootPath && !path.startsWith(rootPath + '/')) throw new Error('文件不属于后端返回的文件根');
  if (!owner.gatewayId || !owner.workspaceId) throw new Error('文件编辑器缺少稳定 Gateway／工作区身份');
  const resource = URI.from({ scheme, authority: owner.gatewayId,
    path: `/${owner.workspaceId}/${encodeURIComponent(rootPath)}${decodeURIComponent(path.slice(rootPath.length))}` });
  return owner.gatewayConnectionId ? withWorkspaceFileConnection(resource, owner.gatewayConnectionId) : resource;
}

export function workspaceFileSource(resource: URI): WorkspaceOwner & { path: string; root: string } {
  const [, workspaceId, encodedRoot, ...children] = resource.path.split('/');
  // 原文件选择器用一个尾分隔符表示目录；只消费该段，不折叠内部空段或改写不透明根。
  if (children.at(-1) === '') children.pop();
  // 原媒体 Webview 添加的 version 仅用于绕过浏览器缓存，不是资源版本参数。
  const mediaCacheQuery = (getMediaMime(resource.path) || !extname(resource)) && /^version=\d+$/.test(resource.query);
  if (resource.scheme !== scheme || !resource.authority || !workspaceId || !encodedRoot || (resource.query && !mediaCacheQuery) || resource.fragment) {
    throw new Error('文件编辑器资源缺少稳定身份，或包含旧临时路由；请从原文件入口重新打开');
  }
  // 仅反转编辑器投影；公开 URI grammar、根权限和真实目标仍由后端唯一 owner 校验。
  const root = decodeURIComponent(encodedRoot);
  return { gatewayId: resource.authority, workspaceId, root,
    path: root + (children.length ? '/' + children.map(segment => encodeURIComponent(segment)
      .replace(/[!'()*]/g, character => '%' + character.charCodeAt(0).toString(16).toUpperCase())).join('/') : '') };
}

/** 复用原完整读取建立的保存基线，不重复读取或计算文件 hash。 */
export function workspaceFileExpectedRevision(files: IFileService, resource: URI): string | undefined {
  if (resource.scheme !== scheme) return undefined;
  const provider = files.getProvider(scheme);
  if (!(provider instanceof WorkspaceFiles)) throw new Error('工作区文件 Provider 未注册，无法取得保存基线');
  return provider.expectedRevisionOf(resource);
}

export function restoreWorkspaceFileRevision(files: IFileService, resource: URI, revision: string | undefined, backupRoute?: FileRoute): void {
  if (resource.scheme !== scheme) return;
  if (backupRoute) {
    const current = fileRoute(workspaceFileSource(resource), resource);
    if (backupRoute.entry !== current.entry || backupRoute.connectionId !== current.connectionId) {
      throw new Error(t('quickAccess.resource.identityChanged'));
    }
  }
  const provider = files.getProvider(scheme);
  if (!(provider instanceof WorkspaceFiles)) throw new Error('工作区文件 Provider 未注册，不能恢复保存基线');
  provider.restoreRevision(resource, revision);
}

/** 每次准入按 owner 批量取规范引用；结果只沿本次调用传递，不保存身份缓存。 */
export async function canonicalWorkspaceFileResources(resources: readonly URI[], signal?: AbortSignal): Promise<URI[]> {
  const result = [...resources];
  const groups = new Map<string, number[]>();
  resources.forEach((resource, index) => {
    if (resource.scheme !== scheme) return;
    const source = workspaceFileSource(resource), route = fileRoute(source, resource);
    const key = workspaceRequestKey({ ...source, gatewayConnectionId: route.connectionId });
    openRoutes.set(resource, route);
    if (source.path === source.root) return;
    const group = groups.get(key) ?? [];
    group.push(index); groups.set(key, group);
  });
  await Promise.all([...groups.entries()].map(async ([workspaceKey, indices]) => {
    for (let offset = 0; offset < indices.length; offset += 100) {
      signal?.throwIfAborted();
      const batch = indices.slice(offset, offset + 100);
      const reply = await gateway.request<WorkspaceFileReferencesDTO>('/api/v1/workspace/files/references', {
        method: 'POST', signal, body: JSON.stringify({ paths: batch.map(index => workspaceFileSource(resources[index]).path) }),
      }, workspaceKey);
      if (reply.uris.length !== batch.length) throw new Error('文件规范引用响应与批量输入不配对');
      batch.forEach((index, position) => {
        const original = workspaceFileSource(resources[index]);
        const root = resourceFileRootUri(reply.uris[position]);
        if (!root) throw new Error('文件规范引用响应缺少 owner 文件根');
        const canonical = workspaceFileUri(original, reply.uris[position], root).with({ query: resources[index].query });
        if (canonical.path === resources[index].path) return;
        openRoutes.set(canonical, openRoutes.get(resources[index])!);
        result[index] = canonical;
      });
    }
  }));
  return result;
}

/** 复用原输入结构；diff／分屏／merge 的所有文件在同次 owner 准入中归一。 */
export async function canonicalWorkspaceFileInputs(inputs: readonly IUntypedEditorInput[], resolver?: IEditorResolverService,
  quick?: IQuickInputService): Promise<IUntypedEditorInput[]> {
  const resources: URI[] = [];
  function project<T extends IUntypedEditorInput>(input: T, resource: (value: URI) => URI): T {
    if ('original' in input && 'modified' in input) return { ...input, original: project(input.original, resource), modified: project(input.modified, resource) };
    if ('primary' in input && 'secondary' in input) return { ...input, primary: project(input.primary, resource), secondary: project(input.secondary, resource) };
    if ('input1' in input && 'input2' in input) return { ...input, input1: project(input.input1, resource), input2: project(input.input2, resource), base: project(input.base, resource), result: project(input.result, resource) };
    if ('resources' in input) return { ...input, resources: input.resources?.map(item => ({ ...item, ...project(item, resource) })) };
    return 'resource' in input && input.resource ? { ...input, resource: resource(input.resource) } : input;
  }
  inputs.forEach(input => project(input, value => { resources.push(value); return value; }));
  const candidates = resources.filter(resource => routedSchemes.has(resource.scheme));
  if (candidates.length && quick) {
    const snapshot = await workspaceContext.ensureReady();
    const selected = new Map<string, string>();
    for (const resource of candidates) {
      if (editorRoutes.has(editorRouteKey(resource))) continue;
      const owner = { gatewayId: resource.authority, workspaceId: resource.path.split('/')[1] };
      const route = fileRoute(owner, resource);
      const key = gatewayWorkspaceKey(owner);
      const connections = snapshot.workspaces.find(workspace => gatewayWorkspaceKey(workspace) === key)?.remote_gateways;
      if (route.connectionId === undefined && connections && connections.length > 1) {
        let connection = selected.get(key);
        if (!connection) {
          const pick = await quick.pick(connections.map(item => ({ label: item.name, description: item.gateway_connection_id })),
            { title: t('workbench.files.selectWorkspace'), placeHolder: t('workbench.files.choose') });
          if (!pick) throw new CancellationError();
          if (workspaceContext.getSnapshot().gatewayId !== snapshot.gatewayId) throw new Error(t('quickAccess.resource.identityChanged'));
          connection = pick.description;
          selected.set(key, connection);
        }
        route.connectionId = connection;
      }
      openRoutes.set(resource, route);
    }
  }
  const canonical = await canonicalWorkspaceFileResources(resources);
  let index = 0;
  return Promise.all(inputs.map(async input => {
    let changed = false;
    const projected = project(input, value => { const next = canonical[index++]; changed ||= value !== next; return next; });
    const result = changed ? projected : input;
    return resolver ? workspaceFileEditorInput(result, resolver) : result;
  }));
}

/** 打开和原 resolver 共用 MIME 选择；显式打开方式仍由原调用方决定。 */
export async function workspaceFileEditorInput<T extends IUntypedEditorInput>(input: T, resolver: IEditorResolverService): Promise<T> {
  if (!('resource' in input) || input.resource?.scheme !== scheme || ('forceUntitled' in input && input.forceUntitled)
    || input.options?.override || extname(input.resource)
    || resolver.getAssociationsForResource(input.resource).length) return input;
  const mime = await workspaceFileMimeType(input.resource);
  const override = mime?.startsWith('image/') ? IMAGE_PREVIEW_EDITOR_ID : mime?.startsWith('audio/') ? AUDIO_PREVIEW_EDITOR_ID
    : mime?.startsWith('video/') ? VIDEO_PREVIEW_EDITOR_ID : undefined;
  return override ? { ...input, options: { ...input.options, override } } : input;
}

/** 无扩展名原件的 MIME 交文件 owner；不保存跨打开元数据或另建媒体正文链。 */
export async function workspaceFileMimeType(resource: URI, token?: CancellationToken): Promise<string | undefined> {
  if (resource.scheme !== scheme || extname(resource)) return undefined;
  const source = workspaceFileSource(resource), controller = new AbortController();
  const release = onGatewayTokenInvalidated(0, () => controller.abort(new Error('Gateway 凭据已失效，请重新读取文件')));
  const cancellation = token?.onCancellationRequested(() => controller.abort());
  if (token?.isCancellationRequested) controller.abort();
  try {
    const mime = await getWorkspaceRawFileMimeType(0, source.path, workspaceFileRequestKey(source, resource), controller.signal);
    controller.signal.throwIfAborted();
    return mime;
  } finally { cancellation?.dispose(); release(); }
}

// 原编辑器组可并发恢复同一文件；只串行化恢复事务，不保存 URI 身份事实。
const restoredFiles = new Sequencer();

/** 原同步反序列化后、首次模型取得前，迁移原备份并交原编辑器组替换输入。 */
export function canonicalRestoredWorkspaceFiles(group: IEditorGroup, create: (input: IUntypedEditorInput) => EditorInput,
  files: IFileService, backups: IWorkingCopyBackupService, identity: IUriIdentityService,
  restoreViewState: (source: EditorInput, target: EditorInput) => object | undefined, quick?: IQuickInputService): Promise<void> {
  return restoredFiles.queue(async () => {
    const editors = group.editors.map(editor => ({ editor, input: editor.toUntyped({ preserveViewState: group.id }) })).filter(
      (entry): entry is { editor: EditorInput; input: IUntypedEditorInput } => !!entry.input);
    for (const { editor, input } of editors) {
      if ('resource' in input && input.resource && editor.resource) {
        const restoration = openRoutes.get(editor.resource);
        if (restoration) openRoutes.set(input.resource, restoration);
      }
    }
    // 连同无标签的热退出备份一起归一，原 BackupTracker 随后仍负责恢复它们。
    const identifiers = (await backups.getBackups()).filter(backup => backup.resource.scheme === scheme);
    const inputs = await canonicalWorkspaceFileInputs([...editors.map(entry => entry.input), ...identifiers.map(({ resource }) => ({ resource }))], undefined, quick);
    editors.forEach(({ editor }, index) => {
      const input = inputs[index];
      if ('resource' in input && input.resource && editor.resource?.toString() === input.resource.toString()) {
        holdWorkspaceFileConnection(editor, input.resource);
      }
    });
    const key = (resource: URI, typeId: string) => JSON.stringify([identity.extUri.getComparisonKey(resource), typeId]);
    const targets = new Set<string>();
    const migrations = identifiers.flatMap((source, index) => {
      const resource = (inputs[editors.length + index] as { resource: URI }).resource;
      if (identity.extUri.isEqual(source.resource, resource)) return [];
      const target = { resource, typeId: source.typeId }, targetKey = key(resource, source.typeId);
      if (backups.hasBackupSync(target) || targets.has(targetKey)) {
        throw new Error(`文件恢复的规范目标已有草稿备份，已保留双方：${source.resource.toString()} → ${resource.toString()}`);
      }
      targets.add(targetKey);
      return [{ source, target }];
    });
    // references 允许未创建后缀；只有真实文件才能承接旧 URI 的未保存正文。
    for (const { target } of migrations) {
      if (!(await files.stat(target.resource)).isFile) throw new Error(`草稿备份的规范目标不是文件：${target.resource.toString()}`);
    }
    for (const { source, target } of migrations) {
      const backup = await backups.resolve(source);
      if (!backup) throw new Error(`文件恢复时原草稿备份不可读取，未删除原键：${source.resource.toString()}`);
      // versionId 仅属于原运行期缓存，磁盘备份不保存它；正文和 metadata 按原合同迁移。
      await backups.backup(target, backup.value, undefined, backup.meta);
      await backups.discardBackup(source);
    }
    const replacements = editors.flatMap(({ editor, input }, index) => {
      const canonical = inputs[index];
      if (input === canonical) return [];
      const replacement = create(canonical), viewState = restoreViewState(editor, replacement);
      return [{ editor, replacement, options: { ...canonical.options, viewState: canonical.options?.viewState ?? viewState,
        pinned: group.isPinned(editor), sticky: group.isSticky(editor), preserveFocus: true } }];
    });
    if (replacements.length) await group.replaceEditors(replacements);
  });
}

class WorkspaceFiles implements IFileSystemProviderWithFileReadWriteCapability, IFileSystemProviderWithFileReadStreamCapability {
  readonly capabilities = FileSystemProviderCapabilities.FileReadWrite | FileSystemProviderCapabilities.FileReadStream | FileSystemProviderCapabilities.PathCaseSensitive;
  readonly onDidChangeCapabilities = Event.None;
  private readonly changes = new Emitter<readonly IFileChange[]>();
  readonly onDidChangeFile = this.changes.event;
  private readonly watchErrors = new Emitter<string>();
  readonly onDidWatchError = this.watchErrors.event;
  // 仅完整正文读取能建立保存基线；stat/watch 和媒体范围读取不得推进它。
  private readonly revisions = new Map<string, string>();
  private directoryObservation?: { route: string; value: WorkspaceDirectoryRevisionDTO };
  private readonly watches = new Map<string, FileWatch>();
  constructor(private readonly identity: IUriIdentityService) { }
  private key(resource: URI): string { return this.identity.extUri.getComparisonKey(resource); }
  expectedRevisionOf(resource: URI): string | undefined { return this.revisions.get(this.key(resource)); }
  restoreRevision(resource: URI, revision: string | undefined): void {
    if (revision !== undefined && !/^[0-9a-f]{64}$/.test(revision)) throw new Error('草稿备份的文件 revision 不是有效的原字节 SHA-256');
    if (revision === undefined) this.revisions.delete(this.key(resource));
    else this.revisions.set(this.key(resource), revision);
  }

  private async access<T>(resource: URI, action: (workspaceKey: string) => Promise<T>, signal?: AbortSignal): Promise<T> {
    const source = workspaceFileSource(resource);
    if (!workspaceContext.getSnapshot().gatewayId) await workspaceContext.ensureGatewayReady();
    // 真实请求由 Gateway 按完整 owner 解析和授权，不在每次 I/O 前重复枚举登记表。
    const workspaceKey = workspaceFileRequestKey(source, resource);
    signal?.throwIfAborted();
    try { return await action(workspaceKey); }
    catch (error) {
      if (error instanceof GatewayRequestError && (error.status === 404 || error.status === 403)) {
        throw Object.assign(createFileSystemProviderError(error, error.status === 404
          ? FileSystemProviderErrorCode.FileNotFound : FileSystemProviderErrorCode.NoPermissions), { cause: error });
      }
      throw error;
    }
  }
  private request<T>(resource: URI, endpoint: string, options: RequestInit = {}): Promise<T> {
    return this.access(resource, workspaceKey => gateway.request<T>(endpoint, options, workspaceKey));
  }
  private async content(resource: URI, options: RequestInit = {}): Promise<WorkspaceFileContentDTO> {
    const source = workspaceFileSource(resource);
    const query = new URLSearchParams({ scope: 'workspace', path: source.path });
    const file = await this.request<WorkspaceFileContentDTO>(resource, `/api/v1/workspace/files/content?${query}`, options);
    if (file.path !== source.path || !/^[0-9a-f]{64}$/.test(file.revision)) throw new Error('文件响应的资源 URI 或 revision 不匹配');
    return file;
  }
  private async createEntry(resource: URI, kind: 'file' | 'directory'): Promise<void> {
    const source = workspaceFileSource(resource);
    const workspaceKey = workspaceFileRequestKey(source, resource);
    const route = JSON.stringify([workspaceContext.getSnapshot().gatewayId, workspaceKey]);
    const { scope } = decodeFileTreePath(source.root);
    const roots = scope === 'filesystem' ? await getWorkspaceFileRoots(0, workspaceKey) : undefined;
    if (roots && source.root !== roots.filesystem_uri) throw new Error('文件创建必须来自后端公布的文件系统 URI 根');
    const parent = URI.from({ scheme: resource.scheme, authority: resource.authority,
      path: resource.path.substring(0, resource.path.lastIndexOf('/')) });
    const parentSource = workspaceFileSource(parent);
    const directoryPath = parentSource.path;
    const intentStore = await openWorkspaceFileIntentStore();
    const intentScope = { gatewayId: source.gatewayId, workspaceId: source.workspaceId, workspaceRoot: roots?.workspace_uri ?? source.root, actor: 'local' as const };
    for (const previous of await intentStore.load(intentScope)) {
      const previousReceipt = await waitForWorkspaceFileOperation(0, previous, intentStore, undefined, undefined, workspaceKey);
      await intentStore.remove(previous);
      if (previousReceipt.state !== 'committed') throw new Error(`前序文件操作未提交: ${previousReceipt.error_detail ?? previousReceipt.state}`);
      this.directoryObservation = undefined;
    }
    const query = new URLSearchParams({ path: directoryPath, scope });
    const known = this.directoryObservation;
    const snapshot = known?.route === route && known.value.directory_key?.path === directoryPath
      && known.value.directory_key.root === source.root
      ? known.value : await gateway.request<WorkspaceDirectoryRevisionDTO>(`/api/v1/workspace/files/directory-revision?${query}`, {}, workspaceKey);
    if (!snapshot.exists || !snapshot.directory_key || snapshot.directory_key.path !== directoryPath
      || snapshot.directory_key.workspace_id !== source.workspaceId || snapshot.directory_key.root !== source.root) {
      throw new Error('创建目标目录响应缺少配对 URI、owner 与 revision');
    }
    const record = await intentStore.insert({
      scope: intentScope,
      directoryPath, directoryKey: snapshot.directory_key, directoryRevision: snapshot.directory_revision,
      command: { kind: 'create', name: resource.path.slice(resource.path.lastIndexOf('/') + 1), entryKind: kind },
    });
    let conflict = false;
    try {
      const receipt = await waitForWorkspaceFileOperation(0, record, intentStore, undefined, undefined, workspaceKey);
      if (receipt.state !== 'committed') {
        if (['rejected', 'cancelled', 'dependency_failed'].includes(receipt.state)) await intentStore.remove(record);
        conflict = receipt.state === 'rejected' && receipt.error_code === 'file_operation_conflict'
          && receipt.effect === 'none' && receipt.created_path === source.path;
        throw new Error(`文件${kind === 'file' ? '创建' : '目录创建'}失败: ${receipt.error_detail ?? receipt.state}`);
      }
      if (receipt.created_path !== source.path) throw new Error('文件创建回执与原资源 URI 不一致，保留回执供核实');
      await intentStore.remove(record);
      const observation = receipt.directories.find(value => value.exists && value.directory_key?.path === directoryPath);
      this.directoryObservation = observation ? { route, value: observation } : undefined;
    } catch (error) {
      this.directoryObservation = undefined;
      if (error instanceof WorkspaceFileIntentRejectedError) {
        await intentStore.remove(record);
        conflict = error.errors[0] instanceof GatewayRequestError && error.errors[0].status === 409;
      }
      // 原 mkdirp 允许并发建立同一目录；只有已结清冲突且准确目标确为目录才沿原 FileExists 合同交还。
      if (kind === 'directory' && conflict) {
        let stat: IStat;
        try { stat = await this.stat(resource); }
        catch (statError) {
          if (toFileSystemProviderErrorCode(statError) === FileSystemProviderErrorCode.FileNotFound) throw error;
          throw new AggregateError([error, statError], '目录创建冲突后无法核实准确目标');
        }
        if (stat.type & FileType.Directory) throw createFileSystemProviderError(error, FileSystemProviderErrorCode.FileExists);
      }
      throw error;
    }
    this.changes.fire([{ resource, type: FileChangeType.ADDED }]);
  }
  async stat(resource: URI): Promise<IStat> {
    const source = workspaceFileSource(resource);
    const result = await this.request<ResourceNavigationResultDTO>(resource, `/api/v1/workspaces/${source.workspaceId}/resources/navigation`, {
      method: 'POST', body: JSON.stringify({ uri: source.path, operation: 'describe' }),
    });
    const { node } = result;
    // 固定工作区入口已核验完整 owner；远端响应会补齐 authority，不能按字符串拒绝等价 URI。
    if (!node?.stat || !['file', 'directory'].includes(node.resource_shape)) {
      throw new Error('后端文件描述缺少配对的资源身份或真实 stat');
    }
    return { type: node.resource_shape === 'directory' ? FileType.Directory : FileType.File,
      ctime: node.stat.changed_at_ms, mtime: node.stat.modified_at_ms, size: node.stat.size };
  }
  async readFile(resource: URI): Promise<Uint8Array> {
    return this.readBytes(resource);
  }
  private async readBytes(resource: URI): Promise<Uint8Array> {
    const chunks: Uint8Array[] = [];
    await this.readInto(resource, chunk => { chunks.push(chunk); });
    return VSBuffer.concat(chunks.map(chunk => VSBuffer.wrap(chunk))).buffer;
  }
  private async readInto(resource: URI, onChunk: (chunk: Uint8Array) => void | Promise<void>, signal?: AbortSignal, options: IFileReadStreamOptions = {}): Promise<void> {
    signal?.throwIfAborted();
    if (options.length === 0) return;
    const start = options.position ?? 0;
    const range = options.position !== undefined || options.length !== undefined
      ? { start, end: options.length === undefined ? undefined : start + options.length - 1 } : undefined;
    const source = workspaceFileSource(resource);
    const controller = new AbortController();
    const reading = signal ? AbortSignal.any([signal, controller.signal]) : controller.signal;
    // 目标切换覆盖整个读取；正文期间的凭据撤销由共用 raw 读取负责。
    const invalidate = () => controller.abort(new DOMException('Gateway 或访问凭据已改变，请重新读取文件', 'AbortError'));
    let gatewayId = workspaceContext.getSnapshot().gatewayId;
    const releaseGateway = workspaceContext.subscribe(() => {
      const current = workspaceContext.getSnapshot().gatewayId;
      if (gatewayId && current !== gatewayId) invalidate();
      gatewayId = current;
    });
    try {
      const hash = range ? undefined : sha256.create();
      await this.access(resource, workspaceKey => readWorkspaceRawFile(0, source.path, workspaceKey, async chunk => {
        hash?.update(chunk);
        await onChunk(chunk);
      }, reading, range), reading);
      reading.throwIfAborted();
      // 仅完整 EOF 建立原字节 CAS；取消、读取失败及 Range 都不推进保存基线。
      if (hash) this.revisions.set(this.key(resource), encodeHex(VSBuffer.wrap(hash.digest())));
    } finally { releaseGateway(); }
  }
  readFileStream(resource: URI, options: IFileReadStreamOptions, token: CancellationToken): ReadableStreamEvents<Uint8Array> {
    const stream = newWriteableStream<Uint8Array>(chunks => VSBuffer.concat(chunks.map(chunk => VSBuffer.wrap(chunk))).buffer, { highWaterMark: 4 });
    const controller = new AbortController();
    const cancellation = token.onCancellationRequested(() => controller.abort());
    if (token.isCancellationRequested) controller.abort();
    void this.readInto(resource, chunk => stream.write(chunk), controller.signal, options).then(() => stream.end(), error => {
      stream.error(error instanceof Error ? error : new Error(String(error)));
      stream.end();
    }).finally(() => cancellation.dispose());
    return stream;
  }
  async writeFile(resource: URI, bytes: Uint8Array, options: IFileWriteOptions): Promise<void> {
    // 当前写入 owner 只接收 UTF-8 文本，先拒绝不支持的正文，避免先创建空文件。
    const content = new TextDecoder('utf-8', { fatal: true }).decode(bytes);
    let expectedRevision = this.revisions.get(this.key(resource));
    let existsBeforeWrite = expectedRevision !== undefined;
    if (!expectedRevision || !options.overwrite) {
      try { await this.stat(resource); existsBeforeWrite = true; }
      catch (error) {
        if (toFileSystemProviderErrorCode(error) !== FileSystemProviderErrorCode.FileNotFound) throw error;
        existsBeforeWrite = false;
        expectedRevision = undefined;
      }
    }
    if (existsBeforeWrite && !options.overwrite) {
      throw createFileSystemProviderError(`目标文件已存在: ${resource.toString()}`, FileSystemProviderErrorCode.FileExists);
    }
    if (!existsBeforeWrite && !options.create) {
      throw createFileSystemProviderError(`目标文件不存在: ${resource.toString()}`, FileSystemProviderErrorCode.FileNotFound);
    }
    if (!expectedRevision) {
      if (existsBeforeWrite) {
        await this.readBytes(resource);
        expectedRevision = this.revisions.get(this.key(resource));
      } else {
        await this.createEntry(resource, 'file');
        // create 回执确认的是空文件；不能重读并把随后他人的正文当成本次保存基线。
        expectedRevision = encodeHex(VSBuffer.wrap(sha256(new Uint8Array())));
        this.revisions.set(this.key(resource), expectedRevision);
        if (bytes.byteLength === 0) return;
      }
    }
    if (!expectedRevision) throw new Error('保存前未能建立后端 revision');
    try {
      const file = await this.content(resource, { method: 'PUT', body: JSON.stringify({ content, expected_revision: expectedRevision }) });
      this.revisions.set(this.key(resource), file.revision);
      this.changes.fire([{ resource, type: FileChangeType.UPDATED }]);
    } catch (error) {
      if (error instanceof GatewayRequestError && error.status === 409) {
        // 重读以确认权威状态，但不替换用户尚未保存的文本或其基线。
        const latest = await this.content(resource);
        throw new FileOperationError(t('workbench.files.revisionConflict', latest.revision, error.message), FileOperationResult.FILE_MODIFIED_SINCE);
      }
      throw error;
    }
  }
  watch(resource: URI): IDisposable {
    if (workspaceContext.getSnapshot().gatewayId) return this.watchReady(resource);
    // 编辑器恢复可能在识别入口之前注册监听，沿其原 disposable 取消迟到的订阅。
    let disposed = false;
    let watch: IDisposable | undefined;
    void workspaceContext.ensureGatewayReady().then(() => {
      if (!disposed) watch = this.watchReady(resource);
    }).catch(error => {
      if (!disposed) this.watchErrors.fire(`文件监听失败：${error instanceof Error ? error.message : String(error)}`);
    });
    return toDisposable(() => { disposed = true; watch?.dispose(); });
  }
  private watchReady(resource: URI): IDisposable {
    const source = workspaceFileSource(resource);
    const requestKey = workspaceFileRequestKey(source, resource);
    const key = JSON.stringify([this.key(workspaceFileUri(source, source.path, source.root)), requestKey]);
    let watch = this.watches.get(key);
    if (!watch) {
      watch = { controller: new AbortController(), resources: new Map() };
      this.watches.set(key, watch);
      const active = watch;
      void this.watchPath(source, active, requestKey).catch(error => {
        if (!active.controller.signal.aborted) this.watchErrors.fire(`文件监听失败：${error instanceof Error ? error.message : String(error)}`);
      });
    }
    const name = this.key(resource), entry = watch.resources.get(name) ?? { resource, references: 0 };
    entry.references++;
    watch.resources.set(name, entry);
    return toDisposable(() => {
      if (--entry.references === 0) watch.resources.delete(name);
      if (!watch.resources.size) { watch.controller.abort(); this.watches.delete(key); }
    });
  }

  /** 只订阅调用者请求的资源；目标后端在实际父目录共享原生监听。 */
  private async watchPath(source: ReturnType<typeof workspaceFileSource>, watch: FileWatch, workspaceKey: string): Promise<void> {
    const signal = watch.controller.signal;
    if (signal.aborted) return;
    const route = JSON.stringify([workspaceContext.getSnapshot().gatewayId, workspaceKey]);
    const invalidate = () => {
      if (this.directoryObservation?.route === route) this.directoryObservation = undefined;
      this.changes.fire([...watch.resources.values()].map(({ resource }) => ({ resource, type: FileChangeType.UPDATED })));
    };
    let connected = false;
    await streamWorkspaceFileEvents(0, [source.path], {
      workspaceId: workspaceKey, signal,
      // 首次注册不是文件变化；连接重建可能漏掉事件，届时才重新核实已打开资源。
      onReady: () => { if (connected) invalidate(); connected = true; },
      onBatch: batch => {
        if (signal.aborted) return;
        if (batch.overflow || batch.invalidated_roots.length) { invalidate(); return; }
        const known = this.directoryObservation;
        if (known?.route === route && known.value.directory_key) {
          const key = known.value.directory_key;
          const revision = batch.directories.find(item => item.directory_key?.path === key.path
            && item.directory_key.workspace_id === key.workspace_id && item.directory_key.root === key.root);
          if (revision && revision.directory_revision > known.value.directory_revision) {
            this.directoryObservation = { route, value: revision };
          } else if (batch.changes.some(change => change.kind !== 'edit'
            && (change.path === key.path || change.path.slice(0, change.path.lastIndexOf('/')) === key.path))) {
            this.directoryObservation = undefined;
          }
        }
        const watched = [...watch.resources.values()];
        const changes = batch.changes.flatMap(change => {
          if (change.path !== source.path && !change.path.startsWith(source.path + '/')) return [];
          const resource = workspaceFileUri(source, change.path, source.root);
          if (!watched.some(entry => this.identity.extUri.isEqualOrParent(resource, entry.resource) || this.identity.extUri.isEqualOrParent(entry.resource, resource))) return [];
          const type = change.kind === 'create' ? FileChangeType.ADDED : change.kind === 'delete' ? FileChangeType.DELETED : FileChangeType.UPDATED;
          return [{ resource, type }];
        });
        if (changes.length) this.changes.fire(changes);
      },
    });
    if (!signal.aborted) throw new Error('文件监听流意外结束');
  }
  // 此 provider 读取原字节并沿原文本合同保存；目录管理复用会话文件树的 operation receipt 链路。
  async mkdir(resource: URI): Promise<void> { await this.createEntry(resource, 'directory'); }
  async readdir(resource: URI): Promise<[string, FileType][]> {
    const source = workspaceFileSource(resource);
    return this.access(resource, async workspaceKey => {
      const route = JSON.stringify([workspaceContext.getSnapshot().gatewayId, workspaceKey]);
      const page = await getWorkspaceFiles(0, source.path, workspaceKey, undefined, { complete: true });
      if (page.directory_key?.workspace_id !== source.workspaceId) throw new Error('文件目录列表不属于请求工作区');
      if (page.truncated || page.next_cursor) throw new Error('文件目录未完整返回；完整读取不应包含分页游标');
      this.directoryObservation = { route, value: { directory_key: page.directory_key, directory_revision: page.directory_revision, exists: true } };
      return page.items!.map((item): [string, FileType] => [item.name, item.kind === 'directory' ? FileType.Directory : FileType.File]);
    });
  }
  async delete(): Promise<void> { throw new Error('文本资源不支持直接删除后端文件'); }
  async rename(): Promise<void> { throw new Error('文本资源不支持直接重命名后端文件'); }
}

export function installBackendFiles(files: IFileService, identity: IUriIdentityService): void {
  files.registerProvider(scheme, new WorkspaceFiles(identity));
}
