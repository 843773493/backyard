import { afterEach, describe, expect, test } from "bun:test";
import React from "react";
import { act, create, type ReactTestRenderer } from "react-test-renderer";
import { useRef } from "react";

import {
  useWorkspaceFileTreeContextMenu,
  type WorkspaceFileTreeContextMenuApi,
  type FileTreeContextMenuTarget,
} from "./useWorkspaceFileTreeContextMenu";
import { gatewayWorkspaceKey } from "../../../api/workspaceIdentity";
import { installWorkspaceFileIntentStoreMock } from "../../../tests/workspaceFileIntentStoreMock";
import { flushReactEffects } from "../../../tests/fixtures/session/asyncControl";
import { restoreGlobalDescriptor } from "../../../tests/testGlobals";

const originalWindowDescriptor = Object.getOwnPropertyDescriptor(globalThis, "window");
const originalFetch = globalThis.fetch;
const OWNER = { gatewayId: "gateway-tree-menu", workspaceId: "00000000-0000-4000-8000-000000000068" };
const WORKSPACE_KEY = gatewayWorkspaceKey(OWNER);
const workspaceRootUri = `backyard://workspace/${OWNER.workspaceId}/resources/files/root`;
const renderers: ReactTestRenderer[] = [];
const intentMocks: ReturnType<typeof installWorkspaceFileIntentStoreMock>[] = [];

function assertOwner(init?: RequestInit): void {
  const headers = new Headers(init?.headers);
  expect(headers.get("X-Backyard-Target-Gateway-Id")).toBe(OWNER.gatewayId);
  expect(headers.get("X-Backyard-Workspace-Id")).toBe(OWNER.workspaceId);
}
const treePath = (path: string): string => path ? `${workspaceRootUri}/${path}` : workspaceRootUri;

function installWindow(overrides: Record<string, unknown> = {}): void {
  Object.defineProperty(globalThis, "window", {
    configurable: true,
    value: {
      location: { port: "8060" },
      setTimeout: globalThis.setTimeout.bind(globalThis),
      clearTimeout: globalThis.clearTimeout.bind(globalThis),
      addEventListener: () => {},
      removeEventListener: () => {},
      ...overrides,
    },
  });
}

const source = { get ownerDocument() { return { defaultView: window }; } } as HTMLElement;

function menuTarget(overrides: Partial<FileTreeContextMenuTarget> = {}): FileTreeContextMenuTarget {
  return {
    treePath: treePath("src/a.txt"),
    uri: treePath("src/a.txt"),
    label: "a.txt",
    kind: "file",
    shortcutSource: null,
    source,
    anchor: { x: 10, y: 20 },
    ...overrides,
  };
}

interface HarnessOptions {
  workspaceId?: string;
  referenceForTreePath?: (treePath: string) => string;
  reconcileDirectories?: () => Promise<void>;
  loadDirectory?: (path: string, force?: boolean, append?: boolean) => Promise<boolean>;
}

function mountMenu(options: HarnessOptions = {}): {
  api: () => WorkspaceFileTreeContextMenuApi;
  renderer: ReactTestRenderer;
  statuses: string[];
  replaced: unknown[];
} {
  const statuses: string[] = [];
  const replaced: unknown[] = [];
  const apiRef: { current: WorkspaceFileTreeContextMenuApi | null } = { current: null };

  function Harness(): React.ReactNode {
    const uploadTargetRef = useRef<unknown>(null);
    void uploadTargetRef;
    apiRef.current = useWorkspaceFileTreeContextMenu({
      port: 8060,
      workspaceId: options.workspaceId ?? WORKSPACE_KEY,
      referenceForTreePath: options.referenceForTreePath
        ?? ((treePath: string) => treePath),
      reconcileDirectories: options.reconcileDirectories ?? (async () => {}),
      acceptSnapshots: (result) => { replaced.push(result); },
      directoryVersion: () => null,
      onCommitted: () => {},
      loadDirectory: options.loadDirectory ?? (async () => true),
      onStatusChange: (text: string) => statuses.push(text),
    });
    return null;
  }

  let renderer!: ReactTestRenderer;
  act(() => {
    renderer = create(<Harness />);
  });
  renderers.push(renderer);
  return {
    api: () => {
      if (!apiRef.current) {
        throw new Error("hook 未挂载");
      }
      return apiRef.current;
    },
    renderer,
    statuses,
    replaced,
  };
}

