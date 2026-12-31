import { IInstantiationService } from '../../../upstream/src/vs/platform/instantiation/common/instantiation.js';
import { useEffect, useState, useSyncExternalStore } from 'react';
import { t } from '../../../../shared/core/i18n/index.js';
import messages from '../../../../shared/core/i18n/messages/en.json';
import { EditorPane } from '../../../upstream/src/vs/workbench/browser/parts/editor/editorPane.js';
import { EditorInput } from '../../../upstream/src/vs/workbench/common/editor/editorInput.js';
import { EditorExtensions, type IEditorOpenContext } from '../../../upstream/src/vs/workbench/common/editor.js';
import { EditorPaneDescriptor, type IEditorPaneRegistry } from '../../../upstream/src/vs/workbench/browser/editor.js';
import { SyncDescriptor } from '../../../upstream/src/vs/platform/instantiation/common/descriptors.js';
import { Registry } from '../../../upstream/src/vs/platform/registry/common/platform.js';
import type { IEditorOptions } from '../../../upstream/src/vs/platform/editor/common/editor.js';
import { IEditorGroup } from '../../../upstream/src/vs/workbench/services/editor/common/editorGroupsService.js';
import { IEditorService } from '../../../upstream/src/vs/workbench/services/editor/common/editorService.js';
import { ITelemetryService } from '../../../upstream/src/vs/platform/telemetry/common/telemetry.js';
import { IThemeService } from '../../../upstream/src/vs/platform/theme/common/themeService.js';
import { IStorageService } from '../../../upstream/src/vs/platform/storage/common/storage.js';
import { Action2, MenuId, registerAction2 } from '../../../upstream/src/vs/platform/actions/common/actions.js';
import type { ServicesAccessor } from '../../../upstream/src/vs/platform/instantiation/common/instantiation.js';
import type { Dimension } from '../../../upstream/src/vs/base/browser/dom.js';
import type { CancellationToken } from '../../../upstream/src/vs/base/common/cancellation.js';
import { ReactSurface } from '../../react/surface.js';
import { workspaceContext } from '../../workspace/workspaceContext.js';
import { managementGateway } from '../../workspace/managementTarget.js';
import { ThreadInput, threadOpenOptions } from '../../sessions/threadInput.js';
import { workspaceRequestKey, type GatewayRequestTarget, type GatewayWorkspaceRequestTarget } from '../../../../web/src/api/workspaceIdentity.js';
import { getSession, getSessionMainThread } from '../../../../web/src/api/session/sessions.js';
import { readUsageDetails, type UsageFilter } from '../../../../web/src/api/providerUsage.js';
import { useProviderUsage } from '../../../../web/src/hooks/useProviderUsage.js';
import { usageAmounts, usageDates, usageUnit } from '../../../../web/src/state/providerUsage.js';
import { errorMessage } from '../../../../web/src/utils/errorMessage.js';
import { UsageCosts, UsagePerformance } from '../../../../web/src/components/settings/ProviderUsageMetrics.js';
import { SearchDropdownField } from '../../../../web/src/components/overlays/SearchDropdownField.js';
import type { ProviderUsageDetailsDTO, UsageAttempt } from '@backyard/protocol/json/workspace/v2/public';
import styles from './providerUsage.css?text';

type Tab = 'costs' | 'performance' | 'details';

export class ProviderUsageInput extends EditorInput {
  static readonly ID = 'backyard.editor.providerUsage';
  readonly resource = undefined;
  filter: UsageFilter;
  tab: Tab = 'costs';
  constructor(readonly target: GatewayRequestTarget, provider?: { provider_id: string; provider_source: string }) {
    super();
    this.filter = { ...usageDates(provider ? 'month' : 'year'), workspace_id: target.workspace_id, ...provider };
  }
  get typeId() { return ProviderUsageInput.ID; }
  override getName() { return t('usage.title'); }
  override getDescription() { return this.target.gateway_id; }
}

