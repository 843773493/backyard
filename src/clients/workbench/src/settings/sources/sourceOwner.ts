import { t } from '../../../../shared/core/i18n/index.js';
import type { GatewayConfigSourceDocumentDTO, GatewayConfigSourceEditRequest, GatewayConfigSourcePreflightDTO, GatewayConfigSourcesDTO } from '@backyard/protocol/json/gateway/v2/public';
import type { ConfigDefinitionSyncRequest, ConfigSourceDocumentDTO, ConfigSourceEditRequest } from '@backyard/protocol/json/workspace/v2/public';
import type { GatewayRequestTarget, GatewayWorkspaceRequestTarget } from '../../../../web/src/api/workspaceIdentity.js';
import type { RequestJsonInit } from '../../../../web/src/api/http.js';
import type { ConfigFieldPageDTO } from '@backyard/protocol/json/common/v1/config';
import { searchConfigFields, getConfigSourceDocument, inspectSourcePlanModels, watchConfigChanges, listConfigSources, preflightConfigSource,
  listDefinitionSources, prepareConfigDefinitionCopy, previewConfigDefinitionSync, readConfigDefinitionSync, saveConfigSource } from '../../../../web/src/api/configSources.js';
import { watchPluginConfigurationSchemas } from '../../../../web/src/api/pluginConfigurationSchemas.js';
import { gateway } from '../../workspace/agentApi.js';
import type { PluginConfigurationFieldsRequest, PluginConfigurationSchemasDTO } from '@backyard/protocol/json/gateway/v2/service_plugin';
import type { SettingsScope } from '../categories.js';

export type SourceDocument = GatewayConfigSourceDocumentDTO | ConfigSourceDocumentDTO;
export type SourceIntent = GatewayConfigSourceEditRequest | ConfigSourceEditRequest;
export type SourceBaseline = Pick<SourceIntent, 'base_file_digest' | 'base_layer_revision' | 'base_layer_digest' | 'expected_active_revision' | 'expected_active_digest'>;

/** 范围取自实际来源归属，不要求显式父链包含固定的 user 层。 */
export function settingsSourceScope(target: Pick<GatewayRequestTarget, 'workspace_id'>, source: { layer: string; uri?: string | null }): SettingsScope {
  if (!target.workspace_id) return 'gateway';
  return source.layer === 'workspace' || source.layer === 'runtime_override'
    || source.layer === 'source' && source.uri?.startsWith('backyard://workspace/') ? 'workspace' : 'backend';
}

/** 展示配置层的用途，读写仍使用目录返回的 source_key。 */
export function workspaceSourceInfo(layer: string) {
  switch (layer) {
    case 'inline': return { label: t('workbench.settings.builtInSource'), description: 'workspace_inline.jsonc', detail: t('configuration.sync.inlineHint') };
    case 'user': return { label: t('workbench.settings.sharedDefaults'), description: 'workspace.jsonc', detail: t('configuration.sync.defaultsHint') };
    case 'user_local': return { label: t('workbench.settings.sharedOverrides'), description: 'workspace_local.jsonc', detail: t('configuration.sync.overridesHint') };
    case 'workspace': return { label: t('workbench.settings.workspaceOnly'), description: '.bkyd/workspace.jsonc', detail: t('configuration.sync.workspaceHint') };
    default: return undefined;
  }
}

/** 技术编辑器保留可搜索的来源标识和优先级，层名称与同步选择器一致。 */
export function sourceEditorChoice(target: GatewayRequestTarget, source: {
  layer: string; source_key?: string | null; presence: string; precedence: number; uri?: string | null;
}) {
  const info = target.workspace_id ? workspaceSourceInfo(source.layer) : undefined;
  return {
    sourceKey: source.source_key!,
    label: info?.label ?? source.source_key!,
    description: info?.description ?? t('settings.editor.layerPresencePriority', source.layer, source.presence, source.precedence),
    detail: source.layer === 'user' ? t('configuration.sync.defaultsHint')
      : info ? t('settings.editor.layerPresencePriority', source.source_key!, source.presence, source.precedence) : source.uri ?? undefined,
    tooltip: source.uri ?? undefined,
  };
}

/** 业务投影保持平铺；原文档路径由明确的 Gateway／Workspace 目标决定。 */
export function sourceDocumentPath(target: Pick<GatewayRequestTarget, 'gateway_id' | 'workspace_id'>, path: readonly (string | number)[]): (string | number)[] {
  return path[0] === 'network' ? ['settings', 'network', ...path.slice(1)]
    : ['settings', target.workspace_id ? 'workspace' : 'gateway', ...path];
}

export function sourceBaseline(document: SourceDocument): SourceBaseline {
  return { base_file_digest: document.file_digest, base_layer_revision: document.layer_revision, base_layer_digest: document.layer_digest,
    expected_active_revision: document.active_revision, expected_active_digest: document.active_digest };
}

