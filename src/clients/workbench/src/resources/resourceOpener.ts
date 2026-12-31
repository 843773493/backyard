import { gatewayWorkspaceKey, type GatewayRequestTarget, type WorkspaceRouteOwner } from '../../../web/src/api/workspaceIdentity.js';
import { onGatewayTokenInvalidated } from '../../../web/src/api/http.js';
import { Disposable, type IReference } from '../../upstream/src/vs/base/common/lifecycle.js';
import { URI } from '../../upstream/src/vs/base/common/uri.js';
import { ITextModelService, type IResolvedTextEditorModel } from '../../upstream/src/vs/editor/common/services/resolverService.js';
import { ICommandService } from '../../upstream/src/vs/platform/commands/common/commands.js';
import { IOpenerService, type IOpener, type OpenOptions } from '../../upstream/src/vs/platform/opener/common/opener.js';
import { registerWorkbenchContribution2, WorkbenchPhase } from '../../upstream/src/vs/workbench/common/contributions.js';
import type { IResourceEditorInput, ITextEditorOptions } from '../../upstream/src/vs/platform/editor/common/editor.js';
import { IEditorService, ACTIVE_GROUP, SIDE_GROUP } from '../../upstream/src/vs/workbench/services/editor/common/editorService.js';
import { IEditorGroupsService } from '../../upstream/src/vs/workbench/services/editor/common/editorGroupsService.js';
import { IEditorResolverService } from '../../upstream/src/vs/workbench/services/editor/common/editorResolverService.js';
import type { GatewayResourceAddressDTO } from '@backyard/protocol/json/gateway/v2/public';
import type { PluginRuntimeStatusDTO } from '@backyard/protocol/json/gateway/v2/service_plugin';
import { PluginEditorInput } from '../extensions/packages/pluginEditor.js';
import { gateway, type ThreadOwner } from '../workspace/agentApi.js';
import { inspectItem } from './itemDocuments.js';
import { ThreadInput, threadOpenOptions } from '../sessions/threadInput.js';
import { withWorkspaceFileConnection, workspaceFileEditorInput, workspaceFileUri } from '../workspace/workspaceFiles.js';
import { workspaceContext } from '../workspace/workspaceContext.js';
import { sourceDocumentUri } from './sourceDocuments.js';
import { captureSearchOwner } from '../search/target.js';
import { ConfigurationSourceOwner } from '../settings/sources/sourceOwner.js';
import { openConfigurationSourceCommand, type ConfigurationSourceOpenRequest } from '../settings/scope.js';
import type { ThreadEditorOptions } from '../sessions/threadPane.js';
import { t } from '../../../shared/core/i18n/index.js';

export interface ResourceOpenOptions extends OpenOptions {
  backyardResourceOwner?: WorkspaceRouteOwner;
  backyardResourceLabel?: string;
  editorOptions?: ThreadEditorOptions & ITextEditorOptions;
}

/** 所有规范资源链接共用原 Opener；模板和归属仍由后端唯一 owner 解释。 */
export class ResourceOpener extends Disposable implements IOpener {
  constructor(
    @IOpenerService opener: IOpenerService,
    @IEditorService private readonly editors: IEditorService,
    @IEditorGroupsService private readonly groups: IEditorGroupsService,
    @ITextModelService private readonly models: ITextModelService,
    @ICommandService private readonly commands: ICommandService,
    @IEditorResolverService private readonly resolver: IEditorResolverService,
  ) {
    super();
    this._register(opener.registerOpener(this));
  }

