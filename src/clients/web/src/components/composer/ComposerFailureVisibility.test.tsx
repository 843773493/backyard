import { useRealtimeSocket } from "../../../../../../tests/harness/js/realtime-socket";
import { installGatewayFetch, apiSuccessResponse, restoreGatewayTestEnvironment } from "../../tests/fixtures/session/gatewayEnvironment";
import React, { useMemo, useRef } from "react";
import { afterEach, describe, expect, spyOn, test } from "bun:test";
import { gatewayWorkspaceKey } from "../../api/workspaceIdentity";
import * as executionApi from "../../api/jobs";
import { act, create, type ReactTestRenderer } from "react-test-renderer";
import { ComposerContext, type ComposerContextType } from "../../hooks/app/appContext";
import {
  reuseComposerStateSnapshot,
  selectComposerState,
  type ComposerStateSnapshot,
} from "../../state/composerState";
import { sessionScopeKey } from "../../state/session/sessionScope";
import WarmConfirmProvider from "../shell/WarmConfirmProvider";
import type { AppState } from "../../types/frontend";
import type { Agent, SessionGoal } from "../../types/backend";
import Composer from "./Composer";
import { ThreadSystemNotices } from "./ThreadSystemNotices";
import WarmActionDialog from "../overlays/WarmActionDialog";
import { ComposerDiagnosticsContext } from "./ComposerDiagnosticsContext";
import { flushComposerPersistence, installComposerTestGlobals, settleComposerDraftReads } from "./composerTestFixtures";
import type { ComposerTasks } from "./ComposerTaskList";
import type { ModelPickerRequest } from "../../state/modelPlanState";
import { conversation } from "../chat/turn/chatTurnTestFixtures";

useRealtimeSocket();
const WORKSPACE_ID = gatewayWorkspaceKey({ gateway_id: "gateway", workspace_id: "workspace" });
const SESSION_ID = "session";
const SCOPE_KEY = sessionScopeKey(WORKSPACE_ID, SESSION_ID);

const agent = (agentId: string, extra: Partial<Agent> = {}): Agent => ({
  agent_id: agentId,
  name: agentId,
  description: null,
  default_model_plan_id: "default",
  tools: [],
  capabilities: [],
  workspace_default: false,
  ...extra,
}) as unknown as Agent;

function appState(agents: Agent[]): AppState {
  return {
    apiPort: 8014,
    activeGatewayWorkspaceId: WORKSPACE_ID,
    currentSession: {
      session_id: SESSION_ID,
      workspace_id: "workspace",
      thread_id: "main",
      title: "失败可见性",
      created_at: "2026-01-01T00:00:00Z",
      updated_at: "2026-01-01T00:00:00Z",
      revision: 0,
      control_revision: 0,
      sync_version: 0,
    },
    currentSessionWorkspaceId: WORKSPACE_ID,
    threadSelection: {
      session_id: SESSION_ID, thread_id: "main", agent_id: "default", model_plan_id: "default", revision: 0,
      session_archived_at: undefined, archived_at: undefined,
      session_archive_operation: undefined, thread_archive_operation: undefined,
    },
    contentView: "default",
    uiSettings: {
      layout: {},
      session_sidebar: {},
      workspace_file_tree: { expanded_paths_by_workspace: {} },
      gateway_console: { view: "routing" },
    },
    agents,
    pendingConversations: new Map(),
    activeJobIdsByThreadScope: new Map(),
    turnTimelinesByThreadScope: new Map(),
    currentGoal: null,
    currentGoalSessionId: null,
    goalLoading: false,
    goalError: null,
    compactLoading: false,
  } as unknown as AppState;
}

type Actions = Omit<ComposerContextType, "state">;

function baseActions(overrides: Partial<Actions> = {}): Actions {
  return {
    getLatestAssistantContent: () => null,
    setStatus: () => undefined,
    sendMessage: async () => undefined,
    refreshTurnHistory: () => undefined,
    compactSession: async () => ({} as never),
    refreshGoal: async () => null,
    updateGoal: async () => undefined,
    clearGoal: async () => undefined,
    switchAgent: async () => undefined,
    switchModelPlan: async () => undefined,
    switchContentView: () => undefined,
    createSession: async () => undefined,
    renameSession: async () => undefined,
    updateUiSettings: async () => undefined,
    ...overrides,
  } as unknown as Actions;
}

