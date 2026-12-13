import { Disposable } from '../../upstream/src/vs/base/common/lifecycle.js';
import { IStorageService, StorageScope, StorageTarget } from '../../upstream/src/vs/platform/storage/common/storage.js';
import { INotificationService } from '../../upstream/src/vs/platform/notification/common/notification.js';
import { IViewsService } from '../../upstream/src/vs/workbench/services/views/common/viewsService.js';
import { registerWorkbenchContribution2, WorkbenchPhase } from '../../upstream/src/vs/workbench/common/contributions.js';
import { t } from '../../../shared/core/i18n/index.js';
import type { WorkspaceRouteOwner } from '../../../web/src/api/workspaceIdentity.js';
import { requireGatewayWorkspaceRequestTarget, workspaceRequestTargetFromKey } from '../../../web/src/api/workspaceIdentity.js';
import { workspaceContext } from '../workspace/workspaceContext.js';
import { managementGateway, onDidChangePanelManagementTarget, panelManagementSelection, selectManagementTarget, type ManagementTarget } from '../workspace/managementTarget.js';

interface PanelSelection { target: ManagementTarget; workspaceId?: string }

/** 显式资源定位只改变面板自己的范围，不激活导航工作区。 */
export function selectPanelWorkspace(owner: WorkspaceRouteOwner): void {
  const workspace = requireGatewayWorkspaceRequestTarget(workspaceContext.getSnapshot().workspaces, owner);
  const connection = workspace.remote_gateways.find(item => item.gateway_connection_id === owner.gatewayConnectionId);
  const target = owner.gatewayConnectionId ? {
    gateway_id: workspace.gateway_id, connection_kind: workspace.connection_kind,
    gateway_connection_id: owner.gatewayConnectionId, name: connection?.name ?? owner.gatewayConnectionId,
  } : managementGateway('panel', workspace.gateway_id);
  if (!target.gateway_connection_id && workspace.remote_gateways.length === 1) {
    target.gateway_connection_id = workspace.remote_gateways[0].gateway_connection_id;
  }
  selectManagementTarget('panel', target, workspace.workspace_id);
}

/** 只持久化面板的范围选择；显隐、标签、尺寸沿用原生 Workbench 布局存储。 */
export class WorkspacePanelState extends Disposable {
  static readonly ID = 'boxteam.workspacePanelState';
  private entry?: string;
  private restoring = false;
  private openMcpAfterRestore = Boolean(new URLSearchParams(location.search).get('mcp_workspace'));

  constructor(
    @IStorageService private readonly storage: IStorageService,
    @INotificationService private readonly notifications: INotificationService,
    @IViewsService private readonly views: IViewsService,
  ) {
    super();
    this._register({ dispose: workspaceContext.subscribe(() => this.restore()) });
    this._register(onDidChangePanelManagementTarget(() => this.save()));
    this.restore();
  }

  private key(): string { return `boxteam.panel.selection.${this.entry}`; }
  private restore(): void {
    const snapshot = workspaceContext.getSnapshot();
    if (!snapshot.gatewayId) return;
    if (this.entry !== snapshot.gatewayId) {
      this.entry = snapshot.gatewayId;
      this.restoring = true;
      try {
        const saved = this.storage.getObject<PanelSelection>(this.key(), StorageScope.WORKSPACE);
        if (saved) selectManagementTarget('panel', saved.target, saved.workspaceId);
      } catch (cause) {
        this.notifications.error(t('workbench.panel.restoreFailed', String(cause)));
      } finally { this.restoring = false; }
    }
    if (this.openMcpAfterRestore && !snapshot.loading && !snapshot.error) {
      this.openMcpAfterRestore = false;
      const query = new URLSearchParams(location.search);
      try {
        const { gateway_id, workspace_id, gateway_connection_id } = workspaceRequestTargetFromKey(query.get('mcp_workspace')!);
        selectPanelWorkspace({ gatewayId: gateway_id, workspaceId: workspace_id,
          gatewayConnectionId: query.get('gateway_connection_id') ?? gateway_connection_id });
      }
      catch (cause) { this.notifications.error(String(cause)); }
      void this.views.openView('boxteam.mcp.view', true).catch((cause: unknown) => this.notifications.error(String(cause)));
    }
  }

  private save(): void {
    if (this.restoring || !this.entry || this.entry !== workspaceContext.getSnapshot().gatewayId) return;
    this.storage.store(this.key(), panelManagementSelection(), StorageScope.WORKSPACE, StorageTarget.MACHINE);
  }
}

registerWorkbenchContribution2(WorkspacePanelState.ID, WorkspacePanelState, WorkbenchPhase.BlockRestore);
