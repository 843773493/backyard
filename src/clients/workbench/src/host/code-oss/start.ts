import { create, URI, commands } from '../../../upstream/src/vs/workbench/workbench.web.main.internal.js';
import { gitWindowParameter } from '../../workspace/gitWindow.js';
import { registerInstalledUpdateService } from './installedUpdates.js';
import { isWindowFilePayloadKey } from './windowFile.js';
import { rejectNativeProject } from './workspace.js';

const fileOpenFragment = '#boxteam-open-files?';

export function startCodeOss(container: HTMLElement): void {
  const initialUrl = new URL(location.href);
  const fileOpen = new URLSearchParams(initialUrl.hash.startsWith(fileOpenFragment) ? initialUrl.hash.slice(fileOpenFragment.length) : '');
  const payload = [...fileOpen].filter(([key]) => isWindowFilePayloadKey(key));
  initialUrl.searchParams.delete('folder');
  initialUrl.searchParams.delete('workspace');
  if (initialUrl.hash.startsWith(fileOpenFragment)) initialUrl.hash = '';
  if (initialUrl.href !== location.href) {
    history.replaceState(history.state, '', initialUrl.href);
  }
  const profile = initialUrl.searchParams.get('profile');
  registerInstalledUpdateService();
  create(container, {
    configurationDefaults: {
      'window.menuBarVisibility': 'visible',
      'workbench.notifications.position': 'top-right',
    },
    profile: profile ? { name: profile } : undefined,
    workspaceProvider: {
      workspace: undefined,
      payload,
      trusted: true,
      async open(workspace, options) {
        if (workspace) rejectNativeProject();
        const target = new URL(location.href);
        target.searchParams.delete(gitWindowParameter);
        // 原生 Profile 打开操作沿宿主 payload 显式指定名字。
        const next = new Map<string, unknown>(Array.isArray(options?.payload) ? options.payload : []);
        const nextProfile = next.get('profile');
        if (typeof nextProfile === 'string') target.searchParams.set('profile', nextProfile);
        else target.searchParams.delete('profile');
        // 原生文件定位只交新窗口启动消费一次，URI 不进入 HTTP 请求。
        const files = new URLSearchParams();
        for (const [key, value] of next) {
          if (isWindowFilePayloadKey(key) && typeof value === 'string') files.set(key, value);
        }
        if (files.size) target.hash = fileOpenFragment + files.toString();
        if (options?.reuse) { location.assign(target.href); return true; }
        return window.open(target.href) !== null;
      },
    },
  });
  Object.assign(globalThis, { workbench: { commands, URI } });
}