/** 表单与 JSONC 共用原配置 owner；这里只选择传输，不合并配置或判定生效。 */
export class ConfigurationSourceOwner {
  readonly target: GatewayRequestTarget;
  constructor(target: GatewayRequestTarget) {
    this.target = { gateway_id: target.gateway_id, gateway_connection_id: target.gateway_connection_id,
      workspace_id: target.workspace_id };
  }
  watch(signal: AbortSignal, changed: () => void): Promise<void> { return watchConfigChanges(this.target, signal, changed); }
  private get workspace(): GatewayWorkspaceRequestTarget {
    return { gateway_id: this.target.gateway_id, workspace_id: this.target.workspace_id!, gateway_connection_id: this.target.gateway_connection_id };
  }
  private path(sourceKey?: string, operation = '', idempotencyKey?: string): string {
    const query = new URLSearchParams();
    if (this.target.gateway_connection_id) query.set('gateway_connection_id', this.target.gateway_connection_id);
    if (idempotencyKey) query.set('idempotency_key', idempotencyKey);
    return '/api/gateway/config/sources' + (sourceKey === undefined ? '' : '/' + encodeURIComponent(sourceKey)) + operation + (query.size ? '?' + query : '');
  }
  private request<T>(path: string, options: RequestJsonInit = {}): Promise<T> {
    return gateway.request<T>(path, { ...options, target: this.target, cache: 'no-store', headers: {
      'X-Backyard-Target-Gateway-Id': this.target.gateway_id,
      ...(this.target.gateway_connection_id ? { 'X-Backyard-Gateway-Connection-Id': this.target.gateway_connection_id } : {}),
    } });
  }
  list(signal?: AbortSignal) {
    return this.target.workspace_id ? listConfigSources(0, this.workspace, signal)
      : this.request<GatewayConfigSourcesDTO>(this.path(), { signal });
  }
  async searchFields(sourceKey: string, query: string, offset: number, signal: AbortSignal): Promise<ConfigFieldPageDTO> {
    const params = new URLSearchParams({ query, offset: String(offset) });
    const path = this.path(sourceKey, '/fields');
    const page = this.target.workspace_id ? await searchConfigFields(this.workspace, sourceKey, params, signal)
      : await this.request<ConfigFieldPageDTO>(path + (path.includes('?') ? '&' : '?') + params, { signal });
    if (page.gateway_id !== this.target.gateway_id || (page.workspace_id ?? undefined) !== this.target.workspace_id
      || page.source_key !== sourceKey) throw new Error(t('settings.source.receiptOwnerMismatch'));
    return page;
  }
  async searchPluginFields(query: string, offset: number, signal: AbortSignal): Promise<ConfigFieldPageDTO> {
    const body: PluginConfigurationFieldsRequest = { ...this.target, query, offset, limit: 20 };
    const page = await this.request<ConfigFieldPageDTO>('/api/gateway/service-plugins/configuration-schemas/fields', {
      method: 'POST', body: JSON.stringify(body), signal,
    });
    if (page.gateway_id !== this.target.gateway_id || (page.workspace_id ?? undefined) !== this.target.workspace_id
      || page.source_key !== 'installed_plugins' || page.items.some(field => !field.installation_id)) {
      throw new Error(t('settings.source.schemaOwnerMismatch'));
    }
    return page;
  }
  async configurationSchemas(signal?: AbortSignal): Promise<PluginConfigurationSchemasDTO> {
    const { gateway_id, gateway_connection_id, workspace_id } = this.target;
    const schemas = await this.request<PluginConfigurationSchemasDTO>('/api/gateway/service-plugins/configuration-schemas', {
      method: 'POST', body: JSON.stringify({ gateway_id, gateway_connection_id, workspace_id }), signal,
    });
    if (schemas.gateway_id !== this.target.gateway_id || (schemas.workspace_id ?? undefined) !== this.target.workspace_id) {
      throw new Error(t('settings.source.schemaOwnerMismatch'));
    }
    return schemas;
  }
  watchConfigurationSchemas(signal: AbortSignal, onSnapshot: (snapshot: PluginConfigurationSchemasDTO) => void): Promise<void> {
    return watchPluginConfigurationSchemas(this.target, signal, onSnapshot);
  }
  private document(document: GatewayConfigSourceDocumentDTO, sourceKey: string, key?: string): GatewayConfigSourceDocumentDTO {
    if (document.gateway_id !== this.target.gateway_id || document.source_key !== sourceKey
      || key && document.edit && document.edit.idempotency_key !== key) throw new Error(t('settings.source.receiptOwnerMismatch'));
    return document;
  }
  async read(sourceKey: string, key?: string, signal?: AbortSignal, operation?: 'refresh'): Promise<SourceDocument> {
    if (this.target.workspace_id) return getConfigSourceDocument(0, this.workspace, sourceKey, { idempotencyKey: key, signal, operation });
    const document = await this.request<GatewayConfigSourceDocumentDTO>(this.path(sourceKey, '', key), { signal, operation });
    return this.document(document, sourceKey, key);
  }
  intent(sourceKey: string, jsonc: string, baseline: SourceBaseline): SourceIntent {
    return { gateway_id: this.target.gateway_id, ...(this.target.workspace_id ? { workspace_id: this.target.workspace_id } : {}),
      source_key: sourceKey, jsonc, ...baseline, idempotency_key: crypto.randomUUID() };
  }
  async inspectPlanModels(sourceKey: string, planId: string, intent: SourceIntent | undefined, signal?: AbortSignal) {
    if (!this.target.workspace_id || (intent && !('workspace_id' in intent))) throw new Error(t('configuration.entities.workspaceRequired'));
    return inspectSourcePlanModels(this.workspace, sourceKey, planId, intent, signal);
  }
  prepareDefinitionCopy(intent: SourceIntent, providerId: string, modelId: string | undefined, name: string, signal: AbortSignal) {
    if (!this.target.workspace_id || !('workspace_id' in intent)) throw new Error(t('configuration.entities.workspaceRequired'));
    return prepareConfigDefinitionCopy(this.workspace, intent, providerId, modelId, name, signal);
  }
  listDefinitionSources(signal: AbortSignal) {
    if (!this.target.workspace_id) throw new Error(t('configuration.entities.workspaceRequired'));
    return listDefinitionSources(this.workspace, signal);
  }
  readDefinitionSync(sourceKey: string, selection: readonly string[], signal: AbortSignal, sourceRevision?: string) {
    if (!this.target.workspace_id) throw new Error(t('configuration.entities.workspaceRequired'));
    return readConfigDefinitionSync(this.workspace, sourceKey, selection, signal, sourceRevision);
  }
  previewDefinitionSync(intent: SourceIntent, definitions: ConfigDefinitionSyncRequest['definitions'], signal: AbortSignal) {
    if (!this.target.workspace_id || !('workspace_id' in intent)) throw new Error(t('configuration.entities.workspaceRequired'));
    return previewConfigDefinitionSync(this.workspace, intent, definitions, signal);
  }
  async preflight(intent: SourceIntent, signal?: AbortSignal, modelRef?: { provider_id: string; model_id?: string }) {
    if (this.target.workspace_id) return preflightConfigSource(0, this.workspace, intent as ConfigSourceEditRequest, signal, modelRef);
    if (modelRef) throw new Error(t('configuration.entities.workspaceRequired'));
    const result = await this.request<GatewayConfigSourcePreflightDTO>(this.path(intent.source_key, '/preflight'), { method: 'POST', body: JSON.stringify(intent), signal });
    if (!result.document) throw new Error(t('settings.source.preflightDocumentMissing'));
    this.document(result.document, intent.source_key);
    return result;
  }
  async save(intent: SourceIntent, signal?: AbortSignal): Promise<SourceDocument> {
    if (this.target.workspace_id) return saveConfigSource(0, this.workspace, intent as ConfigSourceEditRequest, signal);
    const document = await this.request<GatewayConfigSourceDocumentDTO>(this.path(intent.source_key), { method: 'PUT', body: JSON.stringify(intent), signal });
    this.document(document, intent.source_key, intent.idempotency_key);
    if (!document.edit) throw new Error(t('settings.source.saveRecordMissing'));
    return document;
  }
}

