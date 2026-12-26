import { errorSummary } from '../../../web/src/utils/errorMessage.js';
import { t } from '../../../shared/core/i18n/index.js';
import { gatewayWorkspaceKey } from "../../../web/src/api/workspaceIdentity.js";
import { Limiter } from '../../upstream/src/vs/base/common/async.js';
import { EditorResourceAccessor, SideBySideEditor } from '../../upstream/src/vs/workbench/common/editor.js';
import type { IEditorService } from '../../upstream/src/vs/workbench/services/editor/common/editorService.js';
import { gatewayWorkspaceOwner, requireGatewayWorkspaceRequestTarget, workspaceRequestTargetFromKey, type GatewayWorkspaceRequestTarget, type WorkspaceOwner, type WorkspaceRouteOwner } from '../../../web/src/api/workspaceIdentity.js';
import { onGatewayTokenInvalidated } from '../../../web/src/api/http.js';
import { awaitWithAbort } from '../../../web/src/utils/abortable.js';
import type { WorkspaceFileRootsDTO } from '@backyard/protocol/json/workspace/v2/public';
import { gateway } from '../workspace/agentApi.js';
import { gitComparisonScheme, gitComparisonSource } from '../resources/gitComparisonDocuments.js';
import { ThreadInput } from '../sessions/threadInput.js';
import { PersistentTasksInput } from '../persistentTasks/input.js';
import { workspaceContext } from '../workspace/workspaceContext.js';
import { workspaceFileRequestKey, workspaceFileSource } from '../workspace/workspaceFiles.js';
import { sourceDocumentSource } from '../resources/sourceDocuments.js';
import type { SearchScope } from './scope.js';
import { pluginCommandContextKeys, type PluginCommandOwner } from '../extensions/pluginCommandRegistry.js';
import type { IContextKeyService } from '../../upstream/src/vs/platform/contextkey/common/contextkey.js';
import type { AnythingQuickAccessProviderRunOptions, IQuickAccessOptions } from '../../upstream/src/vs/platform/quickinput/common/quickAccess.js';

import { SearchInvocation } from "./quickAccess/quickAccessInvocation.js";
export { SearchInvocation, bindSearchInvocation, handoffSearchInput } from "./quickAccess/quickAccessInvocation.js";

/** 同一次模式转接保留发起归属，不重新采样后来获得焦点的编辑器。 */
export interface SearchInvocationOptions extends AnythingQuickAccessProviderRunOptions {
  searchInvocation?: SearchInvocation;
  searchGroup?: number;
  searchOwner?: WorkspaceRouteOwner;
  searchRoute?: GatewayWorkspaceRequestTarget;
  /** 管理动作的只选择模式：接受不打开目标，也不提供写入或侧开按钮。 */
  resourceSelection?: 'session' | 'thread';
  pluginCommandOwner?: PluginCommandOwner;
  pluginCommandContext?: readonly [string, unknown][];
  searchOwnerError?: string;
  /** 用户明确选择的查询集合；发起 owner 仍独立保留。 */
  searchOwners?: readonly WorkspaceOwner[];
}

function captureFileSearchOwner(gatewayId: string, workspaceId: string, resource?: NonNullable<IEditorService['activeEditor']>['resource']): WorkspaceRouteOwner {
  const target = workspaceRequestTargetFromKey(workspaceFileRequestKey({ gatewayId, workspaceId }, resource));
  return { gatewayId, workspaceId, gatewayConnectionId: target.gateway_connection_id };
}

export function pluginCommandRoute(owner: PluginCommandOwner): PluginCommandOwner {
  if (owner.gatewayConnectionId || !owner.workspaceId) return owner;
  const workspace = workspaceContext.getSnapshot().workspaces.find(item =>
    item.gateway_id === owner.gatewayId && item.workspace_id === owner.workspaceId);
  const connections = workspace?.remote_gateways;
  return connections?.length === 1 ? { ...owner, gatewayConnectionId: connections[0].gateway_connection_id } : owner;
}

