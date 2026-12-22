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
import type { Agent } from "../../types/backend";
import Composer from "./Composer";
import { flushComposerPersistence, installComposerTestGlobals, settleComposerDraftReads } from "./composerTestFixtures";
import { sessionScopeKey } from "../../state/session/sessionScope";

const WORKSPACE_UUID = "00000000-0000-0000-0000-000000000001";
const WORKSPACE_ID = JSON.stringify(["gateway", WORKSPACE_UUID]);
const THREAD_ID = "thr_00000000700070008000000000000001";
const SESSION_A = "session_a";
const SESSION_B = "session_b";
const SCOPE_KEY = sessionScopeKey(WORKSPACE_ID, SESSION_A);

const agent = (): Agent => ({
  agent_id: "default",
  name: "default",
  default_model_plan_id: "default",
  tools: [],
  capabilities: [],
  workspace_default: false,
}) as unknown as Agent;

function appState(sessionId: string): AppState {
  return {
    apiPort: 8014,
    activeGatewayWorkspaceId: WORKSPACE_ID,
    currentSession: {
      session_id: sessionId,
      thread_id: THREAD_ID,
      workspace_id: WORKSPACE_UUID,
      title: sessionId,
      created_at: "2026-01-01T00:00:00Z",
      updated_at: "2026-01-01T00:00:00Z",
    },
    currentSessionWorkspaceId: WORKSPACE_ID,
    threadSelection: { session_id: sessionId, thread_id: THREAD_ID, revision: 1,
      agent_id: "default", model_plan_id: "default" },
    contentView: "default",
    uiSettings: {
      layout: {},
      session_sidebar: {},
      workspace_file_tree: { expanded_paths_by_workspace: {} },
      gateway_console: { view: "routing" },
    },
    agents: [agent()],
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
    refreshAgents: async () => [],
    setWorkspaceDefaultAgent: async () => undefined,
    setWorkspaceDefaultModelPlan: async () => undefined,
    switchContentView: () => undefined,
    createSession: async () => undefined,
    renameSession: async () => undefined,
    updateUiSettings: async () => undefined,
    ...overrides,
  } as unknown as Actions;
}

async function mountComposer(
  readState: () => AppState,
  actions: Actions,
): Promise<{ renderer: ReactTestRenderer; element: () => React.ReactElement }> {
  function Boundary(): React.ReactElement {
    const state = readState();
    const ref = useRef<ComposerStateSnapshot | null>(null);
    const snapshot = reuseComposerStateSnapshot(
      ref.current,
      selectComposerState(state, sessionScopeKey(WORKSPACE_ID, state.currentSession!.session_id)),
    );
    ref.current = snapshot;
    const value = useMemo<ComposerContextType>(
      () => ({ ...actions, state: snapshot }),
      [snapshot],
    );
    return (
      <ComposerContext.Provider value={value}>
        <Composer />
      </ComposerContext.Provider>
    );
  }
  const element = () => (
    <WarmConfirmProvider>
      <Boundary />
    </WarmConfirmProvider>
  );
  let renderer: ReactTestRenderer | undefined;
  act(() => {
    renderer = create(element());
  });
  if (!renderer) {
    throw new Error("Composer 未渲染");
  }
  await settleComposerDraftReads();
  return { renderer, element };
}

let restoreComposerGlobals = () => {};

function installComposerEnvironment(): void {
  restoreComposerGlobals = installComposerTestGlobals();
  const observe = spyOn(executionApi, "observeThreadExecution").mockResolvedValue(undefined);
  executionMocks.push(() => observe.mockRestore());
}

afterEach(() => {
  restoreComposerGlobals();
  restoreComposerGlobals = () => {};
  executionMocks.splice(0).forEach(restore => restore());
});
const executionMocks: Array<() => void> = [];

function inputValue(renderer: ReactTestRenderer): string {
  return renderer.root.findByProps({ id: "input" }).props.value;
}

describe("Composer 会话作用域守卫：在途提交只回写发起它的会话", () => {
  test("停止在途切换会话后，迟到失败不进入另一会话错误区", async () => {
    installComposerEnvironment();
    let state = appState(SESSION_A);
    state.activeJobIdsByThreadScope.set(SCOPE_KEY, "job-a");
    let reject!: (error: Error) => void;
    const observe = spyOn(executionApi, "observeThreadExecution").mockImplementation(async (_port, _workspace, session, thread, listener) => {
      if (session === SESSION_A) listener.control?.({
        session_id: session, thread_id: thread, job_id: "job-a", execution_id: "execution-a", state: "running",
        advancement_paused: false, can_resume: false, pending_steers: [], steer_revision: 0,
      });
    });
    const control = spyOn(executionApi, "controlThreadExecution").mockImplementation(() => new Promise((_resolve, fail) => { reject = fail; }));
    executionMocks.push(() => observe.mockRestore(), () => control.mockRestore());
    const { renderer, element } = await mountComposer(() => state, baseActions());
    await act(async () => { await flushComposerPersistence(); });
    try {
      act(() => renderer.root.findByProps({ id: "interruptButton" }).props.onClick());
      state = appState(SESSION_B);
      act(() => renderer.update(element()));
      await act(async () => { reject(new Error("A 的停止被拒绝")); await flushComposerPersistence(); });
      expect(JSON.stringify(renderer.toJSON())).not.toContain("A 的停止被拒绝");
      expect(renderer.root.findAllByProps({ role: "alert" })).toHaveLength(0);
    } finally {
      act(() => renderer.unmount());
    }
  });
  test("在途发送失败不得把 A 的输入回填进已切换的 B 会话", async () => {
    installComposerEnvironment();
    let rejectSend: (error: unknown) => void = () => undefined;
    let current = appState(SESSION_A);
    const { renderer, element } = await mountComposer(() => current, baseActions({
      sendMessage: () => new Promise<void>((_resolve, reject) => {
        rejectSend = reject;
      }),
    }));

    act(() => {
      renderer.root.findByProps({ id: "input" }).props.onChange({
        target: { value: "会话A内容" },
      });
    });
    await act(async () => {
      renderer.root.findByProps({ id: "sendButton" }).props.onClick();
      await flushComposerPersistence();
    });
    expect(inputValue(renderer)).toBe("会话A内容");

    // 用户切到另一个会话：B 的草稿是空的。
    current = appState(SESSION_B);
    act(() => {
      renderer.update(element());
    });
    expect(inputValue(renderer)).toBe("");

    // A 的发送此时才失败。失败回填必须留在 A，不能污染 B。
    await act(async () => {
      rejectSend(new Error("网络中断"));
      await flushComposerPersistence();
      await flushComposerPersistence();
    });

    expect(inputValue(renderer)).toBe("");
    expect(JSON.stringify(renderer.toJSON())).not.toContain("会话A内容");
    act(() => renderer.unmount());
  });
});
