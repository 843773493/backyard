import { fileTreeWatchResponse } from "./workspaceFileTreeTestFixtures";
import { useRealtimeSocket } from "../../../../../../../tests/harness/js/realtime-socket";
import { afterEach, describe, expect, test } from "bun:test";
import React from "react";
import { act, create, type ReactTestRenderer } from "react-test-renderer";

import WorkspaceFileTreeWithFavorites from "./WorkspaceFileTreeWithFavorites";
import { restoreGlobalDescriptor } from "../../../tests/testGlobals";
import { gatewayWorkspaceKey } from "../../../api/workspaceIdentity";

useRealtimeSocket();

const OWNER = { gatewayId: "gateway_00000000000040008000000000000001", workspaceId: "00000000-0000-4000-8000-000000000001" };
const WORKSPACE_KEY = gatewayWorkspaceKey(OWNER);
const ROOT = `backyard://workspace/${OWNER.workspaceId}/resources/files/root`;
const FILESYSTEM = `backyard://gateway/${OWNER.gatewayId}/resources/files/01900000000070008000000000000001`;

const originalFetch = globalThis.fetch;
const originalWindowDescriptor = Object.getOwnPropertyDescriptor(globalThis, "window");

const mountedRenderers: ReactTestRenderer[] = [];

type Listener = (event: Event) => void;

function installWindow(port: number): void {
  const listeners = new Map<string, Set<Listener>>();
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
}

function apiResponse(data: unknown): Response {
  if (data && typeof data === "object" && "items" in data && "path" in data) {
    data = { directory_key: { workspace_id: OWNER.workspaceId, scope: "workspace", root: ROOT, path: data.path },
      directory_revision: 1, ...data };
  }
  return Response.json({
    code: 0,
    message: "ok",
    request_id: "request-file-tree-settings-test",
    data,
  });
}

interface Harness {
  renderer: ReactTestRenderer;
  rootsRequests: number;
  settingsRequests: number;
  statuses: string[];
  failSettings: boolean;
  failRoots: boolean;
  holdRoots: boolean;
  releaseRoots: (() => void) | null;
}

async function settle(ms = 30): Promise<void> {
  await act(async () => {
    await new Promise((resolve) => setTimeout(resolve, ms));
  });
}

/** 挂载文件树：快捷路径设置接口始终 500，用于复现「永久加载态」。 */
async function mountTree(
  port: number,
  failSettings = true,
  failRoots = false,
  holdRoots = false,
): Promise<Harness> {
  installWindow(port);
  const handle: Harness = {
    renderer: undefined as unknown as ReactTestRenderer,
    rootsRequests: 0,
    settingsRequests: 0,
    statuses: [],
    failSettings,
    failRoots,
    holdRoots,
    releaseRoots: null,
  };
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
    if (url.pathname === "/api/v1/workspace/files/roots") {
      handle.rootsRequests += 1;
      if (handle.holdRoots) {
        return new Promise<Response>((resolve) => {
          handle.releaseRoots = () => resolve(apiResponse({
            workspace_uri: ROOT,
            filesystem_uri: FILESYSTEM,
            filesystem_label: "/",
          }));
        });
      }
      if (handle.failRoots) {
        return new Response(JSON.stringify({ detail: "工作区文件根读取失败" }), {
          status: 500,
          statusText: "Internal Server Error",
          headers: { "content-type": "application/json" },
        });
      }
      return apiResponse({ workspace_uri: ROOT, filesystem_uri: FILESYSTEM, filesystem_label: "/" });
    }
    if (url.pathname.endsWith("/file-tree-settings")) {
      handle.settingsRequests += 1;
      if (handle.failSettings) {
        return new Response(JSON.stringify({ detail: "会话存在性校验失败" }), {
          status: 500,
          statusText: "Internal Server Error",
          headers: { "content-type": "application/json" },
        });
      }
      return apiResponse({
        session_id: "ses_settings",
        session_shortcuts: [],
      });
    }
    if (url.pathname === "/api/v1/workspace/files") {
      return apiResponse({
        root_path: url.searchParams.get("path") || ROOT,
        path: url.searchParams.get("path") || ROOT,
        items: [],
        truncated: false,
        next_cursor: null,
      });
    }
    throw new Error("未声明请求: " + url.pathname);
  }, { preconnect: originalFetch.preconnect });

  await act(async () => {
    handle.renderer = create(
      <WorkspaceFileTreeWithFavorites
        active
        apiPort={port}
        workspaceId={WORKSPACE_KEY}
        workspaceName="project"
        sessionId="ses_settings"
        activeFilePath={null}
        searchOpen={false}
        collapseVersion={0}
        expandedPaths={[ROOT]}
        onExpandedPathsChange={() => {}}
        onCloseSearch={() => {}}
        onOpenFile={() => {}}
        onStatusChange={(text) => handle.statuses.push(text)}
      />,
    );
  });
  mountedRenderers.push(handle.renderer);
  return handle;
}

function treeBusy(renderer: ReactTestRenderer): boolean {
  return Boolean(renderer.root.findByProps({ role: "tree" }).props["aria-busy"]);
}