function mountComposer(state: AppState, actions: Actions, report: (message: string) => void = () => {}, tasks?: ComposerTasks,
  pick: (request: ModelPickerRequest) => Promise<void> = async request => request.onSelect("alternate"),
  props?: React.ComponentProps<typeof Composer>): ReactTestRenderer {
  let renderer: ReactTestRenderer | undefined;
  function Boundary({ children }: { children: React.ReactNode }) {
    const ref = useRef<ComposerStateSnapshot | null>(null);
    const snapshot = reuseComposerStateSnapshot(
      ref.current,
      selectComposerState(state, SCOPE_KEY),
    );
    ref.current = snapshot;
    const value = useMemo<ComposerContextType>(
      () => ({ ...actions, state: snapshot, onPickModel: pick }),
      [snapshot],
    );
    return <ComposerContext.Provider value={value}>{children}</ComposerContext.Provider>;
  }
  act(() => {
    renderer = create(
      <ComposerDiagnosticsContext.Provider value={report}><WarmConfirmProvider>
        <Boundary>
          <Composer status={tasks ? { conversations: [], timeline: null, active: true, tasks } : undefined} {...props} />
        </Boundary>
      </WarmConfirmProvider></ComposerDiagnosticsContext.Provider>,
    );
  });
  if (!renderer) {
    throw new Error("Composer 未渲染");
  }
  return renderer;
}

function selectReviewer(renderer: ReactTestRenderer): void {
  renderer.root.findAllByType("button").find(node =>
    node.props.className === "composer-agent-menu-item" && node.props["aria-pressed"] === false,
  )!.props.onClick();
}

let restoreComposerGlobals = () => {};

function installComposerEnvironment(): void {
  installGatewayFetch(({ path }) => {
    if (path === "/api/v1/config/events/stream" || path === "/api/v1/jobs/control/events") {
      return new Response(new ReadableStream(), { headers: { "Content-Type": "application/x-ndjson" } });
    }
    if (path === "/api/v1/workspaces/workspace/model-plans") return apiSuccessResponse({
      workspace_id: "workspace", active_revision: 1, plans: [{ model_plan_id: "default", name: "默认方案", fallbacks: [] }],
    });
  });
  restoreComposerGlobals = installComposerTestGlobals();
}

afterEach(() => {
  restoreComposerGlobals();
  restoreGatewayTestEnvironment();
  restoreComposerGlobals = () => {};
  executionMocks.splice(0).forEach(restore => restore());
});
const executionMocks: Array<() => void> = [];

