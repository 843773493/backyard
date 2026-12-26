import { useRealtimeSocket } from "../../../../../../../tests/harness/js/realtime-socket";
import { afterEach, describe, expect, test } from "bun:test";
import React from "react";
import { act, create, type ReactTestRenderer } from "react-test-renderer";
import { VirtuosoMockContext } from "react-virtuoso";
import { fileTreeWatchResponse, fileTreeNodeFixture } from "./workspaceFileTreeTestFixtures";
import { gatewayWorkspaceKey } from "../../../api/workspaceIdentity";


useRealtimeSocket();

const OWNER = { gatewayId: "gateway_00000000000040008000000000000001", workspaceId: "00000000-0000-4000-8000-000000000001" };
const WORKSPACE_KEY = gatewayWorkspaceKey(OWNER);
const ROOT = `backyard://workspace/${OWNER.workspaceId}/resources/files/root`;
const FILESYSTEM = `backyard://gateway/${OWNER.gatewayId}/resources/files/01900000000070008000000000000001`;

const originalFetch = globalThis.fetch;
const originalWindowDescriptor = Object.getOwnPropertyDescriptor(globalThis, "window");

const mountedRenderers: ReactTestRenderer[] = [];

import WorkspaceFileTree from "./WorkspaceFileTree";

// 超过阈值时文件树走 react-virtuoso 扁平行路径。用真实 Virtuoso + 固定视口/行高的
// VirtuosoMockContext 渲染，DOM 测量由 createNodeMock 提供宿主节点替身。
// 不再 mock.module("react-virtuoso")：bun 的模块替身是进程级且不可撤销的，会让同一
// 进程后续所有测试文件都看不到真实的 react-virtuoso。

class VirtuosoHostNodeStub {
  style = new Proxy({} as Record<string, string>, { get: () => "", set: () => true });
  offsetHeight = 600;
  offsetWidth = 800;
  scrollHeight = 600;
  scrollWidth = 800;
  scrollTop = 0;
  clientHeight = 600;
  clientWidth = 800;
  addEventListener() {}
  removeEventListener() {}
  appendChild() {}
  removeChild() {}
  setAttribute() {}
  removeAttribute() {}
  querySelector() { return null; }
  getBoundingClientRect() {
    return { x: 0, y: 0, top: 0, left: 0, right: 800, bottom: 600, width: 800, height: 600, toJSON: () => undefined };
  }
}

function installWindow(port: number): void {
  Object.defineProperty(globalThis, "window", {
    configurable: true,
    value: {
      location: { port: String(port), origin: `http://127.0.0.1:${port}` },
      setTimeout: globalThis.setTimeout.bind(globalThis),
      clearTimeout: globalThis.clearTimeout.bind(globalThis),
      addEventListener: () => {},
      removeEventListener: () => {},
    },
  });
}

function apiResponse(data: unknown): Response {
  if (data && typeof data === "object" && "items" in data && "path" in data) {
    data = { directory_key: { workspace_id: OWNER.workspaceId, scope: "workspace", root: ROOT, path: data.path },
      directory_revision: 1, ...data };
  }
  return Response.json({ code: 0, message: "ok", request_id: "req", data });
}

async function mount(
  port: number,
  activeFilePath: string | null,
  expanded: string[],
  searchOpen = false,
): Promise<ReactTestRenderer> {
  installWindow(port);
  const items = [
    fileTreeNodeFixture(`${ROOT}/big`, "directory"),
    ...Array.from({ length: 320 }, (_, index) =>
      fileTreeNodeFixture(`${ROOT}/file-${index}.ts`, "file", index)
    ),
  ];
  globalThis.fetch = Object.assign(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = new URL(input instanceof Request ? input.url : String(input), "http://127.0.0.1");
    if (url.pathname.startsWith("/api/v1/")) {
      const headers = new Headers(init?.headers);
      expect(headers.get("X-Backyard-Target-Gateway-Id")).toBe(OWNER.gatewayId);
      expect(headers.get("X-Backyard-Workspace-Id")).toBe(OWNER.workspaceId);
    }
    if (url.pathname === "/api/gateway/auth/local-credential") return apiResponse({ token: "t" });
    if (url.pathname === "/api/v1/workspace/files/events" && JSON.parse(String(init?.body)).paths) return fileTreeWatchResponse(init);
    if (url.pathname === "/api/v1/workspace/files/roots") return apiResponse({ workspace_uri: ROOT, filesystem_uri: FILESYSTEM, filesystem_label: "/" });
    const path = url.searchParams.get("path") || ROOT;
    return apiResponse({
      root_path: path,
      path,
      items: path === ROOT
        ? items
        : [fileTreeNodeFixture(`${path}/file-999.ts`, "file", 999)],
      truncated: false,
      next_cursor: null,
    });
  }, { preconnect: originalFetch.preconnect });
  let renderer!: ReactTestRenderer;
  await act(async () => {
    renderer = create(
      <VirtuosoMockContext.Provider value={{ viewportHeight: 300, itemHeight: 30 }}>
        <WorkspaceFileTree
          active
          apiPort={port}
          workspaceId={WORKSPACE_KEY}
          workspaceName="project"
          activeFilePath={activeFilePath}
          searchOpen={searchOpen}
          collapseVersion={0}
          expandedPaths={expanded}
          onExpandedPathsChange={() => {}}
          onCloseSearch={() => {}}
          onOpenFile={() => {}}
          onStatusChange={() => {}}
        />
      </VirtuosoMockContext.Provider>,
      { createNodeMock: () => new VirtuosoHostNodeStub() },
    );
  });
  mountedRenderers.push(renderer);
  await act(async () => { await new Promise((resolve) => setTimeout(resolve, 30)); });
  return renderer;
}

