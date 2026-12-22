import { afterEach, describe, expect, spyOn, test } from "bun:test";
import React from "react";
import { act, create, type ReactTestRenderer } from "react-test-renderer";
import * as api from "../../api";
import type { WebUiLayoutSettings, WorkspaceFileContent } from "../../types/backend";
import WarmConfirmProvider from "../../components/shell/WarmConfirmProvider";
import { restoreGlobalDescriptor } from "../../tests/testGlobals";
import { useWorkspacePreviewTabs } from "./useWorkspacePreviewTabs";

const API_PORT = 49_741;
const originalWindowDescriptor = Object.getOwnPropertyDescriptor(globalThis, "window");

/** hook 会使用 window.setTimeout 做布局落库防抖与 beforeunload 监听，必须装上桩。 */
function installWindow(): void {
  Object.defineProperty(globalThis, "window", {
    configurable: true,
    value: {
      location: { port: String(API_PORT) },
      setTimeout: globalThis.setTimeout.bind(globalThis),
      clearTimeout: globalThis.clearTimeout.bind(globalThis),
      addEventListener: () => undefined,
      removeEventListener: () => undefined,
    },
  });
}

interface Deferred<T> {
  promise: Promise<T>;
  resolve: (value: T) => void;
  reject: (reason: unknown) => void;
}

function deferred<T>(): Deferred<T> {
  let resolve!: (value: T) => void;
  let reject!: (reason: unknown) => void;
  const promise = new Promise<T>((resolvePromise, rejectPromise) => {
    resolve = resolvePromise;
    reject = rejectPromise;
  });
  return { promise, resolve, reject };
}

function fileContent(path: string): WorkspaceFileContent {
  return {
    path,
    language: "text",
    content: `内容 ${path}`,
    revision: "rev-1",
  } as unknown as WorkspaceFileContent;
}

function layout(): WebUiLayoutSettings {
  return {
    workspace_preview_visible: true,
    workspace_preview_maximized: false,
    workspace_preview_file_paths: ["backyard://workspace/workspace-preview/resources/files/root/a.txt", "backyard://workspace/workspace-preview/resources/files/root/b.txt", "backyard://workspace/workspace-preview/resources/files/root/c.txt"],
    workspace_preview_active_file_path: "backyard://workspace/workspace-preview/resources/files/root/a.txt",
  } as unknown as WebUiLayoutSettings;
}

const renderers: ReactTestRenderer[] = [];
const restores: Array<() => void> = [];

afterEach(() => {
  for (const renderer of renderers.splice(0)) {
    act(() => renderer.unmount());
  }
  for (const restore of restores.splice(0)) restore();
  restoreGlobalDescriptor("window", originalWindowDescriptor);
});

async function flush(): Promise<void> {
  await act(async () => {
    await new Promise<void>((resolve) => setTimeout(resolve, 0));
  });
}

async function mountPreviewTabs(): Promise<{
  current: () => ReturnType<typeof useWorkspacePreviewTabs>;
}> {
  return await mountPreviewTabsWith(() => undefined);
}

async function mountPreviewTabsWith(
  onPersistLayout: (layout: WebUiLayoutSettings) => void,
): Promise<{
  current: () => ReturnType<typeof useWorkspacePreviewTabs>;
}> {
  installWindow();
  let current: ReturnType<typeof useWorkspacePreviewTabs> | undefined;

  function Probe(): React.ReactNode {
    current = useWorkspacePreviewTabs({
      apiPort: API_PORT,
      workspaceId: "workspace-preview",
      settingsLoaded: true,
      restoredLayout: layout(),
      onPersistLayout,
      onStatusChange: () => undefined,
    });
    return null;
  }

  let renderer: ReactTestRenderer | undefined;
  await act(async () => {
    renderer = create(
      <WarmConfirmProvider>
        <Probe />
      </WarmConfirmProvider>,
    );
  });
  renderers.push(renderer!);
  return { current: () => current! };
}

