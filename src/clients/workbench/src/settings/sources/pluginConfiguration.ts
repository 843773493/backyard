import { t } from '../../../../shared/core/i18n/index.js';
import { applyEdits, setProperty } from '../../../upstream/src/vs/base/common/jsonEdit.js';
import { parse, parseTree, type ParseError } from '../../../upstream/src/vs/base/common/json.js';
import { CancellationToken } from '../../../upstream/src/vs/base/common/cancellation.js';
import { IQuickInputService } from '../../../upstream/src/vs/platform/quickinput/common/quickInput.js';
import { INotificationService } from '../../../upstream/src/vs/platform/notification/common/notification.js';
import { IDialogService } from '../../../upstream/src/vs/platform/dialogs/common/dialogs.js';
import type { ServicesAccessor } from '../../../upstream/src/vs/platform/instantiation/common/instantiation.js';
import type { PluginBinding, PluginTarget, PluginPrivateInputReference, PluginPrivateInputWriteRequest } from '@backyard/protocol/json/gateway/v2/service_plugin';
import type { ChannelProviderIdentity } from '@backyard/protocol/json/gateway/v2/channels';
import { getChannelSnapshot } from '../../../../web/src/api/gateway/channels.js';
import { gatewayWorkspaceRequestHeaders } from '../../../../web/src/api/http.js';
import type { GatewayRequestTarget, GatewayWorkspaceRequestTarget } from '../../../../web/src/api/workspaceIdentity.js';
import { gateway } from '../../workspace/agentApi.js';
import { createManagementTargetLifecycle, managementGateway, managementTargetDisplayName } from '../../workspace/managementTarget.js';
import { workspaceContext } from '../../workspace/workspaceContext.js';
import { ConfigurationSourceOwner, settingsSourceScope, sourceBaseline, sourceDocumentPath, sourceStatus, type SourceDocument } from './sourceOwner.js';
import { errorMessage } from '../../../../web/src/utils/errorMessage.js';

export type Scope = 'gateway' | 'workspace' | 'defaults';
export interface PluginConfigurationTarget extends PluginTarget {
  installation_id?: string;
  workspace_id?: string;
  package_id: string;
  package_version: string;
  plugin_id: string;
}
type ConfigDocument = SourceDocument;
type ConfigurationBinding = Omit<PluginBinding, 'workspace_id'>;
type BindingEdit = ConfigurationBinding & { fromVersion?: string; followBundled?: boolean };
type Source = Awaited<ReturnType<ConfigurationSourceOwner['list']>>['sources'][number];
type PrivateParameter = { pointer: string; schema: Record<string, unknown> };

const targetHeader = (gatewayId: string) => ({ 'X-Backyard-Target-Gateway-Id': gatewayId });
const sameBinding = (a: Pick<PluginBinding, 'package_id' | 'plugin_id'>, b: Pick<PluginBinding, 'package_id' | 'plugin_id'>) =>
  a.package_id === b.package_id && a.plugin_id === b.plugin_id;

export function updateJsonc(text: string, path: (string | number)[], value: unknown): string {
  const errors: ParseError[] = [];
  const root = parseTree(text, errors);
  if (errors.length || root?.type !== 'object') throw new Error(t('plugins.invalidJsonc'));
  const edits = setProperty(text, path, value, { insertSpaces: true, tabSize: 2, eol: text.includes('\r\n') ? '\r\n' : '\n' });
  return applyEdits(text, edits);
}

function sourceBindings(document: ConfigDocument, path: string[]): PluginBinding[] {
  return bindingsAt(parse(document.jsonc), sourceDocumentPath(document, path));
}

