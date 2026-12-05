import "fake-indexeddb/auto";
import { afterEach, describe, expect, spyOn, test } from "bun:test";
import React from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { act } from "react-test-renderer";
import type { AttachmentRef, MessageRunRequest, Session } from "../../types/backend";
import type { AppState } from "../../types/frontend";
import {
  apiSuccessResponse,
  apiErrorResponse,
  installGatewayFetch as installGatewayFetchMock,
  restoreGatewayTestEnvironment,
} from "../../tests/fixtures/session/gatewayEnvironment";
import { createAppStateMirror } from "../../tests/fixtures/session/appState";
import { createDeferredResult, flushReactEffects } from "../../tests/fixtures/session/asyncControl";
import { installGatewayTestWindow } from "../../tests/fixtures/session/gatewayBrowserGlobals";
import { mountReactTestHarness } from "../../tests/fixtures/session/reactHarness";
import { mountSessionRunActions } from "../../tests/fixtures/session/sessionRunActions";
import { gatewayWorkspaceKey } from "../../api/workspaceIdentity";
import { errorDiagnostic, errorMessage } from "../../utils/errorMessage";
import { INITIAL_APP_STATE } from "../app/appStateSeed";
import { sessionScopeKey } from "../../state/session/sessionScope";
import { MessageSubmissionUnknownError } from "../../api/session/sessionMessages";
import { freezeMessageSubmission, loadMessageSubmissions, releaseMessageSubmission } from "../../state/messageSubmissions/storage";
import { useSessionRunActions } from "./useSessionRunActions";

const OWNER_A = { gatewayId: "gateway-run-a", workspaceId: "00000000-0000-4000-8000-000000000071" };
const OWNER_B = { ...OWNER_A, gatewayId: "gateway-run-b" };
const WORKSPACE_A = gatewayWorkspaceKey(OWNER_A);
const WORKSPACE_B = gatewayWorkspaceKey(OWNER_B);
const SESSION_ID = "ses_send_regression";
const CACHE_KEY = sessionScopeKey(WORKSPACE_A, SESSION_ID);
let expectsBusinessRequest = false;
const businessRequests: string[] = [];

function installGatewayFetch(...[handler, options]: Parameters<typeof installGatewayFetchMock>): void {
  expectsBusinessRequest = true;
  installGatewayFetchMock(async (request) => {
    if (request.url.startsWith("data:")) return handler(request);
    expect(request.path.startsWith("/api/v1/")).toBe(true);
    const headers = new Headers(request.init?.headers);
    expect(headers.get("X-BoxTeam-Target-Gateway-Id")).toBe(OWNER_A.gatewayId);
    expect(headers.get("X-BoxTeam-Workspace-Id")).toBe(OWNER_A.workspaceId);
    businessRequests.push(request.path);
    const response = await handler(request);
    if (request.method !== "POST" || !request.path.endsWith("/messages") || !response?.ok) return response;
    const body = JSON.parse(String(request.init?.body)) as MessageRunRequest;
    const envelope = await response.clone().json() as { data?: Record<string, unknown> };
    if (typeof envelope.data?.operation_id === "string") return response;
    return apiSuccessResponse({ ...envelope.data, operation_id: body.operation_id }, response.status);
  }, options);
}

afterEach(async () => {
  restoreGatewayTestEnvironment();
  const count = businessRequests.length;
  const expected = expectsBusinessRequest;
  businessRequests.length = 0;
  expectsBusinessRequest = false;
  if (expected) expect(count).toBeGreaterThan(0);
  for (const owner of [
    { workspaceKey: WORKSPACE_A, sessionId: SESSION_ID, threadId: "thr_run_actions" },
    { workspaceKey: WORKSPACE_A, sessionId: "ses_created_late", threadId: "thr_created_late" },
    { workspaceKey: WORKSPACE_A, sessionId: "ses_created_on_send", threadId: "thr_run_actions" },
    { workspaceKey: WORKSPACE_A, sessionId: SESSION_ID, threadId: "thr_explicit_child" },
  ]) {
    for (const record of await loadMessageSubmissions(owner)) await releaseMessageSubmission(record);
  }
});

/** 回归用的固定会话：网关工作区、主 Thread 与时间戳取稳定值。 */
function session(): Session {
  return {
    session_id: SESSION_ID,
    thread_id: "thr_run_actions",
    workspace_id: OWNER_A.workspaceId,
    resource_identity: `fixture-${SESSION_ID}`,
    uri: `boxteam://workspace/${OWNER_A.workspaceId}/resources/session/${SESSION_ID}`,
    scope: "workspace",
    title: "发送回归",
    title_source: "user",
    parent_session_id: null,
    created_at: "2026-07-20T00:00:00Z",
    updated_at: "2026-07-20T00:00:00Z",
  };
}

const selection = (sessionId: string, threadId: string) => ({
  session_id: sessionId, thread_id: threadId, revision: 1, agent_id: "default", model_plan_id: "default",
});

/** 会话级镜像：只保留本文件断言涉及的字段，其余沿用生产初始状态。 */
function state(currentSession: Session | null): AppState {
  return {
    ...INITIAL_APP_STATE,
    eventQueuesBySession: new Map(),
    pendingConversations: new Map(),
    activeJobIdsBySession: new Map(),
    unreadSessionKeys: new Set(),
    sessionAttachmentSummaries: new Map(),
    sessionsByWorkspace: new Map(),
    sessionGatewayWorkspaceById: new Map(),
    currentSession,
    threadSelection: currentSession?.thread_id ? selection(currentSession.session_id, currentSession.thread_id) : null,
    currentSessionWorkspaceId: WORKSPACE_A,
    activeGatewayWorkspaceId: WORKSPACE_A,
    sessionHistoryReloadNonce: 0,
    status: "",
    contentView: "default",
  };
}

/** 种一个「后端仍在运行」的 job，用于验收失败路径不得乐观清空运行态。 */
function stateWithActiveJob(currentSession: Session, jobId: string): AppState {
  const initial = state(currentSession);
  initial.activeJobIdsBySession.set(CACHE_KEY, jobId);
  return initial;
}

/** 挂载 runActions；默认用固定会话与其空镜像，用例只覆盖自己关心的入参。 */
function runActions(
  currentSession: Session | null = session(),
  initialState: AppState = state(currentSession),
): ReturnType<typeof mountSessionRunActions> {
  return mountSessionRunActions({
    currentSession,
    state: initialState,
    cacheKey: CACHE_KEY,
  });
}

/** 后端 dispatch 事实块；queue 计数与阻塞来源只有显式覆盖时才出现。 */
function dispatchFacts(overrides: {
  session_id?: string;
  thread_id?: string;
  job_id: string;
  job_status?: string;
  active_job_id: string | null;
  queue_dispatch_policy?: string;
  blocked_by_job_id?: string;
  queued_jobs_ahead?: number;
  queued_job_count?: number;
  pending_job_count?: number;
  enqueue_sequence?: number;
  queue_snapshot_version?: number;
}): Record<string, unknown> {
  return {
    session_id: SESSION_ID,
    thread_id: "thr_run_actions",
    job_status: "running",
    queued_jobs_ahead: 0,
    queued_job_count: 0,
    pending_job_count: 0,
    queue_snapshot_version: 1,
    ...overrides,
  };
}

