import PanelFeedback from '../../feedback/PanelFeedback.js';
import { useCallback, useContext, useEffect, useRef, useState } from 'react';
import { t } from '../../../../../shared/core/i18n/index.js';
import { onGatewayTokenInvalidated } from '../../../api/http';
import { listGatewayManagementTargets, watchGatewayManagementTargets, updateRemoteGatewayConnection,
  addRemoteGatewayConnection, reconnectRemoteGatewayConnection, removeRemoteGatewayConnection, updateReverseGatewayAccess } from '../../../gatewayApi';
import type { AddRemoteGatewayConnectionRequest, GatewayWorkspace, GatewayWorkspaceList } from '../../../types/backend';
import type { GatewayManagementDirectoryDTO } from '@backyard/protocol/json/gateway/v2/public';
import { errorDiagnostic, errorMessage } from '../../../utils/errorMessage';
import { failureSummary } from '../../../../../shared/core/failurePresentation';
import { ComposerDiagnosticsContext } from '../../composer/ComposerDiagnosticsContext';
import { useWarmConfirm } from '../../shell/WarmConfirmProvider';
import { GatewayConnectionEditor } from './GatewayConnectionEditor';

export interface ConnectionMenuAction { id: string; label: string; enabled: boolean; run: () => void; }
interface GatewayConnectionsPanelProps {
  apiPort: number; gatewayId: string; workspaces: GatewayWorkspace[]; revision: number;
  reveal?: { id: string };
  adding: boolean; onCloseAdd: () => void;
  mutateWorkspaceDirectory: (operation: () => Promise<GatewayWorkspaceList>, signal: AbortSignal, replaceMissingActive?: boolean) => Promise<void>;
  refreshWorkspaceDirectory: () => Promise<void>;
  onOpenConfiguration: () => Promise<void>; onOpenLogs: (id: string) => void;
  onShowActions: (anchor: HTMLElement, actions: ConnectionMenuAction[]) => void;
}