function bindingJsonc(document: ConfigDocument, path: string[], edit: BindingEdit, enabled: boolean | null | 'preserve'): string {
  const { fromVersion, followBundled, ...binding } = edit;
  const updated = sourceBindings(document, path).slice();
  const index = updated.findIndex(item => sameBinding(item, binding));
  const entries = bindingsAt(document.source_effective, path);
  // 批量启停逐次读取最新文档，期间来源发生变化时不能在旧层创建覆盖列表。
  const gatewayBindings = !('workspace_id' in document) && path[1] === 'runtime';
  if ((enabled === 'preserve' || gatewayBindings) && entries.length && bindingSource(document, path) !== document.source_key) {
    throw new Error(t('plugins.bindingSourceMissing'));
  }
  const current = entries.find(item => sameBinding(item, binding));
  if (enabled === 'preserve') {
    if (index < 0 || !current) throw new Error(t('plugins.bindingSourceMissing'));
    const expectedVersion = fromVersion ?? (binding.pinned !== undefined ? binding.package_version : undefined);
    if (expectedVersion !== undefined && current.package_version !== expectedVersion) {
      throw new Error(t('plugins.bindingVersionChanged', binding.package_id, binding.plugin_id, current.package_version, expectedVersion));
    }
    if (fromVersion !== undefined && current.pinned) throw new Error(t('plugins.versionPinned'));
    const location = [...sourceDocumentPath(document, path), index];
    if (binding.pinned !== undefined) {
      const text = binding.pinned && updated[index].package_version === '@bundled'
        ? updateJsonc(document.jsonc, [...location, 'package_version'], current.package_version)
        : document.jsonc;
      return updateJsonc(text, [...location, 'pinned'], binding.pinned || undefined);
    }
    return updateJsonc(document.jsonc, [...location, 'package_version'], followBundled ? '@bundled' : binding.package_version);
  } else if (current && current.package_version !== binding.package_version) {
    throw new Error(t('plugins.bindingVersionChanged', binding.package_id, binding.plugin_id, current.package_version, binding.package_version));
  }
  if (enabled === null) { if (index >= 0) updated.splice(index, 1); }
  else {
    const pinned = binding.pinned ?? current?.pinned;
    const package_version = followBundled || (index >= 0 && updated[index].package_version === '@bundled') ? '@bundled' : binding.package_version;
    const next = { ...binding, package_version, enabled, ...(pinned === undefined ? {} : { pinned }) };
    if (index < 0) updated.push(next);
    else updated[index] = next;
  }
  return updateJsonc(document.jsonc, sourceDocumentPath(document, path), updated);
}

function bindingsAt(value: unknown, path: readonly (string | number)[]): PluginBinding[] {
  let current: unknown = value;
  for (const key of path) current = current && typeof current === 'object' ? (current as Record<string, unknown>)[key] : undefined;
  if (current === undefined) return [];
  if (!Array.isArray(current) || current.some(item => !item || typeof item !== 'object')) throw new Error(t('plugins.invalidBindings'));
  return current as PluginBinding[];
}

function privateParameterLocation(document: ConfigDocument, binding: ConfigurationBinding, pointer: string): { path: (string | number)[]; current: unknown } {
  if (!/^(?:\/(?:[^~\/]|~[01])*)+$/.test(pointer)) throw new Error(t('plugins.invalidPointer'));
  const base = ['plugins', 'configuration', 'values', binding.package_id, binding.plugin_id];
  const path = sourceDocumentPath(document, base);
  let current: unknown = parse(document.jsonc), effective: unknown = document.source_effective;
  for (const part of path) current = current && typeof current === 'object' ? (current as Record<string, unknown>)[part] : undefined;
  for (const part of base) effective = effective && typeof effective === 'object' ? (effective as Record<string, unknown>)[part] : undefined;
  for (const part of pointer.split('/').slice(1).map(item => item.replace(/~1/g, '/').replace(/~0/g, '~'))) {
    if (Array.isArray(current) || Array.isArray(effective)) {
      if (!Array.isArray(current)) throw new Error(t('plugins.arrayFromLowerSource'));
      if (!/^(0|[1-9][0-9]*)$/.test(part) || Number(part) >= current.length) throw new Error(t('plugins.invalidSecretIndex'));
      const index = Number(part);
      path.push(index); current = current[index]; effective = Array.isArray(effective) ? effective[index] : undefined;
    } else {
      path.push(part);
      current = current && typeof current === 'object' ? (current as Record<string, unknown>)[part] : undefined;
      effective = effective && typeof effective === 'object' ? (effective as Record<string, unknown>)[part] : undefined;
    }
  }
  return { path, current };
}

