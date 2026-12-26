import { definitionObject, definitionValue, localProfilePath, type DefinitionObject, type ConfigurationSelector } from './configurationDefinition.js';
import ListFeedback from '../feedback/ListFeedback.js';
import PanelFeedback from '../feedback/PanelFeedback.js';
import { useEffect, useId, useRef, useState, type ReactNode } from 'react';
import { t } from '../../../../shared/core/i18n/index.js';
import type { ConfigSourceDocumentDTO } from '@backyard/protocol/json/workspace/v2/public';
import { ModelOptionFields } from './ModelOptionFields.js';
import { ModelOptionsInspection, type ConfigurationOptionsReceipt } from './ModelOptionsInspection.js';
import type { GatewayRequestTarget, GatewayWorkspaceRequestTarget } from '../../api/workspaceIdentity.js';
import { ModelCatalogSelect, type CatalogChoice } from './ModelCatalogSelect.js';
import TooltipButton, { TooltipText } from '../overlays/TooltipButton.js';
import type { ModelProbeContent } from './ModelConnectionProbe.js';
import { ConfigurationProxyFields, type ChooseProxyCredential } from './ConfigurationProxyFields.js';
import { settingCompletion } from './settingCompletion.js';
import { useProviderUsage } from '../../hooks/useProviderUsage.js';
import { usageDates, usageSummary } from '../../state/providerUsage.js';
import { errorSummary } from '../../utils/errorMessage.js';

function ConfigurationTextField({ id, label, path, value, suggestion, disabled, onChange, onRestore, hint }: {
  id: string; label: string; path: (string | number)[]; value: string; suggestion: string;
  disabled: boolean; onChange: (value: string) => void; onRestore?: () => void; hint?: ReactNode;
}) {
  const completion = settingCompletion(id, suggestion, disabled, () => onChange(suggestion));
  return <div className="configuration-entity-field" data-search-key={path.join('.')}>
    <label htmlFor={id}>{label}</label>
    <div className="configuration-field-control">
      <input id={id} value={value} disabled={disabled} {...completion.inputProps} onChange={event => onChange(event.target.value)} />
      {onRestore && <button className="configuration-field-reset" type="button" disabled={disabled}
        onClick={onRestore}>{t('configuration.entities.restoreField')}</button>}
    </div>
    {completion.hint ?? hint}
  </div>;
}

const text = (value: unknown): string => typeof value === 'string' ? value : '';

function AddModel({ disabled, inline, catalog, onAdd }: { disabled: boolean; inline: boolean;
  catalog: (value: string, select: (model: string) => void) => ReactNode;
  onAdd: (model: string) => void }) {
  const [model, setModel] = useState('');
  const form = useRef<HTMLFormElement>(null);
  useEffect(() => { if (!inline) form.current?.querySelector('input')?.focus(); }, [inline]);
  return <form ref={form} className="configuration-add-model" onSubmit={event => {
    event.preventDefault(); if (model.trim()) { onAdd(model.trim()); setModel(''); }
  }}>
    <label className="configuration-entity-field">{t(inline ? 'configuration.catalog.litellmCandidates' : 'configuration.catalog.newModel')}
      {catalog(model, setModel) ?? <input disabled={disabled} value={model} onChange={event => setModel(event.target.value)} />}
    </label>
    <button type="submit" disabled={disabled || !model.trim()}>{t('configuration.entities.addModel')}</button>
  </form>;
}

