import { app, BrowserWindow, Notification, shell } from 'electron';
import { execFile } from 'node:child_process';
import { pathToFileURL } from 'node:url';

/** @param {string} value */
function toastText(value) {
  return value.toWellFormed().replace(/[\u0000-\u0008\u000B\u000C\u000E-\u001F\uFFFE\uFFFF]/g, '\uFFFD')
    .replaceAll('&', '&amp;').replaceAll('<', '&lt;').replaceAll('>', '&gt;');
}

/** @param {string} title @param {string} body @param {string} icon @param {boolean} sound */
function windowsReplyToast(title, body, icon, sound) {
  const audio = sound ? '<audio src="ms-winsoundevent:Notification.Default"/>' : '<audio silent="true"/>';
  // 自定义 Toast 会覆盖 Electron 的其余通知选项。横幅和声音仍遵循 Windows 勿扰与应用权限。
  return '<toast duration="long"><visual><binding template="ToastGeneric">'
    + '<text>' + toastText(title) + '</text><text>' + toastText(body) + '</text>'
    + '<image placement="appLogoOverride" src="' + toastText(pathToFileURL(icon).href) + '"/>'
    + '</binding></visual>' + audio + '</toast>';
}

/**
 * @param {Electron.BrowserWindow} window
 * @param {ReturnType<typeof import('./native-state.mjs').attachNativeState>} authorize
 * @param {string} icon
 * @param {(() => Promise<void>) | undefined} registerWindowsShortcut
 * @param {() => void} openWorkbench
 */
export function attachThreadAttention(window, authorize, icon, registerWindowsShortcut, openWorkbench) {
  const contents = window.webContents;
  const linux = process.platform === 'linux';
  // 最小化后的 WebContents 仍可能报聚焦，只有可见窗口能阻止系统通知。
  const inForeground = () => BrowserWindow.getAllWindows().some(view => view.isVisible() && !view.isMinimized() && view.isFocused());
  if (registerWindowsShortcut) contents.ipc.handle('backyard:open-notification-settings', (event, token) => {
    if (!authorize(event, token)) throw new Error('当前页面无权打开 Windows 通知设置');
    return shell.openExternal('ms-settings:notifications');
  });
  if (linux || registerWindowsShortcut) contents.ipc.on('backyard:unread-session-notification', (event, token, title, body, sound, id) => {
    const signal = authorize(event, token);
    if (!signal) return;
    if (inForeground()) return;
    if (typeof title !== 'string' || !title.trim() || title.length > 128 || typeof body !== 'string' || typeof sound !== 'boolean'
      || typeof id !== 'string' || id.length !== 36) return;
    const open = () => {
      if (signal.aborted) return;
      openWorkbench();
      if (!signal.aborted) contents.send('backyard:session-notification-click', id);
    };
    const subtitle = body.slice(0, 180);
    if (linux) {
      // Electron 45 的 libnotify 实现忽略 silent，由桌面通知工具提交 Freedesktop 声音提示。
      const soundHint = sound ? 'string:sound-name:message-new-instant' : 'boolean:suppress-sound:true';
      const label = subtitle.replaceAll('&', '&amp;').replaceAll('<', '&lt;').replaceAll('>', '&gt;');
      execFile('notify-send', [
        '--app-name', app.name, '--icon', icon, '--hint', soundHint,
        '--expire-time=10000', '--action', `default=${title}`, '--', title, label,
      ], { signal, timeout: 30_000 }, (error, action) => {
        if (error) {
          if (!signal.aborted && !error.killed) console.error('Linux 显示会话通知失败', error.message);
        } else if (action.trim() === 'default') open();
      });
      return;
    }
    void registerWindowsShortcut?.().then(() => {
      if (signal.aborted || inForeground()) return;
      const notification = new Notification({ toastXml: windowsReplyToast(title, subtitle, icon, sound) });
      notification.once('click', open);
      notification.once('failed', (_event, error) => console.error('显示会话通知失败', error));
      notification.show();
    }).catch(error => console.error('登记 Windows 会话通知失败', error));
  });
}