/** 原 Controller 的同次模式转接传递调用参数；新入口在浮层聚焦前捕获归属。 */
export function prepareSearchInvocation(options: IQuickAccessOptions | undefined, editors: IEditorService, context: IContextKeyService, sourceGroup: number): IQuickAccessOptions {
  const supplied = options?.providerOptions as SearchInvocationOptions | undefined;
  const providerOptions: SearchInvocationOptions = { ...supplied };
  providerOptions.searchGroup ??= sourceGroup;
  providerOptions.searchInvocation ??= new SearchInvocation();
  if (!('fileSearchDelegate' in providerOptions) && !providerOptions.searchOwners && !providerOptions.searchOwner && !providerOptions.searchOwnerError) {
    try { providerOptions.searchOwner = captureSearchOwner(editors); }
    catch (error) { providerOptions.searchOwnerError = errorSummary(error); }
  }
  if (!providerOptions.pluginCommandOwner) {
    const snapshot = workspaceContext.getSnapshot();
    providerOptions.pluginCommandOwner = (providerOptions.searchOwner && pluginCommandRoute(providerOptions.searchOwner))
      ?? (!editors.activeEditor && !snapshot.activeId && !snapshot.loading && !snapshot.error && snapshot.gatewayId
        ? { gatewayId: snapshot.gatewayId } : undefined);
  }
  const owner = providerOptions.searchOwner;
  if (!providerOptions.searchRoute && owner?.gatewayConnectionId) providerOptions.searchRoute = {
    gateway_id: owner.gatewayId, workspace_id: owner.workspaceId, gateway_connection_id: owner.gatewayConnectionId,
  };
  providerOptions.pluginCommandContext ??= [...pluginCommandContextKeys].map(key => [key, context.getContextKeyValue(key)]);
  return { ...options, providerOptions };
}

/** 必须在 Quick Input 获得焦点前同步读取；异步查根期间不重新采样活动目标。 */
export function captureSearchOwner(editors: IEditorService, input: IEditorService['activeEditor'] | null = editors.activeEditor): WorkspaceRouteOwner {
  if (input instanceof PersistentTasksInput) return { ...input.owner };
  if (input instanceof ThreadInput) return { gatewayId: input.owner.gatewayId, workspaceId: input.owner.workspaceId, gatewayConnectionId: input.owner.gatewayConnectionId };
  const resource = EditorResourceAccessor.getCanonicalUri(input ?? undefined, { supportSideBySide: SideBySideEditor.PRIMARY });
  if (resource?.scheme === 'backyard-file') {
    const { gatewayId, workspaceId } = workspaceFileSource(resource);
    return captureFileSearchOwner(gatewayId, workspaceId, resource);
  }
  if (resource?.scheme === gitComparisonScheme) {
    const { gatewayId, workspaceId } = gitComparisonSource(resource);
    return captureFileSearchOwner(gatewayId, workspaceId, resource);
  }
  if (resource?.scheme === 'backyard-source') {
    const { gatewayId, workspaceId } = sourceDocumentSource(resource);
    return captureFileSearchOwner(gatewayId, workspaceId, resource);
  }
  const snapshot = workspaceContext.getSnapshot();
  const target = snapshot.workspaces.find(workspace => gatewayWorkspaceKey(workspace) === snapshot.activeId);
  if (snapshot.error || snapshot.loading || !target || !snapshot.gatewayId) throw new Error(snapshot.error ?? t('quickAccess.search.workspaceMissing'));
  return gatewayWorkspaceOwner(target);
}

