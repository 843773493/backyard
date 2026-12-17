import { t } from '../../../shared/core/i18n/index.js';
import type { IFileDialogService } from '../../upstream/src/vs/platform/dialogs/common/dialogs.js';
import type { IQuickInputService } from '../../upstream/src/vs/platform/quickinput/common/quickInput.js';
import { gatewayWorkspaceOwner, workspaceRequestKey, type WorkspaceRouteOwner } from '../../../web/src/api/workspaceIdentity.js';
import { getWorkspaceFileRoots } from '../../../web/src/api/workspaceFilesystem.js';
import { workspaceContext } from '../workspace/workspaceContext.js';
import { withWorkspaceFileConnection, workspaceFileUri } from '../workspace/workspaceFiles.js';

export async function pickSearchEditorSaveTarget(quick: IQuickInputService, dialogs: IFileDialogService, name: string) {
  const snapshot = await workspaceContext.ensureReady();
  if (!snapshot.gatewayId) throw new Error(t('quickAccess.scope.registrationPending'));
  const candidates = snapshot.workspaces.flatMap<{ label: string; description: string; owner: WorkspaceRouteOwner }>(workspace => {
    const owner = gatewayWorkspaceOwner(workspace);
    const connections = workspace.remote_gateways;
    return connections.length ? connections.map(connection => ({
      label: workspace.name, description: connection.name,
      owner: { ...owner, gatewayConnectionId: connection.gateway_connection_id },
    })) : [{ label: workspace.name, description: workspace.gateway_id, owner: { ...owner, gatewayConnectionId: undefined } }];
  });
  const target = await quick.pick(candidates, { title: t('quickAccess.editor.saveWorkspace') });
  if (!target) return;
  const assertEntry = () => {
    if (workspaceContext.getSnapshot().gatewayId !== snapshot.gatewayId) throw new Error(t('quickAccess.resource.identityChanged'));
  };
  assertEntry();
  const { workspace_uri: root } = await getWorkspaceFileRoots(0, workspaceRequestKey(target.owner));
  assertEntry();
  const defaultUri = withWorkspaceFileConnection(workspaceFileUri(target.owner, root + '/' + encodeURIComponent(name), root), target.owner.gatewayConnectionId);
  return dialogs.pickFileToSave(defaultUri, [defaultUri.scheme]);
}