/** 投递一份 pending-requests 快照（队列校准用例的权威真值）。 */
function pendingRequestsResponse(overrides: {
  active_job_id?: string | null;
  snapshot_version?: number;
  queue?: unknown[];
  requests?: unknown[];
}): Response {
  return apiSuccessResponse({
    session_id: SESSION_ID,
    thread_id: "thr_run_actions",
    snapshot_version: 1,
    active_job_id: null,
    queue: [],
    requests: [],
    ...overrides,
  });
}

/** 重新生成成功响应（replay 用例共用同一份替换消息事实）。 */
function replayResponse(): Response {
  return apiSuccessResponse({
    message_id: "msg_replay_new",
    job_id: "job_replay_new",
          turn_id: "turn_replay_new",
          thread_id: "thr_run_actions",
    session_id: SESSION_ID,
    action: "regenerate",
    status: "running",
    replaced_message_id: "msg_original",
    notice: "已移除目标消息及其后的会话上下文；工作区文件修改不会被撤销。",
    dispatch: dispatchFacts({ job_id: "job_replay_new", active_job_id: "job_replay_new" }),
  });
}

const PENDING_PATH = `/api/v1/sessions/${SESSION_ID}/main-thread/pending-requests`;
const MESSAGES_PATH = `/api/v1/sessions/${SESSION_ID}/threads/thr_run_actions/messages`;
const SUBMISSION_QUERY_PREFIX = `/api/v1/sessions/${SESSION_ID}/threads/thr_run_actions/message-submissions/`;
const REPLAY_PATH = `/api/v1/sessions/${SESSION_ID}/messages/msg_original/replay`;
const COMPACT_PATH = `/api/v1/sessions/${SESSION_ID}/compact`;

function unknownSubmissionResponse(path: string, sessionId = SESSION_ID, threadId = "thr_run_actions"): Response {
  const operationId = decodeURIComponent(path.slice(path.lastIndexOf("/") + 1));
  return apiSuccessResponse({ session_id: sessionId, thread_id: threadId, operation_id: operationId, status: "unknown", accepted: null });
}