function privateParameterStatus(document: ConfigDocument, binding: ConfigurationBinding, pointer: string): string {
  const parts = ['plugins', 'configuration', 'values', binding.package_id, binding.plugin_id,
    ...pointer.split('/').slice(1).map(part => part.replace(/~1/g, '/').replace(/~0/g, '~'))];
  const at = (root: unknown, path: readonly (string | number)[] = parts): unknown => path.reduce<unknown>((value, part) =>
    value !== null && typeof value === 'object' ? (value as Record<string, unknown>)[part] : undefined, root);
  const state = (value: unknown): string => {
    if (value === undefined) return t('plugins.notConfigured');
    if (value && typeof value === 'object' && 'kind' in value && value.kind === 'plugin_secret') return t('plugins.secretReferenceConfigured');
    if (typeof value === 'string' && /^(?:\$\{[A-Za-z_][A-Za-z0-9_]*\}|env:[A-Za-z_][A-Za-z0-9_]*)$/.test(value)) return t('plugins.environmentConfigured');
    return t('plugins.configured');
  };
  const path = '/' + parts.map(part => part.replace(/~/g, '~0').replace(/\//g, '~1')).join('/');
  // 归属由原 owner 的 origins 提供；引用对象逐叶标注，数组则整体归属，不能在客户端重新合并来源。
  const sources = [...new Set(document.origins.filter(origin => origin.path === path
    || origin.path.startsWith(path + '/') || path.startsWith(origin.path + '/')).map(origin => origin.source_key))];
  return t('plugins.privateSourceStatus', document.source_key, state(at(parse(document.jsonc), sourceDocumentPath(document, parts))), state(at(document.source_effective)))
    + t('plugins.activeValueStatus', sources.length ? t('plugins.sourcesSuffix', sources.join(t('plugins.listSeparator'))) : '',
      'workspace_id' in document && document.workspace_id ? state(at(document.effective)) : t('plugins.gatewayActiveHidden'))
    + t('plugins.privateRevisionsStatus', document.active_revision ?? t('plugins.none'), document.status?.pending_revision ?? t('plugins.none'));
}

async function chooseSource(quickInput: IQuickInputService | undefined, sources: Source[], scope: Scope, target: GatewayRequestTarget, title: string,
  token?: CancellationToken): Promise<Source | undefined> {
  // 范围开关只能修改该范围；跨工作区的用户配置仍从正式设置来源编辑器管理。
  // 目录只公布来源层；是否可写仍读取所选文档的权威 writable，不猜测缺失字段。
  const candidates = sources.filter(source => source.source_key && source.layer !== 'inline' && source.layer !== 'runtime_override'
    && settingsSourceScope(target, source) === (scope === 'workspace' ? 'workspace' : 'gateway'));
  if (!candidates.length) throw new Error(t('plugins.noWritableScopeSource'));
  if (candidates.length === 1) return candidates[0];
  if (!quickInput) return;
  const selected = await quickInput.pick(candidates.map(source => ({
    label: source.layer === 'user_local' ? t('plugins.source.localOverride') : source.layer === 'user'
      ? t('plugins.source.gateway') : source.layer === 'workspace' ? t('workbench.settings.workspaceSettings') : t('plugins.source.custom'),
    description: source.presence === 'absent' ? t('plugins.source.createOnSave') : undefined,
    detail: source.uri ?? source.source_key!, source,
  })), { title, placeHolder: t('plugins.chooseConfigurationSource'), canPickMany: false }, token);
  return selected?.source;
}

function bindingSource(document: ConfigDocument, path: string[]): string | undefined {
  return document.origins.find(origin => origin.path === '/' + path.join('/'))?.source_key;
}

async function readBindingDocument(owner: ConfigurationSourceOwner, sources: Source[], signal?: AbortSignal): Promise<ConfigDocument> {
  const source = sources.filter(source => source.source_key).sort((a, b) => b.precedence - a.precedence)[0];
  if (!source?.source_key) throw new Error(t('plugins.noConfigurationSource'));
  return owner.read(source.source_key, undefined, signal);
}

async function pluginEditDocument(owner: ConfigurationSourceOwner, sources: Source[], scope: Scope,
  path: string[], selection: 'manual' | 'origin' | 'gateway', quickInput: IQuickInputService | undefined,
  token: CancellationToken, signal: AbortSignal): Promise<ConfigDocument | undefined> {
  if (selection === 'manual') {
    const title = scope === 'workspace' ? t('plugins.chooseWorkspaceSource') : t('plugins.chooseGatewaySource');
    const source = await chooseSource(quickInput, sources, scope, owner.target, title, token);
    return source?.source_key ? owner.read(source.source_key, undefined, signal) : undefined;
  }
  const document = await readBindingDocument(owner, sources, signal);
  // entries 按整个数组覆盖。新增插件也要沿用已有列表的来源，避免遮蔽其它插件。
  const key = selection === 'gateway' && !bindingsAt(document.source_effective, path).length
    ? sources.find(source => source.layer === 'user_local')?.source_key ?? document.source_key
    : bindingSource(document, path);
  const source = sources.find(source => source.source_key === key && source.layer !== 'inline'
    && source.layer !== 'runtime_override' && settingsSourceScope(owner.target, source) === (scope === 'workspace' ? 'workspace' : 'gateway'));
  if (!source?.source_key) throw new Error(t('plugins.bindingSourceMissing'));
  return key === document.source_key ? document : owner.read(source.source_key, undefined, signal);
}

type SourceSaveResult = { document: SourceDocument } | { error: Error };

export async function saveSourceEdit(owner: ConfigurationSourceOwner,
  intent: ReturnType<ConfigurationSourceOwner['intent']>): Promise<SourceSaveResult> {
  try {
    return { document: await owner.save(intent) };
  } catch (saveError) {
    try {
      const document = await owner.read(intent.source_key, intent.idempotency_key);
      if (document.edit) return { document };
      return { error: new Error(t('plugins.saveUnknownMissingEdit', intent.idempotency_key, errorMessage(saveError)), { cause: saveError }) };
    } catch (readError) {
      return { error: new AggregateError([saveError, readError], t('plugins.saveUnknownQueryFailed', intent.idempotency_key,
        errorMessage(readError), errorMessage(saveError))) };
    }
  }
}

export async function readPluginBindings(scope: Scope, target: GatewayRequestTarget, signal?: AbortSignal): Promise<PluginBinding[]> {
  return (await readPluginBindingState(scope, target, signal)).desired;
}

export async function readPluginBindingState(scope: Scope, target: GatewayRequestTarget, signal?: AbortSignal) {
  const owner = new ConfigurationSourceOwner(target);
  // 任一正式来源文档都返回完整合并值；使用目录中的实际身份，不要求内置来源参与父链。
  const listed = await owner.list(signal);
  const document = await readBindingDocument(owner, listed.sources, signal);
  const path = ['plugins', scope === 'defaults' ? 'workspace_defaults' : 'runtime', 'entries'];
  const read = (source: unknown) => bindingsAt(source, path)
    .map(binding => target.workspace_id ? { ...binding, workspace_id: target.workspace_id } : binding);
  return { active: read(document.effective), desired: read(document.source_effective),
    restartRequired: Boolean(document.status?.restart_required) };
}

export async function setPluginBindings(scope: Scope, target: PluginTarget, workspace: GatewayWorkspaceRequestTarget | undefined,
  quickInput: IQuickInputService | undefined, bindings: BindingEdit[], enabled: boolean | 'preserve', check: () => void,
  token: CancellationToken, signal: AbortSignal): Promise<{ binding: ConfigurationBinding; configuration: string | Error }[] | undefined> {
  if (scope === 'workspace' && !workspace) throw new Error(t('plugins.noWorkspaceSelected'));
  check();
  const owner = new ConfigurationSourceOwner(scope === 'workspace' ? workspace! : target);
  const path = scope === 'defaults' ? ['plugins', 'workspace_defaults', 'entries'] : ['plugins', 'runtime', 'entries'];
  let selected: ConfigDocument | undefined;
  try {
    const listed = await owner.list(signal);
    check();
    selected = await pluginEditDocument(owner, listed.sources, scope, path,
      enabled === 'preserve' ? 'origin' : scope === 'gateway' ? 'gateway' : 'manual', quickInput, token, signal);
    check();
  } catch (error) {
    return bindings.map(binding => ({ binding, configuration: new Error(t('plugins.notSubmitted', errorMessage(error)), { cause: error }) }));
  }
  if (!selected?.source_key) return;
  const results: { binding: ConfigurationBinding; configuration: string | Error }[] = [];
  // 切版须一次提交完整候选，否则同范围内待替换的旧绑定会挡住预检。
  const batches = enabled === 'preserve' ? [bindings] : bindings.map(binding => [binding]);
  for (let index = 0; index < batches.length; index++) {
    const batch = batches[index];
    try { check(); }
    catch (error) {
      const failure = new Error(t('plugins.notSubmitted', errorMessage(error)), { cause: error });
      results.push(...batches.slice(index).flat().map(binding => ({ binding, configuration: failure })));
      break;
    }
    let intent: ReturnType<ConfigurationSourceOwner['intent']>;
    try {
      const document = index === 0 ? selected : await owner.read(selected.source_key, undefined, signal);
      check();
      if (!document.writable) throw new Error(t('plugins.sourceReadOnly', selected.source_key));
      const jsonc = batch.reduce((text, binding) => bindingJsonc({ ...document, jsonc: text }, path, binding, enabled), document.jsonc);
      if (jsonc === document.jsonc) {
        results.push(...batch.map(binding => ({ binding, configuration: t('plugins.noChange', sourceStatus(document)) })));
        continue;
      }
      intent = owner.intent(selected.source_key, jsonc, sourceBaseline(document));
      await owner.preflight(intent, signal);
      check();
    } catch (error) {
      const configuration = new Error(t('plugins.notSubmitted', errorMessage(error)), { cause: error });
      results.push(...batch.map(binding => ({ binding, configuration })));
      continue;
    }
    const saved = await saveSourceEdit(owner, intent);
    const configuration = 'error' in saved ? saved.error
      : saved.document.edit?.state === 'rejected' || saved.document.edit?.state === 'recovery_required'
        ? new Error(sourceStatus(saved.document)) : sourceStatus(saved.document);
    results.push(...batch.map(binding => ({ binding, configuration })));
  }
  return results;
}

// 注册仅可启用用户选中的版本。取消时以启用回执为基线，不能覆盖另一窗口的新配置。
export async function enableChannelPlugin(target: PluginTarget, identity: ChannelProviderIdentity, bundled: boolean, signal: AbortSignal) {
  const owner = new ConfigurationSourceOwner(target);
  const path = ['plugins', 'runtime', 'entries'];
  const { sources } = await owner.list(signal);
  const before = await pluginEditDocument(owner, sources, 'gateway', path, 'gateway', undefined, CancellationToken.None, signal);
  if (!before?.source_key || !before.writable) throw new Error(t('plugins.noWritableScopeSource'));
  const { package_id, plugin_id, package_version } = identity;
  const current = bindingsAt(before.source_effective, path).find(binding => sameBinding(binding, identity));
  if (current?.enabled) return;
  const jsonc = bindingJsonc(before, path, { package_id, plugin_id, package_version, enabled: true, followBundled: !current && bundled }, true);
  const save = async (document: ConfigDocument, text: string, cancel?: AbortSignal) => {
    const intent = owner.intent(before.source_key!, text, sourceBaseline(document));
    await owner.preflight(intent, cancel);
    cancel?.throwIfAborted();
    const saved = await saveSourceEdit(owner, intent);
    if ('error' in saved) throw saved.error;
    if (!saved.document.edit?.source_saved || saved.document.edit.state === 'rejected' || saved.document.edit.state === 'recovery_required') {
      throw new Error(sourceStatus(saved.document));
    }
    return saved.document;
  };
  const enabled = await save(before, jsonc, signal);
  return async () => {
    const latest = await getChannelSnapshot(target);
    const owns = (provider?: ChannelProviderIdentity) => provider?.package_id === package_id && provider.plugin_id === plugin_id;
    if (latest.accounts.some(account => owns(account.provider))
      || latest.flows.some(flow => owns(flow.provider) && ['waiting', 'save_ready'].includes(flow.status))) return;
    await save(enabled, before.jsonc);
  };
}

export async function manageConfig(scope: Scope, gatewayTarget: PluginTarget, workspaceTarget: GatewayWorkspaceRequestTarget | undefined,
  quickInput: IQuickInputService, notification: INotificationService, binding: BindingEdit, enabled: boolean | null | 'preserve',
  editParameters: boolean, privateParameter: PrivateParameter | undefined, check: () => void, token: CancellationToken, signal: AbortSignal): Promise<void> {
  check();
  const path = scope === 'defaults' ? ['plugins', 'workspace_defaults', 'entries'] : ['plugins', 'runtime', 'entries'];
  if (scope === 'workspace' && !workspaceTarget) throw new Error(t('plugins.noWorkspaceSelected'));
  const owner = new ConfigurationSourceOwner(scope === 'workspace' ? workspaceTarget! : gatewayTarget);
  const listed = await owner.list(signal);
  check();
  const selection = editParameters || privateParameter ? 'manual'
    : scope === 'gateway' ? 'gateway'
    : (binding.pinned !== undefined || binding.followBundled) && enabled === 'preserve' ? 'origin' : 'manual';
  const document = await pluginEditDocument(owner, listed.sources, scope, path, selection, quickInput, token, signal);
  check();
  if (!document) return;
  if (privateParameter || editParameters) {
    const bound = bindingsAt(document.source_effective, ['plugins', 'runtime', 'entries']).find(item => sameBinding(item, binding));
    if (bound && bound.package_version !== binding.package_version) {
      throw new Error(t('plugins.parameterVersionMismatch', bound.package_version, binding.package_version));
    }
  }
  if (!document.writable) throw new Error(t('plugins.readOnlyNoChanges', document.source_key));
  let jsonc: string;
  let privateInputConfirmed = false;
  if (privateParameter) {
    if (!privateParameter.pointer) {
      const pointer = await quickInput.input({ title: t('plugins.chooseSecretLocation'),
        prompt: t('plugins.secretPointerPrompt'),
        validateInput: async value => {
          try { privateParameterLocation(document, binding, value); return null; }
          catch (error) { return error instanceof Error ? error.message : String(error); }
        } }, token);
      check();
      if (pointer === undefined) return;
      privateParameter = { pointer, schema: {} };
    }
    const { path: parameterPath, current } = privateParameterLocation(document, binding, privateParameter.pointer);
    const configured = current !== undefined;
    const action = await quickInput.pick([{ label: configured ? t('plugins.replaceSecret') : t('plugins.setSecret'), clear: false,
      detail: privateParameterStatus(document, binding, privateParameter.pointer) },
      ...(current !== undefined
        ? [{ label: t('plugins.clearSecretOverride'), detail: t('plugins.clearSecretDetail'), clear: true }] : [])],
    { title: `${binding.package_id}/${binding.plugin_id}${privateParameter.pointer}`,
      placeHolder: t('plugins.secretNoReadback') }, token);
    check();
    if (!action) return;
    if (action.clear && typeof parameterPath.at(-1) === 'number') throw new Error(t('plugins.secretArrayRemoval'));
    let storedValue: unknown;
    if (!action.clear) {
      const stringInput = privateParameter.schema.type === 'string';
      const text = await quickInput.input({ title: stringInput ? t('plugins.enterSecret') : t('plugins.enterSecretJson'), prompt: `${gatewayTarget.gateway_id}${workspaceTarget ? ` · ${workspaceTarget.workspace_id}` : ''} · ${document.source_key}`,
        password: true, validateInput: async value => {
          if (stringInput) return null;
          try { JSON.parse(value); return null; } catch { return t('plugins.secretJsonRequired'); }
        } }, token);
      check();
      if (text === undefined) return;
      storedValue = stringInput ? text : JSON.parse(text);
      const accepted = await quickInput.pick([{ label: t('plugins.cancel') }, { label: t('plugins.confirmSecret'), save: true,
        description: `${gatewayTarget.gateway_id}${workspaceTarget ? ` · ${workspaceTarget.workspace_id}` : ''} · ${document.source_key} · ${binding.package_id}@${binding.package_version}/${binding.plugin_id}${privateParameter.pointer}` }],
      { title: t('plugins.confirmSecretTarget') }, token);
      check();
      if (!accepted?.save) return;
      const writeTarget: PluginPrivateInputWriteRequest = { gateway_id: gatewayTarget.gateway_id, ...(gatewayTarget.gateway_connection_id
        ? { gateway_connection_id: gatewayTarget.gateway_connection_id } : {}),
        ...(workspaceTarget ? { workspace_id: workspaceTarget.workspace_id } : {}), package_id: binding.package_id,
        plugin_id: binding.plugin_id, package_version: binding.package_version, source_key: document.source_key,
        parameter_pointer: privateParameter.pointer, value: storedValue };
      const privatePath = workspaceTarget
        ? `/api/v1/workspaces/${encodeURIComponent(workspaceTarget.workspace_id)}/config/plugin-private-inputs`
        : '/api/gateway/service-plugins/private-inputs';
      const reference = await gateway.request<PluginPrivateInputReference>(privatePath, {
        method: 'POST', target: writeTarget, headers: workspaceTarget ? gatewayWorkspaceRequestHeaders(workspaceTarget)
          : targetHeader(gatewayTarget.gateway_id),
        body: JSON.stringify(writeTarget),
      });
      if (reference.kind !== 'plugin_secret' || reference.gateway_id !== gatewayTarget.gateway_id
        || (reference.workspace_id ?? null) !== (workspaceTarget?.workspace_id ?? null) || reference.package_id !== binding.package_id
        || reference.plugin_id !== binding.plugin_id || reference.parameter_pointer !== privateParameter.pointer
        || reference.source_key !== writeTarget.source_key || reference.package_version !== writeTarget.package_version
        || !/^[a-f0-9]{32}$/.test(reference.version)) throw new Error(t('plugins.privateReceiptMismatch'));
      // 写入已受理；只向冻结的原来源提交其回执，避免留下未绑定的凭据。
      privateInputConfirmed = true;
      storedValue = reference;
    }
    jsonc = updateJsonc(document.jsonc, parameterPath, action.clear ? undefined : storedValue);
  } else if (editParameters) {
    if (scope === 'defaults') throw new Error(t('plugins.defaultsBindingOnly'));
    const parameterPath = sourceDocumentPath(document, ['plugins', 'configuration', 'values', binding.package_id, binding.plugin_id]);
    let current: unknown = parse(document.jsonc);
    for (const key of parameterPath) current = current && typeof current === 'object' ? (current as Record<string, unknown>)[key] : undefined;
    const operation = await quickInput.pick([{ label: t('plugins.editSourceParameters'), remove: false }, { label: t('plugins.deleteParameterOverride'), remove: true }],
      { title: `${binding.package_id}/${binding.plugin_id} · ${binding.package_version}`, placeHolder: t('plugins.deleteParameterDetail') }, token);
    check();
    if (!operation) return;
    let values: unknown;
    if (!operation.remove) {
      const text = await quickInput.input({ title: t('plugins.editJsonObject'), prompt: `${gatewayTarget.gateway_id}${workspaceTarget ? ` · ${workspaceTarget.workspace_id}` : ''} · ${document.source_key}`,
        value: JSON.stringify(current ?? {}), validateInput: async value => {
          try { const parsed = JSON.parse(value); return parsed && typeof parsed === 'object' && !Array.isArray(parsed) ? null : t('plugins.jsonObjectRequired'); }
          catch { return t('plugins.validJsonRequired'); }
        } }, token);
      check();
      if (text === undefined) return;
      values = JSON.parse(text);
    }
    jsonc = updateJsonc(document.jsonc, parameterPath, values);
  } else {
    jsonc = bindingJsonc(document, path, binding, enabled);
  }
  if (jsonc === document.jsonc) return;
  if (!privateInputConfirmed) check();
  const intent = owner.intent(document.source_key, jsonc, sourceBaseline(document));
  const change = privateParameter ? t('plugins.changeSecret') : editParameters ? t('plugins.changeParameters')
    : binding.followBundled && enabled === 'preserve' ? t('plugins.followBundled')
    : binding.pinned !== undefined ? t(binding.pinned ? 'plugins.pinVersion' : 'plugins.unpinVersion') : scope === 'defaults'
    ? enabled === 'preserve' ? t('plugins.switchDefaultVersion', binding.package_version)
      : enabled === null ? t('plugins.unbindDefaultTemplate') : enabled ? t('plugins.enableDefaultTemplate') : t('plugins.disableDefaultTemplate')
    : enabled === 'preserve' ? t('plugins.switchBindingVersion', binding.package_version)
      : enabled === null ? t('plugins.unbind') : enabled ? t('plugins.enableAction') : t('plugins.disableAction');
  const confirmation = privateParameter ? t('plugins.secretParameter') : editParameters ? t('plugins.parameters')
    : scope === 'defaults' ? t('plugins.defaultTemplate') : t('plugins.binding');
  let preflight: Awaited<ReturnType<typeof owner.preflight>>;
  try { preflight = await owner.preflight(intent, privateInputConfirmed ? undefined : signal); }
  catch (error) {
    if (!privateInputConfirmed) check();
    notification.error(new Error(t('plugins.notSubmitted', errorMessage(error)), { cause: error }));
    return;
  }
  if (!privateInputConfirmed) check();
  const accepted = privateInputConfirmed ? { save: true } : await quickInput.pick([{ label: t('plugins.cancel') }, { label: t('plugins.confirmSave', scope === 'workspace' ? t('plugins.workspace') : 'Gateway', confirmation), save: true,
    description: `${binding.package_id}/${binding.plugin_id} · ${change}`, detail: preflight.changed_paths.join(' · ') }],
  { title: t('plugins.confirmSubmission') }, token);
  if (!privateInputConfirmed) check();
  if (!accepted?.save) return;
  const result = await saveSourceEdit(owner, intent);
  if ('error' in result) { notification.error(result.error); return; }
  const saved = result.document;
  const state = saved.edit?.state;
  const detail = t('plugins.savedDetail', saved.edit?.source_saved ? t('plugins.sourceSaved') : t('plugins.sourceSaveUnconfirmed'), state,
    saved.status?.last_error ?? saved.status?.reason ?? '')
    + (privateParameter ? ` ${privateParameterStatus(saved, binding, privateParameter.pointer)}` : '');
  if (state === 'rejected' || state === 'recovery_required') {
    notification.error(detail);
  } else {
    notification.info(`${detail} ${scope === 'defaults' ? t('plugins.defaultsFutureOnly')
      : t('plugins.saveNotRuntime')}`);
  }
}

function containsWriteOnly(schema: unknown): boolean {
  return !!schema && typeof schema === 'object' && ((schema as Record<string, unknown>).writeOnly === true
    || Object.values(schema).some(containsWriteOnly));
}

export function writeOnlyFields(schema: Record<string, unknown> | undefined, prefix = ''): PrivateParameter[] {
  const properties = schema?.properties;
  const fields = properties && typeof properties === 'object' && !Array.isArray(properties)
    ? Object.entries(properties as Record<string, unknown>).flatMap(([key, candidate]) => {
      if (!candidate || typeof candidate !== 'object' || Array.isArray(candidate)) return [];
      const value = candidate as Record<string, unknown>;
      const pointer = `${prefix}/${key.replace(/~/g, '~0').replace(/\//g, '~1')}`;
      return value.writeOnly === true ? [{ pointer, schema: value }] : writeOnlyFields(value, pointer);
    }) : [];
  // 复杂位置由用户选择，确切分支、引用和类型统一交原配置 owner 校验。
  if (!prefix && containsWriteOnly(schema)) fields.push({ pointer: '', schema: {} });
  return fields;
}

/** 设置发现只消费安装清单和原配置 owner，不依赖插件管理权限或运行状态。 */
export async function configureServicePlugin(accessor: ServicesAccessor, supplied?: PluginConfigurationTarget): Promise<void> {
  const quickInput = accessor.get(IQuickInputService), notifications = accessor.get(INotificationService);
  const dialogs = accessor.get(IDialogService);
  const frozen = supplied ? { ...supplied } : undefined;
  if (frozen && (![frozen.gateway_id, frozen.package_id, frozen.package_version, frozen.plugin_id].every(value => typeof value === 'string' && value.trim())
    || frozen.workspace_id !== undefined && (typeof frozen.workspace_id !== 'string' || !frozen.workspace_id.trim()))) {
    throw new Error(t('plugins.settingsTargetChanged'));
  }
  const initial = await workspaceContext.ensureReady();
  const lifecycle = createManagementTargetLifecycle(t('plugins.settingsTargetChanged'), initial.gatewayId ?? undefined);
  const target = frozen ? { gateway_id: frozen.gateway_id, gateway_connection_id: frozen.gateway_connection_id } : managementGateway('settings');
  const { check, token, signal } = lifecycle;
  try {
    const scope = frozen ? { scope: frozen.workspace_id ? 'workspace' as const : 'gateway' as const } : await quickInput.pick([{ label: t('plugins.gatewayParameters'), scope: 'gateway' as const },
      { label: t('plugins.workspaceParameters'), scope: 'workspace' as const }],
    { title: t('plugins.settingsTitle', managementTargetDisplayName(managementGateway('settings')), target.gateway_id), canPickMany: false }, token);
    check();
    if (!scope) return;
    const workspace = frozen?.workspace_id ? { ...target, workspace_id: frozen.workspace_id }
      : scope.scope === 'workspace' ? await choosePluginWorkspace(target, quickInput, token) : undefined;
    check();
    if (scope.scope === 'workspace' && !workspace) return;
    check();
    const schemas = await new ConfigurationSourceOwner({ ...target, workspace_id: workspace?.workspace_id }).configurationSchemas(signal);
    check();
    if (!schemas.plugins.length && !frozen) { notifications.info(t('plugins.noConfigurationDeclarations')); return; }
    const selected = frozen ? { plugin: schemas.plugins.find(plugin => plugin.package_id === frozen.package_id
      && plugin.package_version === frozen.package_version && plugin.plugin_id === frozen.plugin_id && plugin.instance_scope === scope.scope) }
      : await quickInput.pick(schemas.plugins.map(plugin => ({ label: plugin.name,
      description: `${plugin.package_id}/${plugin.plugin_id}@${plugin.package_version}`,
      detail: `${schemas.gateway_id}${workspace ? ` · ${workspace.workspace_id}` : ''} · ${plugin.instance_scope}`, plugin })),
    { title: t('plugins.chooseConfigurationVersion'), canPickMany: false }, token);
    check();
    if (!selected) return;
    if (!selected.plugin) throw new Error(t('plugins.versionUnavailable', frozen!.package_id, frozen!.plugin_id, frozen!.package_version));
    const plugin = selected.plugin;
    if (frozen?.installation_id && frozen.installation_id !== plugin.installation_id) throw new Error(t('plugins.settingsTargetChanged'));
    const selectedAction = await quickInput.pick([{ label: t('plugins.viewSchema'), action: 'schema' },
      { label: t('plugins.editParametersJson'), action: 'json' },
      ...writeOnlyFields(plugin.configuration_schema).map(field => ({ label: field.pointer ? t('plugins.manageSecret', field.pointer) : t('plugins.manageSecretLocation'), action: 'secret', field }))],
    { title: `${schemas.gateway_id}${workspace ? ` · ${workspace.workspace_id}` : ''} · ${plugin.package_id}/${plugin.plugin_id}@${plugin.package_version}`,
      canPickMany: false }, token);
    check();
    if (!selectedAction) return;
    if (selectedAction.action === 'schema') {
      await dialogs.info(`${plugin.package_id}/${plugin.plugin_id}@${plugin.package_version}`,
        `${schemas.gateway_id}${workspace ? ` · ${workspace.workspace_id}` : ''}\n${JSON.stringify(plugin.configuration_schema, null, 2)}`);
      return;
    }
    await manageConfig(scope.scope, target, workspace, quickInput, notifications, { package_id: plugin.package_id,
      package_version: plugin.package_version, plugin_id: plugin.plugin_id, enabled: false }, null,
    selectedAction.action === 'json', 'field' in selectedAction ? selectedAction.field : undefined,
    check, token, signal);
  } finally { lifecycle.dispose(); }
}

export async function choosePluginWorkspace(target: PluginTarget, quickInput: IQuickInputService,
  token?: CancellationToken): Promise<GatewayWorkspaceRequestTarget | undefined> {
  const workspaces = (await gateway.workspaces(false)).items.filter(item => item.gateway_id === target.gateway_id);
  const selected = await quickInput.pick(workspaces.map(workspace => ({ label: workspace.name, description: workspace.status,
    detail: workspace.workspace_id, workspace })), { title: t('plugins.managementWorkspace'), placeHolder: t('plugins.managementWorkspacePlaceholder'), canPickMany: false }, token);
  return selected ? { gateway_id: target.gateway_id, workspace_id: selected.workspace.workspace_id, gateway_connection_id: target.gateway_connection_id } : undefined;
}
