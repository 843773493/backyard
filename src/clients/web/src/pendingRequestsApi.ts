import { requestJson, unwrapApiData, workspaceHeader } from "./api";
import type {
  APIResponse,
  PendingRequestList,
  ComposerInputAccepted,
} from "./types/backend";
import type { PendingRequestWithdrawalDTO } from "./types/protocol_generated/backyard/workspace/v2/public";

export type PendingWithdrawalTarget = { messageId: string; operationId?: string };

export async function listThreadPendingRequests(
  port: number,
  sessionId: string,
  workspaceId?: string | null,
  signal?: AbortSignal,
  threadId?: string,
  page?: { afterCommit: number; revision: number },
): Promise<PendingRequestList> {
  const path = `/api/v1/sessions/${encodeURIComponent(sessionId)}/${threadId === undefined ? "main-thread/pending-requests" : `pending-requests?thread_id=${encodeURIComponent(threadId)}`}`;
  const snapshot = unwrapApiData(
    await requestJson<APIResponse<PendingRequestList>>(
      port,
      page ? `${path}&after_commit=${page.afterCommit}&expected_revision=${page.revision}` : path,
      { headers: workspaceHeader(workspaceId), signal },
    ),
  );
  if (threadId !== undefined && (snapshot.session_id !== sessionId || snapshot.thread_id !== threadId)) throw new Error("待处理消息快照的 Session / Thread 归属不一致");
  return snapshot;
}

export async function removePendingRequest(
  port: number,
  sessionId: string,
  messageId: string,
  workspaceId?: string | null,
): Promise<PendingRequestList> {
  return unwrapApiData(
    await requestJson<APIResponse<PendingRequestList>>(
      port,
      `/api/v1/sessions/${encodeURIComponent(sessionId)}/pending-requests/${encodeURIComponent(messageId)}`,
      { method: "DELETE", headers: workspaceHeader(workspaceId) },
    ),
  );
}

export async function withdrawPendingRequests(
  port: number,
  sessionId: string,
  threadId: string,
  messageIds: readonly string[],
  workspaceId: string | null,
  forEdit = false,
): Promise<Omit<PendingRequestWithdrawalDTO, "snapshot"> & { snapshot: PendingRequestList }> {
  return unwrapApiData(
    await requestJson<APIResponse<Omit<PendingRequestWithdrawalDTO, "snapshot"> & { snapshot: PendingRequestList }>>(
      port,
      `/api/v1/sessions/${encodeURIComponent(sessionId)}/threads/${encodeURIComponent(threadId)}/pending-requests/withdraw${forEdit ? "?for_edit=true" : ""}`,
      { method: "POST", headers: workspaceHeader(workspaceId), body: JSON.stringify({ message_ids: messageIds }) },
    ),
  );
}

export async function steerPendingInput(port: number, sessionId: string, threadId: string, messageId: string,
  operationId: string, expectedThreadRevision: number, workspaceId: string | null): Promise<ComposerInputAccepted> {
  return unwrapApiData(await requestJson<APIResponse<ComposerInputAccepted>>(port,
    `/api/v1/sessions/${encodeURIComponent(sessionId)}/threads/${encodeURIComponent(threadId)}/pending-requests/${encodeURIComponent(messageId)}/steer`, {
      method: "POST", headers: workspaceHeader(workspaceId),
      body: JSON.stringify({ operation_id: operationId, expected_thread_revision: expectedThreadRevision }),
    }));
}

export async function reorderPendingRequests(port: number, sessionId: string, threadId: string,
  messageIds: string[], expectedThreadRevision: number, workspaceId: string | null, signal?: AbortSignal): Promise<PendingRequestList> {
  return unwrapApiData(await requestJson<APIResponse<PendingRequestList>>(port,
    `/api/v1/sessions/${encodeURIComponent(sessionId)}/threads/${encodeURIComponent(threadId)}/pending-requests/order`, {
      method: "PUT", headers: workspaceHeader(workspaceId), signal,
      body: JSON.stringify({ message_ids: messageIds, expected_thread_revision: expectedThreadRevision }),
    }));
}