/** 只投影当前来源草稿与后端继承回执，不在客户端重建生效配置。 */
export function ConfigurationEntities({ draft, document, selectedId, selectedModelId, error, onSelect, onSelectModel, onAddModel, onRemoveModel, onShowActions, onEdit,
  onSetSecret, onChooseProxyCredential, onEditOptions, onEditNodeParent, readPreparedConnection, submissionPending,
  onOpenSource, onConnectionCommit, renderModelProbe, draftVersion, onInspectModel, isNodeReady, onPrepareOptions, catalogTarget, catalogSignal, onProviderTemplate, credentialNames = {}, usage }: {
  usage?: { target: GatewayRequestTarget; open(providerId: string, sourceKey: string): void };
  credentialNames?: Record<string, string>;
  draft?: DefinitionObject; document: ConfigSourceDocumentDTO; selectedId?: string; selectedModelId?: string; error?: string;
  onSelect: (id: string) => void;
  onSelectModel?: (id: string) => void;
  onAddModel?: (providerId: string, model: string) => void;
  onRemoveModel?: (providerId: string, modelId: string) => void;
  onShowActions?: (id: string, modelId: string | undefined, anchor: HTMLElement) => void;
  onEdit: (id: string, path: (string | number)[], value: unknown) => void;
  onEditOptions?: (selector: ConfigurationSelector, path: (string | number)[], value: unknown) => void;
  onEditNodeParent?: (selector: ConfigurationSelector, value: string | undefined) => void;
  readPreparedConnection?: (providerId: string) => DefinitionObject | undefined;
  onOpenSource: (sourceKey?: string, definitionPath?: string) => void;
  onConnectionCommit?: (id: string) => void;
  renderModelProbe?: (id: string, providerName: string, models: { id: string; name: string; model: string }[], selectedModelId: string | undefined, content: ModelProbeContent) => ReactNode;
  onChooseProxyCredential?: ChooseProxyCredential;
  onSetSecret?: (id: string, modelId: string | undefined, endpoint: string) => void; submissionPending?: boolean;
  draftVersion?: number;
  onInspectModel?: (reference: ConfigurationSelector, signal: AbortSignal) => Promise<ConfigurationOptionsReceipt>;
  isNodeReady: (selector: ConfigurationSelector, forParent?: boolean) => boolean;
  onPrepareOptions: (selector: ConfigurationSelector, signal: AbortSignal, showDefaults: boolean) => Promise<ConfigurationOptionsReceipt | void>;
  catalogTarget?: GatewayWorkspaceRequestTarget; catalogSignal?: AbortSignal;
  onProviderTemplate?: (id: string, choice: CatalogChoice) => void;
}) {
  const month = useProviderUsage(usage?.target, { ...usageDates('month'), workspace_id: usage?.target.workspace_id }, true);
  const preview = (id: string, source: string) => {
    const metrics = month.data?.providers.find(item => item.provider_id === id && item.provider_source === source)?.metrics;
    return metrics ? usageSummary(metrics) : t(month.data ? 'usage.noRecords' : 'usage.loading');
  };
  const root = useRef<HTMLElement>(null);
  const providerList = useRef<HTMLDivElement>(null);
  const providerHeading = useRef<HTMLHeadingElement>(null);
  const providerFocus = useRef<'list' | 'detail'>();
  const formId = useId();
  const [expandedProvider, setExpandedProvider] = useState<string>();
  const [modelSearch, setModelSearch] = useState('');
  const [providerSearch, setProviderSearch] = useState('');
  const [providerListFrom, setProviderListFrom] = useState<string>();
  const [modelAddFor, setModelAddFor] = useState<string>();
  const modelOverrides = useRef<HTMLDetailsElement>(null);
  const [openModelOverrides, setOpenModelOverrides] = useState<HTMLDetailsElement | null>(null);
  const [inspected, setInspected] = useState<{ version: number; document: ConfigSourceDocumentDTO; data: ConfigurationOptionsReceipt }>();
  const [preparationError, setPreparationError] = useState<unknown>();
  const prepareOptions = useRef(onPrepareOptions);
  prepareOptions.current = onPrepareOptions;
  if (!document.source_inherited) throw new Error(t('settings.editor.inheritedMissing'));
  const workspace = definitionObject(definitionValue(draft, ['settings', 'workspace']));
  const basePath = ['llm', 'providers'];
  const localDefinitions = definitionObject(definitionValue(workspace, basePath));
  // 实体归属直接使用当前来源实际父节点的回执；有效模型选项仍由 Backend resolver 计算。
  const inheritedOrigins = new Map(document.source_inherited_origins.map(origin => [origin.path, origin.source_key]));
  const inheritedDefinitions = new Map<string, string>();
  for (const id of Object.keys(definitionObject(definitionValue(document.source_inherited, basePath)))) {
    const path = '/' + [...basePath, id].map(part => part.replace(/~/g, '~0').replace(/\//g, '~1')).join('/');
    const owner = inheritedOrigins.get(path);
    if (!owner) throw new Error(t('configuration.node.inheritedOriginMissing', id));
    inheritedDefinitions.set(id, owner);
  }
  const entries = [...new Set([...inheritedDefinitions.keys(), ...Object.keys(localDefinitions)])].map(id => {
    const value = definitionObject(localDefinitions[id]);
    const local = Object.hasOwn(localDefinitions, id);
    const inherited = definitionObject(definitionValue(document.source_inherited, [...basePath, id]));
    const profile = localProfilePath(value.config_ref, document.source_baseline[document.source_key]?.uri);
    const adapter = profile ? text(definitionValue(draft, [...profile, 'settings', 'model_options', 'custom_llm_provider'])) : '';
    const localModels = definitionObject(value.models);
    const lowerModels = definitionObject(inherited.models);
    const models = [...new Set([...Object.keys(lowerModels), ...Object.keys(localModels)])].map(key => {
      const current = definitionObject(localModels[key]), lower = definitionObject(lowerModels[key]);
      return { id: key, name: text(current.name ?? lower.name), model: text(current.model ?? lower.model) };
    });
    const name = text(value.name) || text(inherited.name) || adapter || models[0]?.model || t('configuration.modelPicker.unnamedProvider');
    return { id, value, local, name, models, sourceKey: local ? document.source_key : inheritedDefinitions.get(id)! };
  });
  const selected = selectedId === undefined ? entries[0] : entries.find(entry => entry.id === selectedId);
  const preparedConnection = selected ? readPreparedConnection?.(selected.id) : undefined;
  const providerDetail = Boolean(selected && providerListFrom !== selected.id && selectedId);
  useEffect(() => {
    if (providerFocus.current === 'detail') providerHeading.current?.focus();
    if (providerFocus.current === 'list') {
      const focusedEntry = providerList.current?.querySelector<HTMLButtonElement>('button[aria-pressed="true"]');
      (focusedEntry ?? providerList.current?.querySelector<HTMLInputElement>('input'))?.focus();
    }
    providerFocus.current = undefined;
  });
  const providerNames = Map.groupBy(entries, entry => entry.name);
  const term = providerSearch.trim().toLowerCase();
  const visibleEntries = entries.filter(entry => !term || [entry.name, entry.id, ...entry.models.flatMap(model => [model.name, model.model])]
    .some(value => value.toLowerCase().includes(term)));
  const modelsSection = useRef<HTMLElement>(null);
  const editable = Boolean(document.writable && selected && draft);
  const inherited = (path: (string | number)[]): unknown => {
    if (!selected) return undefined;
    return definitionValue(document.source_inherited, [...basePath, selected.id, ...path]);
  };
  const selectedValue = (path: (string | number)[]): unknown => selected?.local
    ? definitionValue(selected.value, path) : inherited(path);
  const models = selected?.models ?? [];
  const modelTerm = modelSearch.trim().toLowerCase();
  const visibleModels = models.filter(({ id, name, model }) => !modelTerm || `${id} ${name} ${model}`.toLowerCase().includes(modelTerm));
  const modelId = selectedModelId === undefined ? models[0]?.id : selectedModelId;
  const hasModel = models.some(model => model.id === modelId);
  const providerReady = selected !== undefined && isNodeReady({ provider_id: selected.id });
  const modelReady = selected !== undefined && (modelId === undefined || isNodeReady({ provider_id: selected.id, model_id: modelId }));
  const currentReceipt = inspected && inspected.version === draftVersion && inspected.document === document ? inspected.data : undefined;
  const inspectedProvider = currentReceipt?.provider_options, inspectedModel = currentReceipt?.model_options;
  const providerReceipt = inspectedProvider?.provider_id === selected?.id ? inspectedProvider : undefined;
  const modelReceipt = inspectedModel?.model_ref?.provider_id === selected?.id && inspectedModel?.model_ref?.model_id === modelId
    ? inspectedModel : undefined;
  const missingDefaults = openModelOverrides !== null && !modelReceipt;
  useEffect(() => {
    setPreparationError(undefined);
    // 保存回执先更新来源文档，提交结算后才可用新基线预检。
    if (!selected || submissionPending) return;
    const controller = new AbortController();
    const showDefaults = missingDefaults && openModelOverrides === modelOverrides.current;
    const prepare = () => void prepareOptions.current(
      { provider_id: selected.id, ...(modelId === undefined ? {} : { model_id: modelId }) }, controller.signal, showDefaults,
    ).then(data => {
      if (data && draftVersion !== undefined && !controller.signal.aborted) setInspected({ version: draftVersion, document, data });
    }, error => { if (!controller.signal.aborted) setPreparationError(error); });
    // 仅为展示刷新时合并连续输入。写入归属缺失时仍立即准备。
    const timer = showDefaults && providerReady && modelReady ? setTimeout(prepare, 250) : undefined;
    if (timer === undefined) prepare();
    return () => { clearTimeout(timer); controller.abort(); };
  }, [selected?.id, modelId, draftVersion, document, submissionPending, providerReady, modelReady, openModelOverrides, missingDefaults]);
  const modelPath = modelId === undefined ? [] : ['models', modelId];
  const modelTitle = text(selectedValue([...modelPath, 'model']) ?? inherited([...modelPath, 'model'])) || t('configuration.modelPicker.unnamedModel');
  const field = (label: string, path: (string | number)[]) => {
    const value = selectedValue(path);
    const placeholder = selected?.local && value === undefined ? text(inherited(path)) : '';
    const inputId = `${formId}-${path.join('.')}`;
    const edit = (input: string) => onEdit(selected!.id, path, path.at(-1) === 'name' && !input ? undefined : input);
    return <ConfigurationTextField id={inputId} label={label} path={path} value={text(value)} suggestion={placeholder}
      disabled={!editable} onChange={edit} hint={placeholder ? <small>{t('configuration.entities.inheritedValue', placeholder)}</small> : null}
      onRestore={editable && definitionValue(selected?.value, path) !== undefined && inherited(path) !== undefined
        ? () => onEdit(selected!.id, path, undefined) : undefined} />;
  };
  const active = definitionValue(document.effective, [...basePath, selected?.id ?? '']);
  const nodeView = (targetModel?: string) => {
    const prefix = targetModel === undefined ? [] : ['models', targetModel];
    const reference = definitionValue(selected?.value, [...prefix, 'config_ref']);
    const profilePath = localProfilePath(reference, document.source_baseline[document.source_key]?.uri);
    const local = profilePath ? definitionObject(definitionValue(draft, [...profilePath, 'settings'])) : {};
    const receipt = targetModel === undefined ? providerReceipt : targetModel === modelId ? modelReceipt : undefined;
    const selector = { provider_id: selected!.id, ...(targetModel === undefined ? {} : { model_id: targetModel }) };
    const lower = profilePath ? receipt?.inherited_settings : receipt ? { model_options: receipt.options, network: receipt.network } : undefined;
    return { local, lower, profilePath, receipt, prefix, selector, ready: isNodeReady(selector) };
  };
  const modelCapabilityDefault = (key: string) => {
    const value = definitionValue(modelReceipt?.options, ['api_mode', 'model_info', key]);
    if (typeof value !== 'boolean' && typeof value !== 'number') return undefined;
    const origin = modelReceipt?.origins.find(origin => origin.path === `/api_mode/model_info/${key}`);
    if (!origin) return undefined;
    const fromService = providerReceipt && modelReceipt?.chain.some(node => node.node_id === providerReceipt.node_id)
      && providerReceipt.chain.some(node => node.node_id === origin.node_id);
    const source = origin.definition === 'catalog' ? 'LiteLLM'
      : t(origin.definition === 'builtin' ? 'configuration.options.builtinDefault'
        : fromService ? 'configuration.options.serviceDefault' : 'configuration.entities.inherit');
    return { value, source };
  };
  const optionFields = (targetModel?: string) => <ModelOptionFields
    scope={targetModel === undefined ? 'provider' : 'model'}
    parameterSchema={definitionObject(definitionValue(document.json_schema, ['$defs', 'modelRequestParameters']))}
    schema={definitionObject(definitionValue(document.json_schema, ['$defs', 'modelOptions']))} disabled={!editable || !onEditOptions || !nodeView(targetModel).ready}
    read={path => definitionValue(nodeView(targetModel).local, ['model_options', ...path])}
    inherited={path => definitionValue(nodeView(targetModel).lower, ['model_options', ...path])}
    voice={targetModel !== undefined ? modelReceipt?.voice : undefined}
    capabilityDefault={targetModel !== undefined ? modelCapabilityDefault : undefined}
    capabilityFeedback={targetModel !== undefined && missingDefaults
      ? (preparationError ? <PanelFeedback message={errorSummary(preparationError)} />
        : <span className="codicon codicon-loading codicon-modifier-spin" role="status" aria-label={t('configuration.inspect.loading')} />) : undefined}
    onEdit={(path, value) => onEditOptions?.(nodeView(targetModel).selector, ['model_options', ...path], value)} />;
  const optionField = (label: string, path: string[], targetModel?: string) => {
    const node = nodeView(targetModel), local = definitionValue(node.local, path), lower = definitionValue(node.lower, path);
    const suggestion = text(local) ? '' : text(lower ?? (targetModel === undefined ? definitionValue(preparedConnection, path.slice(1)) : undefined));
    const scope = targetModel === undefined ? 'provider' : `model-${targetModel}`;
    const id = `${formId}-${scope}-${path.join('.')}`;
    const disabled = !editable || !onEditOptions || !node.ready;
    const edit = (value: string) => onEditOptions?.(node.selector, path, value);
    return <ConfigurationTextField id={id} label={label} path={path} value={text(local)} suggestion={suggestion}
      disabled={disabled} onChange={edit} onRestore={local !== undefined && lower !== undefined
        ? () => onEditOptions?.(node.selector, path, undefined) : undefined} />;
  };
  const nodeFields = (targetModel?: string) => {
    const node = nodeView(targetModel), profile = definitionObject(node.profilePath ? definitionValue(draft, node.profilePath) : undefined);
    const parentId = node.receipt?.chain.find(item => item.node_id === node.receipt?.node_id)?.parent_id;
    const parent = node.receipt?.chain.find(item => item.node_id === parentId);
    const proxy = definitionValue(node.local, ['network', 'proxy']);
    const inheritedProxy = definitionValue(node.lower, ['network', 'proxy']);
    return <details className="configuration-node-reference"><summary>{t('configuration.node.title')}</summary>
      {field(t('configuration.node.reference'), [...node.prefix, 'config_ref'])}
      <label className="configuration-entity-field">{t('configuration.node.parent')}
        <input value={text(profile.extends)} disabled={!editable || !onEditNodeParent || !isNodeReady(node.selector, true)}
          onChange={event => onEditNodeParent?.(node.selector, event.target.value || undefined)} /></label>
      {profile.extends === undefined && parent ? <p>{t('configuration.node.currentParent', parent.reference)}</p> : null}
      <p>{t('configuration.node.isolation')}</p>
      {!node.ready ? <p role={preparationError ? 'alert' : 'status'}>{preparationError ? errorSummary(preparationError) : t('configuration.inspect.loading')}</p> : null}
      <ConfigurationProxyFields onChooseCredential={onChooseProxyCredential} local={proxy === undefined ? undefined : definitionObject(proxy)}
        inherited={inheritedProxy === undefined ? undefined : definitionObject(inheritedProxy)} disabled={!editable || !onEditOptions || !node.ready}
        allowInherit={!node.profilePath || typeof profile.extends === 'string'}
        onChange={value => onEditOptions?.(node.selector, ['network', 'proxy'], value)} />
      {onInspectModel && draftVersion !== undefined ? <ModelOptionsInspection version={draftVersion} modelRef={node.selector}
        inspect={async (selector, signal) => { const result = await onInspectModel(selector, signal); if (!signal.aborted) setInspected({ version: draftVersion, document, data: result }); return result; }} onOpenSource={onOpenSource} /> : null}
    </details>;
  };
  const credential = (targetModel?: string) => {
    const node = nodeView(targetModel), path = ['model_options', 'api_key'];
    const local = definitionValue(node.local, path);
    const lower = definitionValue(node.lower, path);
    const prepared = targetModel === undefined ? preparedConnection : undefined;
    const value = local ?? lower ?? prepared?.api_key;
    const endpoint = text(definitionValue(node.local, ['model_options', 'endpoint'])
      ?? definitionValue(node.lower, ['model_options', 'endpoint']) ?? prepared?.endpoint);
    const reference = text(value);
    const auth = definitionObject(definitionValue(node.local, ['model_options', 'auth']) ?? definitionValue(node.lower, ['model_options', 'auth']) ?? prepared?.auth);
    const oauth = auth.type === 'oauth';
    const env = /^(?:\$\{(.+)\}|env:(.+))$/.exec(reference);
    const label = oauth ? t(auth.method === 'chatgpt' ? 'configuration.catalog.codexAuthFile' : 'configuration.entities.oauth') : value === '' ? t('configuration.entities.noAuthentication')
      : reference.startsWith('secret:') ? t('configuration.credentials.named', credentialNames[reference.slice(7)] ?? t('configuration.credentials.unavailable'))
      : env ? t('configuration.credentials.environment', env[1] ?? env[2])
      : t(reference ? 'configuration.entities.credentialConfigured'
        : !node.ready ? 'configuration.inspect.loading'
        : targetModel !== undefined ? 'configuration.entities.useServiceDefault' : 'configuration.entities.credentialMissing');
    return <section className="configuration-credential" data-credential-scope={targetModel === undefined ? 'provider' : 'model'}>
      <h4>{t(oauth ? 'configuration.entities.authentication' : 'configuration.entities.apiKey')}</h4>
      <div className="configuration-credential-controls">
      <p role={!node.ready && preparationError ? 'alert' : undefined}>{!node.ready && preparationError ? errorSummary(preparationError) : label}</p>
      {onSetSecret && !oauth ? <button type="button" disabled={!editable || !node.ready || submissionPending}
        onClick={() => onSetSecret(selected!.id, targetModel, endpoint)}>{t('configuration.entities.setSecret')}</button> : null}
      {!oauth && local !== undefined && (local !== '' || lower !== undefined || targetModel !== undefined) ? <button type="button" disabled={!editable || !onEditOptions || !node.ready || submissionPending}
        onClick={() => onEditOptions?.(node.selector, path, lower !== undefined || targetModel !== undefined ? undefined : '')}>{t(lower !== undefined ? 'configuration.entities.restoreField'
          : targetModel !== undefined ? 'configuration.entities.useServiceDefault' : 'configuration.entities.clearKey')}</button> : null}
      </div>
    </section>;
  };
  const providerNode = selected ? nodeView() : undefined;
  const provider = text(definitionValue(providerNode?.local, ['model_options', 'custom_llm_provider'])
    ?? definitionValue(providerNode?.lower, ['model_options', 'custom_llm_provider']) ?? preparedConnection?.custom_llm_provider);
  const catalog = (kind: 'provider' | 'model', value: string, onSelect: (choice: CatalogChoice) => void, onInput?: (value: string) => void) => catalogTarget && catalogSignal
    ? <ModelCatalogSelect key={`${kind}:${kind === 'model' ? provider : ''}`} kind={kind} provider={provider} value={value} onInput={onInput}
      target={catalogTarget} signal={catalogSignal} disabled={!editable || !nodeView().ready}
      needsConnection={kind === 'provider' && selected !== undefined && !text(definitionValue(providerNode?.local, ['model_options', 'endpoint'])
        ?? definitionValue(providerNode?.lower, ['model_options', 'endpoint']) ?? preparedConnection?.endpoint)}
      onSelect={onSelect} /> : null;
  const codex = provider === 'chatgpt';
  const addModelOpen = selected !== undefined && modelAddFor === selected.id;
  const addModelButton = useRef<HTMLButtonElement>(null);
  const addModelAction = selected && onAddModel && !codex ? <button ref={addModelButton} type="button" disabled={!editable} aria-expanded={addModelOpen}
    aria-controls={`${formId}-add-model`} onClick={() => setModelAddFor(addModelOpen ? undefined : selected.id)}>
    <span className="codicon codicon-add" aria-hidden="true" /> {t('configuration.catalog.addModel')}
  </button> : null;
  const renderModels = (testAction?: ReactNode) => {
    if (!selected) return null;
    const addModelForm = onAddModel && (codex || addModelOpen) ? <AddModel key={selected.id} disabled={!editable} inline={codex} onAdd={model => {
      addModelButton.current?.focus();
      onAddModel(selected.id, model);
      setModelAddFor(undefined);
    }} catalog={(value, select) => catalog('model', value, choice => select(choice.id), select)} /> : null;
    return <>
      {!codex ? <div id={`${formId}-add-model`} hidden={!addModelOpen}>{addModelForm}</div> : null}
      {models.length > 6 || modelSearch ? <div className="configuration-entity-field configuration-model-search">
        <input type="search" aria-label={t('configuration.catalog.searchModels')} placeholder={t('configuration.catalog.searchModels')}
          value={modelSearch} onChange={event => setModelSearch(event.target.value)} />
      </div> : null}
      {models.length ? <nav aria-label={t('configuration.entities.models')} className="configuration-model-list">
        {visibleModels.map(({ id, name, model }) => {
          const upstream = model || t('configuration.modelPicker.unnamedModel');
          return <TooltipButton type="button" key={id} aria-pressed={id === modelId} tooltip={name && name !== upstream ? `${name}\n${upstream}` : upstream} onClick={() => onSelectModel?.(id)}>
            <strong>{name || upstream}</strong>{name && name !== upstream ? <small>{upstream}</small> : null}
            <span className="codicon codicon-chevron-right" aria-hidden="true" />
          </TooltipButton>;
        })}
        {!visibleModels.length ? <ListFeedback kind="empty" icon="search" message={t('configuration.catalog.noMatches')} /> : null}
      </nav> : !codex ? <ListFeedback kind="empty" icon="symbol-class" message={t('configuration.entities.noModels')} /> : null}
      {modelId !== undefined && hasModel ? <section key={JSON.stringify([selected.id, modelId])} data-model-id={modelId} className="configuration-model-detail">
        <div className="configuration-section-heading">
          <h4><TooltipText tooltip={modelTitle}>{t('configuration.catalog.selectedModel', modelTitle)}</TooltipText></h4>
          <div className="configuration-model-actions">
            {testAction}
            {onRemoveModel && definitionValue(selected.value, modelPath) !== undefined ? <button type="button"
              disabled={!editable || submissionPending} onClick={() => onRemoveModel(selected.id, modelId)}>
              {t('configuration.entities.removeModel')}
            </button> : null}
            {onShowActions ? <TooltipButton type="button" className="configuration-actions-button"
              aria-label={t('configuration.entities.modelActions', modelTitle)} tooltip={t('configuration.entities.modelActions', modelTitle)}
              aria-haspopup="menu" onClick={event => onShowActions(selected.id, modelId, event.currentTarget)}>
              <span className="codicon codicon-more" aria-hidden="true" />
            </TooltipButton> : null}
          </div>
        </div>
        <div className="configuration-form-grid">
          {field(t('configuration.entities.model'), [...modelPath, 'model'])}
          {field(t('configuration.entities.name'), [...modelPath, 'name'])}
        </div>
        <details ref={modelOverrides} className="configuration-model-overrides"
          onToggle={event => setOpenModelOverrides(event.currentTarget.open ? event.currentTarget : null)}>
          <summary>{t('configuration.entities.modelOverrides')}</summary>
          <p>{t('configuration.entities.modelDefaultsHint')}</p>
          {optionField(t('configuration.entities.endpoint'), ['model_options', 'endpoint'], modelId)}
          {optionFields(modelId)}
          {credential(modelId)}
          {nodeFields(modelId)}
        </details>
      </section> : selectedModelId !== undefined ? <p role="alert">{t('configuration.entities.definitionChanged', selectedModelId)}</p> : null}
      {codex ? addModelForm : null}
    </>;
  };
  const definitionDetails = selected ? <details className="configuration-definition-details">
    <summary>{t('configuration.entities.details')}</summary>
    <p>ID: <code>{selected.id}</code></p>
    <p>{t('configuration.entities.definitionSource', selected.sourceKey, active ? t('configuration.entities.activePresent') : t('configuration.entities.activeAbsent'))}</p>
    {!selected.local ? <p>{t('configuration.entities.inheritedDefinition', selected.sourceKey)}</p> : null}
    {!selected.local ? <button type="button" onClick={() => onOpenSource(selected.sourceKey)}>{t('configuration.entities.editOwningSource')}</button> : null}
  </details> : null;
  return <section ref={root} className="configuration-entity-content" data-definition-kind="providers" data-provider-detail={providerDetail}>
    {selectedId !== undefined && !selected ? <div className="configuration-entity-feedback">
      <p role="alert">{t('configuration.entities.definitionChanged', selectedId)}</p>
    </div> : null}
    {error ? <p className="failure-summary bkyd-error-notice" role="alert">{errorSummary(error)}</p> : <div className="configuration-entity-columns">
      <div className="configuration-definition-selector" ref={providerList}>
        <div className="configuration-directory-heading">{t('configuration.entities.providerList')} · {entries.length}</div>
        {usage && <div className="configuration-month-heading">{t('usage.monthUTC')}
          {month.error && <p role="alert">{month.error} <button type="button" onClick={month.refresh}>{t('usage.refresh')}</button></p>}
        </div>}
        {(entries.length > 1 || providerSearch) ? <div className="configuration-entity-field configuration-provider-search">
          <input type="search" aria-label={t('configuration.catalog.searchConfigured')} placeholder={t('configuration.catalog.searchConfigured')}
            value={providerSearch} onChange={event => setProviderSearch(event.target.value)} />
        </div> : null}
        <nav aria-label={t('configuration.entities.providerList')}>
          {entries.length ? visibleEntries.map(entry => {
            const name = entry.name;
            const peers = providerNames.get(name)!;
            const firstModel = entry.models[0]?.model;
            const detail = [firstModel !== name ? firstModel : undefined, t('configuration.catalog.modelCount', entry.models.length),
              peers.length > 1 ? t('configuration.modelPicker.entry', peers.indexOf(entry) + 1) : undefined].filter(Boolean).join(' · ');
            return <button type="button" key={entry.id} aria-pressed={entry.id === selected?.id}
              onClick={() => {
                if (!providerHeading.current?.getClientRects().length) providerFocus.current = 'detail';
                if (entry.id !== selected?.id && root.current) root.current.scrollTop = 0;
                setProviderListFrom(undefined);
                setModelSearch('');
                setModelAddFor(undefined);
                onSelect(entry.id);
              }}>
              <strong>{name}</strong><small>{detail}</small>
              {usage && !month.error && <small className="configuration-month">{preview(entry.id, entry.sourceKey)}</small>}
              <span className="codicon codicon-chevron-right" aria-hidden="true" />
            </button>;
          }) : <ListFeedback kind="empty" icon="plug" message={t(document.writable ? 'configuration.catalog.startProvider' : 'configuration.entities.empty')} />}
          {entries.length > 0 && !visibleEntries.length ? <ListFeedback kind="empty" icon="search" message={t('configuration.catalog.noMatches')} /> : null}
        </nav>
      </div>
      {selected ? <article key={selected.id} data-definition-id={selected.id}>
        <button type="button" className="configuration-provider-back" onClick={() => {
          providerFocus.current = 'list'; setProviderListFrom(selected.id);
        }}><span className="codicon codicon-chevron-left" aria-hidden="true" /> {t('configuration.catalog.backToProviders')}</button>
        <div className="configuration-definition-heading">
          <h2 ref={providerHeading} tabIndex={-1}><TooltipText tooltip={selected.name}>{selected.name}</TooltipText></h2>
          <button type="button" className="configuration-jump-models" onClick={() => {
            modelsSection.current?.focus({ preventScroll: true });
            modelsSection.current?.scrollIntoView({ block: 'start' });
          }}>{t('configuration.catalog.jumpModels', models.length)}</button>
          {selected.local && onShowActions ? <TooltipButton type="button" className="configuration-actions-button"
            aria-label={t('configuration.entities.definitionActions', selected.name)} tooltip={t('configuration.entities.definitionActions', selected.name)}
            aria-haspopup="menu" onClick={event => onShowActions(selected.id, undefined, event.currentTarget)}>
            <span className="codicon codicon-more" aria-hidden="true" />
          </TooltipButton> : null}
        </div>
          {usage && <div className="configuration-definition-heading">
            <button type="button" onClick={() => usage.open(selected.id, selected.sourceKey)}>{t('usage.title')}</button>
            {!month.error && <small>{t('usage.monthUTC')} · {preview(selected.id, selected.sourceKey)}</small>}
          </div>}
          {definitionDetails}
          <section className="configuration-connection-section" aria-label={t('configuration.catalog.connection')} onBlur={event => {
            if (!event.currentTarget.contains(event.relatedTarget as Node | null)) onConnectionCommit?.(selected.id);
          }}>
            <h3>{t('configuration.catalog.connection')}</h3>
            <div className="configuration-form-grid">
            <div className="configuration-entity-field configuration-provider-field"><span>{t('configuration.catalog.provider')}</span>
              {catalog('provider', provider, choice => {
                setExpandedProvider(choice.endpoint ? undefined : selected.id);
                onProviderTemplate?.(selected.id, choice);
              })}
            </div>
            {field(t('configuration.entities.name'), ['name'])}
            <div className="configuration-field-wide">{optionField(t('configuration.entities.endpoint'), ['model_options', 'endpoint'])}</div>
            </div>
            {credential()}
            <details className="configuration-provider-connection" open={expandedProvider === selected.id}
              onToggle={event => { const open = event.currentTarget.open;
                setExpandedProvider(current => open ? selected.id : current === selected.id ? undefined : current); }}>
              <summary>{t('configuration.catalog.connectionSettings')}</summary>
              {optionFields()}
              {nodeFields()}
            </details>
          </section>
          <section ref={modelsSection} tabIndex={-1} className="configuration-models-section">
          {renderModelProbe ? renderModelProbe(selected.id, selected.name, selected.models, hasModel ? modelId : undefined, { addModel: addModelAction, renderModels, upstreamDiscovery: !codex }) : <>
            <div className="configuration-section-heading"><h3>{t('configuration.entities.models')}</h3>{addModelAction}</div>
            {renderModels()}
          </>}
          </section>

      </article> : null}
    </div>}
  </section>;
}
