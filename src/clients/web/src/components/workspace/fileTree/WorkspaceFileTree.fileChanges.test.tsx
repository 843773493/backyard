import { useRealtimeSocket } from "../../../../../../../tests/harness/js/realtime-socket";
import { afterEach, describe, expect, test } from "bun:test";
import React from "react";
import { act, create, type ReactTestRenderer } from "react-test-renderer";

import type { WorkspaceFileNode } from "../../../types/backend";
import WorkspaceFileTree from "./WorkspaceFileTree";
import { fileTreeWatchResponse, fileTreeNodeFixture as fileNode } from "./workspaceFileTreeTestFixtures";
import {
  WORKSPACE_FILE_CHANGES_EVENT,
  type WorkspaceFileChangesEventDetail,
} from "../../../state/workspaceFileTreeEvents";
import { restoreGlobalDescriptor } from "../../../tests/testGlobals";
import { gatewayWorkspaceKey } from "../../../api/workspaceIdentity";

useRealtimeSocket();

const OWNER = { gatewayId: "gateway_00000000000040008000000000000001", workspaceId: "00000000-0000-4000-8000-000000000001" };
const WORKSPACE_KEY = gatewayWorkspaceKey(OWNER);
const ROOT = `backyard://workspace/${OWNER.workspaceId}/resources/files/root`;
const FILESYSTEM = `backyard://gateway/${OWNER.gatewayId}/resources/files/01900000000070008000000000000001`;

const originalFetch = globalThis.fetch;
const originalWindowDescriptor = Object.getOwnPropertyDescriptor(globalThis, "window");

// 组件挂载会启动文件监听重连定时器；这里统一记录以便在恢复 window 之前卸载，
// 否则迟到的重连回调会在 window 被移除后抛 ReferenceError 并污染其他测试文件。
const mountedRenderers: ReactTestRenderer[] = [];

type Listener = (event: Event) => void;

interface DocumentedWindow {
  listeners: Map<string, Set<Listener>>;
  dispatch: (event: Event) => void;
}

// 文件变更 effect 依赖 window 上的事件绑定与定时器；这里给出可派发的最小实现。
function installWindow(port: number): DocumentedWindow {
  const listeners = new Map<string, Set<Listener>>();
  const dispatch = (event: Event) => {
    for (const listener of listeners.get(event.type) ?? []) {
      listener(event);
    }
  };
  Object.defineProperty(globalThis, "window", {
    configurable: true,
    value: {
      location: { port: String(port), origin: `http://127.0.0.1:${port}` },
      setTimeout: globalThis.setTimeout.bind(globalThis),
      clearTimeout: globalThis.clearTimeout.bind(globalThis),
      addEventListener: (type: string, listener: Listener) => {
        const bucket = listeners.get(type) ?? new Set<Listener>();
        bucket.add(listener);
        listeners.set(type, bucket);
      },
      removeEventListener: (type: string, listener: Listener) => {
        listeners.get(type)?.delete(listener);
      },
    },
  });
  return { listeners, dispatch };
}

function apiResponse(data: unknown): Response {
  if (data && typeof data === "object" && "items" in data && "path" in data) {
    data = { directory_key: { workspace_id: OWNER.workspaceId, scope: "workspace", root: ROOT, path: data.path },
      directory_revision: 1, ...data };
  }
  return Response.json({
    code: 0,
    message: "ok",
    request_id: "request-workspace-file-tree-changes-test",
    data,
  });
}

interface Harness {
  renderer: ReactTestRenderer;
  window: DocumentedWindow;
  releaseDeferred: () => void;
  deferredPaths: string[];
  deletedPaths: Set<string>;
  listingRequests: string[];
  listingSignals: Map<string, AbortSignal | null>;
}

async function mountTree(port: number, delayRefreshOf?: string, expanded = [ROOT]): Promise<Harness> {
  const windowHandle = installWindow(port);
  const deferred: Array<() => void> = [];
  const deferredPaths: string[] = [];
  // 后端在删除提交后不再列出该条目；列表请求据此复现真实返回。
  const deletedPaths = new Set<string>();
  const listingRequests: string[] = [];
  const listingSignals = new Map<string, AbortSignal | null>();
  globalThis.fetch = Object.assign(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = new URL(input instanceof Request ? input.url : String(input), "http://127.0.0.1");
    if (url.pathname.startsWith("/api/v1/")) {
      const headers = new Headers(init?.headers);
      expect(headers.get("X-Backyard-Target-Gateway-Id")).toBe(OWNER.gatewayId);
      expect(headers.get("X-Backyard-Workspace-Id")).toBe(OWNER.workspaceId);
    }
    if (url.pathname === "/api/gateway/auth/local-credential") {
      return apiResponse({ token: "token" });
    }
    if (url.pathname === "/api/v1/workspace/files/events" && JSON.parse(String(init?.body)).paths) return fileTreeWatchResponse(init);
    if (url.pathname === "/api/v1/workspace/files/roots") return apiResponse({ workspace_uri: ROOT, filesystem_uri: FILESYSTEM, filesystem_label: "/" });
    if (url.pathname !== "/api/v1/workspace/files") {
      throw new Error("未声明请求: " + url.pathname);
    }
    const path = url.searchParams.get("path") || ROOT;
    const delayRefresh = path === delayRefreshOf && listingRequests.includes(path);
    listingRequests.push(path);
    listingSignals.set(
      path,
      (input instanceof Request ? input.signal : null) ?? init?.signal ?? null,
    );
    if (path === `${ROOT}/src/gone` || delayRefresh) {
      deferredPaths.push(path);
      await new Promise<void>((resolve) => { deferred.push(resolve); });
    }
    const items: WorkspaceFileNode[] = (
      path === ROOT
        ? [fileNode(`${ROOT}/src`, "directory")]
        : path === `${ROOT}/src`
          ? [fileNode(`${ROOT}/src/gone`, "directory"), fileNode(`${ROOT}/src/kept`, "directory")]
          : [fileNode(path + "/a.ts", "file")]
    ).filter((item) => !deletedPaths.has(item.path));
    return apiResponse({ root_path: path, path, items, truncated: false, next_cursor: null });
  }, { preconnect: originalFetch.preconnect });

  let renderer!: ReactTestRenderer;
  await act(async () => {
    renderer = create(
      <WorkspaceFileTree
        active
        apiPort={port}
        workspaceId={WORKSPACE_KEY}
        workspaceName="project"
        activeFilePath={null}
        searchOpen={false}
        collapseVersion={0}
        expandedPaths={expanded}
        onExpandedPathsChange={() => {}}
        onCloseSearch={() => {}}
        onOpenFile={() => {}}
        onStatusChange={() => {}}
      />,
    );
  });
  mountedRenderers.push(renderer);
  return {
    renderer,
    window: windowHandle,
    releaseDeferred: () => { deferred.splice(0).forEach((resolve) => resolve()); },
    deferredPaths,
    deletedPaths,
    listingRequests,
    listingSignals,
  };
}

