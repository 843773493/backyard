import { startWorkbench } from './startWorkbench.js';
import { commands } from '../upstream/src/vs/workbench/workbench.web.main.internal.js';
import { CommandsRegistry } from '../upstream/src/vs/platform/commands/common/commands.js';
import { IStorageService, WillSaveStateReason } from '../upstream/src/vs/platform/storage/common/storage.js';
import { threadHistoryCache } from '../../web/src/state/threadHistoryCache.js';
import { ILifecycleService, LifecyclePhase } from '../upstream/src/vs/workbench/services/lifecycle/common/lifecycle.js';
import { workspaceContext } from './workspace/workspaceContext.js';
import { gatewayWorkspaceKey } from '../../web/src/api/workspaceIdentity.js';

CommandsRegistry.registerCommand('backyard.flushViewState', accessor => accessor.get(IStorageService).flush(WillSaveStateReason.SHUTDOWN));
CommandsRegistry.registerCommand('backyard.waitForWorkbench', async accessor => {
  await accessor.get(ILifecycleService).when(LifecyclePhase.Restored);
  const ready = await workspaceContext.ensureReady();
  const active = ready.workspaces.find(workspace => gatewayWorkspaceKey(workspace) === ready.activeId);
  if (!active) throw new Error('工作台尚未取得当前工作区');
  return active.workspace_id;
});
// Web 与桌面共用同一生命周期；原生宿主只等待既有前端存储提交。
Object.defineProperty(globalThis, 'backyardWorkbenchLifecycle', {
  value: Object.freeze({ prepareToClose: async () => {
    await threadHistoryCache.flushAll();
    await commands.executeCommand('backyard.flushViewState');
  }, waitUntilReady: () => commands.executeCommand('backyard.waitForWorkbench') }),
  writable: false,
});

await startWorkbench();
