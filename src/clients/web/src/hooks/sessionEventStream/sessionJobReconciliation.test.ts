import { afterEach, describe, expect, test } from "bun:test";
import type { Dispatch, SetStateAction } from "react";

import type {
  AppState,
  ConversationView,
} from "../../types/frontend";
import type {
  Job,
  Message,
  PendingRequestList,
  Session,
  TraceEvent,
} from "../../types/backend";
import {
  refreshTerminalSession,
} from "./sessionJobReconciliation";
import {
  createSessionTurnTimeline,
  upsertTurn,
} from "../../state/session/turnTimeline";
import { invalidateGatewayToken } from "../../api/http";
import { gatewayWorkspaceKey } from "../../api/workspaceIdentity";

const originalFetch = globalThis.fetch;
const SESSION_ID = "ses_reconciliation";
const WORKSPACE_ID = gatewayWorkspaceKey({ gatewayId: "gw_reconciliation", workspaceId: "ws_local" });
const SESSION_CACHE_KEY = `${WORKSPACE_ID}::${SESSION_ID}`;
const ACTIVE_JOB_ID = "job_reconciliation";
const ACTIVE_TURN_ID = "turn_reconciliation";

function session(): Session {
  return {
    session_id: SESSION_ID,
    workspace_id: "ws_local",
    resource_identity: `fixture-${SESSION_ID}`,
    uri: `boxteam://workspace/ws_local/resources/session/${SESSION_ID}`,
    scope: "workspace",
    title: "连接恢复测试",
    title_source: "user",
    parent_session_id: null,
    archived_at: undefined,
    created_at: "2026-07-24T00:00:00Z",
    updated_at: "2026-07-24T00:01:00Z",
  };
}

function assistantMessage(content: string = "恢复后的回复"): Message {
  return {
    message_id: "msg_assistant_recovered",
    session_id: SESSION_ID,
    thread_id: "thr_018f0000000070008000000000000001",
    role: "assistant",
    content,
    attachments: [],
    metadata: {},
    created_at: "2026-07-24T00:01:00Z",
    updated_at: "2026-07-24T00:01:00Z",
  };
}

function pendingConversation(): ConversationView {
  return {
    conversationId: "msg_user_active",
    displayMode: "live",
    sessionId: SESSION_ID,
    threadId: "thr_018f0000000070008000000000000001",
    userMessage: null,
    events: [],
    status: "running",
    jobId: ACTIVE_JOB_ID,
    turnId: ACTIVE_TURN_ID,
    pending: true,
    source: "pending",
  };
}

function completedTrace(): TraceEvent {
  return {
    event_id: "evt_job_completed",
    session_id: SESSION_ID,
    thread_id: "thr_018f0000000070008000000000000001",
    job_id: ACTIVE_JOB_ID,
    type: "job_completed",
    phase: "job",
    title: "任务完成",
    content: "",
    status: "completed",
    timestamp: "2026-07-24T00:01:00Z",
    raw: { payload: { result: "ok" } },
  };
}

function textDeltaTrace(): TraceEvent {
  return {
    event_id: "evt_text_delta_recovered",
    part_id: "part_recovered",
    session_id: SESSION_ID,
    thread_id: "thr_018f0000000070008000000000000001",
    job_id: ACTIVE_JOB_ID,
    type: "text_delta",
    phase: "text",
    title: "文本流",
    content: "增量回复",
    timestamp: "2026-07-24T00:00:30Z",
    raw: {
      payload: { kind: "markdown", text: "增量回复" },
    },
  };
}

