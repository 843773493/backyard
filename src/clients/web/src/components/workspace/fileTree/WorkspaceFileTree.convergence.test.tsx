import type { FileTreeMenuRequest } from "./WorkspaceFileTreeContextMenu";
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
import { installWorkspaceFileIntentStoreMock } from "../../../tests/workspaceFileIntentStoreMock";
import { gatewayWorkspaceKey } from "../../../api/workspaceIdentity";
import { useRealtimeSocket } from "../../../../../../../tests/harness/js/realtime-socket";

useRealtimeSocket();

const OWNER = { gatewayId: "gateway_00000000000040008000000000000001", workspaceId: "00000000-0000-4000-8000-000000000001" };
const WORKSPACE_KEY = gatewayWorkspaceKey(OWNER);
const ROOT = `backyard://workspace/${OWNER.workspaceId}/resources/files/root`;
const FILESYSTEM = `backyard://gateway/${OWNER.gatewayId}/resources/files/01900000000070008000000000000001`;

const originalFetch = globalThis.fetch;
const originalWindowDescriptor = Object.getOwnPropertyDescriptor(globalThis, "window");

// 打开右键菜单会挂载 AnchoredOverlay；@floating-ui 用 `instanceof Element` 判定
// 引用，测试环境没有这些全局，补最小构造器以免在被动副作用里抛 ReferenceError。
class OverlayElementStub {}
const OVERLAY_GLOBALS = { Element: OverlayElementStub, Node: OverlayElementStub } as const;
const originalOverlayGlobals = Object.fromEntries(
  Object.keys(OVERLAY_GLOBALS).map((name) => [
    name,
    Object.getOwnPropertyDescriptor(globalThis, name),
  ]),
);

const mountedRenderers: ReactTestRenderer[] = [];
const intentMocks: ReturnType<typeof installWorkspaceFileIntentStoreMock>[] = [];

type Listener = (event: Event) => void;

interface DocumentedWindow {
  dispatch: (event: Event) => void;
}

