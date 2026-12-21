import ListFeedback from '../../../../web/src/components/feedback/ListFeedback.js';
import { useDelayedBusy } from '../../../../web/src/components/feedback/ActionButton.js';
import PanelFeedback from '../../../../web/src/components/feedback/PanelFeedback.js';
import TooltipButton from '../../../../web/src/components/overlays/TooltipButton.js';
import { useEffect, useRef, useState } from 'react';
import { t } from '../../../../shared/core/i18n/index.js';
import { definitionObject, definitionValue, type DefinitionObject } from '../../../../web/src/components/settings/configurationDefinition.js';
import type { ConfigPlanModelOptionsDTO, ConfigSourceDocumentDTO } from '../../../../web/src/types/protocol_generated/backyard/workspace/v2/public.js';
import type { ModelReference } from '../../../../web/src/types/backend.js';
import ModelReferencePicker, { type ModelReferenceChoice } from '../../../../web/src/components/settings/ModelReferencePicker.js';
import { ModelRequestParameterFields } from '../../../../web/src/components/settings/ModelOptionFields.js';
import { errorSummary } from '../../../../web/src/utils/errorMessage.js';
import { modelReferenceKey } from '../../../../web/src/utils/modelReference.js';
import { SearchDropdownField, type PrepareSearchDropdownSelection } from '../../../../web/src/components/overlays/SearchDropdownField.js';

export const modelPlansPath = ['llm', 'model_plans'];
export const sessionNamingPath = ['llm', 'tasks', 'session_naming'];
const string = (value: unknown): string | undefined => typeof value === 'string' ? value : undefined;

export function sourcePlanChoices(draft: DefinitionObject | undefined, document: ConfigSourceDocumentDTO) {
  const local = definitionObject(definitionValue(draft, ['settings', 'workspace', ...modelPlansPath]));
  const inherited = definitionObject(definitionValue(document.source_inherited, modelPlansPath));
  return [...new Set([...Object.keys(inherited), ...Object.keys(local)])].sort().map(id => ({
    id, local: definitionObject(local[id]), inherited: definitionObject(inherited[id]),
    own: Object.hasOwn(local, id), inherits: Object.hasOwn(inherited, id),
    name: string(definitionValue(local[id], ['name']))?.trim() || string(definitionValue(inherited[id], ['name']))?.trim() || t('configuration.modelPicker.unnamedPlan'),
  }));
}

export const planRemovalLabel = (inherits: boolean) => t(inherits ? 'configuration.plan.restoreInherited' : 'configuration.plan.remove');

function sourceModelChoices(draft: DefinitionObject | undefined, document: ConfigSourceDocumentDTO) {
  const path = ['llm', 'providers'];
  const local = definitionObject(definitionValue(draft, ['settings', 'workspace', ...path]));
  const inherited = definitionObject(definitionValue(document.source_inherited, path));
  return [...new Set([...Object.keys(inherited), ...Object.keys(local)])].sort().flatMap(providerId => {
    const localModels = definitionObject(definitionValue(local[providerId], ['models']));
    const inheritedModels = definitionObject(definitionValue(inherited[providerId], ['models']));
    const provider = { ...definitionObject(inherited[providerId]), ...definitionObject(local[providerId]) };
    return [...new Set([...Object.keys(inheritedModels), ...Object.keys(localModels)])].sort().map(modelId => {
      const model = { ...definitionObject(inheritedModels[modelId]), ...definitionObject(localModels[modelId]) };
      return { reference: { provider_id: providerId, model_id: modelId }, name: string(model.name),
        model: string(model.model) ?? '', providerName: string(provider.name) } satisfies ModelReferenceChoice;
    });
  });
}

const referenceOf = (value: unknown): ModelReference | undefined => {
  const { provider_id, model_id } = definitionObject(value);
  return typeof provider_id === 'string' && typeof model_id === 'string' ? { provider_id, model_id } : undefined;
};

const identity = (value: unknown) => {
  const ref = referenceOf(value);
  return ref && modelReferenceKey(ref);
};

function planOptions(plans: ReturnType<typeof sourcePlanChoices>, models: ReadonlyMap<string, ModelReferenceChoice>) {
  return plans.map(plan => {
    const key = identity(plan.local.primary ?? plan.inherited.primary);
    const model = key ? models.get(key) : undefined;
    return { id: plan.id, label: plan.name, description: model
      ? [model.name || model.model, model.providerName].filter(Boolean).join(' · ') : undefined };
  });
}