describe("发送消息状态更新", () => {
  test("发送入口使用 catalog owner 乐观写入，再消费 accepted owner 且隔离附件摘要", async () => {
    let resolveSend!: (response: Response) => void;
    const sent = new Promise<Response>((resolve) => { resolveSend = resolve; });
    const attachment: AttachmentRef = {
      file_id: "attachment_same_id", name: "当前附件.txt", content_type: "text/plain", data_url: "data:text/plain;base64,QQ==",
    };
    const initial = state(session());
    const otherScope = sessionScopeKey(WORKSPACE_B, SESSION_ID);
    initial.sessionAttachmentSummaries.set(otherScope, { count: 1, names: ["其它工作区.txt"], latestAt: null });
    const uploaded = { file_id: attachment.file_id, name: attachment.name, content_type: "text/plain", size: 1 };
    const transfers = "/api/v1/workspace/files/transfers";
    let transfer: { operation_id: string; result_key: string } | undefined;
    let uploads = 0;
    installGatewayFetch(async (request) => {
      if (request.url === attachment.data_url) {
        expect(request.method).toBe("GET");
        expect(request.init).toBeUndefined();
        return new Response(new Uint8Array([0x41]), { headers: { "Content-Type": "text/plain" } });
      }
      if (request.path === `${transfers}/attachments`) {
        expect(request.method).toBe("POST");
        const payload = JSON.parse(String(request.init?.body));
        expect(payload).toMatchObject({ session_id: SESSION_ID, thread_id: "thr_run_actions",
          client_id: "test-transfer-client", content_type: "text/plain;charset=utf-8",
          file: { path: attachment.name, size: 1 } });
        expect(payload.operation_id).toMatch(/^op_/);
        expect(payload.result_key).toMatch(/^op_/);
        transfer = payload;
        uploads += 1;
        return apiSuccessResponse({ state: "committed" });
      }
      if (transfer && request.path === `${transfers}/${transfer.operation_id}`) {
        expect(request.method).toBe("GET");
        expect(new Headers(request.init?.headers).get("X-BoxTeam-Attachment-Result-Key")).toBe(transfer.result_key);
        return apiSuccessResponse({ result: uploaded });
      }
      if (request.path !== MESSAGES_PATH || request.method !== "POST") return undefined;
      const body = JSON.parse(String(request.init?.body)) as MessageRunRequest;
      expect(body.message.attachments).toEqual([uploaded]);
      const records = await loadMessageSubmissions({
        workspaceKey: WORKSPACE_A, sessionId: SESSION_ID, threadId: "thr_run_actions",
      });
      expect(records).toHaveLength(1);
      expect(records[0]?.owner).toEqual({
        workspaceKey: WORKSPACE_A, sessionId: SESSION_ID, threadId: "thr_run_actions",
      });
      expect(records[0]?.request).toEqual(body);
      expect(body.operation_id).toMatch(/^op_/);
      return sent;
    });
    const mounted = runActions(session(), initial);
    const storage = Object.getOwnPropertyDescriptor(globalThis, "sessionStorage");
    Object.defineProperty(globalThis, "sessionStorage", { configurable: true, value: { getItem: () => "test-transfer-client" } });
    try {
      const sending = mounted.actions.sendMessage("带附件输入", [attachment]);
      expect(mounted.state().pendingConversations.get(CACHE_KEY)?.[0]?.userMessage?.thread_id).toBe("thr_run_actions");
      expect(mounted.state().sessionAttachmentSummaries.get(CACHE_KEY)?.names).toEqual([attachment.name!]);
      expect(mounted.state().sessionAttachmentSummaries.get(otherScope)?.names).toEqual(["其它工作区.txt"]);
      resolveSend(apiSuccessResponse({ session_id: SESSION_ID, message_id: "msg_owner_accepted", job_id: "job_owner_accepted",
        turn_id: "turn_owner_accepted", thread_id: "thr_run_actions", status: "running",
        dispatch: dispatchFacts({ job_id: "job_owner_accepted", active_job_id: "job_owner_accepted" }) }));
      await sending;
    } finally {
      if (storage) Object.defineProperty(globalThis, "sessionStorage", storage);
      else Reflect.deleteProperty(globalThis, "sessionStorage");
    }
    expect(uploads).toBe(1);
    const accepted = mounted.state().pendingConversations.get(CACHE_KEY)?.[0];
    expect(accepted?.threadId).toBe("thr_run_actions");
    expect(accepted?.userMessage?.thread_id).toBe("thr_run_actions");
    expect(mounted.state().sessionAttachmentSummaries.has(SESSION_ID)).toBe(false);
  });

  test("缺少 catalog 主线程时发送入口在所有消息副作用前拒绝", async () => {
    const currentSession = session();
    delete currentSession.thread_id;
    let requests = 0;
    installGatewayFetchMock(() => { requests += 1; throw new Error("不应发送请求"); });
    const mounted = runActions(currentSession);
    await expect(mounted.actions.sendMessage("不能猜主线程")).rejects.toThrow("缺少 catalog 主线程身份");
    expect(requests).toBe(0);
    expect(mounted.state().pendingConversations.size).toBe(0);
    expect(mounted.state().sessionAttachmentSummaries.size).toBe(0);
  });

  test("自动创建发送在途时较新选择保持，发送仍使用已冻结来源与新会话缓存", async () => {
    let resolveCreate!: (response: Response) => void;
    const creating = new Promise<Response>((resolve) => { resolveCreate = resolve; });
    const selected = { ...session(), session_id: "ses_selected_later" };
    const initial = state(null);
    initial.sessions = [selected];
    initial.sessionsByWorkspace.set(WORKSPACE_A, [selected]);
    const sentSessions: string[] = [];
    installGatewayFetch(({ path, method }) => {
      if (path === "/api/v1/sessions" && method === "POST") return creating;
      if (path === "/api/v1/sessions/ses_created_late/threads/thr_created_late/messages" && method === "POST") {
        sentSessions.push("ses_created_late");
        return apiSuccessResponse({ session_id: "ses_created_late", thread_id: "thr_created_late",
          message_id: "msg_created_late", job_id: "job_created_late", turn_id: "turn_created_late", status: "running",
          dispatch: dispatchFacts({ session_id: "ses_created_late", thread_id: "thr_created_late", job_id: "job_created_late", active_job_id: "job_created_late" }) });
      }
      return undefined;
    });
    const mounted = runActions(null, initial);
    const sending = mounted.actions.sendMessage("自动创建后发送");
    mounted.actions.selectSession(selected.session_id);
    const selectedStatus = mounted.state().status;
    const created = selection("ses_created_late", "thr_created_late");
    resolveCreate(apiSuccessResponse({ ...session(), session_id: created.session_id, thread_id: created.thread_id,
      initial_thread_selection: created }));
    await sending;
    expect(mounted.state().currentSession?.session_id).toBe(selected.session_id);
    expect(mounted.state().status).toBe(selectedStatus);
    expect(sentSessions).toEqual(["ses_created_late"]);
    expect(mounted.state().pendingConversations.get(sessionScopeKey(WORKSPACE_A, "ses_created_late"))?.[0]?.threadId).toBe("thr_created_late");
    expect(mounted.state().pendingConversations.has(CACHE_KEY)).toBe(false);
  });

  test("同一毫秒并发发送使用不同操作身份，结果未知时保留两条原输入", async () => {
    const currentSession = session();
    const nowSpy = spyOn(Date, "now").mockReturnValue(1_700_000_000_000);
    let queryCalls = 0;
    const secondResponse = createDeferredResult<Response>();
    installGatewayFetch(({ path, method, init }) => {
      if (path === MESSAGES_PATH && method === "POST") {
        const request = JSON.parse(String(init?.body)) as MessageRunRequest;
        if (request.message.content === "第一条") {
          return apiErrorResponse(502, "第一条发送被拒绝");
        }
        return secondResponse.promise;
      }
      if (path.startsWith(SUBMISSION_QUERY_PREFIX)) {
        queryCalls += 1;
        return unknownSubmissionResponse(path);
      }
      return undefined;
    }, { token: "probe-concurrent-token" });

    const mounted = runActions(currentSession);
    const first = mounted.actions.sendMessage("第一条");
    const second = mounted.actions.sendMessage("第二条");
    await expect(first).rejects.toBeInstanceOf(MessageSubmissionUnknownError);

    const conversations = mounted.state().pendingConversations.get(CACHE_KEY) ?? [];
    expect(conversations).toHaveLength(2);
    expect(conversations.map(item => item.userMessage?.content)).toEqual(["第一条", "第二条"]);
    expect(conversations[0]?.pendingSubmissionId).toMatch(/^op_/);
    expect(conversations[1]?.pendingSubmissionId).toMatch(/^op_/);
    expect(conversations[0]?.pendingSubmissionId).not.toBe(conversations[1]?.pendingSubmissionId);
    expect(conversations[0]?.pending).toBe(true);
    expect(conversations[1]?.pending).toBe(true);
    expect(queryCalls).toBe(1);
    secondResponse.release(apiSuccessResponse({ session_id: SESSION_ID, message_id: "msg_second", job_id: "job_second",
      turn_id: "turn_second", thread_id: "thr_run_actions", status: "running",
      dispatch: dispatchFacts({ job_id: "job_second", active_job_id: "job_second" }) }));
    await second;
    nowSpy.mockRestore();
  });

  test("发送回执未知时保留冻结输入，不用待处理队列猜测接收结果", async () => {
    const currentSession = session();
    let pendingCalls = 0;
    installGatewayFetch(({ path, method }) => {
      if (path === MESSAGES_PATH && method === "POST") {
        return apiErrorResponse(502, "模型网关拒绝");
      }
      if (path.startsWith(SUBMISSION_QUERY_PREFIX)) return unknownSubmissionResponse(path);
      if (path === PENDING_PATH) {
        pendingCalls += 1;
        return pendingRequestsResponse({
          snapshot_version: 9,
          active_job_id: "job_server_accepted",
        });
      }
      return undefined;
    }, { token: "test-pending-token" });

    const mounted = runActions(currentSession);
    await expect(mounted.actions.sendMessage("你好")).rejects.toBeInstanceOf(MessageSubmissionUnknownError);

    expect(pendingCalls).toBe(0);
    expect(mounted.state().pendingConversations.get(CACHE_KEY)?.[0]?.pending).toBe(true);
    expect(mounted.state().pendingConversations.get(CACHE_KEY)?.[0]?.status).toBe("error");
    expect((await loadMessageSubmissions({ workspaceKey: WORKSPACE_A, sessionId: SESSION_ID, threadId: "thr_run_actions" })).map(record => record.request.message.content))
      .toEqual(["你好"]);
    expect(mounted.state().status).toContain("发送失败");
    expect(mounted.state().status).toContain("模型网关拒绝");
  });

  test("API 接受请求前的乐观更新不读取尚未返回的 accepted", async () => {
    const currentSession = session();
    installGatewayFetch(({ path }) => {
      if (path === MESSAGES_PATH) {
        return apiSuccessResponse({
          message_id: "msg_send_regression",
          job_id: "job_send_regression",
          turn_id: "turn_send_regression",
          thread_id: "thr_run_actions",
          initial_thread_selection: selection("ses_created_on_send", "thr_run_actions"),
          status: "running",
          dispatch: dispatchFacts({
            job_id: "job_send_regression",
            active_job_id: "job_send_regression",
          }),
        });
      }
      return undefined;
    }, { token: "test-local-token" });

    const mounted = runActions(currentSession);
    await mounted.actions.sendMessage("请只回复：收到");

    expect(mounted.state().status).toBe("已发送，等待生成");
    expect(mounted.state().sessionHistoryReloadNonce).toBe(0);
    expect(mounted.state().activeJobIdsBySession.get(CACHE_KEY)).toBe(
      "job_send_regression",
    );
    expect(
      mounted.state().pendingConversations.get(CACHE_KEY)?.[0]?.conversationId,
    ).toBe("msg_send_regression");
  });

  test("重新生成成功后保留可见的乐观运行回合", async () => {
    const currentSession = session();
    installGatewayFetch(({ path }) => {
      if (path === REPLAY_PATH) return replayResponse();
      return undefined;
    }, { token: "test-replay-token" });

    const mounted = runActions(currentSession);

    await mounted.actions.replayTurn("msg_original", "regenerate", "原始回复");

    const replay = mounted.state().pendingConversations.get(CACHE_KEY)?.[0];
    expect(replay?.conversationId).toBe("msg_replay_new");
    expect(replay?.activeJobOverlay).toBe(true);
    expect(replay?.userMessage?.metadata?.replay_action).toBe("regenerate");
    expect(mounted.state().activeJobIdsBySession.get(CACHE_KEY))
      .toBe("job_replay_new");
    expect(mounted.state().sessionHistoryReloadNonce).toBe(1);
  });

  test("W10-发送成功分支整体投影后端 dispatch 的全部队列事实", async () => {
    const currentSession = session();
    installGatewayFetch(({ path }) => {
      if (path === MESSAGES_PATH) {
        return apiSuccessResponse({
          message_id: "msg_w10_projection",
          job_id: "job_w10_projection",
          turn_id: "turn_w10_projection",
          thread_id: "thr_run_actions",
          status: "queued",
          dispatch: dispatchFacts({
            job_id: "job_w10_projection",
            job_status: "queued",
            active_job_id: "job_w10_active",
            blocked_by_job_id: "job_w10_active",
            queued_jobs_ahead: 2,
            queued_job_count: 3,
            pending_job_count: 4,
            queue_dispatch_policy: "after_execution_interrupt",
            enqueue_sequence: 7,
            queue_snapshot_version: 11,
          }),
        });
      }
      return undefined;
    }, { token: "test-w10-token" });

    const mounted = runActions(currentSession);
    await mounted.actions.sendMessage("投递投影");

    const conversation = mounted.state().pendingConversations.get(CACHE_KEY)?.[0];
    expect(conversation?.queueDispatchPolicy).toBe("after_execution_interrupt");
    expect(conversation?.enqueueSequence).toBe(7);
    expect(conversation?.pendingPosition).toBe(2);
    expect(conversation?.queueSnapshotVersion).toBe(11);
    // 此前被逐字段手挑丢掉的队列计数与阻塞来源必须进入前端状态。
    expect(conversation?.queuedJobCount).toBe(3);
    expect(conversation?.pendingJobCount).toBe(4);
    expect(conversation?.blockedByJobId).toBe("job_w10_active");
  });

  test("W10-后端未提供 queue_dispatch_policy 时不伪造本地默认值", async () => {
    const currentSession = session();
    installGatewayFetch(({ path }) => {
      if (path === MESSAGES_PATH) {
        return apiSuccessResponse({
          message_id: "msg_w10_null",
          job_id: "job_w10_null",
          turn_id: "turn_w10_null",
          thread_id: "thr_run_actions",
          status: "running",
          dispatch: dispatchFacts({
            job_id: "job_w10_null",
            active_job_id: "job_w10_null",
            pending_job_count: 1,
          }),
        });
      }
      return undefined;
    }, { token: "test-w10-token" });

    const mounted = runActions(currentSession);
    // 请求参数带 after_execution，但后端拒绝提供 queue_dispatch_policy。
    await mounted.actions.sendMessage("无投递策略", [], "after_execution");

    const conversation = mounted.state().pendingConversations.get(CACHE_KEY)?.[0];
    expect(conversation?.queueDispatchPolicy).toBeUndefined();
    expect(conversation?.enqueueSequence).toBeUndefined();
    expect(conversation?.blockedByJobId).toBeUndefined();
    expect(conversation?.queuedJobCount).toBe(0);
    expect(conversation?.pendingJobCount).toBe(1);
  });

  test("发送结果未知时显示原始原因并保留冻结操作，不发起队列猜测", async () => {
    const currentSession = session();
    installGatewayFetch(({ path, method }) => {
      if (path === MESSAGES_PATH && method === "POST") {
        return apiErrorResponse(502, "模型网关拒绝");
      }
      if (path.startsWith(SUBMISSION_QUERY_PREFIX)) return unknownSubmissionResponse(path);
      if (path === PENDING_PATH) {
        return apiErrorResponse(503, "队列不可读");
      }
      return undefined;
    }, { token: "test-send-recovery-token" });

    const mounted = runActions(currentSession);

    const sending = mounted.actions.sendMessage("你好");
    await expect(sending).rejects.toBeInstanceOf(MessageSubmissionUnknownError);
    await expect(sending).rejects.toMatchObject({ cause: { status: 502, path: MESSAGES_PATH } });
    expect(errorDiagnostic(await sending.catch(error => error))).toContain("HTTP: 502");

    expect(mounted.state().status).toContain("发送失败: 消息接收结果尚未确认");
    expect(mounted.state().status).toContain("模型网关拒绝");
    expect(mounted.state().pendingConversations.get(CACHE_KEY)?.[0]?.pending).toBe(true);
    expect((await loadMessageSubmissions({ workspaceKey: WORKSPACE_A, sessionId: SESSION_ID, threadId: "thr_run_actions" }))
      .map(record => record.request.message.content)).toEqual(["你好"]);
  });

  test("replay 失败时必须递增历史重载计数，界面不停在脏状态", async () => {
    const currentSession = session();
    installGatewayFetch(({ path }) => {
      if (path === REPLAY_PATH) return apiErrorResponse(409, "上下文窗口已失效");
      return undefined;
    }, { token: "test-replay-failure-token" });

    const mounted = runActions(currentSession);

    const replay = mounted.actions.replayTurn("msg_original", "regenerate", "原始回复");
    await expect(replay).rejects.toThrow("上下文窗口已失效");
    await expect(replay).rejects.toMatchObject({ status: 409, path: REPLAY_PATH });
    expect(errorDiagnostic(await replay.catch(error => error))).toContain("HTTP: 409");

    // 轮次回放失败会改动后端历史投影，必须触发一次历史 bootstrap 重载。
    expect(mounted.state().sessionHistoryReloadNonce).toBe(1);
    expect(mounted.state().status).toBe("轮次操作失败: 上下文窗口已失效");
    // 此错误属于单次轮次操作，不能写入工作区初始化失败通道并替换整个聊天区。
    expect(mounted.state().error).toBeNull();
  });

  test("P3-1 replay 失败不改动本地运行态，不覆盖后端真值也不做多余队列重取", async () => {
    const currentSession = session();
    let pendingRequestsFetches = 0;
    installGatewayFetch(({ path }) => {
      if (path === REPLAY_PATH) return apiErrorResponse(409, "上下文窗口已失效");
      if (path === PENDING_PATH) {
        pendingRequestsFetches += 1;
        return pendingRequestsResponse({ active_job_id: null });
      }
      return undefined;
    }, { token: "test-replay-no-overreach-token" });

    // replay 没有写入任何乐观 pending 回合/运行态，本 hook 守卫的是「不得在
    // 探测到失败时凭一次多余重取覆盖后端真值」。种一个后端仍在运行的 job：
    // 失败处理若误用空快照收敛，会把运行态静默抹掉。
    const mounted = runActions(
      currentSession,
      stateWithActiveJob(currentSession, "job_still_running"),
    );

    await expect(
      mounted.actions.replayTurn("msg_original", "regenerate", "原始回复"),
    ).rejects.toThrow("上下文窗口已失效");

    // 后端真值（仍在运行的 job）绝不被 replay 失败路径覆盖或抹掉。
    expect(mounted.state().activeJobIdsBySession.get(CACHE_KEY)).toBe(
      "job_still_running",
    );
    // 失败侧显式可见：状态串带原始原因，且触发一次历史 bootstrap 承接权威收敛。
    expect(mounted.state().status).toBe("轮次操作失败: 上下文窗口已失效");
    expect(mounted.state().sessionHistoryReloadNonce).toBe(1);
    expect(mounted.state().error).toBeNull();
    // replay 失败不在此 hook 内做本地待处理队列重取（无乐观态可失配）；
    // 若将来引入，必须是「后端权威快照校准」而非此处的一次多余探测。
    expect(pendingRequestsFetches).toBe(0);
  });

  test("未选中会话时首发使用后端默认 Agent 和创建回执", async () => {
    // 空工作区首次发消息：currentSession 为空，必须显式创建会话后继续发送。
    let createCalls = 0;
    // 用对象承载被闭包写入的观测值：裸变量会被 TS 的类型收窄判成 null，
    // 这里必须如实反映「闭包内异步赋值」这一契约。
    const observed: { sentSessionId: string | null } = { sentSessionId: null };
    const createdSelection = {
      ...selection("ses_created_on_send", "thr_run_actions"),
      agent_id: "workspace-default",
      revision: 3,
    };
    installGatewayFetch(({ path, method, init }) => {
      if (path === "/api/v1/sessions" && method === "POST") {
        createCalls += 1;
        expect(JSON.parse(String(init?.body))).not.toHaveProperty("agent_id");
        return apiSuccessResponse({
          session_id: "ses_created_on_send",
          thread_id: "thr_run_actions",
          initial_thread_selection: createdSelection,
          workspace_id: OWNER_A.workspaceId,
          title: "新会话",
          created_at: "2026-07-20T00:00:00Z",
          updated_at: "2026-07-20T00:00:00Z",
        });
      }
      if (path === "/api/v1/sessions/ses_created_on_send/threads/thr_run_actions/messages" && method === "POST") {
        expect(JSON.parse(String(init?.body)).selection_revision).toBe(createdSelection.revision);
        observed.sentSessionId = "ses_created_on_send";
        return apiSuccessResponse({
          message_id: "msg_created_on_send",
          job_id: "job_created_on_send",
          turn_id: "turn_created_on_send",
          thread_id: "thr_run_actions",
          status: "running",
          dispatch: dispatchFacts({
            session_id: "ses_created_on_send",
            job_id: "job_created_on_send",
            active_job_id: "job_created_on_send",
          }),
        });
      }
      return undefined;
    }, { token: "test-create-on-send-token" });

    const mounted = runActions(null);

    await mounted.actions.sendMessage("空工作区首条消息");

    expect(createCalls).toBe(1);
    expect(observed.sentSessionId).toBe("ses_created_on_send");
    expect(mounted.state().currentSession?.session_id).toBe("ses_created_on_send");
  });
});