/** 编辑草稿属于当前 Pane；业务目录只消费原 registry 的完整快照。 */
export default function GatewayConnectionsPanel({ apiPort, gatewayId, workspaces, revision, reveal, adding, onCloseAdd,
  mutateWorkspaceDirectory, refreshWorkspaceDirectory, onOpenConfiguration, onOpenLogs, onShowActions,
}: GatewayConnectionsPanelProps) {
  const confirm = useWarmConfirm(), diagnostics = useContext(ComposerDiagnosticsContext);
  const [directory, setDirectory] = useState<GatewayManagementDirectoryDTO>();
  const [error, setError] = useState<string>();
  const [busy, setBusy] = useState(false);
  const [selected, setSelected] = useState(reveal?.id);
  const [editing, setEditing] = useState(false);
  const [formVersion, setFormVersion] = useState(0);
  const [compactDetail, setCompactDetail] = useState(Boolean(reveal));
  const [scope, setScope] = useState<AbortController>();
  const report = useRef(diagnostics); report.current = diagnostics;
  const accept = useCallback((next: GatewayManagementDirectoryDTO) => {
    if (next.local_gateway_id !== gatewayId) throw new Error(t('gateway.connections.ownerMismatch'));
    setDirectory(current => current && current.instance_id === next.instance_id && current.sequence > next.sequence ? current : next);
  }, [gatewayId]);
  const load = useCallback(async () => {
    if (!scope || scope.signal.aborted) return;
    const next = await listGatewayManagementTargets(apiPort, scope.signal);
    if (!scope.signal.aborted) accept(next);
  }, [apiPort, scope, accept]);
  useEffect(() => {
    const controller = new AbortController(); setScope(controller);
    const release = onGatewayTokenInvalidated(apiPort, reason => { if (reason === 'refresh') return; controller.abort(); setDirectory(undefined); setError(t('gateway.connections.accessChanged')); });
    void watchGatewayManagementTargets(apiPort, next => { if (!controller.signal.aborted) accept(next); }, controller.signal).catch(cause => {
      if (!controller.signal.aborted) { setError(errorMessage(cause)); report.current(errorDiagnostic(cause)); }
    });
    return () => { release(); controller.abort(); };
  }, [apiPort, accept]);
  const previousRevision = useRef(revision);
  useEffect(() => {
    if (!reveal) return;
    setSelected(reveal.id);
    setCompactDetail(true);
    setEditing(false);
  }, [reveal]);
  useEffect(() => {
    if (previousRevision.current === revision) return;
    previousRevision.current = revision; setError(undefined);
    void load().catch(cause => { if (scope && !scope.signal.aborted) setError(errorMessage(cause)); });
  }, [revision, load, scope]);
  const targets = directory?.items.filter(item => item.connection_kind === 'remote_gateway');
  const target = targets?.find(item => item.gateway_connection_id === selected) ?? (!selected ? targets?.[0] : undefined);
  const connectionId = target?.gateway_connection_id ?? (editing ? selected : undefined);
  const members = connectionId ? workspaces.filter(item => item.remote_gateways.some(remote => remote.gateway_connection_id === connectionId)) : [];
  const navigate = (id: string) => { onCloseAdd(); setEditing(false); setSelected(id); setCompactDetail(true); setError(undefined); };
  const run = async (operation: (signal: AbortSignal) => Promise<unknown>) => {
    if (!scope || scope.signal.aborted || busy) return;
    setBusy(true); setError(undefined);
    let failure: string | undefined;
    try { await operation(scope.signal); } catch (cause) {
      failure = errorMessage(cause); diagnostics(errorDiagnostic(cause));
      // 写入失败才补读目录；成功结果由响应和原 registry 事件更新。
      try { await load(); } catch (readError) { failure += `\n${errorMessage(readError)}`; diagnostics(errorDiagnostic(readError)); }
    }
    if (!scope.signal.aborted) { if (failure) setError(failure); setBusy(false); }
  };
  const rePair = target?.actions.includes('re_pair');
  const reconnect = async () => {
    if (!target || !connectionId) return;
    const revision = rePair ? target.configuration_revision : undefined;
    if (rePair && (!revision || !await confirm({
      title: t('gateway.connections.rePair'), message: t('gateway.connections.rePairDetail', target.name, target.gateway_id),
      confirmText: t('gateway.connections.rePair'),
    }))) return;
    await run(signal => mutateWorkspaceDirectory(() => reconnectRemoteGatewayConnection(apiPort, connectionId, revision), signal));
  };
  const decideReverseAccess = (allowed: boolean) => {
    const accessRevision = target?.reverse_access_revision;
    if (!connectionId || !accessRevision) return;
    void run(async signal => {
      const next = await updateReverseGatewayAccess(apiPort, connectionId, accessRevision, allowed, signal);
      if (!signal.aborted) accept(next);
    });
  };
  const remove = async () => {
    if (!target || !connectionId) return;
    const accepted = await confirm({ title: t('gateway.connections.removeTitle'), message: t('gateway.connections.removeDetail', target.name, target.gateway_id),
      confirmText: t('gateway.connections.remove'), danger: true });
    if (accepted && scope && !scope.signal.aborted) await run(async () => {
      await mutateWorkspaceDirectory(() => removeRemoteGatewayConnection(apiPort, connectionId), scope.signal, true);
      if (!scope.signal.aborted) { setSelected(undefined); setCompactDetail(false); }
    });
  };
  const save = async (name: string, connection: AddRemoteGatewayConnectionRequest | undefined, expectedRevision?: string) => {
    if (!scope || scope.signal.aborted) return;
    setError(undefined);
    try {
      if (adding) {
        if (!connection) throw new Error(t('gateway.connection.selectSshConnection'));
        await mutateWorkspaceDirectory(() => addRemoteGatewayConnection(apiPort, { ...connection, name }), scope.signal);
        if (!scope.signal.aborted) { onCloseAdd(); setCompactDetail(false); }
      } else {
        if (!connectionId || !expectedRevision) throw new Error(t('gateway.connections.ownerUnavailable'));
        const result = await updateRemoteGatewayConnection(apiPort, connectionId, { name, connection: connection ? { ...connection, name: connection.name ?? undefined } : undefined, expected_revision: expectedRevision });
        if (scope.signal.aborted) return;
        accept(result); setEditing(false);
        if (connection) {
          try { await refreshWorkspaceDirectory(); } catch (cause) {
            if (!scope.signal.aborted) { setError(t('gateway.workspace.remoteGatewayConnectedButSyncFailed', errorMessage(cause))); diagnostics(errorDiagnostic(cause)); }
          }
        }
      }
    } catch (failure) {
      if (scope && !scope.signal.aborted) await load().catch(cause => { diagnostics(errorDiagnostic(cause)); });
      throw failure;
    }
  };
  const menu = (anchor: HTMLElement) => {
    const actions: ConnectionMenuAction[] = [
      { id: 'logs', label: t('gateway.connections.openLogs'), enabled: !!connectionId, run: () => onOpenLogs(connectionId!) },
      { id: 'configuration', label: t('gateway.connections.openConfiguration'), enabled: true,
        run: () => { void onOpenConfiguration().catch(cause => setError(errorMessage(cause))); } },
    ];
    if (target?.source_owner === 'manual') actions.push({ id: 'remove', label: t('gateway.connections.remove'), enabled: !busy, run: () => void remove() });
    if (target?.source_owner === 'manual') actions.unshift({ id: 'enabled', label: t(target.enabled ? 'gateway.connections.disable' : 'gateway.connections.enable'), enabled: !busy,
      run: () => void run(async signal => {
        const result = await updateRemoteGatewayConnection(apiPort, connectionId!, { name: target.name, expected_revision: target.configuration_revision!, enabled: !target.enabled, connection: undefined });
        if (signal.aborted) return;
        accept(result);
        await refreshWorkspaceDirectory();
      }) });
    onShowActions(anchor, actions);
  };
  return <section className={`gateway-connections-master${adding || editing || compactDetail ? ' is-detail' : ''}`} aria-busy={busy}>
    {error && (directory ? <div className="gateway-directory-problem"><PanelFeedback message={failureSummary(error)} /></div>
      : <p className="failure-summary bkyd-error-notice" role="alert">{failureSummary(error)}</p>)}
    <div className="gateway-connections-layout">
      <div className="gateway-connections-list" aria-label={t('gateway.control.remoteGateways')}>
        {!directory && !error ? <p role="status">{t('gateway.connections.loading')}</p> : null}
        {targets?.map(item => <button type="button" key={item.gateway_connection_id} aria-pressed={!adding && target === item}
          disabled={busy || editing || adding} onClick={() => navigate(item.gateway_connection_id!)}>
          <span className="codicon codicon-remote" aria-hidden="true" />
          <span><strong title={item.name}>{item.name}</strong><small title={item.ssh_config_host || `${item.username}@${item.host}`}>{item.ssh_config_host || `${item.username}@${item.host}`}</small></span>
          <span className={`codicon codicon-${item.status === 'connected' ? 'pass' : item.status === 'blocked' ? 'error' : item.status === 'connecting' || item.status === 'reconnecting' ? 'loading codicon-modifier-spin' : 'circle-slash'}`}
            role="img" aria-label={t(`gateway.connections.status.${item.status}`)} />
        </button>)}
        {targets?.length === 0 ? <p>{t('gateway.control.noRemoteConnections')}</p> : null}
      </div>
      <div className="gateway-connection-detail">
        {target || adding || editing ? <>
          <div className="gateway-connection-detail-heading">
            <button type="button" className="gateway-connections-back" disabled={busy || editing || adding} onClick={() => setCompactDetail(false)} aria-label={t('gateway.connection.back')}><span className="codicon codicon-arrow-left" /></button>
            <h3>{adding ? t('gateway.connection.addSsh') : target?.name ?? t('gateway.connections.edit')}</h3>
            {!adding && !editing && target?.connection_error && <PanelFeedback message={failureSummary(target.connection_error)} />}
            {!adding && !editing ? <button type="button" data-user-only="" className="resource-icon-button" aria-label={t('gateway.connections.moreActions')} onClick={event => menu(event.currentTarget)}><span className="codicon codicon-ellipsis" /></button> : null}
          </div>
          {scope && (adding || editing) ? <GatewayConnectionEditor key={adding ? `new-${formVersion}` : `${connectionId}-${formVersion}`} apiPort={apiPort}
            existing={adding ? undefined : target} signal={scope.signal} onSave={save}
            onCancel={() => { onCloseAdd(); setEditing(false); }} onReload={() => setFormVersion(value => value + 1)} /> : target ? <>
            <p className={`gateway-status gateway-connection-status status-${target.status}`}>{target.enabled === false ? t('gateway.connections.disabled') : t(`gateway.connections.status.${target.status}`)}</p>
            <dl className="gateway-connection-facts">
              <div><dt>{t('gateway.connection.sshHost')}</dt><dd>{target.ssh_config_host ? <>{target.ssh_config_host}<small>{target.username}@{target.host}:{target.port}</small></> : `${target.username}@${target.host}:${target.port}`}</dd></div>
              <div><dt>{t('gateway.connection.remoteGatewayPort')}</dt><dd>{target.remote_gateway_port}</dd></div>
              <div><dt>{t('gateway.connections.workspaces')}</dt><dd>{members.length ? <ul>{members.map(item => <li key={item.workspace_id}>{item.name}</li>)}</ul> : t('gateway.connections.noWorkspaces')}</dd></div>
              <div><dt>{t('gateway.reverseAccess.label')}</dt><dd>{t(`gateway.reverseAccess.status.${target.reverse_access_status ?? 'unconfirmed'}`)}</dd></div>
            </dl>
            <div className="gateway-connection-form-actions">
              <button type="button" disabled={busy || (rePair ? !target.configuration_revision : !target.actions.includes('reconnect'))}
                data-user-only={rePair ? "" : undefined} onClick={() => void reconnect()}>{t(rePair ? 'gateway.connections.rePair' : 'gateway.control.reconnect')}</button>
              {target.source_owner === 'manual' ? <button type="button" disabled={busy} onClick={() => { setSelected(connectionId); setEditing(true); }}>{t('gateway.connections.edit')}</button>
                : <button type="button" data-user-only="" onClick={() => void onOpenConfiguration().catch(cause => setError(errorMessage(cause)))}>{t('gateway.connections.openConfiguration')}</button>}
              {target.reverse_access_revision && target.reverse_access_status !== 'allowed' && target.enabled !== false
                ? <button type="button" disabled={busy} data-user-only="" onClick={() => decideReverseAccess(true)}>{t('gateway.reverseAccess.allow')}</button> : null}
              {target.reverse_access_status === 'pending' || target.reverse_access_status === 'allowed'
                ? <button type="button" disabled={busy} data-user-only="" onClick={() => decideReverseAccess(false)}>
                  {t(target.reverse_access_status === 'pending' ? 'gateway.reverseAccess.deny' : 'gateway.reverseAccess.revoke')}</button> : null}
            </div>
            <details className="gateway-connection-identity"><summary>{t('gateway.connections.details')}</summary><dl className="gateway-connection-facts">
              <div><dt>Gateway ID</dt><dd>{target.gateway_id}</dd></div><div><dt>{t('gateway.connections.connectionId')}</dt><dd>{connectionId}</dd></div>
              <div><dt>{t('gateway.connections.source')}</dt><dd>{t(target.source_owner === 'manual' ? 'gateway.connections.manualOwner' : 'gateway.connections.configOwner')}</dd></div>
            </dl></details>
          </> : null}
        </> : directory ? selected
          ? <><p className="bkyd-error-notice" role="alert">{t('gateway.connections.ownerUnavailable')}</p>
            <button type="button" className="gateway-connections-back" onClick={() => setCompactDetail(false)}>{t('gateway.connection.back')}</button></>
          : <p>{t('gateway.connections.chooseOrAdd')}</p> : null}
      </div>
    </div>
  </section>;
}
