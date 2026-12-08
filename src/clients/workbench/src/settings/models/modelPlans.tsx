import { useEffect, useRef, useState } from 'react';
import { t } from '../../../../shared/core/i18n/index.js';
import { definitionObject, definitionValue, type DefinitionObject } from '../../../../web/src/components/settings/ConfigurationEntities.js';
import type { ConfigSourceDocumentDTO } from '../../../../web/src/types/protocol_generated/boxteam/workspace/v2/public.js';
import type { ModelReference } from '../../../../web/src/types/backend.js';
import { SettingDropdown, type OpenSettingDropdown } from './settingDropdown.js';

export const modelPlansPath = ['llm', 'model_plans'];
export const sessionNamingPath = ['llm', 'tasks', 'session_naming'];
const string = (value: unknown): string | undefined => typeof value === 'string' ? value : undefined;
const modelKey = (providerId: string, modelId: string) => JSON.stringify([providerId, modelId]);

export function sourcePlanChoices(draft: DefinitionObject | undefined, document: ConfigSourceDocumentDTO) {
  const local = definitionObject(definitionValue(draft, ['settings', 'workspace', ...modelPlansPath]));
  const inherited = definitionObject(definitionValue(document.source_inherited, modelPlansPath));
  return [...new Set([...Object.keys(inherited), ...Object.keys(local)])].sort().map(id => ({
    id, local: definitionObject(local[id]), inherited: definitionObject(inherited[id]),
    own: Object.hasOwn(local, id), inherits: Object.hasOwn(inherited, id),
    name: string(definitionValue(local[id], ['name'])) ?? string(definitionValue(inherited[id], ['name'])) ?? id,
  }));
}

export const planRemovalLabel = (inherits: boolean) => t(inherits ? 'configuration.plan.restoreInherited' : 'configuration.plan.remove');

export function sourceModelChoices(draft: DefinitionObject | undefined, document: ConfigSourceDocumentDTO) {
  const path = ['llm', 'providers'];
  const local = definitionObject(definitionValue(draft, ['settings', 'workspace', ...path]));
  const inherited = definitionObject(definitionValue(document.source_inherited, path));
  return [...new Set([...Object.keys(inherited), ...Object.keys(local)])].sort().flatMap(providerId => {
    const localModels = definitionObject(definitionValue(local[providerId], ['models']));
    const inheritedModels = definitionObject(definitionValue(inherited[providerId], ['models']));
    const providerLabel = string(definitionValue(local[providerId], ['name']))
      ?? string(definitionValue(inherited[providerId], ['name'])) ?? providerId;
    return [...new Set([...Object.keys(inheritedModels), ...Object.keys(localModels)])].sort().map(modelId => {
      const model = { ...definitionObject(inheritedModels[modelId]), ...definitionObject(localModels[modelId]) };
      return { id: modelKey(providerId, modelId), reference: { provider_id: providerId, model_id: modelId }, label: string(model.name) ?? string(model.model) ?? modelId,
        description: providerLabel, detail: `${providerId} / ${modelId}` };
    });
  });
}

const identity = (value: unknown) => {
  const { provider_id, model_id } = definitionObject(value);
  return typeof provider_id === 'string' && typeof model_id === 'string' ? modelKey(provider_id, model_id) : undefined;
};