describe("在途运行动作的迟到回写不得污染已切到的会话", () => {
  const OTHER_SESSION_ID = "ses_switched_away";

  /** 切走后的目标会话：只有它才应出现在 AppState.currentSession 上。 */
  function otherSession(): Session {
    return { ...session(), session_id: OTHER_SESSION_ID, title: "切走后的会话" };
  }

  function sameSessionInOtherWorkspace(current: Session): Session {
    const workspaceId = OWNER_B.workspaceId;
    return {
      ...current,
      workspace_id: workspaceId,
      uri: `boxteam://workspace/${workspaceId}/resources/session/${current.session_id}`,
    };
  }

  function mountWithSameSessionInOtherWorkspace(startedSession: Session) {
    return mountWithSessionSwitch({
      startedSession,
      switchedSession: sameSessionInOtherWorkspace(startedSession),
      switchedWorkspaceId: WORKSPACE_B,
    });
  }

  /**
   * 静态渲染一次，再在动作归还后把 AppState.currentSession 替换成目标会话，
   * 用来模拟「请求在途期间用户已切走会话」这一并发窗口。
   */
  function mountWithSessionSwitch(options: {
    startedSession: Session;
    switchedSession: Session;
    switchedWorkspaceId?: string;
    initialState?: AppState;
  }): {
    mirror: { current: () => AppState };
    actions: ReturnType<typeof useSessionRunActions>;
    switchAway: () => void;
  } {
    const startedWorkspaceId = WORKSPACE_A;
    const switchedWorkspaceId = options.switchedWorkspaceId ?? startedWorkspaceId;
    const mirror = createAppStateMirror({
      ...(options.initialState ?? state(options.startedSession)),
      sessions: [options.startedSession, options.switchedSession],
    });
    let actions: ReturnType<typeof useSessionRunActions> | null = null;
    function Harness(): React.ReactNode {
      actions = useSessionRunActions({
        receiveExecutionSteer: () => undefined,
        apiPort: 8014,
        currentSession: options.startedSession,
        threadSelection: mirror.current().threadSelection,
        activeGatewayWorkspaceId: startedWorkspaceId,
        currentSessionGatewayWorkspaceId: startedWorkspaceId,
        currentSessionCacheKey: sessionScopeKey(
          startedWorkspaceId,
          options.startedSession.session_id,
        ),
        defaultGatewayWorkspaceId: startedWorkspaceId,
        contentView: "default",
        setState: mirror.setState,
        refreshAgentStateSnapshot: async () => undefined,
        createSession: async () => { throw new Error("已有会话用例不应创建新会话"); },
      });
      return null;
    }
    renderToStaticMarkup(React.createElement(Harness));
    if (!actions) throw new Error("Harness 未完成渲染");
    return {
      mirror,
      actions,
      switchAway: () => {
        mirror.setState((prev) => ({
          ...prev,
          currentSession: options.switchedSession,
          currentSessionWorkspaceId: switchedWorkspaceId,
          activeGatewayWorkspaceId: switchedWorkspaceId,
          ...(switchedWorkspaceId !== startedWorkspaceId
            ? { status: "新 owner 状态" }
            : {}),
        }));
      },
    };
  }

  test("发送失败回填不得把上一个会话的失败文案写进新会话状态栏", async () => {
    const started = session();
    const { promise: sendResponse, release: releaseSend } =
      createDeferredResult<Response>();
    installGatewayFetch(({ path, method }) => {
      if (path === MESSAGES_PATH && method === "POST") return sendResponse;
      if (path.startsWith(SUBMISSION_QUERY_PREFIX)) return unknownSubmissionResponse(path);
      return undefined;
    }, { token: "test-run-actions-session-switch-send" });

    const { mirror, actions, switchAway } = mountWithSessionSwitch({
      startedSession: started,
      switchedSession: otherSession(),
    });

    const sending = actions.sendMessage("在途发送").catch(() => undefined);
    // 请求仍在途时用户切到另一个会话。
    switchAway();
    expect(mirror.current().currentSession?.session_id).toBe(OTHER_SESSION_ID);

    releaseSend(apiErrorResponse(502, "模型网关拒绝"));
    await sending;

    // 旧会话的发送失败属于旧会话事实，不得写进新会话状态栏。
    expect(mirror.current().status).not.toContain("模型网关拒绝");
    expect(mirror.current().status).not.toContain("发送失败");
  });

  test("同 Session ID 切到另一工作区后，未知发送保留在原 owner 且不改新状态", async () => {
    const started = session();
    const { promise: sendResponse, release: releaseSend } =
      createDeferredResult<Response>();
    installGatewayFetch(({ path, method }) => {
      if (path === MESSAGES_PATH && method === "POST") return sendResponse;
      if (path.startsWith(SUBMISSION_QUERY_PREFIX)) return unknownSubmissionResponse(path);
      return undefined;
    }, { token: "test-run-actions-same-id-send-failure" });

    const { mirror, actions, switchAway } = mountWithSameSessionInOtherWorkspace(started);
    const sending = actions.sendMessage("跨工作区在途发送").catch(() => undefined);
    switchAway();
    expect(mirror.current().currentSession?.session_id).toBe(started.session_id);
    expect(mirror.current().currentSessionWorkspaceId).toBe(WORKSPACE_B);

    releaseSend(apiErrorResponse(502, "来源工作区的模型网关拒绝"));
    await sending;

    expect(mirror.current().status).toBe("新 owner 状态");
    expect(mirror.current().activeJobIdsBySession.has(CACHE_KEY)).toBe(false);
    expect(mirror.current().activeJobIdsBySession.has(
      sessionScopeKey(WORKSPACE_B, started.session_id),
    )).toBe(false);
    const frozen = await loadMessageSubmissions({ workspaceKey: WORKSPACE_A, sessionId: SESSION_ID, threadId: "thr_run_actions" });
    expect(frozen).toHaveLength(1);
    expect(frozen[0]?.request.message.content).toBe("跨工作区在途发送");
    expect(await loadMessageSubmissions({ workspaceKey: WORKSPACE_B, sessionId: SESSION_ID, threadId: "thr_run_actions" })).toEqual([]);
  });

  test("同 Session ID 切到另一工作区后，发送成功保留来源运行态但不改新 owner 状态", async () => {
    const started = session();
    const { promise: sendResponse, release: releaseSend } =
      createDeferredResult<Response>();
    installGatewayFetch(({ path, method }) => {
      if (path === MESSAGES_PATH && method === "POST") return sendResponse;
      return undefined;
    }, { token: "test-run-actions-same-id-send-success" });

    const { mirror, actions, switchAway } = mountWithSameSessionInOtherWorkspace(started);
    const sending = actions.sendMessage("跨工作区在途发送");
    switchAway();
    expect(mirror.current().currentSession?.session_id).toBe(started.session_id);
    expect(mirror.current().currentSessionWorkspaceId).toBe(WORKSPACE_B);

    releaseSend(apiSuccessResponse({
      message_id: "msg_send_source_owner",
      job_id: "job_send_source_owner",
      turn_id: "turn_send_source_owner",
      thread_id: "thr_run_actions",
      session_id: started.session_id,
      status: "running",
      dispatch: dispatchFacts({
        job_id: "job_send_source_owner",
        active_job_id: "job_send_source_owner",
      }),
    }));
    await sending;

    expect(mirror.current().status).toBe("新 owner 状态");
    expect(
      mirror.current().pendingConversations.get(CACHE_KEY)?.[0]?.conversationId,
    ).toBe("msg_send_source_owner");
    expect(mirror.current().activeJobIdsBySession.get(CACHE_KEY)).toBe(
      "job_send_source_owner",
    );
    expect(mirror.current().activeJobIdsBySession.has(
      sessionScopeKey(WORKSPACE_B, started.session_id),
    )).toBe(false);
  });

  test("压缩在途切走后，迟到的结果仍须复位全局 compactLoading", async () => {
    const started = session();
    const { promise: compactResponse, release: releaseCompact } =
      createDeferredResult<Response>();
    installGatewayFetch(({ path }) => {
      if (path === COMPACT_PATH) return compactResponse;
      return undefined;
    }, { token: "test-run-actions-session-switch-compact" });

    const { mirror, actions, switchAway } = mountWithSessionSwitch({
      startedSession: started,
      switchedSession: otherSession(),
    });

    const compacting = actions.compactSession().catch(() => undefined);
    switchAway();
    expect(mirror.current().currentSession?.session_id).toBe(OTHER_SESSION_ID);
    expect(mirror.current().compactLoading).toBe(true);

    releaseCompact(apiSuccessResponse({
      session_id: SESSION_ID,
      status: "compacted",
      message: "ok",
      summarized_message_count: 3,
      before_message_count: 10,
      effective_message_count_before: 10,
      effective_message_count_after: 4,
      retained_message_count: 7,
    }));
    await compacting;

    // compactLoading 是全局单值，压缩请求无论落在哪个会话都必须复位，
    // 否则新会话的 /compact 命令会被永久禁用。
    expect(mirror.current().compactLoading).toBe(false);
    // 但旧会话的压缩结果属于旧会话事实，不得写进新会话状态栏。
    expect(mirror.current().status).not.toContain("已压缩上下文");
  });

  test("轮次回放失败发生在切走之后时，不得把失败原因写进新会话状态栏", async () => {
    const started = session();
    const { promise: replayResponsePromise, release: releaseReplay } =
      createDeferredResult<Response>();
    installGatewayFetch(({ path }) => {
      if (path === REPLAY_PATH) return replayResponsePromise;
      return undefined;
    }, { token: "test-run-actions-session-switch-replay" });

    const { mirror, actions, switchAway } = mountWithSessionSwitch({
      startedSession: started,
      switchedSession: otherSession(),
    });

    const replaying = actions
      .replayTurn("msg_original", "regenerate", "原始回复")
      .catch(() => undefined);
    switchAway();
    expect(mirror.current().currentSession?.session_id).toBe(OTHER_SESSION_ID);

    releaseReplay(apiErrorResponse(409, "上下文窗口已失效"));
    await replaying;

    // 旧会话的回放失败属于旧会话事实，不得写进新会话状态栏。
    expect(mirror.current().status).not.toContain("上下文窗口已失效");
    expect(mirror.current().status).not.toContain("轮次操作失败");
  });

  test("同 Session ID 切到另一工作区后，压缩成功保留来源事件但不改新状态", async () => {
    const started = session();
    const { promise: compactResponse, release: releaseCompact } =
      createDeferredResult<Response>();
    installGatewayFetch(({ path }) => {
      if (path === COMPACT_PATH) return compactResponse;
      return undefined;
    }, { token: "test-run-actions-same-id-compact-success" });

    const { mirror, actions, switchAway } = mountWithSameSessionInOtherWorkspace(started);
    const compacting = actions.compactSession();
    switchAway();
    releaseCompact(apiSuccessResponse({
      session_id: started.session_id,
      status: "compacted",
      message: "ok",
      summarized_message_count: 3,
      before_message_count: 10,
      effective_message_count_before: 10,
      effective_message_count_after: 4,
      retained_message_count: 7,
    }));
    await compacting;

    expect(mirror.current().status).toBe("新 owner 状态");
    expect(mirror.current().compactLoading).toBe(false);
    expect(mirror.current().eventQueuesBySession.has(CACHE_KEY)).toBe(true);
  });

  test("同 Session ID 切到另一工作区后，压缩失败不得覆盖新 owner 状态", async () => {
    const started = session();
    const { promise: compactResponse, release: releaseCompact } =
      createDeferredResult<Response>();
    installGatewayFetch(({ path }) => {
      if (path === COMPACT_PATH) return compactResponse;
      return undefined;
    }, { token: "test-run-actions-same-id-compact-failure" });

    const { mirror, actions, switchAway } = mountWithSameSessionInOtherWorkspace(started);
    const compacting = actions.compactSession().catch(() => undefined);
    switchAway();
    releaseCompact(apiErrorResponse(500, "压缩执行器崩溃"));
    await compacting;

    expect(mirror.current().status).toBe("新 owner 状态");
    expect(mirror.current().compactLoading).toBe(false);
  });

  test("同 Session ID 切到另一工作区后，回放成功保留来源队列但不改新状态", async () => {
    const started = session();
    const { promise: replayResponsePromise, release: releaseReplay } =
      createDeferredResult<Response>();
    installGatewayFetch(({ path }) => {
      if (path === REPLAY_PATH) return replayResponsePromise;
      return undefined;
    }, { token: "test-run-actions-same-id-replay-success" });

    const { mirror, actions, switchAway } = mountWithSameSessionInOtherWorkspace(started);
    const replaying = actions.replayTurn("msg_original", "regenerate", "原始回复");
    switchAway();
    releaseReplay(replayResponse());
    await replaying;

    expect(mirror.current().status).toBe("新 owner 状态");
    expect(mirror.current().pendingConversations.get(CACHE_KEY)?.[0]?.conversationId)
      .toBe("msg_replay_new");
    expect(mirror.current().activeJobIdsBySession.get(CACHE_KEY)).toBe("job_replay_new");
    expect(mirror.current().activeJobIdsBySession.has(
      sessionScopeKey(WORKSPACE_B, started.session_id),
    )).toBe(false);
  });

  test("同 Session ID 切到另一工作区后，回放失败仍刷新历史但不改新状态", async () => {
    const started = session();
    const { promise: replayResponsePromise, release: releaseReplay } =
      createDeferredResult<Response>();
    installGatewayFetch(({ path }) => {
      if (path === REPLAY_PATH) return replayResponsePromise;
      return undefined;
    }, { token: "test-run-actions-same-id-replay-failure" });

    const { mirror, actions, switchAway } = mountWithSameSessionInOtherWorkspace(started);
    const replaying = actions.replayTurn("msg_original", "regenerate", "原始回复")
      .catch(() => undefined);
    switchAway();
    releaseReplay(apiErrorResponse(409, "上下文窗口已失效"));
    await replaying;

    expect(mirror.current().status).toBe("新 owner 状态");
    expect(mirror.current().sessionHistoryReloadNonce).toBe(1);
  });
});

