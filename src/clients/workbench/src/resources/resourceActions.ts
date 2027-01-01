import { URI } from '../../upstream/src/vs/base/common/uri.js';
import { t } from '../../../shared/core/i18n/index.js';
import actionTitles from '../../../shared/core/i18n/actionTitles.en.json';
import { Action2, MenuId, registerAction2 } from '../../upstream/src/vs/platform/actions/common/actions.js';
import { IClipboardService } from '../../upstream/src/vs/platform/clipboard/common/clipboardService.js';
import { ContextKeyExpr } from '../../upstream/src/vs/platform/contextkey/common/contextkey.js';
import type { ServicesAccessor } from '../../upstream/src/vs/platform/instantiation/common/instantiation.js';
import { EditorResourceAccessor, SideBySideEditor } from '../../upstream/src/vs/workbench/common/editor.js';
import { IEditorService } from '../../upstream/src/vs/workbench/services/editor/common/editorService.js';
import { onGatewayTokenInvalidated } from '../../../web/src/api/http.js';
import type { GatewayResourceAddressDTO, GatewayThreadAddressRequest } from '@backyard/protocol/json/gateway/v2/public';
import { gateway } from '../workspace/agentApi.js';
import { sourceDocumentSource } from './sourceDocuments.js';
import { workspaceContext } from '../workspace/workspaceContext.js';
import { workspaceFileSource } from '../workspace/workspaceFiles.js';
import { ThreadInput } from '../sessions/threadInput.js';
import { configSourceScheme, sourceLocation } from '../settings/sources/sourceEditor.js';
import { ConfigurationSourceOwner } from '../settings/sources/sourceOwner.js';
import { workspaceFileSelectionSuffix, type WorkspaceFileSelection } from '../../../web/src/utils/workspaceFileReferences.js';

export async function resourceReferences(resources: readonly URI[]): Promise<string> {
  const references = new Set<string>();
  for (const resource of resources) references.add(await resourceReference(resource));
  return [...references].join('\n');
}

export const COPY_RESOURCE_URI = 'backyard.resource.copyUri';
export const ATTACH_RESOURCE_URI = 'backyard.resource.attachToChat';
export const PASTE_SELECTED_CONTENT = 'backyard.resource.pasteSelectionToChat';
export const ATTACH_SOURCE_URIS = 'backyard.resource.selectSourcesForChat';
export type ResourceReferenceOwner = { gatewayId: string; workspaceId?: string };

export function supportsResourceReference(resource: URI): boolean {
  return resource.scheme === 'backyard-file' || resource.scheme === 'backyard-source' || resource.scheme === 'backyard-thread' || resource.scheme === configSourceScheme;
}