describe("Composer 切换类动作失败必须可见", () => {
  test("重启中止的最新一轮只从系统提示确认重试", async () => {
    installComposerEnvironment();
    const state = appState([agent("default")]);
    const previous = { ...conversation("error"), turnId: "earlier", turnFailure: {
      code: "execution_lost", message: "上一次服务重启", details: {},
    } };
    const stopped = { ...conversation("error", "session_interrupted"), turnStatus: "cancelled" as const };
    stopped.events[0].payload = { phase: "process_exit" };
    const calls: unknown[][] = [];
    const renderer = mountComposer(state, baseActions(), undefined, undefined, undefined, {
      status: { conversations: [previous, stopped], timeline: null, active: true },
      onReplayTurn: async (...args) => { calls.push(args); if (calls.length === 1) throw new Error("重试请求未受理"); },
    });
    try {
      const panel = () => renderer.root.findByProps({ "data-status-panel": "system" });
      expect(panel().props.hidden).toBe(true);
      act(() => renderer.root.findByProps({ "data-status-section": "system" }).props.onClick());
      const retry = panel().findAllByType("button").filter(node => node.children.includes("重试本轮"));
      expect(retry).toHaveLength(1);
      expect(panel().findAllByType("p").some(node => node.children.includes("本轮已停止，不能续接。已生成的内容和工作区修改仍保留。"))).toBe(true);
      act(() => retry[0].props.onClick());
      expect(calls).toEqual([]);
      const submit = async () => act(async () => {
        renderer.root.findByType("form").props.onSubmit({ preventDefault() {} });
      });
      await submit();
      expect(renderer.root.findAllByProps({ role: "alert" }).some(node => node.children.includes("重试请求未受理"))).toBe(true);
      await submit();
      expect(calls).toEqual([
        [stopped.turnId, "retry_failed"],
        [stopped.turnId, "retry_failed"],
      ]);
      expect(renderer.root.findAllByType("dialog")).toHaveLength(0);
    } finally {
      act(() => renderer.unmount());
    }
  });

  test("重试确认打开后执行被替换，滞留的确认回调不能重试原轮或下一轮", async () => {
    installComposerEnvironment();
    const calls: string[] = [];
    const view = (id: string) => <ThreadSystemNotices notices={[{ id, kind:"execution", message:"执行丢失" }]}
      onDismiss={() => {}} retryExecution={{noticeId:id, run:async () => { calls.push(id); }}} />;
    let renderer!: ReactTestRenderer;
    act(() => { renderer = create(view("A")); });
    try {
      act(() => renderer.root.findAllByType("button").find(button => button.children.includes("重试本轮"))!.props.onClick());
      const submit = renderer.root.findByType(WarmActionDialog).props.onConfirm;
      act(() => renderer.update(view("B")));
      expect(renderer.root.findAllByType(WarmActionDialog)).toHaveLength(0);
      await submit("");
      expect(calls).toHaveLength(0);
    } finally { act(() => renderer.unmount()); }
  });

  test("重新同步只调用原来源，不能把执行观察失败转发给历史", () => {
    installComposerEnvironment();
    const state = appState([agent("default")]);
    const calls: string[] = [];
    state.threadSyncIssues = { execution: { id: "failure", category: "stopped", message: "执行观察停止", retry: () => calls.push("execution") } };
    const renderer = mountComposer(state, baseActions({ refreshTurnHistory: () => calls.push("history") }));
    try {
      act(() => renderer.root.findByProps({ "data-status-section": "system" }).props.onClick());
      act(() => renderer.root.findByProps({ "data-status-panel": "system" }).findAllByType("button")
        .find(button => button.children.includes("重新同步"))!.props.onClick());
      expect(calls).toEqual(["execution"]);
    } finally { act(() => renderer.unmount()); }
  });

  test("执行同步失败在状态栏可见，原始诊断仍进入输出", () => {
    installComposerEnvironment();
    const state = appState([agent("default")]);
    state.threadSyncIssues = { execution: { id: "failure", category: "stopped", message: "工作区连接已断开" } };
    const messages: string[] = [];
    const renderer = mountComposer(state, baseActions(), message => messages.push(message));
    expect(messages.some(message => message.includes("工作区连接已断开"))).toBe(true);
    expect(renderer.root.findByProps({ "data-status-section": "system" }).props["aria-label"]).toBe("提示 1");
    expect(renderer.root.findByProps({ "data-status-panel": "system" }).props.hidden).toBe(true);
    act(() => renderer.unmount());
  });

  test("当前会话目标 在统一持续任务列表中展示，不再增加独立 Goal 入口", () => {
    installComposerEnvironment();
    const state = appState([agent("default")]);
    state.currentGoal = {
      goal_id: "goal_1",
      session_id: SESSION_ID,
      thread_id: "thread_1",
      objective: "完成当前任务并验证结果",
      status: "active",
      token_budget: null,
      tokens_used: 0,
      time_used_seconds: 0,
      revision: 1,
      control_revision: 1,
      sync_version: 1,
      created_at: "2026-01-01T00:00:00Z",
      updated_at: "2026-01-01T00:00:00Z",
    } satisfies SessionGoal;
    state.currentGoalSessionId = SESSION_ID;
    const renderer = mountComposer(state, baseActions(), () => {}, {
      items: [{ task_id: "goal_1", workspace_id: WORKSPACE_ID, application_type: "goal", application_version: "1",
        revision: 1, definition_revision: 1, tokens_used: 0, time_used_seconds: 0, sync_version: 1,
        configuration: undefined, lifecycle: "active", phase: "waiting_trigger",
        recovering: false, goal: { ...state.currentGoal, token_budget: state.currentGoal.token_budget ?? undefined },
        created_at: state.currentGoal.created_at, updated_at: state.currentGoal.updated_at }],
      loaded: true, error: null, onAction: async () => {}, onManage() {},
    });
    expect(renderer.root.findAllByProps({ "data-status-section": "goal" })).toHaveLength(0);
    expect(renderer.root.findByProps({ "data-status-section": "tasks" }).props["aria-label"]).toBe("任务 1");
    expect(renderer.root.findByProps({ "data-task-id": "goal_1" })).toBeDefined();
    expect(JSON.stringify(renderer.toJSON())).toContain("完成当前任务并验证结果");
    act(() => renderer.unmount());
  });

  test("同一任务订阅错误只输出一次，已有任务分区承接错误摘要", () => {
    installComposerEnvironment();
    const state = appState([agent("default")]);
    state.goalError = "HTTP 503 · task-stream";
    const messages: string[] = [];
    const renderer = mountComposer(state, baseActions(), message => messages.push(message), {
      items: [], loaded: true, error: state.goalError, onAction: async () => {}, onManage() {},
    });
    expect(messages).toEqual(["任务: HTTP 503 · task-stream"]);
    expect(renderer.root.findByProps({ "data-status-section": "tasks" }).props.className).toContain("needs-attention");
    expect(JSON.stringify(renderer.toJSON())).not.toContain("HTTP 503");
    act(() => renderer.unmount());
  });

  test("switchAgent 失败后界面出现错误文本，且不再被空 catch 吞掉", async () => {
    installComposerEnvironment();
    const renderer = mountComposer(
      appState([agent("default"), agent("reviewer")]),
      baseActions({
        switchAgent: async () => {
          throw new Error("请求失败 500 : 上游模型不可用");
        },
      }),
    );

    // 打开 Agent 菜单，点击 reviewer 触发 handleAgentSelect。
    act(() => {
      renderer.root.findByProps({ id: "agentSelectButton" }).props.onClick();
    });
    await act(async () => {
      selectReviewer(renderer);
      await Promise.resolve();
    });

    expect(JSON.stringify(renderer.toJSON())).toContain(
      "Agent 切换失败：请求失败 500 : 上游模型不可用",
    );
    act(() => renderer.unmount());
  });

  test("下一次成功的切换动作会清掉先前的可见错误", async () => {
    installComposerEnvironment();
    let shouldFail = true;
    const renderer = mountComposer(
      appState([agent("default"), agent("reviewer")]),
      baseActions({
        switchAgent: async () => {
          if (shouldFail) {
            throw new Error("请求失败 500 : 上游模型不可用");
          }
        },
      }),
    );

    const openAgentMenu = () => {
      renderer.root.findByProps({ id: "agentSelectButton" }).props.onClick();
    };
    const selectOtherAgent = () => {
      selectReviewer(renderer);
    };

    act(() => openAgentMenu());
    await act(async () => {
      selectOtherAgent();
      await Promise.resolve();
      await Promise.resolve();
    });
    expect(JSON.stringify(renderer.toJSON())).toContain(
      "Agent 切换失败：请求失败 500 : 上游模型不可用",
    );

    // 后端恢复后再次切换：错误必须消失，不能残留成假失败。
    shouldFail = false;
    act(() => openAgentMenu());
    await act(async () => {
      selectOtherAgent();
      await Promise.resolve();
      await Promise.resolve();
    });
    expect(JSON.stringify(renderer.toJSON())).not.toContain("Agent 切换失败");
    act(() => renderer.unmount());
  });

  test("switchModelPlan 失败后界面出现错误文本", async () => {
    installComposerEnvironment();
    const renderer = mountComposer(
      appState([agent("default")]),
      baseActions({
        switchModelPlan: async () => {
          throw new Error("请求失败 400 : provider 未注册");
        },
      }),
    );

    await act(async () => {
      await renderer.root.findAllByType("button").find(node =>
        node.props.className?.split(" ").includes("composer-model-pill"),
      )!.props.onClick({ currentTarget: {}, shiftKey: false });
      await Promise.resolve();
      await Promise.resolve();
    });

    expect(JSON.stringify(renderer.toJSON())).toContain(
      "无法切换模型方案：请求失败 400 : provider 未注册",
    );
    act(() => renderer.unmount());
  });

  test("暂停控制失败不产生未处理 rejection 且界面可见", async () => {
    installComposerEnvironment();
    const state = appState([agent("default")]);
    state.activeJobIdsByThreadScope.set(SCOPE_KEY, "job_running");
    const snapshot = { session_id: SESSION_ID, thread_id: "main", job_id: "job_running", execution_id: "execution_running",
      state: "running" as const, advancement_paused: false, can_resume: false };
    const observe = spyOn(executionApi, "observeThreadExecution").mockImplementation(async (_port, _workspace, _session, _thread, listener) => {
      listener.control?.(snapshot);
    });
    const read = spyOn(executionApi, "getThreadExecutionControl").mockResolvedValue(snapshot);
    const control = spyOn(executionApi, "controlThreadExecution").mockRejectedValue(new Error("暂停执行器崩溃"));
    executionMocks.push(() => observe.mockRestore(), () => read.mockRestore(), () => control.mockRestore());
    let rejectionSeen: unknown = null;
    const onUnhandled = (event: unknown) => {
      rejectionSeen = (event as { reason?: unknown })?.reason ?? event;
    };
    const globalWithEvents = globalThis as unknown as {
      addEventListener?: (type: string, handler: (event: unknown) => void) => void;
    };
    globalWithEvents.addEventListener?.("unhandledrejection", onUnhandled);
    const renderer = mountComposer(state, baseActions());
    await act(async () => { await Promise.resolve(); });

    await act(async () => {
      renderer.root.findByProps({ id: "interruptButton" }).props.onClick();
      await Promise.resolve();
      await Promise.resolve();
    });

    // 未处理 rejection 会让 bun test 以 Unhandled error 终止本文件；这里额外断言
    // 没有事件冒泡，作为第二重证据。
    expect(rejectionSeen).toBeNull();
    expect(control.mock.calls[0]?.[2].execution_id).toBe("execution_running");
    expect(control.mock.calls[0]?.[3]).toBe("pause");
    expect(JSON.stringify(renderer.toJSON())).toContain("暂停执行器崩溃");
    act(() => renderer.unmount());
  });

  test("空输入 Enter 保持暂停，有正文 Enter 仍发送消息，主按钮继续执行", async () => {
    installComposerEnvironment();
    const state = appState([agent("default")]);
    const paused = { session_id: SESSION_ID, thread_id: "main", job_id: "job_running", execution_id: "execution_running",
      state: "paused" as const, advancement_paused: true, can_resume: true };
    const observe = spyOn(executionApi, "observeThreadExecution").mockImplementation(async (_port, _workspace, _session, _thread, listener) => {
      listener.control?.(paused);
    });
    const control = spyOn(executionApi, "controlThreadExecution").mockResolvedValue({ ...paused, state: "running", advancement_paused: false, can_resume: false });
    executionMocks.push(() => observe.mockRestore(), () => control.mockRestore());
    const sent: string[] = [];
    const renderer = mountComposer(state, baseActions({ sendMessage: async content => { sent.push(content); } }));
    await settleComposerDraftReads();
    const input = () => renderer.root.findByProps({ id: "input" });
    const pressEnter = () => input().props.onKeyDown({ key: "Enter", nativeEvent: { isComposing: false }, preventDefault() {} });
    await act(async () => { pressEnter(); });
    expect(control).toHaveBeenCalledTimes(0);
    expect(sent).toEqual([]);
    act(() => input().props.onChange({ target: { value: "正常正文" } }));
    await act(async () => { pressEnter(); await flushComposerPersistence(); });
    expect(sent).toEqual(["正常正文"]);
    expect(control).toHaveBeenCalledTimes(0);
    await act(async () => { renderer.root.findByProps({ id: "sendButton" }).props.onClick(); });
    expect(control).toHaveBeenCalledTimes(1);
    expect(control.mock.calls[0]?.[3]).toBe("resume");
    expect(control.mock.calls[0]?.[2].execution_id).toBe("execution_running");
    act(() => renderer.unmount());
  });
});