export async function loadSearchRoots(owners: readonly WorkspaceOwner[], signal: AbortSignal, searchRoute?: GatewayWorkspaceRequestTarget): Promise<PromiseSettledResult<SearchScope['workspaces'][number]>[]> {
  if (!owners.length) throw new Error(t('quickAccess.search.workspaceRequired'));
  const snapshot = workspaceContext.getSnapshot();
  // 已就绪的本机路由由导航发布，实际根读取仍由 Gateway 重新鉴权和校验目标。
  const knownLocalRoutes = snapshot.gatewayId && !snapshot.loading && !snapshot.error && owners.every(owner =>
    owner.gatewayId === snapshot.gatewayId && snapshot.workspaces.some(target =>
      target.gateway_id === owner.gatewayId && target.workspace_id === owner.workspaceId && target.status === 'ready'));
  const routes = knownLocalRoutes || searchRoute ? snapshot.workspaces : (await gateway.workspaces(false, signal)).items;
  const limiter = new Limiter<SearchScope['workspaces'][number]>(3);
  try {
    return await Promise.allSettled(owners.map(owner => limiter.queue(async () => {
      signal.throwIfAborted();
      const target = requireGatewayWorkspaceRequestTarget(routes, owner);
      const route = searchRoute && searchRoute.gateway_id === owner.gatewayId && searchRoute.workspace_id === owner.workspaceId
        ? searchRoute : target;
      if (route === target && !target.starting && target.status !== 'ready') throw new Error(t('quickAccess.search.workspaceUnavailable', target.name, target.status));
      const roots = await gateway.request<WorkspaceFileRootsDTO>('/api/v1/workspace/files/roots', { signal }, route);
      return { ...owner, rootUri: roots.workspace_uri, label: target.name };
    })));
  } finally { limiter.dispose(); }
}

/** 单次浮层共享已成功和在途的根读取；输入取消只停止等待，关闭浮层才取消实际读取。 */
export function createSearchRootLoader(lifetime: AbortSignal, route?: GatewayWorkspaceRequestTarget): (owners: readonly WorkspaceOwner[], signal: AbortSignal) => ReturnType<typeof loadSearchRoots> {
  type Result = PromiseSettledResult<SearchScope['workspaces'][number]>;
  const roots = new Map<string, Promise<Result>>();
  return async (owners, signal) => {
    lifetime.throwIfAborted();
    signal.throwIfAborted();
    const missing = owners.filter(owner => !roots.has(gatewayWorkspaceKey(owner)));
    if (missing.length) {
      const loading = loadSearchRoots(missing, lifetime, route).catch((reason: unknown): Result[] => missing.map(() => ({ status: 'rejected', reason })));
      missing.forEach((owner, index) => {
        const pending = loading.then(results => {
          const result = results[index];
          if (result.status === 'rejected') roots.delete(gatewayWorkspaceKey(owner));
          return result;
        });
        roots.set(gatewayWorkspaceKey(owner), pending);
      });
    }
    return await awaitWithAbort(Promise.all(owners.map(owner => roots.get(gatewayWorkspaceKey(owner))!)), signal);
  };
}

/** 原搜索视图需要完整范围；Quick Access 则逐根表达元数据失败。 */
export async function loadSearchScope(owners: readonly WorkspaceOwner[], signal: AbortSignal): Promise<SearchScope> {
  // Search Editor／SearchView 的初次范围加载早于文件查询，必须在这里保护元数据读取。
  const controller = new AbortController(), reading = AbortSignal.any([signal, controller.signal]);
  const invalidate = () => controller.abort(new Error(t('quickAccess.files.identityChanged')));
  const releaseToken = onGatewayTokenInvalidated(0, invalidate);
  let gatewayId = workspaceContext.getSnapshot().gatewayId;
  const releaseGateway = workspaceContext.subscribe(() => {
    const current = workspaceContext.getSnapshot().gatewayId;
    if (gatewayId && current !== gatewayId) invalidate();
    gatewayId = current;
  });
  try {
    const roots = await loadSearchRoots(owners, reading);
    reading.throwIfAborted();
    return { version: 1, workspaces: roots.map(root => {
      if (root.status === 'rejected') throw root.reason;
      return root.value;
    }) };
  } finally { releaseToken(); releaseGateway(); }
}