test("子 Thread 手动压缩传递精确目标，回执保留 scheduled 与原事件归属", async () => {
  const child = "thr_explicit_child";
  const cacheKey = JSON.stringify([WORKSPACE_A, SESSION_ID, child]);
  const mirror = createAppStateMirror(state(session()));
  let actions!: ReturnType<typeof useSessionRunActions>;
  function Harness() {
    actions = useSessionRunActions({
        receiveExecutionSteer: () => undefined,
      apiPort: 0, currentSession: session(), currentThreadId: child,
      threadSelection: selection(SESSION_ID, child),
      activeGatewayWorkspaceId: WORKSPACE_A, currentSessionGatewayWorkspaceId: WORKSPACE_A,
      currentSessionCacheKey: cacheKey, defaultGatewayWorkspaceId: WORKSPACE_A,
      contentView: "default", setState: mirror.setState, refreshAgentStateSnapshot: async () => undefined,
      createSession: async () => { throw new Error("固定 Thread 不应创建替代会话"); },
    });
    return null;
  }
  const targets: (string | null)[] = [];
  installGatewayFetch(({ path, url, method }) => {
    if (method !== "POST" || path !== COMPACT_PATH) return undefined;
    targets.push(new URL(url, "http://localhost").searchParams.get("thread_id"));
    return apiSuccessResponse({
      session_id: SESSION_ID, thread_id: child, task_id: "compaction-child", status: "scheduled", message: "已安排",
      before_message_count: 10, effective_message_count_before: 10, effective_message_count_after: 10,
      summarized_message_count: 0, retained_message_count: 10,
    });
  });
  renderToStaticMarkup(<Harness />);
  const result = await actions.compactSession();
  expect(targets).toEqual([child]);
  expect(result.status).toBe("scheduled");
  expect(mirror.current().lastCompactResult).toEqual(result);
  const event = mirror.current().eventQueuesBySession.get(cacheKey)?.at(-1);
  expect(event?.kind).toBe("frontend");
  if (event?.kind !== "frontend") throw new Error("缺少压缩登记事件");
  expect(event.payload?.thread_id).toBe(child);
  expect(event.payload?.task_id).toBe("compaction-child");
  expect(mirror.current().currentSession?.thread_id).toBe("thr_run_actions");
});

