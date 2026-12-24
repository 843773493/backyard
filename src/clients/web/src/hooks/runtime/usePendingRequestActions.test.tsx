import { afterEach, describe, expect, test } from "bun:test";
import React from "react";
import { act, create, type ReactTestRenderer } from "react-test-renderer";
import { HttpRequestError } from "../../api/http";
import { sessionScopeKey } from "../../state/session/sessionScope";
import { gatewayWorkspaceKey } from "../../api/workspaceIdentity";
import type { PendingRequestList, Session } from "../../types/backend";
import type { AppState } from "../../types/frontend";
import { usePendingRequestActions } from "./usePendingRequestActions";

const PORT = 49_508;
const WORKSPACE_ID = gatewayWorkspaceKey({ gatewayId: "gateway_00000000000040008000000000000001", workspaceId: "00000000-0000-4000-8000-000000000001" });
const SESSION_ID = "ses_pending_error";
const CACHE_KEY = sessionScopeKey(WORKSPACE_ID, SESSION_ID);

const originalFetch = globalThis.fetch;

type Route = (
  path: string,
  method: string,
  payload?: unknown,
) => Response;

let route: Route = () => {
  throw new Error("测试未设置路由");
};
const calls: string[] = [];
const queries: string[] = [];
let currentThreadId: string | undefined;

function apiResponse(data: unknown, status = 200): Response {
  return Response.json({
    code: 0,
    message: status === 200 ? "ok" : "error",
    request_id: "request-pending-error-test",
    data,
  }, { status });
}

function installFetch(): void {
  globalThis.fetch = Object.assign(
    async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = new URL(
        typeof input === "string" || input instanceof URL
          ? String(input)
          : input.url,
      );
      const path = url.pathname;
      const method = String(init?.method ?? "GET");
      if (path === "/api/gateway/auth/local-credential") {
        return apiResponse({ token: "local-pending-error-token" });
      }
      calls.push(`${method} ${path}`);
      queries.push(url.search);
      return route(path, method, typeof init?.body === "string" ? JSON.parse(init.body) : undefined);
    },
    { preconnect: originalFetch.preconnect },
  );
}

function session(): Session {
  return {
    session_id: SESSION_ID,
    thread_id: "thr_018f0000000070008000000000000001",
    workspace_id: "ws_local",
    resource_identity: `fixture-${SESSION_ID}`,
    uri: `backyard://workspace/ws_local/resources/session/${SESSION_ID}`,
    scope: "workspace",
    title: "待处理队列错误语义",
    title_source: "user",
    parent_session_id: null,
    archived_at: undefined,
    created_at: "2026-09-22T00:00:00Z",
    updated_at: "2026-09-22T00:00:00Z",
  };
}

function state(): AppState {
  return {
    eventQueuesByThreadScope: new Map(),
    pendingConversations: new Map(),
    pendingQueueVersions: new Map(),
    activeJobIdsByThreadScope: new Map(),
    sessionAttachmentSummaries: new Map(),
    sessionsByWorkspace: new Map(),
    sessionGatewayWorkspaceById: new Map(),
    currentSession: session(),
    currentSessionWorkspaceId: WORKSPACE_ID,
    status: "",
  } as unknown as AppState;
}

function snapshot(
  messageId: string,
  content: string,
  version: number,
): PendingRequestList {
  return {
    session_id: SESSION_ID,
    active_job_id: `job_${messageId}`,
    thread_id: "thr_018f0000000070008000000000000001",
    snapshot_version: version,
    thread_revision: version,
    requests: [{
      job_id: `job_${messageId}`,
      message_id: messageId,
      session_id: SESSION_ID,
      thread_id: "thr_018f0000000070008000000000000001",
      turn_id: `turn_${messageId}`,
      execution_binding: { job_id: `job_${messageId}`, turn_id: `turn_${messageId}`, admission_idempotency_key: `admission_${messageId}` },
      content,
      queue_dispatch_policy: "after_execution",
      reorderable: true, enqueue_sequence: 1,
      position: 0,
      status: "queued",
      agent_id: "default",
      gateway_id: "gateway_test",
      message_created_at: "2026-09-22T00:00:00Z",
      message_metadata: { updated_at: "2026-09-22T00:00:00Z" },
      created_at: "2026-09-22T00:00:00Z",
      updated_at: "2026-09-22T00:00:00Z",
      snapshot_version: version,
    }],
  };
}