class ProviderUsagePane extends EditorPane {
  static readonly ID = 'backyard.providerUsagePane';
  private container!: HTMLElement;
  private surface?: ReactSurface;
  constructor(group: IEditorGroup, @ITelemetryService telemetry: ITelemetryService, @IThemeService themes: IThemeService,
    @IStorageService storage: IStorageService, @IInstantiationService private readonly instantiation: IInstantiationService,
    @IEditorService private readonly editors: IEditorService) { super(ProviderUsagePane.ID, group, telemetry, themes, storage); }
  protected override createEditor(parent: HTMLElement) {
    this.container = parent.ownerDocument.createElement('section');
    this.container.className = 'provider-usage-editor';
    parent.append(this.container);
  }
  override async setInput(input: ProviderUsageInput, options: IEditorOptions | undefined, context: IEditorOpenContext, token: CancellationToken) {
    this.clearInput();
    await super.setInput(input, options, context, token);
    if (token.isCancellationRequested || this.input !== input) return;
    this.surface = this.instantiation.createInstance(ReactSurface, this.container, [styles], undefined);
    this.surface.render(<ProviderUsage input={input} editors={this.editors} />);
  }
  override layout(size: Dimension) { this.container.style.height = size.height + 'px'; }
  override focus() { this.surface?.focus('.provider-usage button'); }
  override clearInput() { this.surface?.dispose(); this.surface = undefined; super.clearInput(); }
  override dispose() { this.clearInput(); super.dispose(); }
}

Registry.as<IEditorPaneRegistry>(EditorExtensions.EditorPane).registerEditorPane(
  EditorPaneDescriptor.create(ProviderUsagePane, ProviderUsagePane.ID, t('usage.title')), [new SyncDescriptor(ProviderUsageInput)]);

registerAction2(class extends Action2 {
  constructor() { super({ id: 'backyard.gateway.providerUsage', title: { value: t('usage.annual'), original: messages['usage.annual'] },
    f1: true, menu: [{ id: MenuId.GlobalActivity, group: '2_configuration', order: 8 }] }); }
  async run(accessor: ServicesAccessor) {
    const editors = accessor.get(IEditorService);
    await workspaceContext.ensureGatewayReady();
    const { gateway_id, gateway_connection_id } = managementGateway('settings');
    await editors.openEditor(new ProviderUsageInput({ gateway_id, gateway_connection_id: gateway_connection_id ?? undefined }), { pinned: true });
  }
});