test("显式子 Thread 发送始终冻结目标，不改写主线程 metadata", async () => {
  const child = "thr_explicit_child";
  const cacheKey = JSON.stringify([WORKSPACE_A, SESSION_ID, child]);
  const mirror = createAppStateMirror(state(session()));
  let actions!: ReturnType<typeof useSessionRunActions>;
  function Harness() {
    actions = useSessionRunActions({
        receiveExecutionSteer: () => undefined,
      apiPort: 0, currentSession: session(), currentThreadId: child,
      threadSelection: selection(SESSION_ID, child),
      activeGatewayWorkspaceId: WORKSPACE_A, currentSessionGatewayWorkspaceId: WORKSPACE_A,
      currentSessionCacheKey: cacheKey, defaultGatewayWorkspaceId: WORKSPACE_A,
      contentView: "default", setState: mirror.setState, refreshAgentStateSnapshot: async () => undefined,
      createSession: async () => { throw new Error("固定 Thread 不应创建替代会话"); },
    });
    return null;
  }
  const requests: string[] = [];
  installGatewayFetch(({ path, url, method }) => {
    requests.push(`${method} ${new URL(url, "http://localhost").pathname}${new URL(url, "http://localhost").search}`);
    if (method === "POST" && path === `/api/v1/sessions/${SESSION_ID}/threads/${child}/messages`) return apiSuccessResponse({
      session_id: SESSION_ID, thread_id: child, message_id: "msg_child", job_id: "job_child", turn_id: "turn_child", status: "running",
      dispatch: { ...dispatchFacts({ job_id: "job_child", active_job_id: "job_child" }), thread_id: child },
    });
  });
  renderToStaticMarkup(<Harness />);
  await actions.sendMessage("只发送给子线程");
  expect(mirror.current().pendingConversations.get(cacheKey)?.[0]?.threadId).toBe(child);
  expect(mirror.current().currentSession?.thread_id).toBe("thr_run_actions");
  expect(requests).toEqual([
    `POST /api/v1/sessions/${SESSION_ID}/threads/${child}/messages`,
  ]);
  expect(mirror.current().activeJobIdsBySession.get(cacheKey)).toBe("job_child");
  expect(mirror.current().currentSession?.thread_id).toBe("thr_run_actions");
});

