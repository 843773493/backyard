import React, { useMemo, useRef } from "react";
import { afterEach, describe, expect, spyOn, test } from "bun:test";
import * as executionApi from "../../api/jobs";
import { act, create, type ReactTestRenderer } from "react-test-renderer";
import { ComposerContext, type ComposerContextType } from "../../hooks/app/appContext";
import {
  reuseComposerStateSnapshot,
  selectComposerState,
  type ComposerStateSnapshot,
} from "../../state/composerState";
import WarmConfirmProvider from "../shell/WarmConfirmProvider";
import type { AppState } from "../../types/frontend";
import type { Agent, SessionGoal } from "../../types/backend";
import Composer from "./Composer";
import { ComposerDiagnosticsContext } from "./ComposerDiagnosticsContext";
import { installComposerTestGlobals } from "./composerTestFixtures";
import type { ComposerTasks } from "./ComposerTaskList";
import type { ModelPickerRequest } from "../../state/modelPicker";

const WORKSPACE_ID = JSON.stringify(["gateway", "workspace"]);
const SESSION_ID = "session";
const SCOPE_KEY = "workspace::session";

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
      workspace_id: WORKSPACE_ID,
      title: "失败可见性",
      created_at: "2026-01-01T00:00:00Z",
      updated_at: "2026-01-01T00:00:00Z",
      revision: 0,
      control_revision: 0,
      sync_version: 0,
    },
    currentSessionWorkspaceId: WORKSPACE_ID,
    contentView: "default",
    uiSettings: {
      layout: {},
      session_sidebar: {},
      workspace_file_tree: { expanded_paths_by_workspace: {} },
      gateway_console: { view: "routing" },
    },
    agents,
    pendingConversations: new Map(),
    activeJobIdsBySession: new Map(),
    turnTimelinesBySession: new Map(),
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
    refreshAgents: async () => [agent("default"), agent("reviewer")],
    setWorkspaceDefaultAgent: async () => undefined,
    setWorkspaceDefaultModelPlan: async () => undefined,
    switchContentView: () => undefined,
    createSession: async () => undefined,
    renameSession: async () => undefined,
    updateUiSettings: async () => undefined,
    ...overrides,
  } as unknown as Actions;
}

function mountComposer(state: AppState, actions: Actions, report: (message: string) => void = () => {}, tasks?: ComposerTasks,
  pick: (request: ModelPickerRequest) => Promise<void> = async request => request.onSelect("alternate")): ReactTestRenderer {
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
          <Composer status={tasks ? { conversations: [], timeline: null, active: true, tasks } : undefined} />
        </Boundary>
      </WarmConfirmProvider></ComposerDiagnosticsContext.Provider>,
    );
  });
  if (!renderer) {
    throw new Error("Composer 未渲染");
  }
  return renderer;
}

let restoreComposerGlobals = () => {};

function installComposerEnvironment(): void {
  restoreComposerGlobals = installComposerTestGlobals();
}

afterEach(() => {
  restoreComposerGlobals();
  restoreComposerGlobals = () => {};
  executionMocks.splice(0).forEach(restore => restore());
});
const executionMocks: Array<() => void> = [];