function rowFor(renderer: ReactTestRenderer, title: string) {
  return renderer.root.findAll(
    (node) => node.type === "button" && typeof node.props?.onClick === "function" && node.props["data-file-uri"] === title,
  );
}

function classOf(node: { props: { className?: string } }): string {
  return String(node.props.className ?? "");
}

afterEach(() => {
  act(() => { mountedRenderers.splice(0).forEach((r) => r.unmount()); });
  globalThis.fetch = originalFetch;
  if (originalWindowDescriptor) Object.defineProperty(globalThis, "window", originalWindowDescriptor);
  else Reflect.deleteProperty(globalThis, "window");
});

describe("工作区文件树虚拟滚动扁平行", () => {
  test("普通和虚拟文件树使用列表提示，展示可读路径并保留原 URI 供操作", async () => {
    const small = await mount(49_806, null, [FILESYSTEM]);
    const large = await mount(49_807, null, [ROOT]);
    for (const [renderer, paths] of [
      [small, [[ROOT, "project"], [FILESYSTEM, "/"], [`${FILESYSTEM}/file-999.ts`, "/file-999.ts"]]],
      [large, [[ROOT, "project"], [`${ROOT}/big`, "project › big"], [`${ROOT}/file-0.ts`, "project › file-0.ts"]]],
    ] as const) {
      for (const [path, label] of paths) {
        const [row] = rowFor(renderer, path);
        expect(row.props.title).toBeUndefined();
        expect(row.parent?.props).toMatchObject({ tooltipMode: "list", tooltip: label });
      }
    }
  });

  test("超过阈值时扁平行渲染活动文件与目录折叠标记", async () => {
    const port = 49_801;
    const renderer = await mount(port, `${ROOT}/file-7.ts`, [ROOT]);
    const activeRow = rowFor(renderer, `${ROOT}/file-7.ts`);
    expect(activeRow).toHaveLength(1);
    expect(classOf(activeRow[0])).toContain("active");
    const chevron = activeRow[0].find((n) => classOf(n).includes("files-tree-chevron"));
    expect(classOf(chevron)).toBe("codicon files-tree-chevron");
  });

  test("展开的目录扁平行带 directory 类与向下箭头", async () => {
    const port = 49_802;
    const renderer = await mount(port, `${ROOT}/file-7.ts`, [ROOT, `${ROOT}/big`]);
    const dirRow = rowFor(renderer, `${ROOT}/big`);
    expect(dirRow).toHaveLength(1);
    expect(classOf(dirRow[0])).toContain("directory");
    const chevron = dirRow[0].find((n) => classOf(n).includes("files-tree-chevron"));
    expect(classOf(chevron)).toContain("codicon-chevron-down");
  });

  test("未展开的目录扁平行带向右箭头", async () => {
    const port = 49_803;
    const renderer = await mount(port, null, [ROOT]);
    const dirRow = rowFor(renderer, `${ROOT}/big`);
    expect(dirRow).toHaveLength(1);
    const chevron = dirRow[0].find((n) => classOf(n).includes("files-tree-chevron"));
    expect(classOf(chevron)).toContain("codicon-chevron-right");
  });

  test("文件行展示字节大小而目录行不展示", async () => {
    const port = 49_804;
    const renderer = await mount(port, null, [ROOT]);
    const fileRow = rowFor(renderer, `${ROOT}/file-3.ts`);
    expect(fileRow[0].findAll((n) => classOf(n) === "files-tree-meta").length).toBe(1);
    const dirRow = rowFor(renderer, `${ROOT}/big`);
    expect(dirRow[0].findAll((n) => classOf(n) === "files-tree-meta").length).toBe(0);
  });

  test("筛选状态固定在搜索栏内，不覆盖可操作的文件树行", async () => {
    const port = 49_805;
    const renderer = await mount(port, null, [ROOT], true);
    const searchInput = renderer.root.findByProps({
      type: "search",
      "aria-label": "筛选文件",
    });

    await act(async () => {
      searchInput.props.onChange({ target: { value: "file-" } });
    });

    const searchStatus = renderer.root.findByProps({
      className: "files-tree-search-status",
    });
    expect(searchStatus.parent?.props.className).toBe("files-tree-search");
    expect(searchStatus.findByType("span").props.children).toBe("正在筛选：file-");

    const notifications = renderer.root.findByProps({
      className: "files-tree-notifications",
    });
    expect(notifications.findAll(
      (node) => classOf(node).includes("files-tree-search-status"),
    )).toHaveLength(0);
    expect(rowFor(renderer, `${ROOT}/file-0.ts`)).toHaveLength(1);
  });
});