const hasClass = (name: string) => (node: { props: { className?: string } }) =>
  node.props.className?.split(/\s+/).includes(name) === true;

function settingsErrorCards(renderer: ReactTestRenderer): number {
  return renderer.root.findAll(hasClass("files-tree-settings-error")).length;
}

afterEach(() => {
  act(() => {
    mountedRenderers.splice(0).forEach((renderer) => renderer.unmount());
  });
  globalThis.fetch = originalFetch;
  restoreGlobalDescriptor("window", originalWindowDescriptor);
});

describe("工作区文件树快捷路径设置读取失败", () => {
  test("设置接口失败后不得永久停在加载态，且必须给出可见错误与重试入口", async () => {
    const handle = await mountTree(49_801);
    await settle(400);

    expect(handle.settingsRequests).toBe(1);
    // 失败必须落在状态栏之外的可见出口：文件树自身要出错误卡，而不是继续转圈。
    expect(handle.statuses.some((text) => text.includes("读取文件夹收藏失败"))).toBe(true);
    expect(treeBusy(handle.renderer)).toBe(false);
    expect(settingsErrorCards(handle.renderer)).toBe(1);
  });

  test("点击重试后重新读取设置并恢复正常渲染", async () => {
    const handle = await mountTree(49_802);
    await settle(400);
    handle.failSettings = false;

    act(() => {
      handle.renderer.root
        .find(hasClass("files-tree-settings-retry"))
        .props.onClick();
    });
    await settle(400);

    expect(handle.settingsRequests).toBe(2);
    expect(treeBusy(handle.renderer)).toBe(false);
    expect(settingsErrorCards(handle.renderer)).toBe(0);
  });

  test("根目录加载不挤占错误反馈，设置错误持续可见", async () => {
    const handle = await mountTree(49_804, true, false, true);
    await settle(300);

    const notificationRow = handle.renderer.root.findByProps({
      className: "files-tree-notification-row",
    });
    expect(hasClass("files-tree-settings-error")(notificationRow.findByProps({ role: "alert" }))).toBe(true);
    expect(handle.renderer.root.findAll(hasClass("files-tree-notification-next"))).toHaveLength(0);
    expect(handle.renderer.root.findAllByProps({ className: "files-tree-notification-loading" })).toHaveLength(0);

    handle.releaseRoots?.();
    await settle();
    expect(handle.rootsRequests).toBe(1);
    expect(settingsErrorCards(handle.renderer)).toBe(1);
  });

  test("工作区加载仅更新 busy 状态，不插入树前提示行", async () => {
    const handle = await mountTree(49_805, false);
    await settle(50);

    expect(treeBusy(handle.renderer)).toBe(true);
    expect(handle.renderer.root.findAllByProps({ className: "files-tree-notification-loading" })).toHaveLength(0);
    expect(handle.renderer.root.findByProps({ role: "tree" }).parent?.props.className)
      .toBe("workspace-file-tree");

    await settle(250);

    expect(treeBusy(handle.renderer)).toBe(false);
    expect(handle.renderer.root.findAllByProps({
      className: "files-tree-notification-loading",
    })).toHaveLength(0);
    expect(handle.renderer.root.findByProps({ role: "tree" }).parent?.props.className)
      .toBe("workspace-file-tree");
  });

  test("并发错误能逐条切换且根目录重试不会清除快捷路径错误", async () => {
    const handle = await mountTree(49_803, true, true);
    await settle(400);

    const notificationRow = handle.renderer.root.findByProps({
      className: "files-tree-notification-row",
    });
    expect(notificationRow.findByProps({ role: "alert" }).findByType("span").children.join(""))
      .toContain("工作区文件根读取失败");
    expect(handle.renderer.root.find(hasClass("files-tree-notification-next")).findAllByType("span")[0].children.join("")).toBe("1/2");

    act(() => {
      handle.renderer.root.find(hasClass("files-tree-notification-next")).props.onClick();
    });

    const nextNotificationRow = handle.renderer.root.findByProps({
      className: "files-tree-notification-row",
    });
    expect(hasClass("files-tree-settings-error")(nextNotificationRow.findByProps({ role: "alert" }))).toBe(true);
    expect(handle.renderer.root.find(hasClass("files-tree-notification-next")).findAllByType("span")[0].children.join("")).toBe("2/2");
    expect(settingsErrorCards(handle.renderer)).toBe(1);

    act(() => {
      handle.renderer.root.find(hasClass("files-tree-notification-next")).props.onClick();
    });
    const rootErrorAlert = handle.renderer.root.findByProps({ role: "alert" });
    expect(rootErrorAlert.findByType("span").children.join(""))
      .toContain("工作区文件根读取失败");

    handle.failRoots = false;
    act(() => {
      rootErrorAlert.findByType("button").props.onClick();
    });
    await settle(100);

    expect(handle.rootsRequests).toBe(2);
    expect(handle.settingsRequests).toBe(1);
    expect(settingsErrorCards(handle.renderer)).toBe(1);
    expect(handle.renderer.root.findAll(hasClass("files-tree-notification-next"))).toHaveLength(0);
  });
});