describe("Composer 切换类动作失败必须可见", () => {
  test("执行同步失败在状态栏可见，原始诊断仍进入输出", () => {
    installComposerEnvironment();
    const state = appState([agent("default")]);
    state.sessionExecutionSyncError = "工作区连接已断开";
    const messages: string[] = [];
    const renderer = mountComposer(state, baseActions(), message => messages.push(message));
    expect(messages.some(message => message.includes("工作区连接已断开"))).toBe(true);
    expect(renderer.root.findByProps({ "data-status-section": "system" }).props["aria-label"]).toBe("提示 1");
    expect(renderer.root.findByProps({ "data-status-panel": "system" }).props.hidden).toBe(true);
    act(() => renderer.unmount());
  });

  test("当前 Goal 在统一持续任务列表中展示，不再增加独立 Goal 入口", () => {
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
      renderer.root
        .findAllByProps({ role: "menuitemradio" })
        .find((node) => node.props["aria-checked"] === false)
        ?.props.onClick();
      await Promise.resolve();
    });

    expect(JSON.stringify(renderer.toJSON())).toContain(
      "Agent 切换失败：请求失败 500 : 上游模型不可用",
    );
    act(() => renderer.unmount());
  });

  test("三类切换动作的失败文案都能落到可见错误区", async () => {
    installComposerEnvironment();

    const cases: Array<{
      name: string;
      expected: string;
      actions: Partial<Actions>;
      open: (renderer: ReactTestRenderer) => void;
      select: (renderer: ReactTestRenderer) => void;
      pick?: (request: ModelPickerRequest) => Promise<void>;
    }> = [
      {
        name: "switchAgent",
        expected: "Agent 切换失败：agent 挂了",
        actions: {
          switchAgent: async () => {
            throw new Error("agent 挂了");
          },
        },
        open: (renderer) => {
          renderer.root.findByProps({ id: "agentSelectButton" }).props.onClick();
        },
        select: (renderer) => {
          renderer.root
            .findAllByProps({ role: "menuitemradio" })
            .find((node) => node.props["aria-checked"] === false)
            ?.props.onClick();
        },
      },
      {
        name: "setWorkspaceDefaultAgent",
        expected: "设置工作区默认 Agent 失败：pin 挂了",
        actions: {
          setWorkspaceDefaultAgent: async () => {
            throw new Error("pin 挂了");
          },
        },
        open: (renderer) => {
          renderer.root.findByProps({ id: "agentSelectButton" }).props.onClick();
        },
        select: (renderer) => {
          renderer.root
            .findAllByProps({ className: "composer-workspace-default-button" })[0]
            ?.props.onClick();
        },
      },
      {
        name: "switchModelPlan",
        expected: "无法切换模型方案：model 挂了",
        actions: {
          switchModelPlan: async () => {
            throw new Error("model 挂了");
          },
        },
        open: (renderer) => {
          renderer.root.findByProps({ className: "composer-model-pill" }).props.onClick({ currentTarget: {}, shiftKey: false });
        },
        select: () => {},
      },
    ];

    for (const item of cases) {
      const renderer = mountComposer(
        appState([agent("default"), agent("reviewer")]),
        baseActions(item.actions), () => {}, undefined, item.pick,
      );
      // 先渲染出菜单，再点击条目：两次 act 分别对应 React 的两次提交。
      act(() => item.open(renderer));
      await act(async () => {
        item.select(renderer);
        await Promise.resolve();
        await Promise.resolve();
      });
      expect(`${item.name}: ${JSON.stringify(renderer.toJSON())}`).toContain(
        item.expected,
      );
      act(() => renderer.unmount());
    }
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
      renderer.root
        .findAllByProps({ role: "menuitemradio" })
        .find((node) => node.props["aria-checked"] === false)
        ?.props.onClick();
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
      renderer.root.findByProps({ className: "composer-model-pill" }).props.onClick({ currentTarget: {}, shiftKey: false });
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
    state.activeJobIdsBySession.set(SCOPE_KEY, "job_running");
    state.currentSession!.thread_id = "main";
    const snapshot = { session_id: SESSION_ID, thread_id: "main", job_id: "job_running", execution_id: "execution_running",
      state: "running" as const, advancement_paused: false, can_resume: false, pending_steers: [], steer_revision: 0 };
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

  test("空输入 Enter 继续原执行，有正文 Enter 仍发送消息", async () => {
    installComposerEnvironment();
    const state = appState([agent("default")]);
    state.currentSession!.thread_id = "main";
    const paused = { session_id: SESSION_ID, thread_id: "main", job_id: "job_running", execution_id: "execution_running",
      state: "paused" as const, advancement_paused: true, can_resume: true, pending_steers: [], steer_revision: 0 };
    const observe = spyOn(executionApi, "observeThreadExecution").mockImplementation(async (_port, _workspace, _session, _thread, listener) => {
      listener.control?.(paused);
    });
    const control = spyOn(executionApi, "controlThreadExecution").mockResolvedValue({ ...paused, state: "running", advancement_paused: false, can_resume: false, pending_steers: [], steer_revision: 0 });
    executionMocks.push(() => observe.mockRestore(), () => control.mockRestore());
    const sent: string[] = [];
    const renderer = mountComposer(state, baseActions({ sendMessage: async content => { sent.push(content); } }));
    await act(async () => { await Promise.resolve(); });
    const input = () => renderer.root.findByProps({ id: "input" });
    await act(async () => { input().props.onKeyDown({ key: "Enter", preventDefault() {} }); });
    expect(control.mock.calls[0]?.[3]).toBe("resume");
    expect(control.mock.calls[0]?.[2].execution_id).toBe("execution_running");
    expect(sent).toEqual([]);
    act(() => input().props.onChange({ target: { value: "正常正文" } }));
    await act(async () => { input().props.onKeyDown({ key: "Enter", preventDefault() {} }); });
    expect(sent).toEqual(["正常正文"]);
    expect(control).toHaveBeenCalledTimes(1);
    act(() => renderer.unmount());
  });
});
