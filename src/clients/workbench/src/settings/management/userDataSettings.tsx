import { useEffect, useState } from 'react';
import type { GatewayUserDataSourceDTO, GatewayUserDataStatusDTO } from '@backyard/protocol/json/gateway/v2/public';
import { t } from '../../../../shared/core/i18n/index.js';
import { definitionValue } from '../../../../web/src/components/settings/configurationDefinition.js';
import { userDataRequests } from '../../../../web/src/api/gateway/userData.js';
import { UserDataActions, resultLabel } from './userDataActions.js';
import { watchGatewayUserDataStatus } from '../../../../web/src/gatewayApi.js';
import { errorSummary } from '../../../../web/src/utils/errorMessage.js';
import { SearchDropdownField } from '../../../../web/src/components/overlays/SearchDropdownField.js';
import TooltipButton from '../../../../web/src/components/overlays/TooltipButton.js';
import { toAction } from '../../../upstream/src/vs/base/common/actions.js';
import type { IContextMenuService } from '../../../upstream/src/vs/platform/contextview/browser/contextView.js';
import { createManagementTargetLifecycle } from '../../workspace/managementTarget.js';
import type { SourceSettings } from '../sources/editor.js';
import { sourceDocumentPath } from '../sources/sourceOwner.js';
import { settingsCategories, type SettingsCategory } from '../categories.js';
import { categories, readUserData, remoteLabel } from './userDataDraft.js';

const local = { gateway_id: null, connection_id: null };
type Selection = GatewayUserDataSourceDTO | ReturnType<typeof readUserData>['selection'];

function sourceId(selection: Selection): string {
  return JSON.stringify([selection.gateway_id, selection.connection_id]);
}

type SharedSettingsProps = { source: SourceSettings; check: () => void; menus: IContextMenuService };

export function UserDataSettings({ openCategory, importDefinitions, ...shared }: SharedSettingsProps & {
  openCategory: (category: SettingsCategory) => void; importDefinitions: () => void;
}) {
  return <div className="settings-form-content settings-user-data">
    <div className="settings-user-data-shared">
      <h3>{t('settings.userData.sharedTitle')}</h3>
      <SharedSettings {...shared} />
    </div>
    <section className="settings-user-data-links settings-user-data-import">
      <h3>{t('configuration.sync.importTitle')}</h3>
      <p>{t('configuration.sync.importHint')}</p>
      <button type="button" onClick={importDefinitions}>
        <span>{t('configuration.sync.importAction')}</span>
        <span className="codicon codicon-arrow-right" aria-hidden="true" />
      </button>
    </section>
    <div className="settings-user-data-links settings-user-data-other">
      <h3>{t('settings.userData.otherTitle')}</h3>
      {settingsCategories.filter(({ id }) => id === 'providers' || id === 'modelPlans' || id === 'vault').map(({ id, label }) =>
        <button key={id} type="button" data-category={id} onClick={() => openCategory(id)}>
          <span>{t(label)}</span>
          <span>{t(id === 'vault' ? 'settings.userData.currentGateway' : 'settings.userData.independent')}</span>
          <span className="codicon codicon-arrow-right" aria-hidden="true" />
        </button>)}
    </div>
  </div>;
}

