import { t } from '../../../../shared/core/i18n/index.js';
import { Event } from '../../../upstream/src/vs/base/common/event.js';
import { URI } from '../../../upstream/src/vs/base/common/uri.js';
import { getSingleFolderWorkspaceIdentifier } from '../../../upstream/src/vs/platform/workspaces/common/workspaceIdentifier.js';
import type { IWorkspaceEditingService } from '../../../upstream/src/vs/workbench/services/workspaces/common/workspaceEditing.js';

// 沿用原默认窗口的状态身份，不把历史 URI 交给原生工作区服务。
export function emptyWindowIdentity(): { id: string } {
  const { id } = getSingleFolderWorkspaceIdentifier(URI.parse('workbench:/Workspace'));
  return { id };
}

export function rejectNativeProject(): never {
  throw new Error(t('workbench.host.manageBusinessWorkspaces'));
}

async function rejectProjectMutation(): Promise<never> {
  return rejectNativeProject();
}

export class EmptyWindowWorkspaceEditingService implements IWorkspaceEditingService {
  declare readonly _serviceBrand: undefined;
  readonly onWillRemoveFolders = Event.None;
  readonly setFolderLocation = rejectProjectMutation;
  readonly onDidEnterWorkspace = Event.None;
  readonly addFolders = rejectProjectMutation;
  readonly removeFolders = rejectProjectMutation;
  readonly updateFolders = rejectProjectMutation;
  readonly enterWorkspace = rejectProjectMutation;
  readonly createAndEnterWorkspace = rejectProjectMutation;
  readonly saveAndEnterWorkspace = rejectProjectMutation;
  readonly copyWorkspaceSettings = rejectProjectMutation;
  readonly pickNewWorkspacePath = rejectProjectMutation;
}
