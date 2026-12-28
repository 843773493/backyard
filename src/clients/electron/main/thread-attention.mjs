import { app, BrowserWindow, nativeImage, Notification, shell } from 'electron';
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

// Windows 的任务栏叠加图只有 16×16，按像素绘制避免依赖系统字体或额外窗口。
const digits = [
  '111101101101111', '010110010010111', '111001111100111', '111001111001111', '101101111001001',
  '111100111001111', '111100111101111', '111001001001001', '111101111101111', '111101111001111',
];
const plus = '000010111010000';

/** @param {number} count */
function overlayIcon(count) {
  const label = count > 99 ? '99+' : String(count);
  const size = 16;
  const bitmap = Buffer.alloc(size * size * 4);
  for (let y = 0; y < size; y++) {
    for (let x = 0; x < size; x++) {
      const dx = Math.max(4 - x, x - 11, 0);
      const dy = Math.max(4 - y, y - 11, 0);
      if (dx * dx + dy * dy <= 16) bitmap.writeUInt32LE(0xff2563eb, (y * size + x) * 4);
    }
  }
  const scale = label.length === 1 ? 2 : 1;
  const left = Math.floor((size - (label.length * 4 - 1) * scale) / 2);
  const top = Math.floor((size - 5 * scale) / 2);
  for (const [index, character] of Array.from(label).entries()) {
    const glyph = character === '+' ? plus : digits[Number(character)];
    for (let pixel = 0; pixel < glyph.length; pixel++) {
      if (glyph[pixel] !== '1') continue;
      const x = left + (index * 4 + pixel % 3) * scale;
      const y = top + Math.floor(pixel / 3) * scale;
      for (let row = 0; row < scale; row++) {
        const offset = ((y + row) * size + x) * 4;
        bitmap.fill(255, offset, offset + scale * 4);
      }
    }
  }
  return nativeImage.createFromBitmap(bitmap, { width: size, height: size });
}

/**
 * @param {Electron.BrowserWindow} window
 * @param {string} origin
 * @param {string} icon
 * @param {(() => Promise<void>) | undefined} registerWindowsShortcut
 * @param {() => void} openWorkbench
 */
export function attachThreadAttention(window, origin, icon, registerWindowsShortcut, openWorkbench) {
  const contents = window.webContents;
  const linux = process.platform === 'linux';
  let renderedCount = 0;
  /** @param {number} count @param {string} description */
  const render = (count, description) => {
    if (count === renderedCount) return;
    if (linux) app.setBadgeCount(count);
    else window.setOverlayIcon(count ? overlayIcon(count) : null, description);
    renderedCount = count;
  };
  const trusted = (/** @type {Electron.IpcMainEvent | Electron.IpcMainInvokeEvent} */ event) => {
    const frame = event.senderFrame;
    return frame && frame === contents.mainFrame && frame.origin === origin && new URL(frame.url).pathname === '/';
  };
  contents.ipc.on('backyard:unread-session-badge', (event, count, description) => {
    if (!trusted(event)) return;
    if (typeof count !== 'number' || !Number.isSafeInteger(count) || count < 0
      || typeof description !== 'string' || description.length > 128) return;
    render(count, description);
  });
  const pending = new AbortController();
  contents.once('destroyed', () => pending.abort());
  // 最小化后的 WebContents 仍可能报聚焦，只有可见窗口能阻止系统通知。
  const inForeground = () => BrowserWindow.getAllWindows().some(view => view.isVisible() && !view.isMinimized() && view.isFocused());
  if (registerWindowsShortcut) contents.ipc.handle('backyard:open-notification-settings', event => {
    if (!trusted(event)) throw new Error('当前页面无权打开 Windows 通知设置');
    return shell.openExternal('ms-settings:notifications');
  });
  if (linux || registerWindowsShortcut) contents.ipc.on('backyard:unread-session-notification', (event, title, body, sound, id) => {
    if (!trusted(event)) return;
    if (inForeground()) return;
    if (typeof title !== 'string' || !title.trim() || title.length > 128 || typeof body !== 'string' || typeof sound !== 'boolean'
      || typeof id !== 'string' || id.length !== 36) return;
    const open = () => {
      if (pending.signal.aborted) return;
      openWorkbench();
      if (trusted(event)) contents.send('backyard:session-notification-click', id);
    };
    const subtitle = body.slice(0, 180);
    if (linux) {
      // Electron 45 的 libnotify 实现忽略 silent，由桌面通知工具提交 Freedesktop 声音提示。
      const soundHint = sound ? 'string:sound-name:message-new-instant' : 'boolean:suppress-sound:true';
      const label = subtitle.replaceAll('&', '&amp;').replaceAll('<', '&lt;').replaceAll('>', '&gt;');
      execFile('notify-send', [
        '--app-name', app.name, '--icon', icon, '--hint', soundHint,
        '--expire-time=10000', '--action', `default=${title}`, '--', title, label,
      ], { signal: pending.signal, timeout: 30_000 }, (error, action) => {
        if (error) {
          if (!pending.signal.aborted && !error.killed) console.error('Linux 显示会话通知失败', error.message);
        } else if (action.trim() === 'default') open();
      });
      return;
    }
    void registerWindowsShortcut?.().then(() => {
      if (pending.signal.aborted || inForeground()) return;
      const notification = new Notification({ toastXml: windowsReplyToast(title, subtitle, icon, sound) });
      notification.once('click', open);
      notification.once('failed', (_event, error) => console.error('显示会话通知失败', error));
      notification.show();
    }).catch(error => console.error('登记 Windows 会话通知失败', error));
  });
  contents.on('did-navigate', () => render(0, ''));
  // Linux 的徽标属于应用，关闭窗口时也要清除。
  if (linux) window.once('closed', () => render(0, ''));
}