let currentState = state();
let actions: ReturnType<typeof usePendingRequestActions>;
let renderer: ReactTestRenderer | undefined;

function Harness(): null {
  actions = usePendingRequestActions({
    apiPort: PORT,
    currentSession: session(),
    currentThreadId,
    currentSessionGatewayWorkspaceId: WORKSPACE_ID,
    currentThreadScopeKey: CACHE_KEY,
    setState: (update) => {
      currentState = typeof update === "function"
        ? update(currentState)
        : update;
    },
  });
  return null;
}

async function mount(): Promise<void> {
  currentState = state();
  calls.length = 0;
  queries.length = 0;
  installFetch();
  await act(async () => {
    renderer = create(<Harness />);
  });
}

afterEach(() => {
  act(() => renderer?.unmount());
  renderer = undefined;
  currentThreadId = undefined;
  globalThis.fetch = originalFetch;
});

describe("待处理请求动作的失败补偿", () => {
  test.each(["opened", "withdrawn"])("撤回回执丢失按原提交终态结算 (%s)", async disposition => {
    await mount();
    const threadId = session().thread_id;
    const pendingPath = `/api/v1/sessions/${SESSION_ID}/pending-requests`;
    const originalPath = `/api/v1/sessions/${SESSION_ID}/threads/${threadId}/message-submissions/op-a`;
    route = (path, method) => {
      if (method === "DELETE") return Response.json({ detail: "响应丢失" }, { status: 502 });
      if (path === pendingPath) return apiResponse(snapshot("msg_new", "并发新增", 8));
      if (path === originalPath) return apiResponse({ session_id: SESSION_ID, thread_id: threadId, operation_id: "op-a",
        status: "accepted", accepted: { session_id: SESSION_ID, thread_id: threadId, operation_id: "op-a",
          message_id: "msg_a", disposition, delivery: "after_execution", revision: 7 } });
      throw new Error(`未预期请求: ${method} ${path}`);
    };
    const result = actions.removePendingRequest("msg_a", "op-a");
    if (disposition === "withdrawn") await expect(result).resolves.toBeUndefined();
    else await expect(result).rejects.toBeInstanceOf(HttpRequestError);
    expect(calls).toEqual([`DELETE ${pendingPath}/msg_a`, `GET ${pendingPath}`, `GET ${originalPath}`]);
    expect(currentState.pendingConversations.get(CACHE_KEY)?.map(item => item.conversationId)).toEqual(["msg_new"]);
  });

  test("重排冲突时静默重读完整权威快照", async () => {
    currentThreadId = "thr_018f0000000070008000000000000001";
    await mount();
    route = (path, method) => {
      if (method === "PUT") {
        return Response.json({ detail: "消息已被领取" }, { status: 409 });
      }
      if (path === `/api/v1/sessions/${SESSION_ID}/pending-requests`) {
        return apiResponse(snapshot("msg_remaining", "后端剩余消息", 8));
      }
      throw new Error(`未预期请求: ${method} ${path}`);
    };
    await actions.reorderPendingRequests(["msg_remaining", "msg_claimed"], 6);
    expect(calls).toEqual([
      `PUT /api/v1/sessions/${SESSION_ID}/threads/${currentThreadId}/pending-requests/order`,
      `GET /api/v1/sessions/${SESSION_ID}/pending-requests`,
    ]);
    expect(queries.at(-1)).toBe(`?thread_id=${currentThreadId}`);
    const pending = currentState.pendingConversations.get(CACHE_KEY);
    expect(pending).toHaveLength(1);
    expect(pending?.[0].conversationId).toBe("msg_remaining");
    expect(pending?.[0].queueThreadRevision).toBe(8);
    expect(currentState.status).toBe("");
  });

  test("引导回执丢失时以同一动作身份重试，采用权威队列", async () => {
    await mount();
    const threadId = session().thread_id;
    const path = `/api/v1/sessions/${SESSION_ID}/threads/${threadId}/pending-requests/msg_c/steer`;
    const transmitted: string[] = [];
    route = (target, method, payload) => {
      if (target === path && method === "POST") {
        const { operation_id, expected_thread_revision } = payload as { operation_id: string; expected_thread_revision: number };
        expect(expected_thread_revision).toBe(1);
        expect(operation_id).toBeString();
        transmitted.push(operation_id);
        if (transmitted.length === 1) return Response.json({ detail: "回执丢失" }, { status: 502 });
        return apiResponse({ session_id: SESSION_ID, thread_id: threadId, message_id: "msg_c" });
      }
      if (target === `/api/v1/sessions/${SESSION_ID}/pending-requests`) {
        const next = snapshot("msg_c", "原消息", 5);
        return apiResponse({ ...next, requests: [{ ...next.requests![0], pending_steering: true }] });
      }
      throw new Error(`未预期请求: ${method} ${target}`);
    };
    await actions.steerPendingInput("msg_c", 1);
    expect(transmitted).toEqual([transmitted[0], transmitted[0]]);
    expect(currentState.pendingConversations.get(CACHE_KEY)?.[0]).toMatchObject({
      conversationId: "msg_c", pendingSteering: true, queueSnapshotVersion: 5,
    });
  });

  test("引导冲突不重试，也不提交另一个引导", async () => {
    await mount();
    route = (_path, method) => {
      expect(method).toBe("POST");
      return Response.json({ detail: "队列版本已变化" }, { status: 409 });
    };
    await expect(actions.steerPendingInput("msg_c", 1)).rejects.toThrow("队列版本已变化");
    expect(calls).toHaveLength(1);
  });

  test("Thread 全部撤回直接采用同一 owner 回执，完整替换队列镜像", async () => {
    currentThreadId = "thr_018f0000000070008000000000000001";
    await mount();
    route = () => apiResponse({
      snapshot: { ...snapshot("msg_removed", "已撤回", 7), active_job_id: "job_active", requests: [] },
      outcomes: { msg_removed: "withdrawn" },
    });
    expect(await actions.withdrawPendingRequests([{ messageId: "msg_removed" }])).toEqual({ msg_removed: "withdrawn" });
    expect(calls).toEqual([
      `POST /api/v1/sessions/${SESSION_ID}/threads/${currentThreadId}/pending-requests/withdraw`,
    ]);
    expect(queries).toEqual([""]);
    expect(currentState.pendingConversations.has(CACHE_KEY)).toBe(false);
    expect(currentState.activeJobIdsByThreadScope.get(CACHE_KEY)).toBe("job_active");
  });

  test.each([
    [408, "opened", true],
    [502, "opened", true],
    [502, "queued", false],
    [409, "opened", false],
  ] as const)("批量撤回按原目标对账 (%s, %s)", async (status, disposition, settled) => {
    await mount();
    const threadId = session().thread_id;
    const pending = `/api/v1/sessions/${SESSION_ID}/threads/${threadId}/pending-requests`;
    const submission = `/api/v1/sessions/${SESSION_ID}/threads/${threadId}/message-submissions`;
    route = (path, method, body) => {
      if (path === `${pending}/withdraw` && method === "POST") {
        expect(body).toEqual({ message_ids: ["msg_a", "msg_b"] });
        return Response.json({ detail: "撤回响应中断" }, { status });
      }
      if (path === `/api/v1/sessions/${SESSION_ID}/pending-requests`) {
        return apiResponse(snapshot("msg_new", "未选中的新增消息", 8));
      }
      if (path === `${submission}/op-a` || path === `${submission}/op-b`) {
        const original = path.endsWith("op-a");
        const operationId = original ? "op-a" : "op-b";
        return apiResponse({ session_id: SESSION_ID, thread_id: threadId, operation_id: operationId,
          status: "accepted", accepted: { session_id: SESSION_ID, thread_id: threadId, operation_id: operationId,
            message_id: original ? "msg_a" : "msg_b", disposition: original ? "withdrawn" : disposition,
            delivery: "after_execution", revision: 7 } });
      }
      throw new Error(`未预期请求: ${method} ${path}`);
    };
    const result = actions.withdrawPendingRequests([
      { messageId: "msg_a", operationId: "op-a" }, { messageId: "msg_b", operationId: "op-b" },
    ]);
    if (settled) await expect(result).resolves.toEqual({ msg_a: "withdrawn", msg_b: "claimed" });
    else await expect(result).rejects.toBeInstanceOf(HttpRequestError);
    expect(calls.filter(call => call.startsWith(`GET ${submission}/`))).toEqual(status === 409
      ? [] : [`GET ${submission}/op-a`, `GET ${submission}/op-b`]);
    expect(currentState.pendingConversations.get(CACHE_KEY)?.map(item => item.conversationId)).toEqual(["msg_new"]);
  });

});
