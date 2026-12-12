import './resources/itemDocuments.js';
import { create, URI, commands } from '../upstream/src/vs/workbench/workbench.web.main.internal.js';
import { workspaceFolder } from './workspace/filesystem.js';
import { gitWindowParameter, gitWindowScheme } from './workspace/gitWindow.js';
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
import './resources/skillManagement.js';
import './extensions/contribution.js';
import './extensions/pluginCommands.js';
import './debug/contribution.js';
import './workspace/managementTarget.js';
import './theme/appearance.contribution.js';
import './shell/statusbar.js';
import './shell/layout.js';
import './panels/panelToolbar.js';

installReadonlyDocumentSerialization();

export async function startWorkbench(): Promise<void> {
  const parameters = new URLSearchParams(location.search);
  await import('./agent.contribution.js');
  const folder = parameters.get('folder');
  const workspaceFile = parameters.get('workspace');
  const workspace = workspaceFile ? { workspaceUri: URI.parse(workspaceFile) }
    : { folderUri: folder ? URI.parse(folder) : workspaceFolder };
  const container = document.getElementById('workbench');
  if (!container) throw new Error('缺少 Workbench 容器');
  create(container, {
    configurationDefaults: {
      'window.menuBarVisibility': 'visible',
      // 避开底部 Composer，防止错误通知在消失前阻挡输入和发送。
      'workbench.notifications.position': 'top-right',
    },
    // TODO：辅助侧边栏的 Agent 内容待后续设计；会话资源只放入对应 Thread 编辑器。
    workspaceProvider: {
      workspace, trusted: folder || workspaceFile ? undefined : true,
      async open(next, options) {
        const target = new URL(location.href);
        if (next && 'folderUri' in next && next.folderUri.scheme === gitWindowScheme) {
          // 新窗口只接收选择意图，不挂载入口机器的目录，也不改 Workbench 的 workspace。
          target.searchParams.set(gitWindowParameter, next.folderUri.toString());
        } else {
          target.searchParams.delete(gitWindowParameter);
          target.searchParams.delete('folder');
          target.searchParams.delete('workspace');
          if (next && 'folderUri' in next) target.searchParams.set('folder', next.folderUri.toString());
          if (next && 'workspaceUri' in next) target.searchParams.set('workspace', next.workspaceUri.toString());
        }
        if (options?.reuse) { location.assign(target.href); return true; }
        return window.open(target.href) !== null;
      },
    },
  });
  // 仅暴露原版嵌入 API，供宿主及真实浏览器验收使用。
  Object.assign(globalThis, { workbench: { commands, URI } });
}
