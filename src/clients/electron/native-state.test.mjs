import { expect, mock, test } from 'bun:test';
import { EventEmitter } from 'node:events';
import { readFile } from 'node:fs/promises';
import { join } from 'node:path';

const writes = [];
let available = true;
mock.module('electron', () => ({
  app: { setBadgeCount(count) { writes.push(count); return available; } },
  nativeImage: { createFromBitmap: bitmap => bitmap },
  nativeTheme: { shouldUseDarkColors: false },
}));
const { attachNativeState } = await import('./main/native-state.mjs');

function connect(primary = true) {
  const origin = 'http://127.0.0.1:11444';
  const frame = { url: origin + '/', origin };
  const event = { senderFrame: frame };
  const handlers = new Map();
  const ipc = { handle: (name, listener) => handlers.set(name, listener) };
  const contents = Object.assign(new EventEmitter(), { ipc, mainFrame: frame, isDestroyed: () => false });
  const window = Object.assign(new EventEmitter(), { webContents: contents, isDestroyed: () => false, isFocused: () => true,
    setTitleBarOverlay() {}, setOverlayIcon(icon, label) {
      writes.push(icon ? Number(label) : 0);
      if (!available) throw new Error('拒绝写入');
    } });
  const authorize = attachNativeState(window, origin, primary);
  contents.emit('did-navigate');
  const bind = () => handlers.get('backyard:native-document')(event);
  const token = bind();
  const send = (count, generation = token) => handlers.get('backyard:native-state')(event, generation, 'badge', count, String(count));
  return { window, frame, event, contents, send, bind, signal: authorize(event, token) };
}

test('接管和首值分别清零，成功后去重，失败同值重试，否决保留，重载撤销旧回调', () => {
  writes.length = 0;
  const { send, window, contents, bind, signal } = connect();
  send(0);
  send(0);
  expect(writes).toEqual([0, 0]);
  available = false;
  try {
    if (process.platform === 'linux') expect(send(4)).toBe(false);
    else expect(() => send(4)).toThrow('拒绝写入');
  } finally { available = true; }
  expect(send(4)).toBe(true);
  window.emit('minimize');
  window.emit('close');
  contents.emit('will-prevent-unload');
  send(4);
  expect(writes).toEqual([0, 0, 4, 4]);
  expect(signal.aborted).toBe(false);
  contents.emit('did-navigate');
  expect(signal.aborted).toBe(true);
  const token = bind();
  send(2, token);
  expect(() => send(0)).toThrow();
  contents.emit('render-process-gone');
  expect(() => send(1, token)).toThrow();
  contents.emit('destroyed');
  window.emit('closed');
  expect(writes).toEqual([0, 0, 4, 4, 0, 2, 0]);
});

test('拒绝跨框架、跨来源、错误范围和越界数字，辅助窗与迟到释放不清主窗', () => {
  writes.length = 0;
  const first = connect();
  const child = connect(false);
  expect(() => child.send(8)).toThrow();
  expect(() => first.send(-1)).toThrow();
  expect(() => first.send(1.5)).toThrow();
  first.event.senderFrame = { ...first.frame };
  expect(() => first.send(3)).toThrow();
  first.event.senderFrame = first.frame;
  first.frame.origin = 'https://other.invalid';
  expect(() => first.bind()).toThrow();
  const current = connect();
  current.send(5);
  child.window.emit('closed');
  if (process.platform === 'linux') {
    first.window.emit('closed');
    expect(writes).toEqual([0, 0, 5]);
  }
  current.window.emit('closed');
  expect(writes.at(-1)).toBe(0);
});

test('只有原生状态入口可直接写任务栏和控件', async () => {
  const bypass = /(?:\.|\[\s*['"])(?:setBadgeCount|setOverlayIcon|setTitleBarOverlay)(?:['"]\s*\])?\s*\(/;
  expect(bypass.test('window.setOverlayIcon(null, "")')).toBe(true);
  expect(bypass.test("app['setBadgeCount'](3)")).toBe(true);
  expect(bypass.test('desktop.setUnreadSessions(1, text)')).toBe(false);
  for await (const file of new Bun.Glob('{main,preload}/**/*.mjs').scan(import.meta.dir)) {
    const source = await readFile(join(import.meta.dir, file), 'utf8');
    expect(bypass.test(source), file).toBe(file === 'main/native-state.mjs');
  }
});