export function sourcePlanOptions(draft: DefinitionObject | undefined, document: ConfigSourceDocumentDTO) {
  return planOptions(sourcePlanChoices(draft, document),
    new Map(sourceModelChoices(draft, document).map(model => [modelReferenceKey(model.reference), model])));
}

function SessionNamingSettings({ document, draft, plans, onEdit, prepareSelection }: {
  document: ConfigSourceDocumentDTO;
  draft?: DefinitionObject;
  plans: ReturnType<typeof planOptions>;
  onEdit(key: string, value: unknown): void;
  prepareSelection: PrepareSearchDropdownSelection;
}) {
  const local = definitionObject(definitionValue(draft, ['settings', 'workspace', ...sessionNamingPath]));
  const inherited = definitionObject(definitionValue(document.source_inherited, sessionNamingPath));
  const defaults = definitionObject(definitionValue(document.json_schema, ['$defs', 'sessionNaming', 'properties']));
  const disabled = !document.writable || !draft;
  const builtin = (field: string) => definitionValue(defaults, [field, 'default']);
  const read = (field: string) => string(local[field] ?? inherited[field] ?? builtin(field));
  const choice = (field: string, label: string, choices: { id: string; label: string; description?: string }[]) => (
    <div className="configuration-entity-field">
      <span>{label}</span>
      <div className="configuration-field-control">
        <SearchDropdownField className="configuration-setting-dropdown" label={label} selected={read(field)} focusSelected
          caption={choices.find(value => value.id === read(field))?.label ?? t(read(field) ? 'configuration.modelPicker.missingPlan' : 'configuration.naming.choosePlan')}
          items={choices} disabled={disabled} prepareSelection={prepareSelection} onSelect={value => onEdit(field, value.id)} />
        {restore(field)}
      </div>
    </div>
  );
  const restore = (field: string) => <small>
    {t(Object.hasOwn(local, field) ? 'configuration.naming.local' : Object.hasOwn(inherited, field)
      ? 'configuration.naming.inherited' : 'configuration.naming.builtin')}
    {Object.hasOwn(local, field) && <button type="button" disabled={disabled}
      onClick={() => onEdit(field, undefined)}>{t(Object.hasOwn(inherited, field) ? 'configuration.entities.restoreField' : 'configuration.entities.restoreBuiltin')}</button>}
  </small>;
  return <details className="configuration-entity-field">
    <summary>{t('configuration.naming.title')}</summary>
    {choice('mode', t('configuration.naming.mode'), [
      { id: 'off', label: t('configuration.naming.off') },
      { id: 'manual', label: t('configuration.naming.manual') },
      { id: 'automatic', label: t('configuration.naming.automatic') },
    ])}
    {choice('model_plan_id', t('workbench.settings.modelPlans'), plans)}
    {choice('input_scope', t('configuration.naming.inputScope'), [
      { id: 'latest_user_message', label: t('configuration.naming.latest') },
      { id: 'recent_context', label: t('configuration.naming.recent') },
    ])}
    <small>{t('configuration.naming.providerNotice')}</small>
    <details>
      <summary>{t('configuration.naming.instruction')}</summary>
      <textarea aria-label={t('configuration.naming.instruction')} disabled={disabled}
        placeholder={string(inherited.instruction ?? builtin('instruction'))}
        value={string(local.instruction) ?? ''} maxLength={2048}
        onChange={event => onEdit('instruction', event.target.value || undefined)} />
      {restore('instruction')}
    </details>
  </details>;
}

const requestParametersPath = ['request_options', 'parameters'];

function PlanMemberParameters({ document, member, source, disabled, override, model, error, open, onOpen, onEdit }: {
  document: ConfigSourceDocumentDTO; member: unknown; source: string;
  override?: { label: string; apply(): void };
  disabled: boolean; model?: ConfigPlanModelOptionsDTO; error?: string; open: boolean;
  onOpen(open: boolean): void; onEdit(key: string, value: unknown): void;
}) {
  const waiting = useDelayedBusy(open && !error && !model);
  const memberParameters = definitionObject(definitionValue(member, requestParametersPath));
  return <details className="configuration-option-section" open={open} onToggle={event => onOpen(event.currentTarget.open)}>
    <summary className="configuration-member-summary">
      <span className="feedback-row">
        <span>{t('configuration.plan.memberParameters')}</span>
        <span className="feedback-row-status">
          {open && error && <PanelFeedback message={error} />}
          {waiting && <span role="status" className="codicon codicon-loading codicon-modifier-spin" aria-label={t('configuration.inspect.loading')} />}
        </span>
      </span>
    </summary>
    {open ? <>
      {Object.keys(memberParameters).length ? <small>{t('configuration.plan.memberParameterSource', source)}</small> : null}
      {override && !disabled ? <button type="button" onClick={override.apply}>{override.label}</button> : null}
      <ModelRequestParameterFields schema={definitionObject(definitionValue(document.json_schema, ['$defs', 'modelRequestParameters']))}
        protocol={model?.protocol}
        local={override ? undefined : memberParameters} inherited={definitionObject(model?.parameters)}
        inheritedMember={override ? { parameters: memberParameters, source } : undefined}
        disabled={disabled || Boolean(override)} onEdit={onEdit}
        inheritedSource={key => model?.parameter_sources[key]} />
    </> : null}
  </details>;
}

