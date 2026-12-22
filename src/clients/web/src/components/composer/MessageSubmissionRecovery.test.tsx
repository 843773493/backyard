import "fake-indexeddb/auto";
import React from "react";
import { afterEach, expect, test } from "bun:test";
import { act, create, type ReactTestRenderer } from "react-test-renderer";
import { installSessionApiFetchMock, unwrapSessionApiFetch } from "../../api/session/sessionApiFetchMock";
import { gatewayWorkspaceKey } from "../../api/workspaceIdentity";
import type { ComposerInputAccepted, MessageRunRequest } from "../../types/backend";
import { pendingSnapshotToConversations } from "../../state/conversations/pendingQueue";
import { observedSubmissions } from "../../state/messageSubmissions/projection";
import { TooltipText } from "../overlays/TooltipButton";
import { installComposerTestGlobals } from "./composerTestFixtures";
import MessageSubmissionRecovery from "./MessageSubmissionRecovery";
import { ComposerDiagnosticsContext } from "./ComposerDiagnosticsContext";
import {
  freezeMessageSubmission,
  loadMessageSubmissions,
  releaseMessageSubmission,
  rejectMessageSubmission,
  type MessageSubmissionOwner,
} from "../../state/messageSubmissions/storage";

const PORT = 54_621;
const OWNER_A = {
  workspaceKey: gatewayWorkspaceKey({ gatewayId: "gateway-recovery-a", workspaceId: "00000000-0000-4000-8000-000000000081" }),
  sessionId: "ses_recovery",
  threadId: "thr_recovery",
};
const OWNER_B = {
  workspaceKey: gatewayWorkspaceKey({ gatewayId: "gateway-recovery-b", workspaceId: "00000000-0000-4000-8000-000000000082" }),
  sessionId: "ses_recovery",
  threadId: "thr_recovery",
};
const originalOperationId = "op_original_recovery";
const requests: Array<{ method: string; path: string; body?: MessageRunRequest }> = [];
let restoreComposerGlobals: () => void = () => {};

function input(content: string, operationId: string): MessageRunRequest {
  return {
    operation_id: operationId,
    message: { role: "user", content, attachments: [], metadata: {} },
    run: { mode: "single_agent", agent_id: "default", response_mode: "stream", async: true, queue_dispatch_policy: "after_execution" },
  };
}

function receipt(owner: MessageSubmissionOwner, operationId: string): ComposerInputAccepted {
  return {
    operation_id: operationId,
    session_id: owner.sessionId,
    thread_id: owner.threadId,
    message_id: "msg_recovery",
    disposition: "queued",
    delivery: "after_execution",
    received_commit_id: 1,
    revision: 2,
    job_id: null, turn_id: null, execution_id: null, assembly_id: null,
  };
}

function response(data: unknown, status = 200): Response {
  return Response.json({ code: status === 200 ? 0 : status, request_id: "req_recovery", data }, { status });
}

async function settle(): Promise<void> {
  await new Promise<void>(resolve => setTimeout(resolve, 0));
}

function findButton(renderer: ReactTestRenderer, label: string) {
  return renderer.root.findAllByType("button").find(button => button.props["aria-label"] === label);
}

afterEach(async () => {
  unwrapSessionApiFetch();
  restoreComposerGlobals();
  restoreComposerGlobals = () => undefined;
  for (const owner of [OWNER_A, OWNER_B]) {
    for (const record of await loadMessageSubmissions(owner)) await releaseMessageSubmission(record);
  }
  requests.length = 0;
});

