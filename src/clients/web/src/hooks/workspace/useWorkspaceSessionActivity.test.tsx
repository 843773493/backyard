import { afterEach, describe, expect, jest, spyOn, test } from "bun:test";
import React from "react";
import { act, create, type ReactTestRenderer } from "react-test-renderer";
import * as sessionActivityApi from "../../api/session/sessionActivity";
import * as sessionRefresh from "../sessionEventStream/sessionRefresh";
import { SESSION_STREAM_MAX_RECONNECT_ATTEMPTS } from "../sessionEventStream/sessionEventStreamPolicy";
import type { AppState } from "../../types/frontend";
import type { Session } from "../../types/backend";
import { observeWorkspaceSessionActivity, useWorkspaceSessionActivity } from "./useWorkspaceSessionActivity";
import { gatewayWorkspaceKey, requireGatewayWorkspaceRequestTarget } from "../../api/workspaceIdentity";
import { restoreGlobalDescriptor } from "../../tests/testGlobals";

const API_PORT = 49_712;
const WORKSPACE_TARGET = { gateway_id: "gateway-test", workspace_id: "00000000-0000-0000-0000-000000000001" };
const WORKSPACE_ID = gatewayWorkspaceKey(WORKSPACE_TARGET);

const originalWindowDescriptor = Object.getOwnPropertyDescriptor(globalThis, "window");
const originalDocumentDescriptor = Object.getOwnPropertyDescriptor(globalThis, "document");

/** 把 window.setTimeout 压成 0 延迟，避免真实退避等待把测试拖成分钟级。 */
function installWindow(): void {
  Object.defineProperty(globalThis, "window", {
    configurable: true,
    value: {
      setTimeout: (handler: () => void) => globalThis.setTimeout(handler, 0),
      clearTimeout: (id: number) => globalThis.clearTimeout(id),
    },
  });
  installDocument();
}

/**
 * 假定时器版 window：保留真实退避延迟，让测试用 jest.advanceTimersByTime
 * 精确推进到「退避等待中」这一时刻，不必真实等待 1 秒以上。
 */
function installControlledWindow(): void {
  jest.useFakeTimers();
  Object.defineProperty(globalThis, "window", {
    configurable: true,
    value: {
      setTimeout: (handler: () => void, delayMs?: number) =>
        globalThis.setTimeout(handler, delayMs),
      clearTimeout: (id: number) => globalThis.clearTimeout(id),
    },
  });
  installDocument();
}

function installDocument(): void {
  Object.defineProperty(globalThis, "document", {
    configurable: true,
    value: {
      visibilityState: "hidden",
      hasFocus: () => false,
    },
  });
}

function appState(
  gatewayWorkspaces: AppState["gatewayWorkspaces"] = [],
): AppState {
  return {
    apiPort: API_PORT,
    activeGatewayWorkspaceId: WORKSPACE_ID,
    sessionsByWorkspace: new Map(),
    sessions: [],
    gatewayWorkspaces,
    status: "准备就绪",
  } as unknown as AppState;
}

function gatewayWorkspace(backendWorkspaceId: string): AppState["gatewayWorkspaces"][number] {
  return { gateway_id: "gateway-test", workspace_id: backendWorkspaceId, connection_kind: "local", name: "测试工作区", backend_url: "http://127.0.0.1:8010", affected_workspace_ids: [], active: false, managed: true, removable: true, system_default: false, remote_gateways: [], services: {}, checked_at: "2026-10-19", status: "ready" };
}

let renderer: ReactTestRenderer | undefined;
const restoreSpies: Array<() => void> = [];

async function mountActivity(
  state: AppState,
  onChange: (next: AppState) => void,
  apiPort = API_PORT,
): Promise<void> {
  function Probe(): React.ReactNode {
    useWorkspaceSessionActivity({
      apiPort,
      workspaceTarget: WORKSPACE_TARGET,
      setState: (update) => {
        const next = typeof update === "function"
          ? (update as (previous: AppState) => AppState)(state)
          : update;
        Object.assign(state, next);
        onChange(next);
      },
    });
    return null;
  }
  await act(async () => {
    renderer = create(<Probe />);
  });
}

