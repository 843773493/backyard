import PanelFeedback from '../../feedback/PanelFeedback.js';
import { lazy, Suspense, useEffect, useState } from 'react';
import { t } from '../../../../../shared/core/i18n/index.js';
import { gatewayRequestKey, type GatewayRequestTarget } from '../../../api/workspaceIdentity';
import { getGatewayHealth } from '../../../gatewayApi';
import { errorSummary } from '../../../utils/errorMessage';
import type { GatewayHealth, GatewayWorkspace, GatewayWorkspaceList } from '../../../types/backend';
import type { ChannelSettingsProps } from './channels/ChannelSettingsPage.js';
import type { ConnectionMenuAction } from './GatewayConnectionsPanel';
const Connections = lazy(() => import('./GatewayConnectionsPanel'));
const Devices = lazy(() => import('./GatewayInboundAccessPanel'));
const DeviceAuthorizationDialog = lazy(() => import('./GatewayDeviceAuthorizationDialog'));
const Channels = lazy(() => import('./channels/ChannelSettingsPage'));

export type GatewaySettingsPage = 'connections' | 'credentials' | 'channels';
export type GatewaySettingsContentProps = (
  | { page: 'connections' } | { page: 'credentials' }
  | ({ page: 'channels' } & Pick<ChannelSettingsProps, 'channelPlugins' | 'onInstallPlugins' | 'revealChannelAccount'>)
) & {
  entryGatewayId: string;
  workspaces: GatewayWorkspace[];
  revision: number;
  target: GatewayRequestTarget;
  revealConnection?: { id: string };
  dialog?: 'ssh' | 'external-device';
  onCloseDialog: () => void;
  onChanged: () => void;
  mutateWorkspaceDirectory: (operation: () => Promise<GatewayWorkspaceList>, signal: AbortSignal, replaceMissingActive?: boolean) => Promise<void>;
  refreshWorkspaceDirectory: () => Promise<void>;
  onOpenConfiguration: () => Promise<void>;
  onOpenLogs: (gatewayConnectionId: string) => void;
  onShowConnectionActions: (anchor: HTMLElement, actions: ConnectionMenuAction[]) => void;
};

/** 只渲染原设置 Pane 的管理内容；分类、范围与工具栏均由原生 Workbench 持有。 */
export default function GatewaySettingsContent(props: GatewaySettingsContentProps) {
  const [health, setHealth] = useState<{ data?: GatewayHealth; error?: unknown }>();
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
          <span>{health?.error ? t('gateway.control.errorStatus') : health?.data ? t('gateway.control.available') : t('gateway.checkingHealth')}</span>
          {health?.error ? <PanelFeedback message={errorSummary(health.error)} /> : null}
        </div>
        <Connections apiPort={0} gatewayId={props.entryGatewayId} workspaces={props.workspaces} revision={props.revision} reveal={props.revealConnection}
          adding={props.dialog === 'ssh'} onCloseAdd={props.onCloseDialog} onShowActions={props.onShowConnectionActions}
          mutateWorkspaceDirectory={props.mutateWorkspaceDirectory} refreshWorkspaceDirectory={props.refreshWorkspaceDirectory}
          onOpenConfiguration={props.onOpenConfiguration} onOpenLogs={props.onOpenLogs} />
      </> : props.page === 'credentials' ? <Devices apiPort={0} revision={props.revision} />
        : <Channels key={gatewayRequestKey(props.target)}
          target={{ gateway_id: props.target.gateway_id, gateway_connection_id: props.target.gateway_connection_id }} revision={props.revision}
          channelPlugins={props.channelPlugins} onInstallPlugins={props.onInstallPlugins} revealChannelAccount={props.revealChannelAccount}
          onShowActions={props.onShowConnectionActions} />}
      {props.dialog === 'external-device' ? <DeviceAuthorizationDialog open apiPort={0} onClose={props.onCloseDialog}
        onDeviceConnectionsChanged={props.onChanged} /> : null}
    </Suspense>
  </div>;
}
