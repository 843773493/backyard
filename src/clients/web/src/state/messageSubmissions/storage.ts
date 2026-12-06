import type { MessageRunRequest, ExecutionSteerRequest } from "../../types/backend";
import type { ExecutionSteerReceiptDTO } from "../../types/protocol_generated/boxteam/workspace/v2/public";
import { workspaceOwnerFromKey } from "../../api/workspaceIdentity";
import { browserViewKey, readBrowserView, updateBrowserView } from "../browserViewStore";

export interface MessageSubmissionOwner {
  workspaceKey: string;
  sessionId: string;
  threadId: string;
}

interface SubmissionRecord {
  owner: MessageSubmissionOwner;
  createdAt: string;
  state: "unconfirmed" | "rejected" | "steer_pending" | "steer_forwardable";
  error?: string;
  steerExpiry?: "ended" | "replaced";
  teamId?: string;
}
export type FrozenQueuedMessageSubmission = SubmissionRecord & { executionId?: undefined; request: MessageRunRequest };
export type FrozenSteerSubmission = SubmissionRecord & { executionId: string; request: ExecutionSteerRequest };
export type FrozenMessageSubmission = FrozenQueuedMessageSubmission | FrozenSteerSubmission;

export function messageSubmissionKey(owner: MessageSubmissionOwner): string {
  const workspace = workspaceOwnerFromKey(owner.workspaceKey);
  return browserViewKey(workspace.gatewayId, "message-submissions", workspace.workspaceId, owner.sessionId, owner.threadId);
}

export async function loadMessageSubmissions(owner: MessageSubmissionOwner): Promise<FrozenMessageSubmission[]> {
  return await readBrowserView<FrozenMessageSubmission[]>(messageSubmissionKey(owner)) ?? [];
}

/** 正文和内联附件一次冻结；列表只含未交接操作，不能当作消息历史缓存淘汰。 */
export function freezeMessageSubmission(owner: MessageSubmissionOwner, request: MessageRunRequest): Promise<FrozenQueuedMessageSubmission>;
export function freezeMessageSubmission(owner: MessageSubmissionOwner, request: ExecutionSteerRequest, executionId: string, teamId?: string): Promise<FrozenSteerSubmission>;
export async function freezeMessageSubmission(owner: MessageSubmissionOwner, request: MessageRunRequest | ExecutionSteerRequest, executionId?: string, teamId?: string): Promise<FrozenMessageSubmission> {
  const frozen: FrozenMessageSubmission = {
    owner: { ...owner }, request: structuredClone(request), executionId, teamId,
    createdAt: new Date().toISOString(), state: "unconfirmed",
  } as FrozenMessageSubmission;
  for (const attachment of frozen.request.message.attachments ?? []) {
    if (attachment.file_id.startsWith("blob:") || attachment.data_url?.startsWith("blob:")) {
      throw new Error("消息附件尚未保存为可恢复输入，不能发送临时页面 URL");
    }
  }
  await updateBrowserView<FrozenMessageSubmission[]>(messageSubmissionKey(owner), current => {
    if (current?.some(item => item.request.operation_id === request.operation_id)) {
      throw new Error("消息操作身份已冻结，重试必须使用原输入");
    }
    return [...current ?? [], frozen];
  });
  return frozen;
}

export async function rejectMessageSubmission(record: FrozenMessageSubmission, error: string): Promise<void> {
  await updateBrowserView<FrozenMessageSubmission[]>(messageSubmissionKey(record.owner), current => current?.map(item =>
    item.request.operation_id === record.request.operation_id ? { ...item, state: "rejected", error } : item,
  ));
}

/** 只处理该浏览器实际发出的冻结输入，迟到的待应用回执不能还原终态。 */
export async function retainSteerInput(
  owner: MessageSubmissionOwner, operationId: string, executionId: string,
  status: ExecutionSteerReceiptDTO["status"] | "target_expired", error?: string,
  steerExpiry?: SubmissionRecord["steerExpiry"],
): Promise<void> {
  await updateBrowserView<FrozenMessageSubmission[]>(messageSubmissionKey(owner), current => {
    const original = current?.find(item => item.request.operation_id === operationId);
    if (!current || !original || original.executionId !== executionId) return current;
    if (status === "applied") {
      const remaining = current.filter(item => item !== original);
      return remaining.length ? remaining : undefined;
    }
    const state = status === "pending" ? "steer_pending" : "steer_forwardable";
    if (original.state === state || original.state === "steer_forwardable") return current;
    return current.map(item => item === original ? { ...item, state, error, steerExpiry } : item);
  });
}

/** 转发沿现有普通消息 outbox，转换提交后使用同一个操作身份对账。 */
export async function forwardUnappliedSteer(record: FrozenSteerSubmission): Promise<FrozenQueuedMessageSubmission> {
  const operationId = `forward-steer:${record.request.operation_id}`;
  const next: FrozenQueuedMessageSubmission = {
    owner: record.owner, teamId: record.teamId, createdAt: new Date().toISOString(), state: "unconfirmed",
    request: {
      operation_id: operationId, message: record.request.message,
      run: { mode: "single_agent", response_mode: "stream", async: true, queue_dispatch_policy: "after_execution" },
    },
  };
  const updated = await updateBrowserView<FrozenMessageSubmission[]>(messageSubmissionKey(record.owner), current => {
    if (current?.some(item => item.request.operation_id === operationId)) return current;
    const original = current?.find(item => item.request.operation_id === record.request.operation_id);
    if (!current || original?.executionId !== record.executionId || original.state !== "steer_forwardable") {
      throw new Error("补充输入已在其它窗口处理，请刷新状态");
    }
    return current.map(item => item === original ? next : item);
  });
  const frozen = updated?.find(item => item.request.operation_id === operationId);
  if (!frozen || frozen.executionId !== undefined) throw new Error("无法确认发送为新一轮的冻结操作");
  return frozen;
}

export async function releaseMessageSubmission(record: FrozenMessageSubmission): Promise<void> {
  await updateBrowserView<FrozenMessageSubmission[]>(messageSubmissionKey(record.owner), current => {
    const remaining = current?.filter(item => item.request.operation_id !== record.request.operation_id);
    return remaining?.length ? remaining : undefined;
  });
}

/** 失败输入直接交给用户明确的新操作；新冻结和旧记录释放在同一事务完成。 */
export async function resubmitRejectedMessage(record: FrozenMessageSubmission, content: string,
  omitSkills = false): Promise<FrozenMessageSubmission> {
  if (record.state !== "rejected") throw new Error("结果未知的消息不能改写原输入");
  const next = { ...record, state: "unconfirmed", error: undefined,
    createdAt: new Date().toISOString(), request: { ...record.request,
      operation_id: `op_${crypto.randomUUID().replaceAll("-", "")}`,
      message: { ...record.request.message, content } } } as FrozenMessageSubmission;
  if (omitSkills) delete next.request.message.skill_selection;
  await updateBrowserView<FrozenMessageSubmission[]>(messageSubmissionKey(record.owner), current => {
    if (!current?.some(item => item.request.operation_id === record.request.operation_id && item.state === "rejected")) {
      throw new Error("原失败输入已由另一窗口处理，请刷新");
    }
    return current.map(item => item.request.operation_id === record.request.operation_id ? next : item);
  });
  return next;
}