async function flush(): Promise<void> {
  await act(async () => {
    await new Promise<void>((resolve) => setTimeout(resolve, 0));
  });
}

/** 只排空微任务，不推进任何定时器。 */
async function drainMicrotasks(): Promise<void> {
  await act(async () => {
    for (let round = 0; round < 50; round += 1) {
      await Promise.resolve();
    }
  });
}

afterEach(() => {
  jest.useRealTimers();
  if (renderer) {
    act(() => renderer!.unmount());
    renderer = undefined;
  }
  for (const restore of restoreSpies.splice(0)) restore();
  restoreGlobalDescriptor("window", originalWindowDescriptor);
  restoreGlobalDescriptor("document", originalDocumentDescriptor);
});

describe("useWorkspaceSessionActivity 重连与卸载", () => {
  test("同源端口 0 仍建立工作区活动订阅", async () => {
    installWindow();
    const listSpy = spyOn(sessionActivityApi, "listSessionActivity")
      .mockResolvedValue({ items: [], next_cursor: 0 } as never);
    const streamSpy = spyOn(sessionActivityApi, "streamSessionActivity")
      .mockImplementation(async (_port, _target, options) => {
        await new Promise<void>(resolve => options?.signal?.addEventListener("abort", () => resolve(), { once: true }));
      });
    restoreSpies.push(() => listSpy.mockRestore(), () => streamSpy.mockRestore());
    await mountActivity(appState(), () => {}, 0);
    await flush();
    expect(listSpy).not.toHaveBeenCalled();
    expect(streamSpy.mock.calls[0]?.[0]).toBe(0);
    expect(streamSpy.mock.calls[0]?.[2]?.after).toBeUndefined();
  });
  test("AppState 切换工作区 owner 后只重建一次订阅，并使用新 UUID", async () => {
    installWindow();
    const listedBackendWorkspaceIds: Array<string | null | undefined> = [];
    const streamedBackendWorkspaceIds: Array<string | null | undefined> = [];
    const listSpy = spyOn(sessionActivityApi, "listSessionActivity")
      .mockImplementation(async (_apiPort, target) => {
        listedBackendWorkspaceIds.push(target.workspace_id);
        return { items: [], next_cursor: 0 } as never;
      });
    const streamSpy = spyOn(sessionActivityApi, "streamSessionActivity")
      .mockImplementation(async (_apiPort, target, options) => {
        streamedBackendWorkspaceIds.push(target.workspace_id);
        return await new Promise<void>((resolve) => {
          options?.signal?.addEventListener("abort", () => resolve(), { once: true });
        });
      });
    restoreSpies.push(() => listSpy.mockRestore(), () => streamSpy.mockRestore());
    let reloadGatewayWorkspaces!: (
      workspaces: AppState["gatewayWorkspaces"],
    ) => void;
    let updateUnrelatedState!: () => void;

    function Probe(): React.ReactNode {
      const [state, setState] = React.useState<AppState>(
        appState([gatewayWorkspace("00000000-0000-0000-0000-000000000001")]),
      );
      reloadGatewayWorkspaces = (workspaces) => {
        setState((previous) => ({ ...previous, gatewayWorkspaces: workspaces, activeGatewayWorkspaceId: gatewayWorkspaceKey(workspaces[0]!) }));
      };
      updateUnrelatedState = () => {
        setState((previous) => ({ ...previous, status: "其他状态更新" }));
      };
      const workspaceTarget = requireGatewayWorkspaceRequestTarget(
        state.gatewayWorkspaces,
        state.activeGatewayWorkspaceId!,
      );
      useWorkspaceSessionActivity({
        apiPort: state.apiPort,
        workspaceTarget,
        setState,
      });
      return null;
    }

    await act(async () => {
      renderer = create(<Probe />);
    });
    await drainMicrotasks();
    expect(streamedBackendWorkspaceIds).toEqual([
      "00000000-0000-0000-0000-000000000001",
    ]);

    await act(async () => {
      reloadGatewayWorkspaces([
        gatewayWorkspace("00000000-0000-0000-0000-000000000002"),
      ]);
    });
    await drainMicrotasks();
    await act(async () => updateUnrelatedState());
    await drainMicrotasks();

    expect(listedBackendWorkspaceIds).toEqual([]);
    expect(streamedBackendWorkspaceIds).toEqual([
      "00000000-0000-0000-0000-000000000001",
      "00000000-0000-0000-0000-000000000002",
    ]);
  });

  test("共享入口返回意外结束时只报告一次，不在 Hook 外层重开预算", async () => {
    installWindow();
    const listSpy = spyOn(sessionActivityApi, "listSessionActivity")
      .mockResolvedValue({ items: [], next_cursor: 0 } as never);
    const streamSpy = spyOn(sessionActivityApi, "streamSessionActivity")
      .mockResolvedValue(undefined);
    const state = appState();
    await mountActivity(state, () => undefined);

    for (let round = 0; round < SESSION_STREAM_MAX_RECONNECT_ATTEMPTS + 3; round += 1) {
      await flush();
    }

    expect(streamSpy).toHaveBeenCalledTimes(1);
    expect(state.status).toContain("意外结束");
    listSpy.mockRestore();
    streamSpy.mockRestore();
  });

  test("刷新请求在卸载后才失败时不再写状态", async () => {
    installWindow();
    let rejectRefresh!: (cause: unknown) => void;
    const pendingRefresh = new Promise<void>((_resolve, reject) => {
      rejectRefresh = reject;
    });
    const listSpy = spyOn(sessionActivityApi, "listSessionActivity")
      .mockResolvedValue({ items: [], next_cursor: 0 } as never);
    const streamSpy = spyOn(sessionActivityApi, "streamSessionActivity")
      .mockRejectedValueOnce(new sessionActivityApi.SessionActivityCursorGoneError(7))
      .mockImplementation(async (_port, _workspaceId, options) => {
        options?.onReady?.(8, []);
        await new Promise<void>(resolve => options?.signal?.addEventListener("abort", () => resolve(), { once: true }));
      });
    const refreshSpy = spyOn(sessionRefresh, "refreshWorkspaceSessionList")
      .mockReturnValue(pendingRefresh as never);
    const state = appState();
    await mountActivity(state, () => undefined);

    await flush();
    expect(refreshSpy).toHaveBeenCalled();
    const statusBeforeUnmount = state.status;

    act(() => renderer!.unmount());
    renderer = undefined;
    // 卸载后刷新才失败：绝不能把失败写回已卸载组件。
    rejectRefresh(new Error("卸载后的刷新失败"));
    await flush();

    expect(state.status).toBe(statusBeforeUnmount);
    expect(state.status).not.toContain("刷新会话摘要失败");
    listSpy.mockRestore();
    streamSpy.mockRestore();
    refreshSpy.mockRestore();
  });

  test("共享入口恢复期间卸载会取消原订阅且不发起第二次调用", async () => {
    installControlledWindow();
    const listSpy = spyOn(sessionActivityApi, "listSessionActivity")
      .mockResolvedValue({ items: [], next_cursor: 0 } as never);
    const streamSpy = spyOn(sessionActivityApi, "streamSessionActivity")
      .mockImplementation(async (_port, _target, options) => {
        options?.onDisconnected?.(new TypeError("断开"));
        await new Promise<void>((resolve) => {
          options?.signal?.addEventListener("abort", () => resolve(), { once: true });
        });
      });
    const state = appState();
    await mountActivity(state, () => undefined);

    await drainMicrotasks();
    expect(streamSpy.mock.calls.length).toBe(1);
    expect(state.status).toContain("正在由共享订阅恢复: 断开");
    const listsAtUnmount = listSpy.mock.calls.length;
    const streamsAtUnmount = streamSpy.mock.calls.length;
    act(() => {
      renderer!.unmount();
      renderer = undefined;
    });
    await drainMicrotasks();

    expect(listSpy.mock.calls.length).toBe(listsAtUnmount);
    expect(streamSpy.mock.calls.length).toBe(streamsAtUnmount);
    listSpy.mockRestore();
    streamSpy.mockRestore();
  });
});
describe("useWorkspaceSessionActivity 游标失效有界重连", () => {
  test("上游持续 410 时同走有界重连，不会无限重连", async () => {
    installWindow();
    const listSpy = spyOn(sessionActivityApi, "listSessionActivity")
      .mockResolvedValue({ items: [], next_cursor: 0 } as never);
    // 服务端保留窗口已裁掉游标：每次订阅都以 410 失败；摘要刷新则成功。
    const streamSpy = spyOn(sessionActivityApi, "streamSessionActivity")
      .mockRejectedValue(new sessionActivityApi.SessionActivityCursorGoneError(7));
    const refreshSpy = spyOn(sessionRefresh, "refreshWorkspaceSessionList")
      .mockResolvedValue(undefined as never);
    const state = appState();
    await mountActivity(state, () => undefined);

    for (let round = 0; round < SESSION_STREAM_MAX_RECONNECT_ATTEMPTS + 3; round += 1) {
      await flush();
    }

    // 只有收到新游标才回读一次；上游持续拒绝时不反复请求两份列表。
    expect(refreshSpy).not.toHaveBeenCalled();
    expect(listSpy).not.toHaveBeenCalled();
    expect(streamSpy).toHaveBeenCalledTimes(SESSION_STREAM_MAX_RECONNECT_ATTEMPTS + 1);
    expect(state.status).toContain("已停止自动恢复");
    listSpy.mockRestore();
    streamSpy.mockRestore();
    refreshSpy.mockRestore();
  });
});