function ProviderUsage({ input, editors }: { input: ProviderUsageInput; editors: IEditorService }) {
  const { target } = input;
  const [filter, setFilter] = useState(input.filter);
  const [tab, setTab] = useState(input.tab);
  const { data, error, refresh } = useProviderUsage(target, filter);
  const { workspaces, error: directoryError } = useSyncExternalStore(workspaceContext.subscribe, workspaceContext.getSnapshot);
  const known = new Map(workspaces.filter(item => item.gateway_id === target.gateway_id).map(item => [item.workspace_id, item]));
  const update = (patch: Partial<UsageFilter>) => setFilter(input.filter = { ...filter, ...patch });
  const sources = data?.sources.filter(source => !filter.workspace_id || source.workspace_id === filter.workspace_id) ?? [];
  const selected = filter.workspace_id && known.get(filter.workspace_id);
  const metrics = data?.metrics;
  const choose = (key: string, current: string | undefined, items: string[], apply: (value?: string) => void, label = (value: string) => value) => {
    const choices = new Set(items);
    if (current) choices.add(current);
    return <label>{t(`usage.${key}`)}<SearchDropdownField label={t(`usage.${key}`)} selected={current ?? ''}
      fixed={[{ id: '', label: t('usage.all') }]} items={Array.from(choices, id => ({ id, label: label(id) }))}
      onSelect={item => apply(item.id || undefined)} /></label>;
  };
  const pair = (first: string, second?: string | null) => JSON.stringify([first, second ?? '']);
  const provider = filter.provider_id && pair(filter.provider_id, filter.provider_source);
  const credential = filter.credential_ref === undefined ? undefined : pair(filter.credential_ref, filter.credential_version);
  const sourceName = (id: string) => known.has(id) ? known.get(id)!.name + ' · ' + id : id;
  const removed = new Set(data?.sources.filter(source => source.removed).map(source => source.workspace_id));
  const workspaceLabel = (id: string) => sourceName(id) + (removed.has(id) ? ' · ' + t('usage.removed') : '');
  return <main className="provider-usage">
    <header><h2>{t('usage.title')}</h2><span>{target.gateway_id} {target.gateway_connection_id}</span>
      <button onClick={refresh}>{t('usage.refresh')}</button></header>
    <div className="usage-ranges">
      {(['today', 'week', 'month', 'year'] as const).map(range => <button key={range} onClick={() => update(usageDates(range))}>{t(`usage.${range}`)}</button>)}
      <button onClick={() => {
        const year = Number(filter.start_day.slice(0, 4)) - 1;
        update({ start_day: year + '-01-01', end_day: year + '-12-31' });
      }} disabled={!filter.start_day}>{t('usage.previous')}</button>
      <label>UTC <input type="date" aria-label={t('usage.from')} value={filter.start_day} onChange={event => update({ start_day: event.target.value })} /></label>
      <input type="date" aria-label={t('usage.to')} value={filter.end_day} onChange={event => update({ end_day: event.target.value })} />
    </div>
    <div className="usage-filters">
      {choose('provider', provider, data?.providers.map(item => pair(item.provider_id, item.provider_source)) ?? [], value => {
        const [provider_id, provider_source] = value ? JSON.parse(value) as string[] : [];
        update({ provider_id, provider_source });
      }, value => (JSON.parse(value) as string[]).join(' · '))}
      {choose('workspace', filter.workspace_id, data?.sources.map(item => item.workspace_id) ?? [], workspace_id => update({ workspace_id }), workspaceLabel)}
      {choose('model', filter.model, data?.models ?? [], model => update({ model }))}
      {choose('purpose', filter.purpose, data?.purposes ?? [], purpose => update({ purpose }))}
      {choose('credential', credential, data?.credentials.map(item => pair(item.credential_ref ?? '', item.credential_version)) ?? [], value => {
        const [credential_ref, credential_version] = value ? JSON.parse(value) as string[] : [];
        update({ credential_ref, credential_version });
      }, value => (JSON.parse(value) as string[]).filter(Boolean).join(' · ') || t('usage.unidentified'))}
    </div>
    <nav>{(['costs', 'performance', 'details'] as const).map(item => <button key={item} aria-pressed={tab === item}
      onClick={() => setTab(input.tab = item)}>{t(`usage.${item}`)}</button>)}</nav>
    {error ? <p role="alert">{error}</p> : !data ? <p role="status">{t('usage.loading')}</p> : <>
      <h3>{metrics?.attempts ? t('usage.attempts', metrics.attempts) : t('usage.noRecords')}</h3>
      {sources.length ? <details>
        <summary>{t('usage.sync', sources.length, sources.reduce((last, item) => item.synced_at > last ? item.synced_at : last, ''),
          sources.filter(item => item.pending || item.has_gap || item.started_at.slice(0, 10) > filter.start_day).length)}</summary>
        {sources.map(item => <p key={item.workspace_id}>{workspaceLabel(item.workspace_id)} · {t('usage.interval', item.started_at, item.synced_at)}
          {item.has_gap && ' · ' + t('usage.gap')}{item.pending && ' · ' + t('usage.unsettled')}{item.closed && ' · ' + t('usage.closed')}</p>)}
      </details> : <p>{t('usage.noCoverage')}</p>}
      {tab === 'costs' && !!metrics?.attempts && <UsageCosts metrics={metrics} data={data} />}
      {tab === 'performance' && !!metrics?.attempts && <UsagePerformance metrics={metrics} />}
      {tab === 'details' && (!filter.workspace_id ? <p>{t('usage.selectWorkspace')}</p>
        : removed.has(filter.workspace_id) ? <p>{t('usage.removedDetails')}</p>
        : directoryError || !selected || selected.status !== 'ready' ? <p>{directoryError || t('usage.offline')}</p>
        : <UsageDetails key={JSON.stringify(filter)} target={{ ...target, workspace_id: filter.workspace_id }}
          filter={filter} snapshot={data} editors={editors} />)}
    </>}
  </main>;
}

