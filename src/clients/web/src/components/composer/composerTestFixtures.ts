import "fake-indexeddb/auto";
import { act } from "react-test-renderer";
import { readBrowserView } from "../../state/browserViewStore";
import { restoreGlobalDescriptor } from "../../tests/testGlobals";

interface ComposerTestIntervalController {
  setInterval: (callback: () => void, delay?: number) => number;
  clearInterval: (timerId: number) => void;
}

interface ComposerTestGlobalsOptions {
  port?: number;
  intervalController?: ComposerTestIntervalController;
}

const OVERLAY_CONSTRUCTOR_NAMES = ["Element", "Node", "HTMLElement"] as const;

class OverlayElementStub {}
class OverlayNodeStub {}

const OVERLAY_CONSTRUCTORS = {
  Element: OverlayElementStub,
  Node: OverlayNodeStub,
  HTMLElement: OverlayElementStub,
};

const RESTORED_GLOBALS = [
  "window",
  "BroadcastChannel",
  "document",
  "FileReader",
  ...OVERLAY_CONSTRUCTOR_NAMES,
] as const;

/** 等待挂载时已经发起的草稿读取事务及其 React 更新。 */
export async function settleComposerDraftReads(): Promise<void> {
  await act(flushComposerPersistence);
}

export async function flushComposerPersistence(): Promise<void> {
  // 接纳交接依次提交冻结列表、草稿版本及列表状态，等待各次 IndexedDB 事务。
  for (let i = 0; i < 10; i++) await readBrowserView("composer-test-draft-read-barrier");
}

/** Composer hook 测试共用的最小浏览器环境；返回函数按安装前描述符逐项还原。 */
export function installComposerTestGlobals(
  options: ComposerTestGlobalsOptions = {},
): () => void {
  const originalDescriptors = RESTORED_GLOBALS.map((name) => [
    name,
    Object.getOwnPropertyDescriptor(globalThis, name),
  ] as const);
  const storage = new Map<string, string>();
  const windowListeners = new Map<string, Set<(event: unknown) => void>>();
  const port = options.port ?? 8011;

  // Floating UI 同时检查 window.Element 和全局 Element，二者必须指向同一个构造器。
  for (const [name, value] of Object.entries(OVERLAY_CONSTRUCTORS)) {
    Object.defineProperty(globalThis, name, { configurable: true, value });
  }
  Object.defineProperty(globalThis, "window", {
    configurable: true,
    value: {
      localStorage: {
        getItem: (key: string) => storage.get(key) ?? null,
        setItem: (key: string, value: string) => {
          storage.set(key, value);
        },
        removeItem: (key: string) => {
          storage.delete(key);
        },
      },
      ...OVERLAY_CONSTRUCTORS,
      location: {
        port: String(port),
        origin: `http://127.0.0.1:${port}`,
      },
      setInterval: options.intervalController?.setInterval
        ?? globalThis.setInterval.bind(globalThis),
      clearInterval: options.intervalController?.clearInterval
        ?? globalThis.clearInterval.bind(globalThis),
      addEventListener: (type: string, handler: (event: unknown) => void) => {
        const listeners = windowListeners.get(type) ?? new Set();
        listeners.add(handler);
        windowListeners.set(type, listeners);
      },
      removeEventListener: (type: string, handler: (event: unknown) => void) => {
        windowListeners.get(type)?.delete(handler);
      },
    },
  });
  Object.defineProperty(globalThis, "BroadcastChannel", {
    configurable: true,
    value: class {
      postMessage() {}
      addEventListener() {}
      removeEventListener() {}
      close() {}
    },
  });

  return () => {
    for (const [name, descriptor] of originalDescriptors) {
      restoreGlobalDescriptor(name, descriptor);
    }
  };
}
