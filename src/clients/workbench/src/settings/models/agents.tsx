import ListFeedback from '../../../../web/src/components/feedback/ListFeedback.js';
import PanelFeedback from '../../../../web/src/components/feedback/PanelFeedback.js';
import TooltipButton, { TooltipText } from '../../../../web/src/components/overlays/TooltipButton.js';
import { useEffect, useId, useMemo, useRef, useState, useSyncExternalStore, type ReactNode } from 'react';
import { t } from '../../../../shared/core/i18n/index.js';
import { definitionObject, definitionValue, type DefinitionObject } from '../../../../web/src/components/settings/configurationDefinition.js';
import { setWorkspaceDefaultAgent, setWorkspaceDefaultModelPlan } from '../../../../web/src/api/workspace.js';
import type { GatewayWorkspaceRequestTarget } from '../../../../web/src/api/workspaceIdentity.js';
import type { ConfigSourceDocumentDTO } from '../../../../web/src/types/protocol_generated/backyard/workspace/v2/public.js';
import { AgentDirectory } from '../../../../web/src/state/agentDirectory.js';
import { ModelPlanDirectory } from '../../../../web/src/state/modelPlanState.js';
import { errorMessage } from '../../../../web/src/utils/errorMessage.js';
import { configuredModelLabel } from '../../../../web/src/utils/modelReference.js';
import { sourcePlanOptions } from './modelPlans.js';
import AgentToolSettings from '../../../../web/src/components/settings/AgentToolSettings.js';
import { SearchDropdownField, type PrepareSearchDropdownSelection, type SearchDropdownChoice } from '../../../../web/src/components/overlays/SearchDropdownField.js';