test("恢复控件按 workspace/session/thread 隔离，并以原 operation_id 重试后再查询", async () => {
  restoreComposerGlobals = installComposerTestGlobals({ port: PORT });
  const frozen = await freezeMessageSubmission(OWNER_A, input("A 的冻结输入", originalOperationId));
  await freezeMessageSubmission(OWNER_B, input("B 的其它工作区输入", "op_other_workspace"));
  let queryAttempt = 0;
  let acceptedRefreshes = 0;
  const diagnostics: string[] = [];
  installSessionApiFetchMock(({ method, path, init }) => {
    const body = method === "POST" ? JSON.parse(String(init?.body)) as MessageRunRequest : undefined;
    requests.push({ method, path, ...(body ? { body } : {}) });
    if (method === "POST" && path === `/api/v1/sessions/${OWNER_A.sessionId}/threads/${OWNER_A.threadId}/messages`) {
      expect(body).toEqual(frozen.request);
      return Response.json({ detail: "发送响应未收到" }, { status: 503 });
    }
    if (method === "GET" && path.endsWith(`/message-submissions/${originalOperationId}`)) {
      queryAttempt += 1;
      return queryAttempt === 1
        ? response({ session_id: OWNER_A.sessionId, thread_id: OWNER_A.threadId, operation_id: originalOperationId, status: "unknown", accepted: null })
        : response({ session_id: OWNER_A.sessionId, thread_id: OWNER_A.threadId, operation_id: originalOperationId, status: "accepted", accepted: receipt(OWNER_A, originalOperationId) });
    }
    return undefined;
  });

  let renderer: ReactTestRenderer | undefined;
  try {
    expect(await loadMessageSubmissions(OWNER_A)).toEqual([frozen]);
    await act(async () => {
      renderer = create(<ComposerDiagnosticsContext.Provider value={message => diagnostics.push(message)}>
        <MessageSubmissionRecovery owner={OWNER_A} port={PORT} onAccepted={() => { acceptedRefreshes += 1; }} />
      </ComposerDiagnosticsContext.Provider>);
      await settle();
      await settle();
    });
    if (!renderer) throw new Error("恢复控件未挂载");
    expect(JSON.stringify(renderer.toJSON())).toContain("A 的冻结输入");
    expect(JSON.stringify(renderer.toJSON())).not.toContain("B 的其它工作区输入");
    expect(requests).toEqual([]);

    const retry = findButton(renderer, "重试发送");
    if (!retry) throw new Error("恢复控件缺少原身份重试按钮");
    await act(async () => { retry.props.onClick(); await settle(); await settle(); });

    expect(requests.map(request => request.method)).toEqual(["POST", "GET"]);
    expect(requests[0]?.body?.operation_id).toBe(originalOperationId);
    expect(requests[0]?.body?.message.content).toBe("A 的冻结输入");
    expect(await loadMessageSubmissions(OWNER_A)).toEqual([frozen]);
    expect(renderer.root.findAllByType(TooltipText).find(node => node.props.role === "alert")?.props.tooltip)
      .toContain("消息接收结果待确认，原输入已保存");
    expect(renderer.root.findAllByProps({ role: "listitem" })).toHaveLength(1);
    expect(renderer.root.findAllByType("span").find(node => node.props.role === "alert")?.children).toEqual(["待确认"]);
    expect(JSON.stringify(renderer.toJSON())).not.toContain("发送响应未收到");
    expect(diagnostics.some(message => message.includes("发送响应未收到"))).toBe(true);

    act(() => findButton(renderer!, "更多操作")!.props.onClick({ currentTarget: null }));
    const query = renderer.root.findByProps({ role: "menuitem" });
    if (!query) throw new Error("恢复控件缺少结果查询按钮");
    await act(async () => { query.props.onClick(); await settle(); await settle(); await settle(); });

    expect(requests.map(request => request.method)).toEqual(["POST", "GET", "GET"]);
    expect(requests.slice(1).every(request => request.path.endsWith(`/message-submissions/${originalOperationId}`))).toBe(true);
    expect(queryAttempt).toBe(2);
    expect(await loadMessageSubmissions(OWNER_A)).toEqual([]);
    expect(acceptedRefreshes).toBe(1);
  } finally {
    if (renderer) act(() => renderer?.unmount());
  }
});