function SessionNamingSettings({ document, draft, onEdit, onChoose }: {
  document: ConfigSourceDocumentDTO;
  draft?: DefinitionObject;
  onEdit(key: string, value: unknown): void;
  onChoose: OpenSettingDropdown;
}) {
  const local = definitionObject(definitionValue(draft, ['settings', 'workspace', ...sessionNamingPath]));
  const inherited = definitionObject(definitionValue(document.source_inherited, sessionNamingPath));
  const defaults = definitionObject(definitionValue(document.json_schema, ['$defs', 'sessionNaming', 'properties']));
  const disabled = !document.writable || !draft;
  const builtin = (field: string) => definitionValue(defaults, [field, 'default']);
  const read = (field: string) => string(local[field] ?? inherited[field] ?? builtin(field));
  const choice = (field: string, label: string, choices: { id: string; label: string }[]) => (
    <div className="configuration-entity-field">
      <span>{label}</span>
      <div className="configuration-field-control">
        <SettingDropdown label={label} selected={read(field)}
          caption={choices.find(value => value.id === read(field))?.label ?? t('configuration.naming.choosePlan')}
          choices={choices} disabled={disabled} open={onChoose} onSelect={value => onEdit(field, value.id)} />
        {restore(field)}
      </div>
    </div>
  );
  const restore = (field: string) => <small>
    {t(Object.hasOwn(local, field) ? 'configuration.naming.local' : Object.hasOwn(inherited, field)
      ? 'configuration.naming.inherited' : 'configuration.naming.builtin')}
    {Object.hasOwn(local, field) && <button type="button" disabled={disabled}
      onClick={() => onEdit(field, undefined)}>{t('configuration.entities.restoreField')}</button>}
  </small>;
  return <details className="configuration-entity-field">
    <summary>{t('configuration.naming.title')}</summary>
    {choice('mode', t('configuration.naming.mode'), [
      { id: 'off', label: t('configuration.naming.off') },
      { id: 'manual', label: t('configuration.naming.manual') },
      { id: 'automatic', label: t('configuration.naming.automatic') },
    ])}
    {choice('model_plan_id', t('workbench.settings.modelPlans'), sourcePlanChoices(draft, document).map(({ id, name }) => ({ id, label: name })))}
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

export function ModelPlanSettings({ document, draft, selectedId, error, dirty, onSelect, onEdit, onEditNaming, onChoose, onRemove, onMore }: {
  document: ConfigSourceDocumentDTO; draft?: DefinitionObject; selectedId?: string; error?: string; dirty: boolean;
  onSelect(id: string): void; onEdit(id: string, field: string, value: unknown): void;
  onEditNaming(key: string, value: unknown): void;
  onChoose: OpenSettingDropdown;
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
  const labelOf = (value: unknown) => {
    const id = identity(value);
    const model = models.find(choice => choice.id === id);
    if (!model) return id === undefined ? undefined : `${definitionValue(value, ['provider_id'])} / ${definitionValue(value, ['model_id'])}`;
    const duplicate = models.filter(choice => choice.label === model.label);
    if (duplicate.length === 1) return model.label;
    if (duplicate.filter(choice => choice.description === model.description).length === 1) return `${model.label} · ${model.description}`;
    return `${model.label} · ${model.detail}`;
  };
  const writable = document.writable && Boolean(draft);
  const read = (field: string) => selected?.local[field] ?? selected?.inherited[field];
  const primary = read('primary');
  const fallbackValue = read('fallbacks');
  const fallbacks = Array.isArray(fallbackValue) ? fallbackValue : [];
  const edit = (field: string, value: unknown) => { if (selected) onEdit(selected.id, field, value); };
  const modelDropdown = (label: string, caption: string, value: unknown, excluded: unknown[],
    apply: (reference: ModelReference) => void) => {
    const excludedIds = new Set(excluded.map(identity));
    const available = models.filter(model => !excludedIds.has(model.id)).map(model => ({ ...model, description: model.detail }));
    return <SettingDropdown label={label} caption={caption} selected={identity(value)} disabled={!writable}
      choices={available} open={onChoose} onSelect={model => apply(model.reference)} />;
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
    {error ? <p className="bt-error-notice" role="alert">{error}</p> : null}
    {dirty || document.status?.restart_required ? <small role="status">{t(dirty ? 'configuration.plan.unsaved' : 'configuration.plan.pending')}</small> : null}
    <SessionNamingSettings document={document} draft={draft} onEdit={onEditNaming} onChoose={onChoose} />
    <div className="configuration-entity-columns">
      <div className="configuration-agent-sidebar">
        {entries.length > 1 || query ? <input className="configuration-list-search" type="search"
          aria-label={t('configuration.entities.filterPlans')} placeholder={t('configuration.entities.filterPlans')}
          value={query} onChange={event => setQuery(event.target.value)} /> : null}
        <nav ref={list} aria-label={t('workbench.settings.modelPlans')}>
        {matches.map(entry => <button type="button" key={entry.id}
          aria-pressed={entry.id === selected?.id} onClick={() => { onSelect(entry.id); setDetail(true); }}>
          <strong>{entry.name}</strong><small>{labelOf(entry.local.primary ?? entry.inherited.primary)}</small>
        </button>)}
          {!matches.length && <p role="status">{t(entries.length ? 'configuration.catalog.noMatches' : 'configuration.entities.empty')}</p>}
        </nav>
      </div>
      {!selected && selectedId !== undefined && <p role="status">{t('configuration.entities.definitionChanged', selectedId)}</p>}
      {selected ? <article>
        <button type="button" className="configuration-plans-back" onClick={() => { setDetail(false); setListFocus(true); }}>
          <span className="codicon codicon-chevron-left" aria-hidden="true" /> {t('configuration.plan.back')}
        </button>
        <div className="configuration-definition-heading">
          <h2 ref={heading} tabIndex={-1}>{selected.name}</h2>
          {writable && selected.own ? <button type="button" className="configuration-actions-button" aria-label={planRemovalLabel(selected.inherits)}
            title={planRemovalLabel(selected.inherits)} onClick={() => onRemove(selected.id)}>
            <span className={`codicon codicon-${selected.inherits ? 'discard' : 'trash'}`} aria-hidden="true" />
          </button> : null}
          <button type="button" className="configuration-actions-button" aria-label={t('configuration.plan.more')}
            onClick={event => onMore(selected.id, event.currentTarget)}><span className="codicon codicon-ellipsis" aria-hidden="true" /></button>
        </div>
        <label className="configuration-entity-field">{t('configuration.entities.name')}
          <input value={selected.name} disabled={!writable} onChange={event => edit('name', event.target.value)} />
        </label>
        {restore('name')}
        <div className="configuration-entity-field">
          <span>{primaryLabel}</span>
          <div className="configuration-field-control">
            {modelDropdown(primaryLabel, labelOf(primary) ?? choosePrimary, primary, fallbacks, reference => edit('primary', reference))}
            {restore('primary')}
          </div>
        </div>
        {!models.length ? <p>{t('configuration.entities.addModelsInProviders')}</p> : null}
        <h3>{t('configuration.entities.fallbackModels')}</h3>
        <ol ref={fallbackRows}>{fallbacks.map((reference, index) => <li key={identity(reference) ?? index}>
          {modelDropdown(labelOf(reference) ?? t('configuration.entities.fallbackModels'), labelOf(reference) ?? '—', reference,
            [primary, ...fallbacks.filter((_, offset) => offset !== index)],
            value => edit('fallbacks', fallbacks.map((old, offset) => offset === index ? value : old)))}
          {([[-1, 'arrow-up', 'configuration.plan.up'], [1, 'arrow-down', 'configuration.plan.down']] as const).map(([delta, icon, key]) =>
            <button key={key} type="button" className="configuration-actions-button" aria-label={t(key)} title={t(key)}
              disabled={!writable || index + delta < 0 || index + delta >= fallbacks.length} onClick={() => reorder(index, index + delta)}>
              <span className={`codicon codicon-${icon}`} aria-hidden="true" /></button>)}
          <button type="button" className="configuration-actions-button" disabled={!writable} aria-label={t('configuration.entities.removeFallback')}
            onClick={() => edit('fallbacks', fallbacks.filter((_, offset) => offset !== index))}><span className="codicon codicon-close" aria-hidden="true" /></button>
        </li>)}</ol>
        {modelDropdown(addFallbackLabel, addFallbackLabel, undefined, [primary, ...fallbacks],
          value => edit('fallbacks', [...fallbacks, value]))}
        {restore('fallbacks')}
      </article> : null}
    </div>
  </section>;
}
