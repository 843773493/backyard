import React, { useMemo, useRef } from "react";
import { describe, expect, test } from "bun:test";
import { act, create, type ReactTestRenderer } from "react-test-renderer";
import {
  ComposerContext,
  useComposerState,
  type ComposerContextType,
} from "../app/appContext";
import {
  reuseComposerStateSnapshot,
  selectComposerState,
  type ComposerStateSnapshot,
} from "../../state/composerState";
import type { AppState } from "../../types/frontend";
import { createSessionTurnTimeline } from "../../state/session/turnTimeline";

const SESSION_CACHE_KEY = "workspace::session";

function appState(): AppState {
  return {
    apiPort: 8014,
    gatewayWorkspaces: [],
    activeGatewayWorkspaceId: "workspace",
    workspaceSwitching: false,
    uiSettings: {
      layout: {},
      session_sidebar: {
        filter_mode: "all",
        sort_mode: "updated",
        grouping_mode: "workspace",
        workspace_group_capped: false,
        collapsed_workspace_ids: [],
        collapsed_session_ids: [],
        expanded_root_tree_ids: [],
        collapsed_section_ids: [],
      },
      workspace_file_tree: { expanded_paths_by_workspace: {} },
      gateway_console: { view: "routing" },
    },
    agents: [],
    currentSession: {
      session_id: "session",
      workspace_id: "workspace",
      title: "长会话",
      created_at: "2026-07-28T00:00:00Z",
      updated_at: "2026-07-28T00:00:00Z",
    },
    currentSessionWorkspaceId: "workspace",
    contentView: "default",
    currentGoal: null,
    currentGoalSessionId: null,
    goalLoading: false,
    goalError: null,
    compactLoading: false,
    pendingConversations: new Map(),
    activeJobIdsByThreadScope: new Map(),
    turnTimelinesByThreadScope: new Map(),
  } as unknown as AppState;
}

const composerActions: Omit<ComposerContextType, "state"> = {
  getLatestAssistantContent: () => null,
  setStatus: () => undefined,
  sendMessage: async () => undefined,
  refreshTurnHistory: () => undefined,
  compactSession: async () => ({
    session_id: "session",
    thread_id: "thread",
    task_id: "compaction-test",
    status: "scheduled",
    message: "测试压缩",
    before_message_count: 0,
    effective_message_count_before: 0,
    effective_message_count_after: 0,
    summarized_message_count: 0,
    retained_message_count: 0,
    summary: null,
    strategy: null,
    compacted_at: null,
  }),
  refreshGoal: async () => null,
  updateGoal: async () => {
    throw new Error("测试不调用 updateGoal");
  },
  clearGoal: async () => undefined,
  switchAgent: async () => undefined,
  switchModelPlan: async () => undefined,
  switchContentView: () => undefined,
  createSession: async () => {
    throw new Error("测试不调用 createSession");
  },
  renameSession: async () => undefined,
  updateUiSettings: async () => undefined,
};

function ComposerBoundary({
  state,
  children,
}: {
  state: AppState;
  children: React.ReactNode;
}) {
  const snapshotRef = useRef<ComposerStateSnapshot | null>(null);
  const snapshot = reuseComposerStateSnapshot(
    snapshotRef.current,
    selectComposerState(state, SESSION_CACHE_KEY),
  );
  snapshotRef.current = snapshot;
  const value = useMemo<ComposerContextType>(
    () => ({ ...composerActions, state: snapshot }),
    [snapshot],
  );
  return <ComposerContext.Provider value={value}>{children}</ComposerContext.Provider>;
}

describe("Composer React 状态边界", () => {
  test("timeline 更新不触发 Context consumer 重渲染", () => {
    let renderCount = 0;
    const Consumer = React.memo(() => {
      useComposerState();
      renderCount += 1;
      return null;
    });
    const initial = appState();
    let renderer: ReactTestRenderer;
    act(() => {
      renderer = create(
        <ComposerBoundary state={initial}>
          <Consumer />
        </ComposerBoundary>,
      );
    });
    const timelineDelta = {
      ...initial,
      turnTimelinesByThreadScope: new Map([
        [SESSION_CACHE_KEY, {
          ...createSessionTurnTimeline(SESSION_CACHE_KEY),
          phase: "ready",
        }],
      ]),
    } as unknown as AppState;
    act(() => {
      renderer.update(
        <ComposerBoundary state={timelineDelta}>
          <Consumer />
        </ComposerBoundary>,
      );
    });

    expect(renderCount).toBe(1);
  });

});