test("状态摘要使用原提交存储，关闭详情后保留失败输入，切 Thread 后隔离", async () => {
  restoreComposerGlobals = installComposerTestGlobals({ port: PORT });
  const record = await freezeMessageSubmission(OWNER_A, input("原始输入", "op_status_recovery"));
  await rejectMessageSubmission(record, "后端拒绝");
  let summary: Parameters<NonNullable<React.ComponentProps<typeof MessageSubmissionRecovery>["render"]>>[0] | undefined;
  const draw = (open: boolean, owner = OWNER_A) => <MessageSubmissionRecovery owner={owner} port={PORT} onAccepted={() => {}}
    render={state => { summary = state; return open ? state.rows : <span>已折叠</span>; }} />;
  let renderer!: ReactTestRenderer;
  await act(async () => { renderer = create(draw(true)); await settle(); await settle(); });
  expect(summary?.rows).toHaveLength(1);
  expect(summary?.attention).toBe(true);
  expect(summary?.rejection).toMatchObject({ id: "op_status_recovery", kind: "submission", message: "后端拒绝" });
  act(() => renderer.root.findByType("textarea").props.onChange({ target: { value: "重新编辑但不发送" } }));
  act(() => renderer.update(draw(false)));
  act(() => renderer.update(draw(true)));
  expect(renderer.root.findByType("textarea").props.value).toBe("重新编辑但不发送");
  await act(async () => { summary?.rejection?.onDismiss?.(); await settle(); await settle(); });
  expect(summary?.rejection).toBeUndefined();
  expect((await loadMessageSubmissions(OWNER_A))[0]).toMatchObject({ failureAcknowledged: true });
  await act(async () => { renderer.update(draw(true, OWNER_B)); await settle(); await settle(); });
  expect(summary?.rows).toHaveLength(0);
  expect(summary?.rejection).toBeUndefined();
  expect(renderer.root.findAllByType("textarea")).toHaveLength(0);
  act(() => renderer.unmount());
  await act(async () => { renderer = create(draw(true)); await settle(); await settle(); });
  expect(summary?.rejection).toBeUndefined();
  expect(summary?.rows).toHaveLength(1);
  act(() => renderer.unmount());
});

test("队列快照先于 HTTP 回执到达时只交接同一操作，同文输入仍保留", async () => {
  restoreComposerGlobals = installComposerTestGlobals({ port: PORT });
  const first = await freezeMessageSubmission(OWNER_A, input("1+1=", "op_received"));
  const second = await freezeMessageSubmission(OWNER_A, input("1+1=", "op_unknown"));
  const { sessionId: session_id, threadId: thread_id } = OWNER_A;
  const now = "2026-12-06T00:00:00Z";
  const conversations = pendingSnapshotToConversations({
    session_id, thread_id, active_job_id: null, snapshot_version: 1, thread_revision: 1,
    requests: [{ session_id, thread_id, operation_id: first.request.operation_id, message_id: "msg_recovery",
      job_id: null, turn_id: null,
      queue_dispatch_policy: "after_execution", content: "1+1=", attachments: [], agent_id: "default",
      position: 0, reorderable: true, snapshot_version: 1, enqueue_sequence: 1, execution_binding: {},
      created_at: now, updated_at: now, message_created_at: now, message_metadata: { updated_at: now } }],
  });
  const draw = (items: typeof conversations) => <MessageSubmissionRecovery owner={OWNER_A} received={observedSubmissions(items, session_id, thread_id)}
    port={PORT} onAccepted={() => {}} render={({ rows }) => <div role="list">{rows}</div>} />;
  let renderer!: ReactTestRenderer;
  await act(async () => { renderer = create(draw([])); await settle(); await settle(); });
  const operations = () => renderer.root.findAllByProps({ role: "listitem" }).map(row => row.props["data-operation-id"]);
  expect(operations()).toEqual([first.request.operation_id, second.request.operation_id]);
  expect(renderer.root.findAllByType("span").filter(node => node.props.className === "chat-pending-state-label")
    .map(node => node.children.join(""))).toEqual(["待确认", "待确认"]);
  await act(async () => { renderer.update(draw(conversations)); await settle(); await settle(); });
  expect(operations()).toEqual([second.request.operation_id]);
  expect(await loadMessageSubmissions(OWNER_A)).toEqual([second]);
  act(() => renderer.unmount());
});