export function ModelPlanSettings({ document, draft, draftKey, selectedId, error, onSelect, onEdit, onEditNaming, prepareSelection, prepareModelChoice, inspectPlanModels, onRemove, onMore }: {
  document: ConfigSourceDocumentDTO; draft?: DefinitionObject; draftKey: string; selectedId?: string; error?: string;
  onSelect(id: string): void; onEdit(id: string, path: (string | number)[], value: unknown): void;
  onEditNaming(key: string, value: unknown): void;
  prepareSelection: PrepareSearchDropdownSelection;
  prepareModelChoice(apply: (reference: ModelReference) => void): (reference: ModelReference) => void;
  inspectPlanModels(planId: string, signal: AbortSignal): Promise<ConfigPlanModelOptionsDTO[]>;
  onRemove(id: string): void; onMore(id: string, anchor: HTMLElement): void;
}) {
  const entries = sourcePlanChoices(draft, document);
  const [query, setQuery] = useState('');
  const matches = entries.filter(entry => `${entry.name} ${entry.id}`.toLowerCase().includes(query.trim().toLowerCase()));
  const selected = selectedId === undefined ? entries[0] : entries.find(entry => entry.id === selectedId);
  const [detail, setDetail] = useState(Boolean(selectedId));
  useEffect(() => { if (selectedId) setDetail(true); }, [selectedId]);
  const [listFocus, setListFocus] = useState(false);
  const list = useRef<HTMLElement>(null);
  const heading = useRef<HTMLHeadingElement>(null);
  const fallbackRows = useRef<HTMLOListElement>(null);
  useEffect(() => { if (detail) heading.current?.focus({ preventScroll: true }); }, [detail]);
  useEffect(() => {
    if (listFocus) {
      list.current?.querySelector<HTMLElement>('[aria-pressed="true"]')?.focus();
      setListFocus(false);
    }
  }, [listFocus]);
  const models = sourceModelChoices(draft, document);
  const modelsByKey = new Map(models.map(model => [modelReferenceKey(model.reference), model]));
  const labelOf = (value: unknown) => {
    const id = identity(value);
    const model = id === undefined ? undefined : modelsByKey.get(id);
    return model ? [model.name || model.model || t('configuration.modelPicker.unnamedModel'), model.providerName].filter(Boolean).join(' · ')
      : id === undefined ? undefined : t('configuration.modelPicker.missingModel');
  };
  const writable = document.writable && Boolean(draft);
  const read = (field: string) => selected?.local[field] ?? selected?.inherited[field];
  const primary = read('primary');
  const fallbackValue = read('fallbacks');
  const fallbacks = Array.isArray(fallbackValue) ? fallbackValue : [];
  const [openMembers, setOpenMembers] = useState<{ planId: string; keys: Set<string> }>();
  const [preview, setPreview] = useState<{ draftKey: string; planId: string;
    models?: Map<string, ConfigPlanModelOptionsDTO>; error?: string }>();
  const planId = selected?.id;
  const current = preview?.draftKey === draftKey && preview.planId === planId ? preview : undefined;
  const inspect = detail && planId !== undefined && openMembers?.planId === planId
    && [primary, ...fallbacks].some(member => {
      const key = identity(member);
      return key !== undefined && openMembers.keys.has(key);
    });
  useEffect(() => {
    if (!inspect || planId === undefined || current) return;
    const controller = new AbortController();
    const timer = setTimeout(() => void inspectPlanModels(planId, controller.signal).then(
      models => {
        if (!controller.signal.aborted) setPreview({ draftKey, planId,
          models: new Map(models.flatMap(model => model.model_ref ? [[modelReferenceKey(model.model_ref), model]] : [])) });
      },
      error => {
        if (!controller.signal.aborted) setPreview({ draftKey, planId, error: errorSummary(error) });
      },
    ), 180);
    return () => { clearTimeout(timer); controller.abort(); };
  }, [inspect, planId, current, draftKey, inspectPlanModels]);
  const edit = (field: string, value: unknown) => { if (selected) onEdit(selected.id, [field], value); };
  const parameterEditor = (member: unknown, field: 'primary' | 'fallbacks', index?: number) => {
    const reference = referenceOf(member);
    if (!selected || !reference) return null;
    const localField = selected.local[field] !== undefined;
    const source = localField ? document.source_key : document.source_inherited_origins
      .find(origin => origin.path === '/' + [...modelPlansPath, selected.id, field].join('/'))?.source_key;
    const path = index === undefined ? [field] : [field, index];
    const key = modelReferenceKey(reference);
    const model = current?.models?.get(key);
    return <PlanMemberParameters key={selected.id + ':' + key} document={document}
      member={member} source={source ?? t('configuration.entities.inherit')} model={model}
      error={current?.error ?? (current && !model ? t('configuration.modelPicker.missingModel') : undefined)}
      override={localField ? undefined : {
        label: t(field === 'primary' ? 'configuration.plan.overridePrimaryHere' : 'configuration.plan.overrideFallbacksHere'),
        apply: () => edit(field, read(field)),
      }}
      disabled={!writable} open={openMembers?.planId === selected.id && openMembers.keys.has(key)}
      onOpen={open => setOpenMembers(previous => {
        const previousKeys = previous?.planId === selected.id ? previous.keys : undefined;
        if ((previousKeys?.has(key) ?? false) === open) return previous;
        const keys = new Set(previousKeys);
        if (open) keys.add(key);
        else keys.delete(key);
        return { planId: selected.id, keys };
      })} onEdit={(key, value) => {
        if (!localField) return;
        const overrides = definitionObject(definitionValue(member, requestParametersPath));
        const last = value === undefined && Object.hasOwn(overrides, key) && Object.keys(overrides).length === 1;
        onEdit(selected.id, last ? [...path, 'request_options'] : [...path, ...requestParametersPath, key], value);
      }} />;
  };
  const modelDropdown = (label: string, caption: string, value: unknown, excluded: unknown[],
    apply: (reference: ModelReference) => void) => {
    const excludedIds = new Set(excluded.map(identity));
    const available = models.filter(model => !excludedIds.has(modelReferenceKey(model.reference)));
    const selectedModel = referenceOf(value);
    return <ModelReferencePicker label={label} caption={caption} selected={selectedModel ? [selectedModel] : []}
      disabled={!writable} choices={available} onChoose={apply} prepareChoice={() => prepareModelChoice(apply)} />;
  };
  const primaryLabel = t('configuration.entities.primaryModel');
  const choosePrimary = t('configuration.plan.choosePrimary');
  const addFallbackLabel = t('configuration.entities.addFallback');
  const restore = (field: string) => selected?.local[field] !== undefined && selected.inherited[field] !== undefined
    ? <button type="button" disabled={!writable} onClick={() => edit(field, undefined)}>{t('configuration.entities.restoreField')}</button> : null;
  const reorder = (from: number, to: number) => {
    const next = fallbacks.slice();
    next.splice(to, 0, next.splice(from, 1)[0]);
    const buttons = fallbackRows.current?.children[from]?.querySelectorAll('button');
    const direction = [...(buttons ?? [])].findIndex(button => button === fallbackRows.current?.ownerDocument.activeElement);
    edit('fallbacks', next);
    requestAnimationFrame(() => {
      const targets = fallbackRows.current?.children[to]?.querySelectorAll('button');
      (targets?.[direction]?.disabled ? targets?.[0] : targets?.[direction])?.focus();
    });
  };
  return <section className={`configuration-entity-content configuration-plans${selected && detail ? ' configuration-plans-detail' : ''}`}>
    <SessionNamingSettings document={document} draft={draft} plans={planOptions(entries, modelsByKey)} onEdit={onEditNaming} prepareSelection={prepareSelection} />
    <div className="configuration-entity-columns">
      <div className="configuration-agent-sidebar">
        <div className="configuration-directory-heading">{t('workbench.settings.modelPlans')} · {entries.length}
          {error && <PanelFeedback message={error} />}</div>
        {entries.length > 1 || query ? <input className="configuration-list-search" type="search"
          aria-label={t('configuration.entities.filterPlans')} placeholder={t('configuration.entities.filterPlans')}
          value={query} onChange={event => setQuery(event.target.value)} /> : null}
        <nav ref={list} aria-label={t('workbench.settings.modelPlans')}>
        {matches.map(entry => <button type="button" key={entry.id}
          aria-pressed={entry.id === selected?.id} onClick={() => { onSelect(entry.id); setDetail(true); }}>
          <strong>{entry.name}</strong><small>{labelOf(entry.local.primary ?? entry.inherited.primary)}</small>
        </button>)}
          {!matches.length && <ListFeedback kind="empty" icon="search" message={t(entries.length ? 'configuration.catalog.noMatches' : 'configuration.entities.empty')} />}
        </nav>
      </div>
      {!selected && selectedId !== undefined && <p role="status">{t('configuration.entities.definitionChanged', selectedId)}</p>}
      {selected ? <article>
        <button type="button" className="configuration-plans-back" onClick={() => { setDetail(false); setListFocus(true); }}>
          <span className="codicon codicon-chevron-left" aria-hidden="true" /> {t('configuration.plan.back')}
        </button>
        <div className="configuration-definition-heading">
          <h2 ref={heading} tabIndex={-1}>{selected.name}</h2>
          {writable && selected.own ? <TooltipButton type="button" className="configuration-actions-button" aria-label={planRemovalLabel(selected.inherits)}
            tooltip={planRemovalLabel(selected.inherits)} onClick={() => onRemove(selected.id)}>
            <span className={`codicon codicon-${selected.inherits ? 'discard' : 'trash'}`} aria-hidden="true" />
          </TooltipButton> : null}
          <TooltipButton type="button" className="configuration-actions-button" aria-label={t('configuration.plan.more')} tooltip={t('configuration.plan.more')}
            onClick={event => onMore(selected.id, event.currentTarget)}><span className="codicon codicon-ellipsis" aria-hidden="true" /></TooltipButton>
        </div>
        <label className="configuration-entity-field">{t('configuration.entities.name')}
          <input value={string(read('name')) ?? ''} disabled={!writable} onChange={event => edit('name', event.target.value)} />
        </label>
        {restore('name')}
        <div className="configuration-entity-field">
          <span>{primaryLabel}</span>
          <div className="configuration-field-control">
            {modelDropdown(primaryLabel, labelOf(primary) ?? choosePrimary, primary, fallbacks, reference => edit('primary', reference))}
            {restore('primary')}
          </div>
        </div>
        {parameterEditor(primary, 'primary')}
        {!models.length ? <p>{t('configuration.entities.addModelsInProviders')}</p> : null}
        <h3>{t('configuration.entities.fallbackModels')}</h3>
        <ol ref={fallbackRows}>{fallbacks.map((reference, index) => <li key={identity(reference) ?? index}>
          {modelDropdown(labelOf(reference) ?? t('configuration.entities.fallbackModels'), labelOf(reference) ?? '—', reference,
            [primary, ...fallbacks.filter((_, offset) => offset !== index)],
            value => edit('fallbacks', fallbacks.map((old, offset) => offset === index ? value : old)))}
          {([[-1, 'arrow-up', 'configuration.plan.up'], [1, 'arrow-down', 'configuration.plan.down']] as const).map(([delta, icon, key]) =>
            <TooltipButton key={key} type="button" className="configuration-actions-button" aria-label={t(key)} tooltip={t(key)}
              disabled={!writable || index + delta < 0 || index + delta >= fallbacks.length} onClick={() => reorder(index, index + delta)}>
              <span className={`codicon codicon-${icon}`} aria-hidden="true" /></TooltipButton>)}
          <TooltipButton type="button" className="configuration-actions-button" disabled={!writable} aria-label={t('configuration.entities.removeFallback')} tooltip={t('configuration.entities.removeFallback')}
            onClick={() => edit('fallbacks', fallbacks.filter((_, offset) => offset !== index))}><span className="codicon codicon-close" aria-hidden="true" /></TooltipButton>
          {parameterEditor(reference, 'fallbacks', index)}
        </li>)}</ol>
        {modelDropdown(addFallbackLabel, addFallbackLabel, undefined, [primary, ...fallbacks],
          value => edit('fallbacks', [...fallbacks, value]))}
        {restore('fallbacks')}
      </article> : null}
    </div>
  </section>;
}