export function sourceStatus(document: SourceDocument): string {
  const status = document.status, edit = document.edit;
  return t('settings.source.status', document.source_key, edit ? t('settings.source.editStatus',
    edit.source_saved ? t('plugins.sourceSaved') : t('settings.source.notSaved'),
    edit.layer_imported ? t('settings.source.layerImported') : t('settings.source.layerNotImported'), edit.idempotency_key, edit.state) : '',
  document.active_revision ?? t('plugins.none'), status?.pending_revision ?? t('plugins.none'),
  status?.restart_required ? t('settings.source.restartRequired') : t('settings.source.noRestart'))
    + [document.layer === 'user' ? t('configuration.sync.defaultsHint') : '', status?.reason, status?.last_error].filter(Boolean).map(line => '\n' + line).join('') + sourceFanoutStatus(document);
}

/** 已保存和层导入是不同领域结果；关联留在诊断中，不把成功保存改成异常提交。 */
export function sourceFailure(document: SourceDocument): Error {
  const reason = document.status?.last_error ?? document.status?.reason;
  return new Error(`${t('plugins.sourceSaved')} · ${t('settings.source.layerNotImported')}${reason ? `：${reason}` : ''}`, {
    cause: new Error(`Gateway=${document.gateway_id}${'workspace_id' in document ? ` workspace=${document.workspace_id}` : ''}\n${sourceStatus(document)}`),
  });
}

export function sourceFanoutStatus(document: SourceDocument): string {
  if (!('workspace_id' in document) || !document.fanout) return '';
  const fanout = document.fanout;
  const scope = t('settings.source.sharedScope');
  return scope
    + t('settings.source.observedWorkspaces', fanout.workspaces.map(item =>
      `${item.workspace_id}: ${item.status === 'unobserved' ? t('settings.source.unobserved') : item.result ?? item.status}${item.error ? ' · ' + item.error : ''}`)
      .join('\n') || t('settings.source.noWorkspaces'))
    + t('settings.source.fanoutResult', fanout.fanout_id, fanout.result === 'unobserved'
      ? t('settings.source.fanoutUnknown') : fanout.result);
}
