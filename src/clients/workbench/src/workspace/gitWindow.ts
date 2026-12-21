import { URI } from '../../upstream/src/vs/base/common/uri.js';
import type { WorkspaceRouteOwner } from '../../../web/src/api/workspaceIdentity.js';
import { resourceFileRootUri } from '../../../web/src/utils/workspaceFileReferences.js';
import { t } from '../../../shared/core/i18n/index.js';

const gitWindowScheme = 'backyard-git-window';
export const gitWindowParameter = 'backyard-git';

interface GitWindowTarget extends WorkspaceRouteOwner {
  repositoryId: string;
  root: string;
}

export function openGitWindow(target: GitWindowTarget): void {
  const query = new URLSearchParams({ root: target.root });
  if (target.gatewayConnectionId) query.set('gateway_connection_id', target.gatewayConnectionId);
  const selection = URI.from({ scheme: gitWindowScheme, authority: target.gatewayId,
    path: '/' + target.workspaceId + '/' + target.repositoryId,
    query: query.toString(),
  });
  const url = new URL(location.href);
  url.searchParams.set(gitWindowParameter, selection.toString());
  if (!window.open(url.href)) throw new Error(t('workbench.host.windowBlocked'));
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