function appState(): AppState {
  const currentSession = session();
  const turnTimeline = upsertTurn(
    {
      ...createSessionTurnTimeline(SESSION_CACHE_KEY, 1),
      threadId: "thr_018f0000000070008000000000000001",
      phase: "ready",
      projectionEpoch: 1,
    },
    {
      turn_id: ACTIVE_TURN_ID,
      job_id: ACTIVE_JOB_ID,
      session_id: SESSION_ID,
      ordinal: 1,
      root_logical_item_ordinal: 0,
      source_view_id: "view_history_fixture",
      source_view_revision: 1,
      revision: 1,
      status: "running",
      created_at: "2026-07-24T00:00:00Z",
      updated_at: "2026-07-24T00:00:30Z",
      items_view: "summary",
      user_messages: [],
      response_preview: "",
    },
  );
  return {
    threadSelection: null,
    apiPort: 49_100,
    gatewayWorkspaces: [],
    activeGatewayWorkspaceId: WORKSPACE_ID,
    sessionsByWorkspace: new Map([[WORKSPACE_ID, [currentSession]]]),
    sessionGatewayWorkspaceById: new Map([
      [SESSION_CACHE_KEY, WORKSPACE_ID],
    ]),
    removingGatewayWorkspaceIds: new Set(),
    sessionHistoryReloadNonce: 0,
    workspaceSwitching: false,
    gatewayError: null,
    gatewayWorkspacesStale: false,
    sessionViewStates: new Map(),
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
    uiSettingsLoaded: true,
    workspaceName: "reconciliation-workspace",
    agents: [],
    sessions: [currentSession],
    sessionAttachmentSummaries: new Map(),
    currentSession,
    currentSessionWorkspaceId: WORKSPACE_ID,
    turnTimelinesBySession: new Map([[SESSION_CACHE_KEY, turnTimeline]]),
    llmRequestLogs: [],
    llmRequestLogsLoadedAt: null,
    llmRequestLogsLoading: false,
    llmRequestLogsError: null,
    sessionChangesets: [],
    selectedChangesetId: null,
    activeChangeset: null,
    sessionChangesLoadedAt: null,
    sessionChangesLoading: false,
    sessionChangesError: null,
    sessionResources: [],
    sessionResourcesLoadedAt: null,
    sessionResourcesLoading: false,
    sessionResourcesError: null,
    eventQueuesBySession: new Map(),
    sessionTraceHistoryBySession: new Map(),
    pendingConversations: new Map([
      [SESSION_CACHE_KEY, [pendingConversation()]],
    ]),
    pendingQueueVersions: new Map(),
    activeJobIdsBySession: new Map([
      [SESSION_CACHE_KEY, ACTIVE_JOB_ID],
    ]),
    unreadSessionKeys: new Set(),
    status: "正在处理",
    error: null,
    isBootstrapping: false,
    expandDetails: false,
    agentSessionsPanelOpen: true,
    contentView: "default",
    agentStateJsonl: "",
    agentStateMessageCount: 0,
    agentStateLoadedAt: null,
    agentStateLoading: false,
    agentStateError: null,
    compactLoading: false,
    lastCompactResult: null,
    currentGoal: null,
    currentGoalSessionId: null,
    currentGoalControlRevision: 0,
    currentGoalSyncVersion: 0,
    goalLoading: false,
    goalError: null,
    sessionExecutionSyncError: null,
  };
}

function job(status: Job["status"], errorMessage: string | null = null): Job {
  return {
    job_id: ACTIVE_JOB_ID,
    message_id: "msg_user_active",
    thread_id: "thr_018f0000000070008000000000000001",
    session_id: SESSION_ID,
    mode: "single_agent",
    status,
    entry_agent: "default",
    progress: status === "running" ? 50 : 100,
    error_message: errorMessage,
    metadata: {},
    created_at: "2026-07-24T00:00:00Z",
    updated_at: "2026-07-24T00:01:00Z",
    ended_at: status === "running" ? null : "2026-07-24T00:01:00Z",
  };
}

function apiResponse(data: unknown): Response {
  return Response.json({
    code: 0,
    message: "ok",
    request_id: "req_reconciliation",
    data,
  });
}