test("普通活动用流中的权威摘要替换已加载会话，无列表回读", async () => {
  installWindow();
  const session = { session_id: "session-1", workspace_id: WORKSPACE_TARGET.workspace_id,
    node_revision: 2, title: "原摘要" } as Session;
  const other = { ...session, session_id: "session-2" };
  const state = appState();
  state.sessionsByWorkspace.set(WORKSPACE_ID, [other, session]);
  state.sessions = [other, session];
  const streamSpy = spyOn(sessionActivityApi, "streamSessionActivity").mockImplementation(async (_port, _target, options) => {
    options?.onReady?.(2000, []);
    options?.onEvent?.({ event_id: "evt-2001", session_id: session.session_id, event_seq: 2001,
      occurred_at: "2026-12-16T12:00:00Z", status: "completed", summary: "任务完成",
      session: { ...session, node_revision: 3, title: "活动摘要" } }, 2001);
    await new Promise<void>(resolve => options?.signal?.addEventListener("abort", () => resolve(), { once: true }));
  });
  const refresh = spyOn(sessionRefresh, "refreshWorkspaceSessionList");
  restoreSpies.push(() => streamSpy.mockRestore(), () => refresh.mockRestore());
  await mountActivity(state, () => undefined);
  expect(state.sessions).toEqual([other, { ...session, node_revision: 3, title: "活动摘要" }]);
  expect(refresh).not.toHaveBeenCalled();
});