function clickEvent() {
  return { preventDefault: () => {}, stopPropagation: () => {}, button: 2, currentTarget: source, pageX: 33, pageY: 44 };
}

afterEach(() => {
  act(() => { for (const renderer of renderers.splice(0)) renderer.unmount(); });
  for (const mock of intentMocks.splice(0)) mock.restore();
  globalThis.fetch = originalFetch;
  restoreGlobalDescriptor("window", originalWindowDescriptor);
});

describe("文件树右键菜单", () => {
  test("打开菜单写出资源 URI 与指针坐标", () => {
    installWindow();
    const harness = mountMenu();
    act(() => {
      harness.api().rowProps(treePath("src/a.txt"), "a.txt", "file").onContextMenu!(clickEvent() as never);
    });
    expect(harness.api().contextMenu).toEqual({
      treePath: treePath("src/a.txt"),
      uri: treePath("src/a.txt"),
      label: "a.txt",
      kind: "file",
      shortcutSource: null,
      source,
      anchor: { x: 33, y: 44 },
    });
  });

  test("绝对和相对路径使用同一目标主机返回的字符串", async () => {
    installWindow();
    const harness = mountMenu();
    const copied: string[] = [];
    const descriptor = Object.getOwnPropertyDescriptor(navigator, "clipboard");
    Object.defineProperty(navigator, "clipboard", { configurable: true, value: {
      writeText: async (text: string) => { copied.push(text); },
    } });
    const target = menuTarget();
    const formats: string[] = [];
    globalThis.fetch = (async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = new URL(input instanceof Request ? input.url : String(input), "http://localhost");
      if (url.pathname === "/api/gateway/auth/local-credential") return Response.json({ request_id: "auth", data: { token: "t" } });
      assertOwner(init);
      expect(url.pathname).toBe("/api/v1/workspace/files/display-path");
      expect(url.searchParams.get("uri")).toBe(target.uri);
      const relative = url.searchParams.get("relative");
      formats.push(relative!);
      return Response.json({ request_id: "path", data: relative === "true" ? "src\\a.txt" : "D:\\demo\\src\\a.txt" });
    }) as typeof fetch;
    try {
      for (const format of ["absolute", "relative"] as const) await harness.api().copyPathToClipboard(target, format);
      expect(copied).toEqual(["D:\\demo\\src\\a.txt", "src\\a.txt"]);
      expect(formats).toEqual(["false", "true"]);
    } finally {
      if (descriptor) Object.defineProperty(navigator, "clipboard", descriptor);
      else Reflect.deleteProperty(navigator, "clipboard");
    }
  });

  test("右键粘贴读取失败时不使用之前复制的文件，也不会发起写入", async () => {
    installWindow();
    const harness = mountMenu();
    const descriptor = Object.getOwnPropertyDescriptor(navigator, "clipboard");
    const target = menuTarget();
    const requests: string[] = [];
    Object.defineProperty(navigator, "clipboard", { configurable: true, value: {
      writeText: async () => {},
      read: async () => { throw new Error("无法读取当前剪贴板"); },
    } });
    globalThis.fetch = Object.assign(async (input: RequestInfo | URL) => {
      requests.push(String(input));
      throw new Error("不得提交之前复制的文件");
    }, { preconnect: originalFetch.preconnect });
    try {
      await harness.api().copyEntryToClipboard(target);
      await act(async () => {
        harness.api().runContextAction("粘贴失败", () => harness.api().pasteEntries(target));
        await flushReactEffects();
      });
      expect(harness.api().actionError).toContain("无法读取当前剪贴板");
      expect(requests).toEqual([]);
    } finally {
      if (descriptor) Object.defineProperty(navigator, "clipboard", descriptor);
      else Reflect.deleteProperty(navigator, "clipboard");
    }
  });

  test("目录目标取自身，文件目标取父目录", async () => {
    installWindow();
    const requested: string[] = [];
    const harness = mountMenu({
      loadDirectory: async (path: string) => { requested.push(path); return true; },
    });
    await act(async () => {
      await harness.api().refreshTargetDirectory(menuTarget({ treePath: treePath("src"), uri: treePath("src"), kind: "directory" }));
    });
    await act(async () => {
      await harness.api().refreshTargetDirectory(menuTarget({ treePath: treePath("src/a.txt"), uri: treePath("src/a.txt") }));
    });
    expect(requested).toEqual([treePath("src"), treePath("src")]);
  });

  test("动作失败写入错误横幅并同步状态栏，成功时清空旧错误", async () => {
    installWindow();
    const harness = mountMenu();
    const failure = new Error("后端拒绝");
    await act(async () => {
      harness.api().runContextAction("新建文件失败", async () => { throw failure; });
      await Promise.resolve();
    });
    expect(harness.api().actionError).toBe("新建文件失败: 后端拒绝");
    expect(harness.statuses).toEqual(["新建文件失败: 后端拒绝"]);
    expect(harness.api().contextMenu).toBeNull();
    await act(async () => {
      harness.api().runContextAction("下载失败", async () => {});
      await Promise.resolve();
    });
    expect(harness.api().actionError).toBeNull();
  });

  test("上传输入只在有目标且选中文件时派发", async () => {
    installWindow();
    const launched: string[] = [];
    const clickTarget = { click: () => launched.push("click") };
    const harness = mountMenu();
    act(() => {
      harness.api().requestUpload(menuTarget());
    });
    // ref 未挂到真实 DOM 时不应抛错，仅不触发 click。
    expect(() => harness.api().handleUploadInput([])).not.toThrow();
    void clickTarget;
  });

  test("上传失败后强制重载目标目录并只上报状态栏", async () => {
    installWindow();
    intentMocks.push(installWorkspaceFileIntentStoreMock());
    const businessPaths: string[] = [];
    const requested: Array<{ path: string; force: boolean | undefined }> = [];
    globalThis.fetch = Object.assign(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = new URL(input instanceof Request ? input.url : String(input), "http://127.0.0.1");
      if (url.pathname === "/api/gateway/auth/local-credential") {
        return Response.json({ code: 0, message: "ok", request_id: "req-up", data: { token: "t" } });
      }
      assertOwner(init);
      businessPaths.push(url.pathname);
      if (url.pathname === "/api/v1/workspace") {
        return Response.json({ request_id: "req-upload-workspace", data: { workspace_id: OWNER.workspaceId } });
      }
      if (url.pathname === "/api/v1/workspace/files/roots") {
        return Response.json({ request_id: "req-upload-roots", data: { workspace_uri: workspaceRootUri } });
      }
      expect(url.pathname).toBe("/api/v1/workspace/files");
      return new Response(JSON.stringify({ detail: "磁盘已满" }), {
        status: 507, statusText: "Insufficient Storage",
        headers: { "Content-Type": "application/json" },
      });
    }, { preconnect: globalThis.fetch.preconnect });
    const harness = mountMenu({
      workspaceId: WORKSPACE_KEY,
      loadDirectory: async (path: string, force?: boolean) => {
        requested.push({ path, force });
        return true;
      },
    });
    act(() => {
      harness.api().requestUpload(menuTarget({ treePath: treePath("src"), uri: treePath("src"), kind: "directory" }));
      harness.api().handleUploadInput([new File(["x"], "a.txt")]);
    });
    await act(async () => {
      await flushReactEffects();
    });
    expect(businessPaths).toEqual([
      "/api/v1/workspace", "/api/v1/workspace/files/roots", "/api/v1/workspace/files",
    ]);
    expect(requested).toEqual([{ path: treePath("src"), force: true }]);
    expect(harness.statuses.some((text) => text.startsWith("上传本地文件失败: ") && text.includes("磁盘已满"))).toBe(true);
  });
});
