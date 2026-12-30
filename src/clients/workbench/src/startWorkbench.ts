import './resources/itemDocuments.js';
import { startCodeOss } from './host/code-oss/start.js';
import './sessions/thread.contribution.js';
import './resources/resourceOpener.js';
import './sessions/composerActions.js';
import './resources/gitComparisonDocuments.js';
import { installReadonlyDocumentSerialization } from './resources/readonlyDocuments.js';
import './resources/readonlyDocuments.contribution.js';
import './search/quickAccess/nameModes.js';
import './search/quickAccess/workspaceQuickAccess.js';
import './persistentTasks/contribution.js';
import './resources/quickAccess.js';
import './settings/quickAccess.js';
import './resources/skillManagement.js';
import './extensions/contribution.js';
import './extensions/pluginCommands.js';
import './debug/contribution.js';
import './workspace/managementTarget.js';
import './theme/appearance.contribution.js';
import './shell/statusbar.js';
import './shell/layout.js';
import './panels/panelToolbar.js';
import { hasInstalledUpdates } from './host/code-oss/installedUpdates.js';
import { waitForWorkspaceStartup } from "./workspace/workspaceContext.js";
import { connectStartingLocalGateway, installWorkspaceStartupWait } from '../../web/src/api/http.js';

installReadonlyDocumentSerialization();

export async function startWorkbench(): Promise<void> {
  if (hasInstalledUpdates()) connectStartingLocalGateway();
  installWorkspaceStartupWait(waitForWorkspaceStartup);
  await import('./agent.contribution.js');
  const container = document.getElementById('workbench');
  if (!container) throw new Error('缺少 Workbench 容器');
  startCodeOss(container);
}
