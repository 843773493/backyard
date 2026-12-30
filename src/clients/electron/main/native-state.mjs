import { app, nativeImage, nativeTheme } from 'electron';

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

// 同一应用只能由当前主窗口持有 Linux 徽标。旧窗口的销毁回调可能晚于新窗口接管。
/** @type {Electron.BrowserWindow | undefined} */
let applicationOwner;

/** @param {Electron.BrowserWindow} window @param {string} origin @param {boolean} primary */
export function attachNativeState(window, origin, primary) {
  const contents = window.webContents;
  const linux = process.platform === 'linux';
  if (linux && primary) applicationOwner = window;
  let document = new AbortController();
  let generation = 0;
  /** @type {string[] | undefined} */
  let colors;
  /** @type {string | undefined} */
  let painted;
  /** @type {{count: number, description: string} | undefined} */
  let badge;
  const ownsBadge = () => primary && (linux ? applicationOwner === window : !window.isDestroyed());
  /** @param {number} count @param {string} description */
  function writeBadge(count, description) {
    if (linux) {
      if (!app.setBadgeCount(count)) {
        console.warn('当前桌面未应用 LauncherEntry 徽标');
        return false;
      }
    } else window.setOverlayIcon(count ? overlayIcon(count) : null, description);
    return true;
  }
  const paint = () => {
    if (!colors || window.isDestroyed()) return;
    const symbolColor = colors[window.isFocused() ? 0 : 1];
    if (painted === symbolColor) return;
    window.setTitleBarOverlay({ color: '#00000000', symbolColor });
    painted = symbolColor;
  };
  const clear = () => {
    badge = colors = painted = undefined;
    if (ownsBadge()) {
      try { writeBadge(0, ''); } catch (error) { console.error('清除会话徽标失败', error); }
    }
    if (!linux && !window.isDestroyed()) {
      try {
        window.setTitleBarOverlay({ color: '#00000000', symbolColor: nativeTheme.shouldUseDarkColors ? '#ffffff' : '#000000' });
      } catch (error) { console.error('重置窗口控件颜色失败', error); }
    }
  };
  const release = () => {
    if (document.signal.aborted) return;
    document.abort();
    clear();
  };
  clear();
  contents.on('did-navigate', () => {
    if (generation || badge || colors) release();
    else document.abort();
    document = new AbortController();
    generation++;
  });
  contents.on('render-process-gone', release);
  contents.once('destroyed', release);
  window.once('closed', () => {
    release();
    if (applicationOwner === window) applicationOwner = undefined;
  });
  if (!linux) {
    const refresh = () => {
      try { paint(); } catch (error) { console.error('刷新窗口控件颜色失败', error); }
    };
    window.on('focus', refresh);
    window.on('blur', refresh);
  }
  /** @param {Electron.IpcMainEvent | Electron.IpcMainInvokeEvent} event */
  function trusted(event) {
    const frame = event.senderFrame;
    return !document.signal.aborted && !contents.isDestroyed() && frame && frame === contents.mainFrame
      && !frame.detached && frame.origin === origin && (frame.url === 'about:blank' ? !primary : new URL(frame.url).pathname === '/');
  }
  contents.ipc.handle('backyard:native-document', event => {
    if (!trusted(event)) throw new Error('当前文档无权绑定窗口');
    return generation;
  });
  /** @param {Electron.IpcMainEvent | Electron.IpcMainInvokeEvent} event @param {unknown} token */
  function authorize(event, token) {
    if (token === generation && trusted(event)) return document.signal;
  }
  contents.ipc.handle('backyard:native-state', (event, token, kind, first, second) => {
    if (!authorize(event, token)) throw new Error('原生窗口绑定已失效');
    if (kind === 'badge' && ownsBadge() && Number.isSafeInteger(first) && first >= 0
      && typeof second === 'string' && second.length <= 128) {
      if (badge?.count === first && badge?.description === second) return true;
      if (!writeBadge(first, second)) return false;
      badge = { count: first, description: second };
    } else if (kind === 'colors' && !linux && [first, second].every(value => typeof value === 'string' && /^#[\da-f]{8}$/i.test(value))) {
      colors = [first, second];
      paint();
    } else throw new Error('窗口不支持该原生状态或参数无效');
    return true;
  });
  return authorize;
}
