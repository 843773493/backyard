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

  test("变更失败且补偿重取成功时抛出原始错误", async () => {
    await mount();
    route = (path, method) => {
      if (method === "PATCH") {
        return Response.json({ detail: "队列快照已过期" }, { status: 409 });
      }
      if (path === `/api/v1/sessions/${SESSION_ID}/pending-requests`) {
        return apiResponse(snapshot("msg_a", "服务端真值", 3));
      }
      throw new Error(`未预期请求: ${method} ${path}`);
    };

    const error = await actions.updatePendingRequestPolicy("msg_a", "after_execution_interrupt", 1)
      .then(() => null, (thrown: unknown) => thrown);

    expect(error).toBeInstanceOf(HttpRequestError);
    expect((error as HttpRequestError).status).toBe(409);
    expect((error as Error).message).toContain("队列快照已过期");
    expect((error as Error).message).not.toContain("也失败");
    // 补偿成功时必须用后端真值整表替换本地快照。
    expect(calls).toEqual([
      `PATCH /api/v1/sessions/${SESSION_ID}/pending-requests/msg_a/policy`,
      `GET /api/v1/sessions/${SESSION_ID}/pending-requests`,
    ]);
    expect(currentState.pendingConversations.get(CACHE_KEY)?.[0].conversationId)
      .toBe("msg_a");
    expect(currentState.activeJobIdsByThreadScope.get(CACHE_KEY)).toBe("job_msg_a");
  });

  test("变更失败且补偿重取也失败时仍抛原始错误并拼接补偿信息", async () => {
    await mount();
    route = (path, method) => {
      if (method === "PATCH") {
        return Response.json({ detail: "队列快照已过期" }, { status: 409 });
      }
      if (path === `/api/v1/sessions/${SESSION_ID}/pending-requests`) {
        return Response.json(
          { detail: "待处理队列服务不可用" },
          { status: 500 },
        );
      }
      throw new Error(`未预期请求: ${method} ${path}`);
    };

    const error = await actions.updatePendingRequestPolicy("msg_b", "after_execution_interrupt", 1)
      .then(() => null, (thrown: unknown) => thrown);

    // 必须仍是原始 HttpRequestError 对象：上层按 status 判断语义，不能被包装。
    expect(error).toBeInstanceOf(HttpRequestError);
    expect((error as HttpRequestError).status).toBe(409);
    expect((error as Error).name).toBe("HttpRequestError");
    expect((error as Error).message).toContain("队列快照已过期");
    expect((error as Error).message)
      .toContain("重新读取待处理队列也失败: 待处理队列服务不可用");
  });

  test.each([false, true])("修改回执按目标范围交接（错误范围：%s）", async (wrongOwner) => {
    await mount();
    route = (path, method, payload) => {
      if (method === "PATCH") {
        expect(payload).toEqual({ queue_dispatch_policy: "after_execution_interrupt",
          thread_id: "thr_018f0000000070008000000000000001", expected_thread_revision: 1 });
        const result = snapshot("msg_c", "服务端返回内容", 5);
        return apiResponse(wrongOwner ? { ...result, thread_id: "thr_child" } : result);
      }
      if (path === `/api/v1/sessions/${SESSION_ID}/pending-requests`) {
        return apiResponse(snapshot("msg_c", "服务端返回内容", 5));
      }
      throw new Error(`未预期请求: ${method}`);
    };

    const action = actions.updatePendingRequestPolicy("msg_c", "after_execution_interrupt", 1);
    if (wrongOwner) await expect(action).rejects.toThrow("Session / Thread 归属不一致");
    else await action;

    expect(calls).toEqual([
      `PATCH /api/v1/sessions/${SESSION_ID}/pending-requests/msg_c/policy`,
      ...(wrongOwner ? [`GET /api/v1/sessions/${SESSION_ID}/pending-requests`] : []),
    ]);
    const conversations = currentState.pendingConversations.get(CACHE_KEY);
    expect(conversations).toHaveLength(1);
    expect(conversations?.[0].conversationId).toBe("msg_c");
    expect(conversations?.[0].userMessage?.content).toBe("服务端返回内容");
    expect(conversations?.[0].queueSnapshotVersion).toBe(5);
    expect(currentState.activeJobIdsByThreadScope.get(CACHE_KEY)).toBe("job_msg_c");
  });
  test("Thread 全部撤回直接采用同一 owner 回执，完整替换队列镜像", async () => {
    currentThreadId = "thr_018f0000000070008000000000000001";
    await mount();
    route = () => apiResponse({ ...snapshot("msg_removed", "等待撤回", 6), active_job_id: "job_active" });
    await actions.updatePendingRequestPolicy("msg_removed", "after_execution", 6);
    expect(currentState.pendingConversations.get(CACHE_KEY)).toHaveLength(1);
    calls.length = 0;
    queries.length = 0;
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