  async open(resource: URI | string, options: ResourceOpenOptions = {}): Promise<boolean> {
    const uri = typeof resource === 'string' ? resource : resource.toString();
    if (!/^backyard:/i.test(uri)) return false;
    const groupId = options.editorOptions?.sourceGroup ?? this.groups.activeGroup.id;
    const openToSide = options.openToSide;
    const editorOptions = { ...options.editorOptions, sourceGroup: groupId };
    const label = options.backyardResourceLabel;
    const resourceOwner = options.backyardResourceOwner && { ...options.backyardResourceOwner };
    const gatewayId = workspaceContext.getSnapshot().gatewayId;
    if (!gatewayId) throw new Error(t('quickAccess.resource.gatewayIdentityMissing'));
    // inline 配置本身不含业务目标；在异步解析前捕获发起者，不从 URI 文件名猜配置域。
    let sourceOwner = resourceOwner;
    if (!sourceOwner) {
      try { sourceOwner = captureSearchOwner(this.editors); } catch { /* 目标自包含的 URI 不需要发起编辑器归属。 */ }
    }
    let invalidated = false;
    const releaseToken = onGatewayTokenInvalidated(0, () => { invalidated = true; });
    const releaseGateway = workspaceContext.subscribe(() => {
      if (workspaceContext.getSnapshot().gatewayId !== gatewayId) invalidated = true;
    });
    const assertAccess = () => {
      if (invalidated) {
        throw new Error(t('quickAccess.resource.identityChanged'));
      }
    };
    const references: IReference<IResolvedTextEditorModel>[] = [];
    try {
      let address = await gateway.request<GatewayResourceAddressDTO>('/api/gateway/resource-addresses/parse', {
        method: 'POST', body: JSON.stringify({ uri, local_gateway_id: gatewayId, resource_gateway_id: resourceOwner?.gatewayId }),
      });
      assertAccess();
      if (address.kind === 'plugins') {
        const { scope, gateway_id, scope_id } = address;
        if ((scope !== 'workspace' && scope !== 'gateway') || (scope === 'gateway' && scope_id !== gateway_id)
          || (resourceOwner && (resourceOwner.gatewayId !== gateway_id
            || (scope === 'workspace' && resourceOwner.workspaceId !== scope_id)))) {
          throw new Error(t('quickAccess.resource.ownerMismatch'));
        }
        const target = { gateway_id, gateway_connection_id: sourceOwner?.gatewayId === gateway_id
          ? sourceOwner.gatewayConnectionId : undefined };
        const runtime = await gateway.request<PluginRuntimeStatusDTO>('/api/gateway/service-plugins/status', {
          method: 'POST', target, body: JSON.stringify(target),
        });
        assertAccess();
        const workspace = scope === 'workspace' ? { ...target, workspace_id: scope_id } : undefined;
        const matches = runtime.plugins.filter(slot => slot.gateway_id === gateway_id
          && slot.binding_uri === address.reference_uri && slot.instance_scope === scope
          && (slot.binding?.workspace_id ?? undefined) === workspace?.workspace_id);
        if (matches.length !== 1 || !matches[0].binding) throw new Error(t('plugins.bindingSourceMissing'));
        const { package_id, package_version, plugin_id } = matches[0].binding;
        if (!this.groups.getGroup(groupId)) throw new Error(t('quickAccess.resource.invokingGroupClosed'));
        await this.editors.openEditor(new PluginEditorInput(target, workspace, scope, package_id, package_version,
          plugin_id, plugin_id), editorOptions, openToSide ? SIDE_GROUP : ACTIVE_GROUP);
        return true;
      }
      if (address.kind === 'config' && address.gateway_id !== gatewayId && !resourceOwner) {
        // 远端 reference_uri 再交同一 grammar，以目标 Gateway 规范化 owner URI。
        address = await gateway.request<GatewayResourceAddressDTO>('/api/gateway/resource-addresses/parse', {
          method: 'POST', body: JSON.stringify({ uri: address.reference_uri, local_gateway_id: gatewayId, resource_gateway_id: address.gateway_id }),
        });
        assertAccess();
      }
      if (address.kind === 'config') {
        const targets: GatewayRequestTarget[] = address.scope === 'workspace'
          ? [{ gateway_id: address.gateway_id, workspace_id: address.scope_id }]
          : [{ gateway_id: address.gateway_id }, ...(address.scope !== 'gateway' && sourceOwner?.gatewayId === address.gateway_id
            ? [{ gateway_id: sourceOwner.gatewayId, workspace_id: sourceOwner.workspaceId }] : [])];
        if (resourceOwner && (address.gateway_id !== resourceOwner.gatewayId
          || address.scope === 'workspace' && address.scope_id !== resourceOwner.workspaceId)) {
          throw new Error(t('quickAccess.resource.configOwnerMismatch'));
        }
        const matches = (await Promise.all(targets.map(async target => {
          const routed = sourceOwner?.gatewayId === target.gateway_id && (!target.workspace_id || target.workspace_id === sourceOwner.workspaceId)
            ? { ...target, gateway_connection_id: sourceOwner.gatewayConnectionId } : target;
          const listed = await new ConfigurationSourceOwner(routed).list();
          return listed.sources.flatMap(source => source.uri === address.uri && source.source_key
            ? [{ target: routed, sourceKey: source.source_key }] : []);
        }))).flat();
        assertAccess();
        if (matches.length !== 1) throw new Error(t(matches.length ? 'quickAccess.resource.configMultipleSources' : 'quickAccess.resource.configSourceMissing'));
        const match = matches[0];
        await this.commands.executeCommand(openConfigurationSourceCommand, {
          location: { ...match.target, version: 2, source_key: match.sourceKey, name: match.target.workspace_id ?? 'Gateway' },
          openToSide, editorOptions,
        } satisfies ConfigurationSourceOpenRequest);
        return true;
      }
      let owner: WorkspaceRouteOwner;
      if (address.scope === 'workspace') {
        owner = { gatewayId: address.gateway_id, workspaceId: address.scope_id };
      } else if (address.scope === 'gateway' && address.kind === 'skills') {
        // Gateway 来源仍有 Workspace audience；沿发现入口固定的工作区读取，不能猜当前激活工作区。
        if (!resourceOwner || address.scope_id !== address.gateway_id) throw new Error(t('quickAccess.resource.skillOwnerRequired'));
        owner = resourceOwner;
      } else {
        throw new Error(t('quickAccess.resource.unsupportedEditor', address.scope, address.kind));
      }
      if (resourceOwner && (address.gateway_id !== resourceOwner.gatewayId || owner.workspaceId !== resourceOwner.workspaceId)) {
        throw new Error(t('quickAccess.resource.ownerMismatch'));
      }
      const matchingSource = sourceOwner?.gatewayId === owner.gatewayId && sourceOwner.workspaceId === owner.workspaceId;
      owner.gatewayConnectionId = matchingSource ? sourceOwner?.gatewayConnectionId : undefined;
      let input: ThreadOwner | IResourceEditorInput;
      if (address.session_id || address.file_root_uri) {
        const trace = editorOptions?.backyardTrace?.reference, requestLog = editorOptions?.backyardRequestLog?.reference;
        if (trace && (trace.session_id !== address.session_id || address.thread_id && trace.thread_id !== address.thread_id)
          || requestLog && requestLog.session_id !== address.session_id) {
          throw new Error(t('quickAccess.resource.logLocationMismatch'));
        }
        const target = await gateway.resolveWorkspaceTarget(owner);
        assertAccess();
        if (!owner.gatewayConnectionId && !target.starting && target.status !== 'ready') throw new Error(t('quickAccess.resource.workspaceUnavailable', target.status));
        input = address.session_id
          ? { ...owner, workspaceKey: gatewayWorkspaceKey(target), sessionId: address.session_id,
            threadId: address.thread_id ?? trace?.thread_id ?? (await gateway.mainThread(target, address.session_id)).thread_id,
            title: label ?? address.thread_id ?? address.session_id }
          : { resource: withWorkspaceFileConnection(workspaceFileUri(owner, address.uri, address.file_root_uri!), owner.gatewayConnectionId) };
      } else {
        // 单文件来源（包括 Session 产物）交原导航 owner 核验读取能力，不在客户端重复 URI 模板。
        const sourceUri = address.gateway_id === gatewayId ? address.uri : address.reference_uri;
        input = { resource: withWorkspaceFileConnection(sourceDocumentUri(owner, sourceUri), owner.gatewayConnectionId), description: `${owner.workspaceId} · ${address.kind}` };
        // 沿原 resolver 先取得引用：一次重解路由及读取即可完成核验，失败时不创建空分屏。
        references.push(await this.models.createModelReference(input.resource));
      }
      assertAccess();
      if (address.item_id && 'threadId' in input) {
        const result = await inspectItem(input, { item_id: address.item_id, operation: 'location' });
        assertAccess();
        if (!result.location) throw new Error(t('quickAccess.resource.itemLocationMissing'));
        Object.assign(editorOptions, { backyardMessage: result.location });
      }
      if (!('threadId' in input)) {
        input = await workspaceFileEditorInput({ ...input, options: editorOptions }, this.resolver);
      }
      assertAccess();
      if (!this.groups.getGroup(groupId)) throw new Error(t('quickAccess.resource.invokingGroupClosed'));
      const group = openToSide ? SIDE_GROUP : ACTIVE_GROUP;
      if ('threadId' in input) await this.editors.openEditor(new ThreadInput(input), threadOpenOptions(input.gatewayConnectionId, editorOptions), group);
      else await this.editors.openEditor(input, group);
      return true;
    } finally { for (const reference of references) reference.dispose(); releaseToken(); releaseGateway(); }
  }
}

registerWorkbenchContribution2('backyard.resourceOpener', ResourceOpener, WorkbenchPhase.BlockRestore);