function installMockBackend({
  port,
  activeJob,
  pendingSnapshot = {
    session_id: SESSION_ID,
    thread_id: "thr_018f0000000070008000000000000001",
    snapshot_version: 1,
    active_job_id: null,
    requests: [],
  },
  traces = [],
  messages = [assistantMessage()],
  turnProjectionEpoch = 1,
}: {
  port: number;
  activeJob: Job;
  pendingSnapshot?: PendingRequestList;
  traces?: TraceEvent[];
  messages?: Message[];
  turnProjectionEpoch?: number;
}): string[] {
  const businessRequests: string[] = [];
  // 进程级 token 缓存跨测试文件按端口存活；端口在不同文件间会复用，
  // 必须显式作废，否则会跳过本文件的凭据桩直接复用旧 token。
  invalidateGatewayToken(port);
  globalThis.fetch = Object.assign(
    async (...args: Parameters<typeof fetch>) => {
      const [input] = args;
      const url = new URL(String(input));
      if (url.pathname === "/api/gateway/auth/local-credential") {
        return apiResponse({ token: `token-${port}` });
      }
      businessRequests.push(`${url.pathname}${url.search}`);
      if (url.pathname === `/api/v1/jobs/${ACTIVE_JOB_ID}`) {
        return apiResponse(activeJob);
      }
      if (
        url.pathname ===
        `/api/v1/sessions/${SESSION_ID}/main-thread/pending-requests`
      ) {
        return apiResponse(pendingSnapshot);
      }
      if (url.pathname === `/api/v1/sessions/${SESSION_ID}/traces`) {
        return apiResponse(traces);
      }
      if (url.pathname === `/api/v1/sessions/${SESSION_ID}/messages`) {
        return apiResponse({
          items: messages,
          next_cursor: null,
          has_more: false,
        });
      }
      if (url.pathname === `/api/v1/sessions/${SESSION_ID}/history`) {
        return apiResponse({
          thread_id: "thr_018f0000000070008000000000000001",
          projection_epoch: turnProjectionEpoch,
          items: [{
            turn_id: ACTIVE_TURN_ID,
            job_id: ACTIVE_JOB_ID,
            session_id: SESSION_ID,
            ordinal: 1,
            revision: 2,
            status: activeJob.status,
            created_at: "2026-07-24T00:00:00Z",
            updated_at: "2026-07-24T00:01:00Z",
            completed_at: "2026-07-24T00:01:00Z",
            items_view: "full",
            user_messages: [],
            response_preview: messages[0]?.content ?? "",
            final_response: messages[0]?.content ?? "",
            items: traces,
          }],
        });
      }
      if (url.pathname === `/api/v1/sessions/${SESSION_ID}`) {
        return apiResponse(session());
      }
      throw new Error(`测试收到未预期请求: ${url.pathname}${url.search}`);
    },
    { preconnect: originalFetch.preconnect },
  );
  return businessRequests;
}

function stateHarness(initialState: AppState): {
  current: () => AppState;
  setState: Dispatch<SetStateAction<AppState>>;
} {
  let currentState = initialState;
  return {
    current: () => currentState,
    setState: (update) => {
      currentState =
        typeof update === "function" ? update(currentState) : update;
    },
  };
}

afterEach(() => {
  globalThis.fetch = originalFetch;
});

describe("运行中 Job 对账", () => {
  test("消息流和 Trace 同时结束时共享一次终态会话收尾请求", async () => {
    const port = 49_111;
    const requests = installMockBackend({
      port,
      activeJob: job("completed"),
      traces: [completedTrace()],
    });
    const harness = stateHarness(appState());
    await Promise.all([
      refreshTerminalSession(
        port,
        SESSION_ID,
        WORKSPACE_ID,
        SESSION_CACHE_KEY,
        completedTrace(),
        harness.setState,
      ),
      refreshTerminalSession(
        port,
        SESSION_ID,
        WORKSPACE_ID,
        SESSION_CACHE_KEY,
        completedTrace(),
        harness.setState,
      ),
    ]);

    expect(requests.filter((path) => path.endsWith("/history"))).toHaveLength(0);
    expect(requests.filter((path) => path === `/api/v1/sessions/${SESSION_ID}`)).toHaveLength(1);
    expect(requests.filter((path) => path.endsWith("/pending-requests"))).toHaveLength(1);
  });


});

test("同一 Thread 的两个 Editor 收尾分别更新镜像，不被全局请求合并跳过", async () => {
  const port = 49_130;
  installMockBackend({ port, activeJob: job("completed"), traces: [completedTrace()] });
  const left = stateHarness(appState());
  const right = stateHarness(appState());
  await Promise.all([left, right].map(harness => refreshTerminalSession(
    port, SESSION_ID, WORKSPACE_ID, SESSION_CACHE_KEY, completedTrace(), harness.setState,
  )));
  for (const instance of [left, right]) {
    expect(instance.current().activeJobIdsBySession.has(SESSION_CACHE_KEY)).toBe(false);
    expect(instance.current().status).toBe("回复已完成");
  }
});
