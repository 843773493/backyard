import { URI } from '../../upstream/src/vs/base/common/uri.js';
import type { IHostService } from '../../upstream/src/vs/workbench/services/host/browser/host.js';
import type { WorkspaceRouteOwner } from '../../../web/src/api/workspaceIdentity.js';
import { resourceFileRootUri } from '../../../web/src/utils/workspaceFileReferences.js';
import { t } from '../../../shared/core/i18n/index.js';

export const gitWindowScheme = 'boxteam-git-window';
export const gitWindowParameter = 'boxteam-git';

interface GitWindowTarget extends WorkspaceRouteOwner {
  repositoryId: string;
  root: string;
}

export function openGitWindow(host: IHostService, target: GitWindowTarget, label: string): Promise<void> {
  const query = new URLSearchParams({ root: target.root });
  if (target.gatewayConnectionId) query.set('gateway_connection_id', target.gatewayConnectionId);
  const folderUri = URI.from({ scheme: gitWindowScheme, authority: target.gatewayId,
    path: '/' + target.workspaceId + '/' + target.repositoryId,
    query: query.toString(),
  });
  return host.openWindow([{ folderUri, label }], { forceNewWindow: true });
}

export function gitWindowTarget(value: string): GitWindowTarget {
  const uri = URI.parse(value);
  const [, workspaceId, repositoryId, excess] = uri.path.split('/');
  const query = new URLSearchParams(uri.query);
  const root = query.get('root');
  if (uri.scheme !== gitWindowScheme || !uri.authority || !workspaceId || !/^[0-9a-f]{64}$/.test(repositoryId ?? '')
    || excess !== undefined || !root || !resourceFileRootUri(root)) throw new Error(t('workbench.git.ownerMismatch'));
  return { gatewayId: uri.authority, workspaceId, repositoryId, root, gatewayConnectionId: query.get('gateway_connection_id') ?? undefined };
}