describe("useWorkspacePreviewTabs 预览页签切换的在途归属", () => {
  /** 挂载后依次点击两个占位页签，制造「先点的响应后到」这一真实序列。 */
  async function selectTwoTabs() {
    const requestB = deferred<WorkspaceFileContent>();
    const requestC = deferred<WorkspaceFileContent>();
    const getContent = spyOn(api, "getWorkspaceFileContent")
      .mockImplementation(async (_port, path) => {
        if (path === "backyard://workspace/workspace-preview/resources/files/root/b.txt") return await requestB.promise;
        if (path === "backyard://workspace/workspace-preview/resources/files/root/c.txt") return await requestC.promise;
        return fileContent(path);
      });
    restores.push(() => getContent.mockRestore());

    const mounted = await mountPreviewTabs();
    await flush();
    act(() => {
      mounted.current().selectWorkspacePreviewTab("backyard://workspace/workspace-preview/resources/files/root/b.txt");
    });
    await flush();
    act(() => {
      mounted.current().selectWorkspacePreviewTab("backyard://workspace/workspace-preview/resources/files/root/c.txt");
    });
    await flush();
    return { ...mounted, requestB, requestC };
  }

  test("先点 B 再点 C 时，B 的迟到响应不得把活动页签抢回 B", async () => {
    const { current, requestB, requestC } = await selectTwoTabs();
    expect(current().activePath).toBe("backyard://workspace/workspace-preview/resources/files/root/c.txt");

    // 用户已经切到 C，B 的响应此刻才回来。
    requestB.resolve(fileContent("backyard://workspace/workspace-preview/resources/files/root/b.txt"));
    await flush();
    expect(current().activePath).toBe("backyard://workspace/workspace-preview/resources/files/root/c.txt");
    expect(current().loadingPath).toBe("backyard://workspace/workspace-preview/resources/files/root/c.txt");

    requestC.resolve(fileContent("backyard://workspace/workspace-preview/resources/files/root/c.txt"));
    await flush();
    expect(current().activePath).toBe("backyard://workspace/workspace-preview/resources/files/root/c.txt");
    expect(current().loadingPath).toBeNull();
  });

  test("先点 B 再点 C 时，B 的迟到失败不得污染 C 的加载态与错误通道", async () => {
    const { current, requestB, requestC } = await selectTwoTabs();

    requestB.reject(new Error("文件读取失败 500"));
    await flush();
    // C 仍在装载中：B 的失败既不能写成全局错误，也不能把 C 的加载指示清掉。
    expect(current().error).toBeNull();
    expect(current().loadingPath).toBe("backyard://workspace/workspace-preview/resources/files/root/c.txt");
    expect(current().activePath).toBe("backyard://workspace/workspace-preview/resources/files/root/c.txt");

    requestC.resolve(fileContent("backyard://workspace/workspace-preview/resources/files/root/c.txt"));
    await flush();
    expect(current().error).toBeNull();
    expect(current().loadingPath).toBeNull();
    expect(current().activePath).toBe("backyard://workspace/workspace-preview/resources/files/root/c.txt");
  });

  test("页签在装载中被关闭后，迟到响应不得把它重新加回列表", async () => {
    const requestB = deferred<WorkspaceFileContent>();
    const getContent = spyOn(api, "getWorkspaceFileContent")
      .mockImplementation(async (_port, path) => (
        path === "backyard://workspace/workspace-preview/resources/files/root/b.txt" ? await requestB.promise : fileContent(path)
      ));
    restores.push(() => getContent.mockRestore());

    const { current } = await mountPreviewTabs();
    await flush();
    act(() => {
      current().selectWorkspacePreviewTab("backyard://workspace/workspace-preview/resources/files/root/b.txt");
    });
    await flush();
    // 用户不等 B 读完就关掉它。
    await act(async () => {
      await current().closeWorkspaceFilePreview("backyard://workspace/workspace-preview/resources/files/root/b.txt");
    });
    expect(current().tabs.some((tab) => tab.path === "backyard://workspace/workspace-preview/resources/files/root/b.txt")).toBe(false);

    requestB.resolve(fileContent("backyard://workspace/workspace-preview/resources/files/root/b.txt"));
    await flush();
    expect(current().tabs.some((tab) => tab.path === "backyard://workspace/workspace-preview/resources/files/root/b.txt")).toBe(false);
  });

  test("从预览切回文件树后，迟到的文件读取不会盖住文件树", async () => {
    const { current, requestB, requestC } = await selectTwoTabs();
    act(() => current().setVisible(false));
    expect(current().loadingPath).toBeNull();

    requestB.resolve(fileContent("backyard://workspace/workspace-preview/resources/files/root/b.txt"));
    requestC.resolve(fileContent("backyard://workspace/workspace-preview/resources/files/root/c.txt"));
    await flush();
    expect(current().visible).toBe(false);
    expect(current().loadingPath).toBeNull();
  });

  test("恢复读取被用户点击顶替后，布局落库闸门不得被永久关闭", async () => {
    const persisted: WebUiLayoutSettings[] = [];
    const requestA = deferred<WorkspaceFileContent>();
    const getContent = spyOn(api, "getWorkspaceFileContent")
      .mockImplementation(async (_port, path) => (
        path === "backyard://workspace/workspace-preview/resources/files/root/a.txt" ? await requestA.promise : fileContent(path)
      ));
    restores.push(() => getContent.mockRestore());

    const { current } = await mountPreviewTabsWith((layout) => persisted.push(layout));
    await flush();
    // 挂载恢复的 /a.txt 尚未返回时，用户先点了 B 并等它装载完成。
    act(() => {
      current().selectWorkspacePreviewTab("backyard://workspace/workspace-preview/resources/files/root/b.txt");
    });
    await flush();
    // 顶替发生后，恢复读取才迟到返回：加载指示属于 B，但落库闸门必须已放行。
    requestA.resolve(fileContent("backyard://workspace/workspace-preview/resources/files/root/a.txt"));
    await flush();

    act(() => {
      current().setVisible(true);
    });
    await act(async () => {
      await new Promise<void>((resolve) => setTimeout(resolve, 260));
    });
    expect(persisted.length).toBeGreaterThan(0);
    expect(current().activePath).toBe("backyard://workspace/workspace-preview/resources/files/root/b.txt");
  });
});

test("Markdown 锚点通过同一文件打开入口传到新文件和已加载页签", async () => {
  const getContent = spyOn(api, "getWorkspaceFileContent").mockImplementation(async (_port, path) => fileContent(path));
  restores.push(() => getContent.mockRestore());
  const { current } = await mountPreviewTabs();
  await flush();
  const path = "backyard://workspace/workspace-preview/resources/files/root/guide.md";
  await act(async () => { await current().openWorkspaceFilePath(path, "#安装"); });
  expect(current().tabs.find(tab => tab.path === path)).toMatchObject({ previewType: "file", fragment: "#安装", selection: null });
  const reads = getContent.mock.calls.length;
  await act(async () => { await current().openWorkspaceFilePath(path, "#下一节"); });
  expect(getContent.mock.calls.length).toBe(reads);
  expect(current().tabs.find(tab => tab.path === path)).toMatchObject({ fragment: "#下一节" });
});