function installWindow(port: number): DocumentedWindow {
  const listeners = new Map<string, Set<Listener>>();
  const dispatch = (event: Event) => {
    for (const listener of listeners.get(event.type) ?? []) {
      listener(event);
    }
  };
  for (const [name, value] of Object.entries(OVERLAY_GLOBALS)) {
    Object.defineProperty(globalThis, name, { configurable: true, value });
  }
  Object.defineProperty(globalThis, "window", {
    configurable: true,
    value: {
      location: { port: String(port), origin: `http://127.0.0.1:${port}` },
      setTimeout: globalThis.setTimeout.bind(globalThis),
      clearTimeout: globalThis.clearTimeout.bind(globalThis),
      ...OVERLAY_GLOBALS,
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
  return { dispatch };
}

function apiResponse(data: unknown): Response {
  if (data && typeof data === "object" && "items" in data && "path" in data) {
    data = { directory_key: { workspace_id: OWNER.workspaceId, scope: "workspace", root: ROOT, path: data.path },
      directory_revision: 1, ...data };
  }
  return Response.json({
    code: 0,
    message: "ok",
    request_id: "request-file-tree-convergence-test",
    data,
  });
}

interface Harness {
  changeActive(active: boolean): Promise<void>;
  menu: () => FileTreeMenuRequest | undefined;
  renderer: ReactTestRenderer;
  window: DocumentedWindow;
  listingRequests: string[];
  listingSignals: (AbortSignal | null | undefined)[];
  subscriptions: string[][];
  identityRequests: string[];
  directoryItems: Map<string, WorkspaceFileNode[]>;
}

/** 每次 GET /workspace/files 都按 directoryItems 的当前快照返回，便于断言重载次数与被替换内容。 */
async function mountTree(port: number, expanded = [ROOT, `${ROOT}/src`, `${ROOT}/other`]): Promise<Harness> {
  intentMocks.push(installWorkspaceFileIntentStoreMock());
  const windowHandle = installWindow(port);
  const listingRequests: string[] = [];
  const listingSignals: (AbortSignal | null | undefined)[] = [];
  const subscriptions: string[][] = [];
  const identityRequests: string[] = [];
  const directoryItems = new Map<string, WorkspaceFileNode[]>([
    [ROOT, expanded.slice(1).map(path => fileNode(path, "directory"))],
    [expanded[1], [fileNode(expanded[1] + "/old.ts")]],
    [expanded[2], [fileNode(expanded[2] + "/b.ts")]],
  ]);
  const receipts = new Map<string, Record<string, unknown>>();
  const observeOperation = new Map<string, () => void>();
  globalThis.fetch = Object.assign(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = new URL(input instanceof Request ? input.url : String(input), "http://127.0.0.1");
    if (url.pathname.startsWith("/api/v1/")) {
      const headers = new Headers(init?.headers);
      expect(headers.get("X-Backyard-Target-Gateway-Id")).toBe(OWNER.gatewayId);
      expect(headers.get("X-Backyard-Workspace-Id")).toBe(OWNER.workspaceId);
    }
    if (["/api/v1/workspace", "/api/v1/workspace/files/roots"].includes(url.pathname)) {
      identityRequests.push(url.pathname);
    }
    if (url.pathname === "/api/gateway/auth/local-credential") {
      return apiResponse({ token: "token" });
    }
    if (url.pathname === "/api/v1/workspace/files/events" && JSON.parse(String(init?.body)).paths) {
      subscriptions.push(JSON.parse(String(init?.body)).paths);
      return fileTreeWatchResponse(init);
    }
    if (url.pathname === "/api/v1/workspace/files/roots") return apiResponse({ workspace_uri: ROOT, filesystem_uri: FILESYSTEM, filesystem_label: "/" });
    if (url.pathname === "/api/v1/workspace") return apiResponse({ workspace_id: OWNER.workspaceId, root_path: ROOT });
    if (url.pathname === "/api/v1/workspace/files/events") {
      const ids: string[] = JSON.parse(String(init?.body)).operation_ids ?? [];
      const encoder = new TextEncoder();
      return new Response(new ReadableStream({
        start(stream) {
          const send = (event: string, operation_ids: string[]) => stream.enqueue(encoder.encode(JSON.stringify({
            type: "event", event, id: null,
            data: { changes: [], overflow: false, directories: [], invalidated_roots: [], operation_ids },
          }) + "\n"));
          for (const id of ids) observeOperation.set(id, () => send("changes", [id]));
          send("ready", []);
        },
        cancel() { for (const id of ids) observeOperation.delete(id); },
      }), { headers: { "Content-Type": "application/x-ndjson" } });
    }
    if (url.pathname === "/api/v1/workspace/files/operations") {
      expect(url.searchParams.get("expected_workspace_id")).toBe(OWNER.workspaceId);
      const receipt = receipts.get(url.searchParams.get("operation_id") ?? "");
      return receipt ? apiResponse({ operations: [receipt], worker_state: "running" })
        : Response.json({ detail: "原操作不存在" }, { status: 404 });
    }
    if (url.pathname === "/api/v1/workspace/files") {
      const path = url.searchParams.get("path") || ROOT;
      listingRequests.push(path);
      listingSignals.push(init?.signal);
      return apiResponse({
        root_path: path,
        path,
        items: directoryItems.get(path) ?? [],
        truncated: false,
        next_cursor: null,
      });
    }
    if (url.pathname === "/api/v1/workspace/files/entries") {
      const path = url.searchParams.get("path") || ROOT;
      const next = [...(directoryItems.get(path) ?? []), fileNode(`${path}/new.ts`, "file")];
      directoryItems.set(path, next);
      const command = JSON.parse(String(init?.body));
      const key = command.intent.directory_key;
      expect(key).toEqual({ workspace_id: OWNER.workspaceId, scope: "workspace", root: ROOT, path: `${ROOT}/src` });
      expect(command.intent.expected_directory_revision).toBe(1);
      const snapshot = { root_path: ROOT, path, items: next, truncated: false, limit: 500,
        next_cursor: null, directory_key: key, directory_revision: 2 };
      const queued = { operation_id: command.intent.client_operation_id, client_sequence: command.intent.client_sequence,
        queue_seq: 1, kind: "create", state: "queued", receipt_revision: 1, effect: "none", items: [], directories: [], snapshots: [] };
      receipts.set(queued.operation_id, { ...queued, state: "committed", effect: "complete", receipt_revision: 3,
        directories: [{ directory_key: key, directory_revision: 2, exists: true }], snapshots: [snapshot] });
      observeOperation.get(queued.operation_id)?.();
      return Response.json({ request_id: "request-file-tree-202", data: queued }, { status: 202 });
    }
    throw new Error("未声明请求: " + url.pathname);
  }, { preconnect: originalFetch.preconnect });

  let menu: FileTreeMenuRequest | undefined;
  let renderer!: ReactTestRenderer;
  const tree = (active: boolean) => (
    <WorkspaceFileTree
      active={active}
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
      showFileTreeMenu={request => { menu = request; return request.onHide; }}
      onStatusChange={() => {}}
    />
  );
  await act(async () => { renderer = create(tree(true)); });
  const changeActive = async (active: boolean) => {
    await act(async () => renderer.update(tree(active)));
  };
  mountedRenderers.push(renderer);
  return { renderer, changeActive, menu: () => menu, window: windowHandle, listingRequests, listingSignals, subscriptions, identityRequests, directoryItems };
}

function titlesOf(renderer: ReactTestRenderer): string[] {
  return renderer.root
    .findAll((node) => node.type === "button" && typeof node.props?.["data-file-uri"] === "string")
    .map((node) => String(node.props["data-file-uri"]));
}

async function settle(ms = 30): Promise<void> {
  await act(async () => {
    await new Promise((resolve) => setTimeout(resolve, ms));
  });
}

function findButton(renderer: ReactTestRenderer, title: string) {
  return renderer.root.find(
    (node) => node.type === "button" && typeof node.props?.onClick === "function" && node.props["data-file-uri"] === title,
  );
}

function openMenu(renderer: ReactTestRenderer, title: string): void {
  const target = findButton(renderer, title);
  act(() => {
    target.props.onContextMenu({ preventDefault: () => {}, stopPropagation: () => {}, currentTarget: { ownerDocument: { defaultView: window } }, button: 2, pageX: 5, pageY: 6 });
  });
}

function dispatchChange(handle: Harness, kind: string, absolutePath: string): void {
  act(() => {
    handle.window.dispatch(new CustomEvent<WorkspaceFileChangesEventDetail>(
      WORKSPACE_FILE_CHANGES_EVENT,
      { detail: { workspaceId: WORKSPACE_KEY, directories: [], snapshots: [], changes: [{ kind, path: absolutePath }] } },
    ));
  });
}

function requestCount(handle: Harness, path: string): number {
  return handle.listingRequests.filter((requested) => requested === path).length;
}

afterEach(() => {
  act(() => {
    mountedRenderers.splice(0).forEach((renderer) => renderer.unmount());
  });
  intentMocks.splice(0).forEach((mock) => mock.restore());
  globalThis.fetch = originalFetch;
  restoreGlobalDescriptor("window", originalWindowDescriptor);
  for (const [name, descriptor] of Object.entries(originalOverlayGlobals)) {
    restoreGlobalDescriptor(name, descriptor);
  }
});

describe("工作区文件树精确收敛", () => {
  test("跨组冷开和隐藏切回每个目录只核对一次，隐藏期间同路径替换沿新列表展示", async () => {
    const paths = [ROOT, ROOT + "/z-last", ...Array.from({ length: 99 }, (_, i) => ROOT + "/d" + i)];
    const handle = await mountTree(49_903, paths);
    const { renderer, changeActive, directoryItems, subscriptions, listingRequests, listingSignals } = handle;
    for (const [round, name] of ["old.ts", "old.ts", "replacement"].entries()) {
      if (round) {
        await changeActive(false);
        directoryItems.set(paths[1], [fileNode(paths[1] + "/" + name)]);
        await changeActive(true);
      }
      await settle();
      expect(subscriptions.splice(0).map(group => group.length)).toEqual([100, 1]);
      expect(listingRequests.splice(0).sort()).toEqual([...paths].sort());
      expect(listingSignals.splice(0).every(signal => signal?.aborted === false)).toBe(true);
      expect(titlesOf(renderer)).toContain(paths[1] + "/" + name);
      if (name === "replacement") expect(titlesOf(renderer)).not.toContain(paths[1] + "/old.ts");
    }
  }, 15_000);

  test("隐藏期间删除目录或替换为文件，切回按完整父列表跳过子树", async () => {
    const { changeActive, directoryItems, listingRequests, renderer } = await mountTree(49_904);
    await settle();
    expect(titlesOf(renderer)).toContain(ROOT + "/src/old.ts");
    await changeActive(false);
    listingRequests.length = 0;
    directoryItems.set(ROOT, [fileNode(ROOT + "/other", "file")]);
    await changeActive(true);
    await settle();
    expect(listingRequests).toEqual([ROOT]);
    expect(titlesOf(renderer)).not.toContain(ROOT + "/src");
    expect(titlesOf(renderer)).not.toContain(ROOT + "/other/b.ts");
  });

  test("菜单退出和隐藏后，原写操作不能转到替换后的同名目录", async () => {
    const handle = await mountTree(49_907);
    await settle();
    openMenu(handle.renderer, `${ROOT}/src`);
    await settle();
    const original = handle.menu()!;
    expect(original.check).toBeFunction();
    original.check!();
    await handle.changeActive(false);
    expect(original.check).toThrow("选中的资源已变化");
    handle.directoryItems.set(ROOT, [fileNode(`${ROOT}/src`, "directory")]);
    await handle.changeActive(true);
    await settle();
    expect(original.check).toThrow("选中的资源已变化");
  });

  test("单目录写操作成功后只替换该目录且不触发任何目录重拉", async () => {
    const port = 49_901;
    const handle = await mountTree(port);
    await settle();

    // 展开 src 与 other 各一次目录读取，根目录一次。
    expect(requestCount(handle, `${ROOT}/src`)).toBe(1);
    expect(requestCount(handle, `${ROOT}/other`)).toBe(1);
    expect(requestCount(handle, ROOT)).toBe(1);

    const identityBefore = handle.identityRequests.length;
    openMenu(handle.renderer, `${ROOT}/src`);
    await settle();
    const request = handle.menu()!;
    const createFile = request.groups.flat().find(action => action.label === "新建文件")!;
    act(() => { request.onHide(); createFile.run(); });
    const dialog = handle.renderer.root.findByType("dialog");
    act(() => dialog.findByType("input").props.onChange({ target: { value: "new.ts" } }));
    await act(async () => dialog.findByType("form").props.onSubmit({ preventDefault() {} }));
    for (let attempt = 0; attempt < 150 && !titlesOf(handle.renderer).includes(`${ROOT}/src/new.ts`); attempt += 1) {
      await settle(10);
    }

    // 身份沿轻量接口核验；目录直接消费权威快照，不为冻结 intent 重拉根目录正文。
    expect(requestCount(handle, `${ROOT}/src`)).toBe(1);
    expect(requestCount(handle, `${ROOT}/other`)).toBe(1);
    expect(requestCount(handle, ROOT)).toBe(1);
    expect(handle.listingRequests).toEqual([ROOT, `${ROOT}/other`, `${ROOT}/src`]);
    expect(handle.identityRequests.slice(identityBefore)).toEqual(expect.arrayContaining([
      "/api/v1/workspace", "/api/v1/workspace/files/roots",
    ]));
    const errors = handle.renderer.root.findAllByProps({ role: "alert" });
    expect(errors.flatMap(error => error.findAllByType("span").map(span => span.props.title).filter(Boolean))).toEqual([]);
    expect(titlesOf(handle.renderer)).toContain(`${ROOT}/src/new.ts`);
  });

  test("外部变更按受影响父目录收敛，不触发整树重载", async () => {
    const port = 49_902;
    const handle = await mountTree(port);
    await settle();
    expect(requestCount(handle, `${ROOT}/src`)).toBe(1);
    expect(requestCount(handle, `${ROOT}/other`)).toBe(1);

    // 让下次读取 src 时返回新增条目，复现外部（Agent/终端）写入。
    handle.directoryItems.set(`${ROOT}/src`, [
      fileNode(`${ROOT}/src/old.ts`, "file"),
      fileNode(`${ROOT}/src/added.ts`, "file"),
    ]);
    dispatchChange(handle, "create", `${ROOT}/src/added.ts`);
    await settle(320);

    // 只有受影响父目录被重取一次；根目录与兄弟目录不受影响。
    expect(requestCount(handle, `${ROOT}/src`)).toBe(2);
    expect(requestCount(handle, `${ROOT}/other`)).toBe(1);
    expect(requestCount(handle, ROOT)).toBe(1);
    expect(handle.listingRequests).toHaveLength(4);
    expect(titlesOf(handle.renderer)).toContain(`${ROOT}/src/added.ts`);
  });
});