test("隐藏时撤销消息对账，迟到回执不发布；重新可见立即按原身份确认", async () => {
  installGatewayTestWindow(8014);
  const visibility = Object.assign(new EventTarget(), { visibilityState: "visible" });
  Object.defineProperty(globalThis, "document", { configurable: true, value: visibility });
  const owner = { workspaceKey: WORKSPACE_A, sessionId: SESSION_ID, threadId: "thr_run_actions" };
  const record = await freezeMessageSubmission(owner, {
    operation_id: "op_visibility", message: { content: "隐藏前的输入", attachments: [], metadata: {} }, run: {},
  });
  const mirror = createAppStateMirror(state(session()));
  const pending = createDeferredResult<Response>();
  const started = createDeferredResult<AbortSignal | null | undefined>();
  const accepted = apiSuccessResponse({ session_id: SESSION_ID, thread_id: owner.threadId,
    operation_id: record.request.operation_id, status: "accepted", accepted: {
      operation_id: record.request.operation_id, message_id: "msg_visibility", job_id: "job_visibility",
      turn_id: "turn_visibility", thread_id: owner.threadId, status: "running",
      dispatch: dispatchFacts({ job_id: "job_visibility", active_job_id: "job_visibility", queue_snapshot_version: 5 }),
    } });
  let reads = 0;
  installGatewayFetch(({ path, init }) => {
    if (!path.startsWith(SUBMISSION_QUERY_PREFIX)) return undefined;
    reads++;
    if (reads === 1) { started.release(init?.signal); return pending.promise; }
    return accepted.clone();
  });
  function Harness() {
    useSessionRunActions({
        receiveExecutionSteer: () => undefined,
      apiPort: 8014, currentSession: session(), activeGatewayWorkspaceId: WORKSPACE_A,
      currentSessionGatewayWorkspaceId: WORKSPACE_A, currentSessionCacheKey: CACHE_KEY,
      defaultGatewayWorkspaceId: WORKSPACE_A, contentView: "default", setState: mirror.setState,
      refreshAgentStateSnapshot: async () => undefined,
      createSession: async () => { throw new Error("恢复不得创建新会话"); },
    });
    return null;
  }
  const unmount = await mountReactTestHarness(Harness);
  try {
    const signal = await started.promise;
    await act(async () => {
      visibility.visibilityState = "hidden";
      visibility.dispatchEvent(new Event("visibilitychange"));
      expect(signal?.aborted).toBe(true);
      pending.release(accepted.clone());
      await flushReactEffects();
    });
    expect(await loadMessageSubmissions(owner)).toEqual([record]);
    expect(mirror.current().activeJobIdsBySession.has(CACHE_KEY)).toBe(false);
    await act(async () => {
      visibility.visibilityState = "visible";
      visibility.dispatchEvent(new Event("visibilitychange"));
      for (let index = 0; index < 10; index++) await flushReactEffects();
    });
    expect(reads).toBe(2);
    expect(await loadMessageSubmissions(owner)).toEqual([]);
    expect(mirror.current().activeJobIdsBySession.get(CACHE_KEY)).toBe("job_visibility");
  } finally { unmount(); }
});