function SharedSettings({ source, check, menus }: SharedSettingsProps) {
  const { location, document } = source;
  const [snapshot, setSnapshot] = useState<{ status?: GatewayUserDataStatusDTO; error?: string }>();
  const [details, setDetails] = useState(false);
  const [refresh, setRefresh] = useState(0);
  const [receipts, setReceipts] = useState<Record<string, { owner: string; state: string }>>({});
  const [editError, setEditError] = useState('');
  useEffect(() => {
    const lifetime = createManagementTargetLifecycle(t('workbench.settings.reopenSource'), undefined, location);
    const invalidate = () => setSnapshot({ error: t('gateway.connections.accessChanged') });
    lifetime.signal.addEventListener('abort', invalidate);
    setSnapshot(undefined);
    if (lifetime.signal.aborted) invalidate();
    else void watchGatewayUserDataStatus(0, location, lifetime.signal, status => {
      if (!lifetime.signal.aborted) setSnapshot({ status });
    }, () => setSnapshot({ error: t('settings.userData.disconnected') })).catch(error => {
      if (!lifetime.signal.aborted) setSnapshot({ error: errorSummary(error) });
    });
    return () => {
      lifetime.signal.removeEventListener('abort', invalidate);
      lifetime.dispose();
    };
  }, [location, refresh]);

  let draft: ReturnType<typeof readUserData>;
  try {
    const overrides = definitionValue(source.readDraft(), sourceDocumentPath(location, ['user_data']));
    draft = readUserData(overrides, document.source_inherited?.user_data, document.source_effective?.user_data);
  } catch (error) {
    return <p className="bkyd-error-notice" role="alert">{errorSummary(error)}</p>;
  }
  const status = snapshot?.status;
  const writable = document.writable;
  const owner = location.gateway_id;
  // 来源目录属于正在编辑的 Gateway，不能使用顶栏的入口目录。
  const remotes = status?.directory?.items.filter(item => item.connection_kind !== 'local') ?? [];
  const choices = [{ id: sourceId(local), value: local, label: t('settings.userData.local') },
    ...remotes.map(item => {
      const value = { gateway_id: item.gateway_id, connection_id: item.gateway_connection_id ?? null };
      return { id: sourceId(value), value, label: remoteLabel(item, remotes),
        description: item.status && t(`gateway.connections.status.${item.status}`) };
    })];
  const label = (selection: Selection) => choices.find(item => item.id === sourceId(selection))?.label
    ?? (selection.gateway_id === owner && !selection.connection_id ? t('settings.userData.local')
      : !selection.connection_id ? remotes.find(item => item.gateway_id === selection.gateway_id)?.name
        ?? t('settings.userData.implicit') : t('settings.userData.unlisted'));
  const selected = sourceId(draft.selection);
  const active = status?.source;
  const destination = active?.gateway_id ?? owner;
  const routes = status?.directory?.items.filter(item => item.gateway_id === destination &&
    (!active?.connection_id || item.gateway_connection_id === active.connection_id));
  const route = routes?.length === 1 ? routes[0] : undefined;
  const bound = active && selected === sourceId(active) && (!active.gateway_id || route?.status === 'connected');
  const actions = (kind: typeof categories[number] | 'import') => {
    if (!bound || !status) return null;
    const resources = (kind === 'import' ? categories : [kind]).map(key => status[key]);
    // 尚未消费的 Skill 没有观察快照，按需读取由资源 owner 重新判权。
    if (!resources.some(resource => resource?.enabled) || resources.some(resource => resource?.enabled && !resource.readable && resource.state !== 'pending')) return null;
    const identity = JSON.stringify([destination, status.directory?.instance_id, route?.gateway_connection_id,
      route?.registration_id, route?.generation, resources.map(r => r?.enabled)]);
    return <UserDataActions key={identity} kind={kind} owner={label(active)} check={check}
      api={userDataRequests(location, destination, route?.gateway_connection_id)}
      record={(id, state) => setReceipts(previous => ({ ...previous, [id]: { owner: destination, state } }))} />;
  };
  const edit = (path: string[], value: unknown) => {
    try { check(); source.editPath(['user_data', ...path], value); setEditError(''); }
    catch (error) { setEditError(errorSummary(error)); }
  };
  const reset = (name: string, path: string[]) => <button type="button" className="settings-management-form-button"
    aria-label={t('settings.userData.reset', name)} disabled={!writable}
    onClick={() => edit(path, undefined)}>{t('configuration.entities.inherit')}</button>;
  const sourceLabel = t('settings.userData.source');
  const remote = draft.selection.gateway_id !== null;
  const changed = active && selected !== sourceId(active);
  const impact = t('settings.userData.impact');
  const showMenu = (anchor: HTMLElement | { x: number; y: number }) => menus.showContextMenu({
    getAnchor: () => anchor,
    getActions: () => [
      ...(remote ? [toAction({ id: 'userData.local', label: t('settings.userData.returnLocal'), enabled: writable,
        run: () => edit(['shared_source'], local) })] : []),
      ...(draft.overridden ? [toAction({ id: 'userData.inherit', label: t('settings.userData.reset', sourceLabel), enabled: writable,
        run: () => edit(['shared_source'], undefined) })] : []),
      toAction({ id: 'userData.refresh', label: t('gateway.common.refresh'), run: () => setRefresh(n => n + 1) }),
    ],
  });
  const identity = (selection: Selection) => [selection.gateway_id ?? owner,
    selection.gateway_id && (selection.connection_id ?? t('settings.userData.implicit')),
    selection.gateway_id && !selection.connection_id && active && sourceId(selection) === sourceId(active) && route?.gateway_connection_id,
  ].filter(Boolean).join(' · ');
  return <>
    {!writable && <p>{t('settings.editor.currentSourceReadOnly')}</p>}
    <div className="settings-user-data-source" onContextMenu={event => {
      event.preventDefault(); event.stopPropagation();
      showMenu({ x: event.clientX, y: event.clientY });
    }}>
      <div className="settings-user-data-caption">
        <strong>{sourceLabel}</strong>
        <TooltipButton type="button" className="codicon codicon-info" aria-label={t('settings.userData.details')}
          tooltip={impact} aria-expanded={details} onClick={() => setDetails(!details)} />
      </div>
      <div className="settings-user-data-picker">
        <SearchDropdownField label={sourceLabel} searchLabel={t('workbench.managementTarget.search')}
          items={choices} selected={selected} caption={label(draft.selection)} disabled={!writable}
          onSelect={choice => edit(['shared_source'], choice.value)} />
        <TooltipButton type="button" className="codicon codicon-ellipsis" aria-haspopup="menu"
          aria-label={t('settings.userData.more')} tooltip={t('settings.userData.more')} onClick={event => showMenu(event.currentTarget)} />
      </div>
      {active && <span role="status">{changed ? t('settings.userData.active', label(active)) : t('settings.userData.applied')}</span>}
    </div>
    {changed && !details && <p>{impact}</p>}
    {details && <div className="settings-user-data-details">
      <p>{impact}</p>
      <div>{t('settings.userData.configuring', owner)}</div>
      <div>{sourceLabel} · {identity(draft.selection)}</div>
      {changed && <div>{t('settings.userData.active', identity(active))}</div>}
    </div>}
    {editError && <p className="bkyd-error-notice" role="alert">{editError}</p>}
    {snapshot?.error && <p className="bkyd-error-notice" role="alert">{snapshot.error}</p>}
    {document.edit?.source_saved && <p>{t('plugins.sourceSaved')}</p>}
    {!snapshot && <p role="status">{t('gateway.diagnostics.loading')}</p>}
    <p>{t('settings.userData.historyDisclosure')}</p>
    {draft.switches.map(({ category, enabled, overridden }) => {
      const name = t(`settings.userData.${category}`);
      const current = status?.[category];
      return <section key={category}>
        <div className="settings-user-data-row">
          <label><input type="checkbox" checked={enabled} disabled={!writable}
            onChange={event => edit([category, 'enabled'], event.target.checked)} />{name}</label>
          {current && <span>{t(`settings.userData.state.${current.state}`)}
            {current.readable && !current.writable && t('settings.editor.readOnlySuffix')}</span>}
          {overridden && reset(name, [category, 'enabled'])}
        </div>
        {current?.reason && <p>{current.reason}</p>}
        {actions(category)}
      </section>;
    })}
    {active?.gateway_id && actions('import')}
    {Object.entries(receipts).map(([id, result]) => <details key={id} className="settings-user-data-receipt">
      <summary>{resultLabel(result.state)}</summary>
      {t('settings.userData.receipt', result.owner, id, resultLabel(result.state))}
    </details>)}
  </>;
}