const string = (value: unknown): string => typeof value === 'string' ? value : '';
const pointer = (id: string): string => id.replace(/~/g, '~0').replace(/\//g, '~1');
export const agentDraftPath = ['settings', 'workspace', 'agents'];

export function sourceAgentEntries(draft: DefinitionObject | undefined, document: ConfigSourceDocumentDTO) {
  const local = definitionObject(definitionValue(draft, agentDraftPath));
  const inherited = definitionObject(document.source_inherited?.agents);
  const origins = new Map(document.source_inherited_origins.map(({ path, source_key }) => [path, source_key]));
  return [...new Set([...Object.keys(inherited), ...Object.keys(local)])].map(id => {
    const ownValue = (path: string[]) => definitionValue(local[id], path);
    const inheritedValue = (path: string[]) => definitionValue(inherited[id], path);
    const read = (path: string[]) => {
      const value = ownValue(path);
      return value === undefined ? inheritedValue(path) : value;
    };
    return { id, name: string(read(['name'])) || id, description: string(read(['description'])), read, ownValue, inheritedValue,
      own: Object.hasOwn(local, id), sourceKey: Object.hasOwn(local, id) ? document.source_key : origins.get('/agents/' + pointer(id)) };
  });
}

type FieldAction = { id: string; label: string; run(): void };
type Props = {
  target: GatewayWorkspaceRequestTarget;
  workspaceScope: boolean;
  document: ConfigSourceDocumentDTO;
  draft?: DefinitionObject;
  error?: string;
  selectedId?: string;
  toolReveal: number;
  onSelect(id: string): void;
  onEdit(path: string[], value: unknown): void;
  prepareSelection: PrepareSearchDropdownSelection;
  onMore(id: string, anchor: HTMLElement): void;
  onFieldActions(anchor: HTMLElement, actions: FieldAction[]): void;
  onOpenInstructionFile(uri: string): void;
};

export function AgentSettings(props: Props) {
  const { document, draft, workspaceScope } = props;
  const { gateway_id, workspace_id, gateway_connection_id } = props.target;
  const target = useMemo(() => ({ gateway_id, workspace_id, gateway_connection_id }), [gateway_id, workspace_id, gateway_connection_id]);
  const entries = sourceAgentEntries(draft, document);
  const selected = props.selectedId ? entries.find(entry => entry.id === props.selectedId) : entries[0];
  const sourcePlans = sourcePlanOptions(draft, document);
  const directory = useMemo(() => AgentDirectory.forWorkspace(0, target),
    [target.gateway_id, target.workspace_id, target.gateway_connection_id]);
  const { agents, error: directoryError } = useSyncExternalStore(directory.subscribe, directory.getSnapshot);
  const active = agents?.find(agent => agent.agent_id === selected?.id);
  const workspaceDefault = agents?.find(agent => agent.workspace_default);
  const planDirectory = useMemo(() => ModelPlanDirectory.forWorkspace(0, target),
    [target.gateway_id, target.workspace_id, target.gateway_connection_id]);
  const models = useSyncExternalStore(planDirectory.subscribe, planDirectory.getSnapshot);
  const nameOfPlan = (id?: string | null) => id ? models.value?.plans.find(plan => plan.model_plan_id === id)?.name
    ?? t(models.loading ? 'composer.model.loading' : models.error ? 'composer.plan.retry' : 'configuration.modelPicker.missingPlan') : undefined;
  const [query, setQuery] = useState('');
  const matches = entries.filter(entry => [entry.name, entry.description, entry.id].join(' ').toLowerCase().includes(query.trim().toLowerCase()));
  const [detail, setDetail] = useState(Boolean(props.selectedId));
  const [returnFocus, setReturnFocus] = useState(false);
  const [pending, setPending] = useState(false);
  const [failure, setFailure] = useState<string>();
  const list = useRef<HTMLElement>(null);
  const heading = useRef<HTMLHeadingElement>(null);
  const fieldPrefix = useId();
  useEffect(() => { if (props.selectedId) setDetail(true); }, [props.selectedId]);
  useEffect(() => {
    if (detail && !props.toolReveal) heading.current?.focus({ preventScroll: true });
  }, [detail, props.toolReveal]);
  useEffect(() => {
    if (!returnFocus) return;
    list.current?.querySelector<HTMLElement>('[aria-pressed="true"]')?.focus({ preventScroll: true });
    setReturnFocus(false);
  }, [returnFocus]);
  const mutate = (action: () => ReturnType<typeof setWorkspaceDefaultAgent>) => {
    setPending(true);
    setFailure(undefined);
    void directory.mutate(action).catch(error => setFailure(errorMessage(error))).finally(() => setPending(false));
  };
  const ownDefault = definitionValue(draft, ['settings', 'workspace', 'default_agent']);
  const configuredDefault = string(ownDefault)
    || string(document.source_inherited?.default_agent);
  const writable = document.writable && Boolean(draft);
  const choose = (label: string, items: SearchDropdownChoice[], current: string, apply: (id: string) => void, disabled = false, value?: string) => {
    const caption = value ?? items.find(item => item.id === current)?.label ?? (current || '—');
    return <SearchDropdownField className="configuration-setting-dropdown" label={label} caption={caption} items={items}
      selected={current} focusSelected disabled={disabled} prepareSelection={props.prepareSelection} onSelect={item => apply(item.id)} />;
  };
  const edit = (path: string[], value: unknown) => {
    if (selected) props.onEdit(['agents', selected.id, ...path], value);
  };
  const resetAction = (run: () => void): FieldAction => ({ id: 'reset', label: t('configuration.agent.restoreParent'), run });
  const restore = (path: string[]) => writable && selected && selected.ownValue(path) !== undefined
    && selected.inheritedValue(path) !== undefined ? resetAction(() => edit(path, undefined)) : undefined;
  const fieldActions = (label: string, ...items: (FieldAction | undefined)[]) => {
    const actions = items.filter(action => action !== undefined);
    if (!actions.length) return null;
    const title = t('configuration.agent.fieldActions', label);
    return <TooltipButton className="configuration-actions-button configuration-agent-field-actions" type="button"
      aria-haspopup="menu" aria-label={title} tooltip={title} onClick={event => props.onFieldActions(event.currentTarget, actions)}>
      <span className="codicon codicon-ellipsis" aria-hidden="true" />
    </TooltipButton>;
  };
  const pickerField = (label: string, control: ReactNode, action?: FieldAction, hint?: string) =>
    <div className="configuration-agent-field configuration-agent-option">
      <TooltipText tooltip={hint ?? label}>{label}</TooltipText>
      {control}
      {fieldActions(label, action)}
    </div>;
  const field = (label: string, path: string[], rows = 0) => {
    const value = string(selected?.read(path));
    const file = path.at(-1)?.endsWith('_file');
    const id = fieldPrefix + path.join('.');
    return <div className="configuration-entity-field configuration-agent-field">
      <div className="configuration-agent-field-heading">
        <label htmlFor={id}>{label}</label>
        {fieldActions(label, restore(path), file && value ? {
          id: 'open', label: t('workbench.fileMenu.open'), run: () => props.onOpenInstructionFile(value),
        } : undefined)}
      </div>
      {rows ? <textarea id={id} rows={rows} disabled={!writable} value={value} onChange={event => edit(path, event.target.value)} />
        : <input id={id} disabled={!writable} value={value} onChange={event =>
          edit(path, file && !event.target.value ? null : event.target.value)} />}
    </div>;
  };
  const activeDefaultLabel = t('configuration.agent.activeDefault');
  const sourceDefaultLabel = t('configuration.agent.sourceDefault');
  const defaultPlanLabel = t('configuration.plan.agentDefault');
  const workspacePlanLabel = t('configuration.agent.effectivePlan');
  const reportLabel = t('configuration.agent.requireReport');
  const effectivePlan = nameOfPlan(active?.default_model_plan_id);
  return <section className={`configuration-entity-content configuration-plans configuration-agents${detail && selected ? ' configuration-plans-detail' : ''}`}>
    <div className="configuration-agent-defaults">
      {Boolean(props.error || failure || directoryError || models.error) && <div className="configuration-agent-problem">
        <PanelFeedback message={[props.error, failure, directoryError && errorMessage(directoryError), models.error && errorMessage(models.error)].filter(Boolean).join('\n')} />
      </div>}
      {pickerField(sourceDefaultLabel,
        choose(sourceDefaultLabel, entries.map(entry => ({ id: entry.id, label: entry.name, description: entry.id })),
          configuredDefault, id => props.onEdit(['default_agent'], id), !writable),
        writable && ownDefault !== undefined && document.source_inherited?.default_agent !== undefined
          ? resetAction(() => props.onEdit(['default_agent'], undefined)) : undefined)}
      {pickerField(activeDefaultLabel, workspaceScope ? choose(activeDefaultLabel, [
        ...(workspaceDefault?.workspace_default_override ? [{ id: '', label: t('configuration.agent.clearOverride') }] : []),
        ...(agents?.map(agent => ({ id: agent.agent_id, label: agent.name, description: agent.agent_id })) ?? []),
      ], workspaceDefault?.agent_id ?? '', id => mutate(() => setWorkspaceDefaultAgent(0, id || null, target)), pending)
        : <strong><TooltipText tooltip={workspaceDefault?.name}>{workspaceDefault?.name ?? '—'}</TooltipText></strong>, undefined, t('configuration.agent.defaultHint'))}
    </div>
    <div className="configuration-entity-columns">
      <aside className="configuration-agent-sidebar">
        <div className="configuration-directory-heading">{t('configuration.entities.agentList')} · {entries.length}</div>
        {entries.length > 1 || query ? <input className="configuration-list-search" type="search"
          aria-label={t('configuration.entities.filterAgents')} placeholder={t('configuration.entities.filterAgents')}
          value={query} onChange={event => setQuery(event.target.value)} /> : null}
        <nav ref={list} aria-label={t('configuration.entities.agentList')}>
          {matches.map(entry => <TooltipButton type="button" key={entry.id} aria-pressed={entry.id === selected?.id}
            tooltip={entry.description || entry.name} onClick={() => { props.onSelect(entry.id); setDetail(true); }}>
            <strong>{entry.name}</strong>
            {workspaceDefault?.agent_id === entry.id && <span className="codicon codicon-star-full" role="img" aria-label={activeDefaultLabel} />}
          </TooltipButton>)}
          {!matches.length && <ListFeedback kind="empty" icon="search" message={t(entries.length ? 'configuration.catalog.noMatches' : 'configuration.entities.empty')} />}
        </nav>
      </aside>
      <article>
        {!selected && props.selectedId !== undefined && <p role="status">{t('configuration.entities.definitionChanged', props.selectedId)}</p>}
        {selected && <button type="button" className="configuration-plans-back" onClick={() => { setDetail(false); setReturnFocus(true); }}>
          <span className="codicon codicon-chevron-left" aria-hidden="true" /> {t('configuration.agent.back')}
        </button>}
        {selected && <>
          <div className="configuration-definition-heading">
            <h2 ref={heading} tabIndex={-1}>{selected.name}</h2>
            <button type="button" className="configuration-actions-button" aria-haspopup="menu" aria-label={t('configuration.entities.definitionActions', selected.name)}
              onClick={event => props.onMore(selected.id, event.currentTarget)}><span className="codicon codicon-ellipsis" aria-hidden="true" /></button>
          </div>
          {field(t('configuration.entities.name'), ['name'])}
          <div className="configuration-agent-plans">
            {pickerField(defaultPlanLabel, choose(defaultPlanLabel, sourcePlans,
              string(selected.read(['model_plan_id'])), id => edit(['model_plan_id'], id), !writable,
              sourcePlans.find(plan => plan.id === selected.read(['model_plan_id']))?.label
                ?? (selected.read(['model_plan_id']) ? t('configuration.modelPicker.missingPlan') : undefined)), restore(['model_plan_id']))}
            {pickerField(workspacePlanLabel, workspaceScope ? choose(workspacePlanLabel, [
              { id: '', label: t('configuration.plan.useAgent') },
              ...(models.value?.plans.map(plan => ({ id: plan.model_plan_id, label: plan.name, description: configuredModelLabel(plan.primary) })) ?? []),
            ], active?.workspace_default_model_plan_id ?? '',
            id => mutate(() => setWorkspaceDefaultModelPlan(0, selected.id, id || null, target)), pending || !active, effectivePlan ?? undefined)
              : <strong><TooltipText tooltip={effectivePlan ?? undefined}>{effectivePlan ?? '—'}</TooltipText></strong>,
            undefined, t('configuration.plan.workspaceHint'))}
            {pickerField(t('configuration.options.reasoningEffort'), choose(
              t('configuration.options.reasoningEffort'),
              [{ id: '', label: t('configuration.entities.inherit') },
                ...['none', 'minimal', 'low', 'medium', 'high', 'xhigh', 'max'].map(value => ({
                  id: value, label: t(`configuration.reasoningEffort.${value}`),
                }))],
              string(selected.read(['model', 'reasoning_effort'])),
              id => edit(['model', 'reasoning_effort'], id || undefined), !writable),
              restore(['model', 'reasoning_effort']),
              t('configuration.options.reasoningEffortHint'))}
          </div>
          {field(t('configuration.entities.description'), ['description'], 2)}
          {workspaceScope && active
            ? <AgentToolSettings key={`${selected.id}:${props.toolReveal}`} apiPort={0} agentId={selected.id} target={target} reveal={props.toolReveal > 0} />
            : <details className="configuration-definition-details">
                <summary>{t('configuration.agent.tools')}</summary>
                <small>{t(workspaceScope ? 'configuration.agent.toolsInactive' : 'configuration.agent.toolsWorkspaceScope')}</small>
              </details>}
          <details className="configuration-definition-details">
            <summary>{t('configuration.agent.instructions')}</summary>
            {field(t('configuration.entities.systemPrompt'), ['instructions', 'system_prompt'], 5)}
            {field(t('configuration.entities.promptFile'), ['instructions', 'system_prompt_file'])}
            {field(t('configuration.agent.developerPrompt'), ['instructions', 'developer_prompt'], 5)}
            {field(t('configuration.agent.fallbackPrompt'), ['instructions', 'fallback_prompt'], 5)}
            {field(t('configuration.agent.runtimeDescription'), ['instructions', 'runtime_identity', 'description'], 5)}
            {field(t('configuration.agent.runtimeFile'), ['instructions', 'runtime_identity', 'description_file'])}
          </details>
          <details className="configuration-definition-details">
            <summary>{t('configuration.agent.advanced')}</summary>
            <div className="configuration-form-grid">
              {field(t('configuration.agent.language'), ['language'])}
              {field(t('configuration.agent.timezone'), ['timezone'])}
            </div>
            <div className="configuration-agent-field configuration-agent-field-heading">
              <label><input type="checkbox" disabled={!writable} checked={selected.read(['execution', 'require_delegated_report']) === true}
                onChange={event => edit(['execution', 'require_delegated_report'], event.target.checked)} />
                {' '}{reportLabel}
              </label>
              {fieldActions(reportLabel, restore(['execution', 'require_delegated_report']))}
            </div>
            <p><code>{selected.id}</code> · {selected.sourceKey ?? '—'}</p>
          </details>
        </>}
      </article>
    </div>
  </section>;
}