function titlesOf(renderer: ReactTestRenderer): string[] {
  return renderer.root
    .findAll((node) => node.type === "button" && typeof node.props?.onClick === "function")
    .map((node) => String(node.props["data-file-uri"]));
}

async function settle(ms = 30): Promise<void> {
  await act(async () => {
    await new Promise((resolve) => setTimeout(resolve, ms));
  });
}

function clickByTitle(renderer: ReactTestRenderer, title: string): void {
  const target = renderer.root.find(
    (node) => node.type === "button" && typeof node.props?.onClick === "function" && node.props["data-file-uri"] === title,
  );
  act(() => {
    target.props.onClick();
  });
}

function dispatchChange(handle: Harness, kind: "delete" | "edit", absolutePath: string): void {
  act(() => {
    handle.window.dispatch(new CustomEvent<WorkspaceFileChangesEventDetail>(
      WORKSPACE_FILE_CHANGES_EVENT,
      { detail: { workspaceId: WORKSPACE_KEY, directories: [], snapshots: [], changes: [{ kind, path: absolutePath }] } },
    ));
  });
  if (kind === "delete") handle.deletedPaths.add(absolutePath);
}

afterEach(() => {
  act(() => {
    mountedRenderers.splice(0).forEach((renderer) => renderer.unmount());
  });
  globalThis.fetch = originalFetch;
  restoreGlobalDescriptor("window", originalWindowDescriptor);
});

describe("工作区文件树文件变更边界", () => {
  test("外部变化刷新父目录期间保留可见行，完成后不重读未变化的展开子目录", async () => {
    const src = `${ROOT}/src`;
    const kept = `${src}/kept`;
    const handle = await mountTree(49_703, src, [ROOT, src, kept]);
    await settle();
    const before = titlesOf(handle.renderer);
    expect(before).toContain(`${kept}/a.ts`);
    dispatchChange(handle, "edit", `${src}/gone`);
    await settle(320);
    expect(handle.deferredPaths).toEqual([src]);
    expect(titlesOf(handle.renderer)).toEqual(before);
    handle.releaseDeferred();
    await settle();
    expect(titlesOf(handle.renderer)).toEqual(before);
    expect(handle.listingRequests).toEqual([ROOT, src, kept, src]);
  });

  test("删除展开中的目录后迟到响应不再把它渲染回来", async () => {
    const port = 49_701;
    const handle = await mountTree(port);
    await settle();
    clickByTitle(handle.renderer, `${ROOT}/src`);
    await settle();
    expect(titlesOf(handle.renderer)).toContain(`${ROOT}/src/gone`);

    // 展开 gone 会发起请求，但该请求在删除派发之后才会返回。
    clickByTitle(handle.renderer, `${ROOT}/src/gone`);
    await settle();
    expect(handle.deferredPaths).toEqual([`${ROOT}/src/gone`]);

    dispatchChange(handle, "delete", `${ROOT}/src/gone`);
    await settle(300);
    expect(titlesOf(handle.renderer)).not.toContain(`${ROOT}/src/gone`);
    // 删除必须真正中止在途请求，而不是等它返回后再丢弃：请求所用的
    // AbortSignal 必须在删除派发后已经进入 aborted 状态。
    const inFlightSignal = handle.listingSignals.get(`${ROOT}/src/gone`);
    expect(inFlightSignal?.aborted).toBe(true);

    handle.releaseDeferred();
    await settle(50);
    expect(titlesOf(handle.renderer)).not.toContain(`${ROOT}/src/gone`);
    expect(titlesOf(handle.renderer)).toContain(`${ROOT}/src/kept`);
  });

  test("删除子目录后父级强制重新读取后端，被删除的子目录不再渲染", async () => {
    const port = 49_702;
    const handle = await mountTree(port);
    await settle();
    clickByTitle(handle.renderer, `${ROOT}/src`);
    await settle();
    expect(titlesOf(handle.renderer)).toContain(`${ROOT}/src/kept`);
    dispatchChange(handle, "delete", `${ROOT}/src/kept`);
    await settle(300);
    expect(handle.deletedPaths.has(`${ROOT}/src/kept`)).toBe(true);
    expect(handle.listingRequests.filter((path) => path === `${ROOT}/src`).length)
      .toBeGreaterThan(1);
    expect(titlesOf(handle.renderer)).not.toContain(`${ROOT}/src/kept`);
    expect(titlesOf(handle.renderer)).toContain(`${ROOT}/src/gone`);
  });
});