/** 只反转内部编辑器投影；公开引用由统一寻址 owner 生成，不读取正文或打开资源。 */
export async function resourceReference(resource: URI, resourceOwner?: ResourceReferenceOwner, itemId?: string): Promise<string> {
  const configuration = resource.scheme === configSourceScheme ? sourceLocation(resource) : undefined;
  const thread = resource.scheme === 'backyard-thread' ? ThreadInput.ownerFromResource(resource) : undefined;
  const source = resource.scheme === 'backyard' && resourceOwner ? { ...resourceOwner, uri: resource.toString() }
    : resource.scheme === 'backyard-file' ? workspaceFileSource(resource)
    : resource.scheme === 'backyard-source' ? sourceDocumentSource(resource) : undefined;
  const owner = thread ?? source ?? (configuration && { gatewayId: configuration.target.gateway_id, workspaceId: configuration.target.workspace_id });
  if (!owner) throw new Error(t('workbench.resource.referenceUnavailable'));
  if (itemId && !thread) throw new Error(t('workbench.resource.referenceThreadMismatch'));
  let sourceUri = source && ('path' in source ? source.path : source.uri);
  const gatewayId = workspaceContext.getSnapshot().gatewayId;
  if (!gatewayId) throw new Error(t('workbench.resource.gatewayMissing'));
  let invalidated = false;
  const releaseToken = onGatewayTokenInvalidated(0, () => { invalidated = true; });
  const releaseGateway = workspaceContext.subscribe(() => {
    if (workspaceContext.getSnapshot().gatewayId !== gatewayId) invalidated = true;
  });
  const assertAccess = () => {
    if (invalidated) throw new Error(t('workbench.resource.referenceAccessChanged'));
  };
  try {
    if (configuration) {
      // 已打开的配置只重读原目录元数据；不从来源名造地址，也不读取草稿或配置正文。
      const listed = await new ConfigurationSourceOwner(configuration.target).list();
      assertAccess();
      const entry = listed.sources.find(item => item.source_key === configuration.sourceKey);
      if (!entry?.uri) throw new Error(t('workbench.resource.configurationReferenceUnavailable'));
      sourceUri = entry.uri;
    }
    const address = await gateway.request<GatewayResourceAddressDTO>(thread
      ? '/api/gateway/resource-addresses/thread' : '/api/gateway/resource-addresses/parse', {
      method: 'POST', body: JSON.stringify(thread ? {
        local_gateway_id: gatewayId, resource_gateway_id: thread.gatewayId,
        workspace_id: thread.workspaceId, session_id: thread.sessionId, thread_id: thread.threadId, item_id: itemId,
      } satisfies GatewayThreadAddressRequest : { uri: sourceUri,
        local_gateway_id: gatewayId, resource_gateway_id: owner.gatewayId }),
    });
    assertAccess();
    const sameScope = address.scope === 'workspace' ? address.scope_id === owner.workspaceId
      : resource.scheme === 'backyard-file' && address.scope === 'gateway' && address.kind === 'files' && address.scope_id === owner.gatewayId
        || (configuration || resource.scheme === 'backyard') && address.kind === 'config'
        && (address.scope === 'inline' || address.scope === 'user' || address.scope === 'gateway' && address.scope_id === owner.gatewayId)
        || resource.scheme === 'backyard-source' && address.scope === 'gateway' && address.kind === 'skills' && address.scope_id === owner.gatewayId;
    if (address.gateway_id !== owner.gatewayId || !sameScope) {
      throw new Error(t('workbench.resource.referenceOwnerMismatch'));
    }
    if (thread && (address.kind !== 'session' || address.session_id !== thread.sessionId || address.thread_id !== thread.threadId || itemId && address.item_id !== itemId)) {
      throw new Error(t('workbench.resource.referenceThreadMismatch'));
    }
    if (configuration && address.kind !== 'config') throw new Error(t('workbench.resource.configurationUriMissing'));
    return address.reference_uri;
  } finally { releaseToken(); releaseGateway(); }
}

const referenceContext = ContextKeyExpr.or(...['backyard-file', 'backyard-source', 'backyard-thread', configSourceScheme].map(scheme => ContextKeyExpr.equals('resourceScheme', scheme)));

registerAction2(class CopyResourceUri extends Action2 {
  constructor() {
    super({ id: COPY_RESOURCE_URI, title: { value: t('workbench.resource.copyUri'), original: actionTitles['workbench.resource.copyUri'] },
      f1: true, precondition: referenceContext,
      menu: { id: MenuId.EditorTitleContext, group: '2_copy', when: referenceContext } });
  }
  async run(accessor: ServicesAccessor, supplied?: URI | URI[], owner?: ResourceReferenceOwner, selection?: WorkspaceFileSelection): Promise<void> {
    if (Array.isArray(supplied)) {
      const clipboard = accessor.get(IClipboardService);
      return clipboard.writeText(await resourceReferences(supplied));
    }
    if (supplied !== undefined && !URI.isUri(supplied)) throw new Error(t('workbench.resource.copyUriRequired'));
    const resource = supplied ?? EditorResourceAccessor.getCanonicalUri(accessor.get(IEditorService).activeEditor, { supportSideBySide: SideBySideEditor.PRIMARY });
    if (!resource) throw new Error(t('workbench.resource.referenceTargetMissing'));
    const clipboard = accessor.get(IClipboardService);
    const reference = await resourceReference(resource, owner);
    await clipboard.writeText(selection ? reference + workspaceFileSelectionSuffix(selection) : reference);
  }
});