test("工作区活动共用原游标，首帧回放抛错只释放失败的视图", async () => {
  const thread = { session_id: "s", thread_id: "t", job_id: "j" };
  const stream = spyOn(sessionActivityApi, "streamSessionActivity").mockImplementation(async (_port, _target, options) => {
    options?.onReady?.(7, [thread]);
    await new Promise<void>(resolve => options?.signal?.addEventListener("abort", () => resolve(), { once: true }));
  });
  const errors: string[] = [], active: string[] = [];
  const listener = { reset() {}, event() {}, status(message: string) { errors.push(message); },
    activeThread(value: sessionActivityApi.ActiveThreadActivity) { active.push(value.job_id); } };
  const first = observeWorkspaceSessionActivity(API_PORT, WORKSPACE_TARGET, listener);
  const bad = observeWorkspaceSessionActivity(API_PORT, WORKSPACE_TARGET, {
    ...listener, activeThread() { throw new Error("视图失败"); },
  });
  const late = observeWorkspaceSessionActivity(API_PORT, WORKSPACE_TARGET, listener);
  try {
    await drainMicrotasks();
    expect(stream).toHaveBeenCalledTimes(1);
    expect(active).toEqual(["j", "j"]);
    expect(errors).toHaveLength(1);
    expect(errors[0]).toContain("视图失败");
    first();
    expect(stream.mock.calls[0][2]?.signal?.aborted).toBe(false);
    late();
    expect(stream.mock.calls[0][2]?.signal?.aborted).toBe(true);
  } finally { first(); late(); bad(); stream.mockRestore(); }
});
