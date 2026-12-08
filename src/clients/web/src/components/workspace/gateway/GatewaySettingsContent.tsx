import { lazy, Suspense, useEffect, useState } from 'react';
import { t } from '../../../../../shared/core/i18n/index.js';
import { gatewayWorkspaceKey, type GatewayRequestTarget, type WorkspaceOwner } from '../../../api/workspaceIdentity';
import { getGatewayHealth, type GatewayLogTarget } from '../../../gatewayApi';
import { errorSummary } from '../../../utils/errorMessage';
import type { GatewayHealth, GatewayWorkspace, AddRemoteGatewayConnectionRequest } from '../../../types/backend';
import type { ChannelBindingTarget } from '../../../types/protocol_generated/boxteam/gateway/v2/channels.js';
import type { GatewayBackendRuntimeActions } from './GatewayBackendRuntimePanel';
import type { ConnectionMenuAction } from './GatewayConnectionsPanel';
const Connections = lazy(() => import('./GatewayConnectionsPanel'));
const Devices = lazy(() => import('./GatewayInboundAccessPanel'));
const Runtime = lazy(() => import('./GatewayBackendRuntimePanel'));
const Diagnostics = lazy(() => import('./GatewayDiagnosticsPanel'));
const ConnectionDialog = lazy(() => import('./GatewayConnectionDialog'));
const Channels = lazy(() => import('./channels/GatewayChannelsPanel'));

export type GatewaySettingsPage = 'connections' | 'credentials' | 'runtime' | 'diagnostics' | 'channels';
export interface GatewaySettingsContentProps extends GatewayBackendRuntimeActions {
  page: GatewaySettingsPage;
  entryGatewayId: string;
  workspaces: GatewayWorkspace[];
  revision: number;
  target: GatewayRequestTarget;
  revealConnection?: { id: string };
  revealRuntimeWorkspace?: WorkspaceOwner;
  dialog?: 'ssh' | 'external-device';
  onCloseDialog: () => void;
  onChanged: () => void;
  onAddRemoteGatewayConnection: (payload: AddRemoteGatewayConnectionRequest) => Promise<void>;
  onRefresh: () => Promise<void>;
  onRemoteGatewayReconnected: (id: string) => void;
  onOpenConfiguration: (target?: GatewayRequestTarget) => Promise<void>;
  onOpenLogs: (gatewayConnectionId: string) => void;
  onShowConnectionActions: (anchor: HTMLElement, actions: ConnectionMenuAction[]) => void;
  onOpenChannelThread: (target: ChannelBindingTarget) => Promise<void>;
  onOpenLog: (target: GatewayLogTarget & { log_id: string }) => Promise<void>;
}

/** 只渲染原设置 Pane 的管理内容；分类、范围与工具栏均由原生 Workbench 持有。 */
export default function GatewaySettingsContent(props: GatewaySettingsContentProps) {
  const [health, setHealth] = useState<{ data?: GatewayHealth; error?: unknown }>();
  const runtimeWorkspaceId = props.revealRuntimeWorkspace?.gatewayId === props.target.gateway_id
    ? props.revealRuntimeWorkspace.workspaceId : props.target.workspace_id;
  useEffect(() => {
    if (props.page !== 'connections') return;
    let active = true;
    void getGatewayHealth(0).then(data => {
      if (data.gateway_id !== props.entryGatewayId) throw new Error(t('gateway.connections.ownerMismatch'));
      if (active) setHealth({ data });
    }).catch(cause => { if (active) setHealth({ error: cause }); });
    return () => { active = false; };
  }, [props.page, props.entryGatewayId, props.revision]);
  return <div className="gateway-settings-content" data-management-page={props.page}>
    <Suspense fallback={<p role="status">{t('gateway.control.loadingPage')}</p>}>
      {props.page === 'connections' ? <>
        <div className="gateway-settings-local" aria-label={t('gateway.control.localGatewayConnection')}>
          <span className="codicon codicon-device-desktop" aria-hidden="true" />
          <strong>{t('workbench.managementTarget.local')}</strong>
          <span>{health?.error ? t('gateway.control.errorStatus') : health?.data ? t('gateway.control.available') : t('gateway.control.loadingPage')}</span>
        </div>
        {health?.error ? <p className="failure-summary bt-error-notice" role="alert">{errorSummary(health.error)}</p> : null}
        <Connections apiPort={0} gatewayId={props.entryGatewayId} workspaces={props.workspaces} revision={props.revision} reveal={props.revealConnection}
          adding={props.dialog === 'ssh'} onCloseAdd={props.onCloseDialog} onShowActions={props.onShowConnectionActions}
          onAddRemoteGatewayConnection={props.onAddRemoteGatewayConnection} onRefresh={props.onRefresh} onRemoteGatewayReconnected={props.onRemoteGatewayReconnected}
          onOpenConfiguration={props.onOpenConfiguration} onOpenLogs={props.onOpenLogs} />
      </> : props.page === 'credentials' ? <Devices apiPort={0} revision={props.revision} />
        : props.page === 'runtime' ? <>
          <Runtime workspaces={props.workspaces} workspaceKey={runtimeWorkspaceId ? gatewayWorkspaceKey({ gatewayId: props.target.gateway_id, workspaceId: runtimeWorkspaceId }) : undefined} onStart={props.onStart} onStop={props.onStop}
            onSafeRestart={props.onSafeRestart} onForceRestart={props.onForceRestart} />
        </>
        : props.page === 'channels' ? <Channels key={JSON.stringify([props.target.gateway_id, props.target.gateway_connection_id])}
          target={{ gateway_id: props.target.gateway_id, gateway_connection_id: props.target.gateway_connection_id }} revision={props.revision}
          workspaces={props.workspaces} onShowActions={props.onShowConnectionActions} onOpenThread={props.onOpenChannelThread} />
        : <Diagnostics key={props.revision} apiPort={0} target={props.target} onOpenRetention={props.onOpenConfiguration} onOpenLog={props.onOpenLog} />}
      {props.dialog === 'external-device' ? <ConnectionDialog open apiPort={0} onClose={props.onCloseDialog}
        onDeviceConnectionsChanged={props.onChanged} /> : null}
    </Suspense>
  </div>;
}