function UsageDetails({ target, filter, editors, snapshot }: {
  target: GatewayWorkspaceRequestTarget; filter: UsageFilter; editors: IEditorService; snapshot: object;
}) {
  const [page, setPage] = useState<ProviderUsageDetailsDTO>();
  const [cursors, setCursors] = useState<string[]>([]);
  const [error, setError] = useState<string>();
  const [opening, setOpening] = useState<AbortController>();
  useEffect(() => {
    const controller = new AbortController();
    setPage(undefined);
    setError(undefined);
    void readUsageDetails(target, filter, controller.signal, cursors.at(-1)).then(
      result => { if (!controller.signal.aborted) setPage(result); },
      cause => { if (!controller.signal.aborted) setError(errorMessage(cause)); });
    return () => controller.abort();
  }, [snapshot, cursors]);
  useEffect(() => () => opening?.abort(), [opening]);
  const open = async (item: UsageAttempt) => {
    if (!item.session_id || opening) return;
    const controller = new AbortController();
    setOpening(controller);
    setError(undefined);
    try {
      const workspaceKey = workspaceRequestKey(target);
      const session = await getSession(0, item.session_id, workspaceKey, { signal: controller.signal });
      if (session.workspace_id !== target.workspace_id || session.session_id !== item.session_id || session.archived_at)
        throw new Error(t('usage.noSession'));
      const threadId = item.thread_id ?? (await getSessionMainThread(0, item.session_id, target)).thread_id;
      controller.signal.throwIfAborted();
      await editors.openEditor(new ThreadInput({ gatewayId: target.gateway_id, workspaceId: target.workspace_id,
        gatewayConnectionId: target.gateway_connection_id, workspaceKey, sessionId: item.session_id, threadId,
        title: session.title }), threadOpenOptions(target.gateway_connection_id, { pinned: true }));
    } catch (cause) {
      if (!controller.signal.aborted) setError(t('usage.noSession') + ' · ' + errorMessage(cause));
    } finally {
      if (!controller.signal.aborted) setOpening(undefined);
    }
  };
  return <>
    <p>{t('usage.retention')}</p>
    {error && <p role="alert">{error}</p>}
    {!page && !error && <p role="status">{t('usage.loading')}</p>}
    {page && !page.items.length && <p>{t('usage.noDetails')}</p>}
    {page?.items.map(item => <article key={item.attempt_id}>
      <header><strong>{item.model}</strong>{item.status} · {item.started_at}
        {item.session_id && <button disabled={!!opening} onClick={() => void open(item)}>{t('usage.openSession')}</button>}
      </header>
      <p>{[item.provider_id, item.provider_source, item.purpose, item.credential_ref ?? t('usage.unidentified'), item.credential_version,
        item.retry && t('usage.retry'), item.fallback && t('usage.fallback')].filter(Boolean).join(' · ')}</p>
      <p>{[...Object.entries(item.quantities).map(([key, value]) => usageUnit(key) + ' ' + value),
        Object.keys(item.upstream).length && t('usage.upstream') + ' ' + usageAmounts(item.upstream),
        Object.keys(item.reference).length && t('usage.reference') + ' ' + usageAmounts(item.reference),
        item.first_output_ms != null && t('usage.first') + ' ' + item.first_output_ms + ' ms',
        item.elapsed_ms != null && t('usage.elapsed') + ' ' + item.elapsed_ms + ' ms'].filter(Boolean).join(' · ')}</p>
    </article>)}
    <nav>
      {!!cursors.length && <button onClick={() => setCursors(cursors.slice(0, -1))}>{t('usage.back')}</button>}
      {page?.next_cursor && <button onClick={() => setCursors([...cursors, page.next_cursor!])}>{t('usage.next')}</button>}
    </nav>
  </>;
}