test("补充提交的权威回执直接交接，不创建普通排队回合", async () => {
  const current = session();
  const received: unknown[] = [];
  const mounted = mountSessionRunActions({ currentSession: current, state: state(current), cacheKey: CACHE_KEY,
    receiveExecutionSteer: receipt => { received.push(receipt); } });
  let expected: unknown;
  installGatewayFetch(({ path, method, init }) => {
    expect(method).toBe("POST");
    expect(path).toBe(`/api/v1/sessions/${SESSION_ID}/threads/${current.thread_id}/executions/original-execution/steer`);
    const body = JSON.parse(String(init?.body));
    expect(body.message.content).toBe("补充本次执行");
    expected = { session_id: SESSION_ID, thread_id: current.thread_id, execution_id: "original-execution",
      operation_id: body.operation_id, job_id: "original-job", turn_id: "original-turn", message_id: "supplement",
      item_id: "supplement-item", status: "applied", revision: 12, created_at: "2026-11-26T00:00:00Z" };
    return apiSuccessResponse(expected);
  });
  await mounted.actions.sendMessage("补充本次执行", [], "after_execution", "original-execution");
  expect(received).toEqual([expected]);
  expect(mounted.state().pendingConversations.get(CACHE_KEY) ?? []).toEqual([]);
});
