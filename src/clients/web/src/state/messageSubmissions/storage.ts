import type { ComposerInputAccepted, MessageRunRequest } from "../../types/backend";
import { workspaceOwnerFromKey } from "../../api/workspaceIdentity";
import { browserViewKey, readBrowserView, updateBrowserView, updateBrowserViews } from "../browserViewStore";
import { acceptComposerInput, changeComposerSubmissionState, composerDraftKey, composerInputsKey, freezeComposerInput, replaceRejectedComposerSubmission,
  type ComposerInputList, type ComposerSubmissionSource } from "../composerDrafts/storage";

export interface MessageSubmissionOwner {
  workspaceKey: string;
  sessionId: string;
  threadId: string;
}

export interface FrozenMessageSubmission {
  owner: MessageSubmissionOwner;
  createdAt: string;
  composerScope?: string;
  state: "unconfirmed" | "rejected";
  error?: string;
  failureAcknowledged?: true;
  request: MessageRunRequest;
}

export function messageSubmissionKey(owner: MessageSubmissionOwner): string {
  const workspace = workspaceOwnerFromKey(owner.workspaceKey);
  return browserViewKey(workspace.gatewayId, "message-submissions", workspace.workspaceId, owner.sessionId, owner.threadId);
}

export async function loadMessageSubmissions(owner: MessageSubmissionOwner): Promise<FrozenMessageSubmission[]> {
  const records = await readBrowserView<FrozenMessageSubmission[]>(messageSubmissionKey(owner));
  // 只有完整 Composer 请求能通过排队入口恢复。
  return records?.filter(record => record.request.run !== undefined) ?? [];
}

function requireFrozenComposerDelivery(request: MessageRunRequest): void {
  // 当前 Composer 每次冻结都会写明投递方式，读回的未知格式只能查询原回执。
  const delivery = request.run?.delivery;
  if (delivery !== "after_execution" && delivery !== "start_or_steer_turn") {
    throw new Error("原提交的投递格式不可用，已保留原输入");
  }
}

export function requestForFrozenSubmission(request: MessageRunRequest): MessageRunRequest {
  const run = request.run as MessageRunRequest["run"] & { queue_dispatch_policy?: unknown };
  if (run.delivery === undefined && run.queue_dispatch_policy === "after_execution") {
    // TODO: Insiders 1.0.11／1.0.12 退出支持范围后移除旧普通发送的重试转换。
    // 后端仍以原字段计算等价普通发送的幂等摘要。
    const { queue_dispatch_policy: _legacy, ...options } = run;
    return { ...request, run: { ...options, delivery: "after_execution" } };
  }
  requireFrozenComposerDelivery(request);
  return request;
}

/** 正文和内联附件一次冻结；列表只含未交接操作，不能当作消息历史缓存淘汰。 */
export async function freezeMessageSubmission(owner: MessageSubmissionOwner, request: MessageRunRequest,
  composerScope?: string, source?: ComposerSubmissionSource): Promise<FrozenMessageSubmission> {
  requireFrozenComposerDelivery(request);
  if (source && !composerScope) throw new Error("提交消息缺少原草稿作用域");
  const frozen: FrozenMessageSubmission = {
    owner: { ...owner }, request: structuredClone(request), composerScope,
    createdAt: new Date().toISOString(), state: "unconfirmed",
  };
  for (const attachment of frozen.request.message.attachments ?? []) {
    if (attachment.file_id.startsWith("blob:") || attachment.data_url?.startsWith("blob:")) {
      throw new Error("消息附件尚未保存为可恢复输入，不能发送临时页面 URL");
    }
  }
  const add = (current?: FrozenMessageSubmission[]) => {
    if (current?.some(item => item.request.operation_id === request.operation_id)) {
      throw new Error("消息操作身份已冻结，重试必须使用原输入");
    }
    return [...current ?? [], frozen];
  };
  const key = messageSubmissionKey(owner);
  if (composerScope) await updateBrowserViews([key, composerInputsKey(composerScope), composerDraftKey(composerScope)],
    ([submissions, list, draft]) => [
      add(submissions as FrozenMessageSubmission[] | undefined),
      ...freezeComposerInput(list as ComposerInputList | undefined, draft, request, source),
    ]);
  else await updateBrowserView(key, add);
  return frozen;
}

async function updateSubmissionViews(record: FrozenMessageSubmission,
  update: (current?: FrozenMessageSubmission[]) => FrozenMessageSubmission[] | undefined,
  updateComposer: (list: ComposerInputList | undefined) => ComposerInputList | undefined): Promise<void> {
  const key = messageSubmissionKey(record.owner);
  if (record.composerScope) {
    await updateBrowserViews([key, composerInputsKey(record.composerScope)], ([submissions, composer]) => [
      update(submissions as FrozenMessageSubmission[] | undefined),
      updateComposer(composer as ComposerInputList | undefined),
    ]);
  } else await updateBrowserView(key, update);
}

export async function rejectMessageSubmission(record: FrozenMessageSubmission, error: string): Promise<void> {
  await updateSubmissionViews(record, current => current?.map(item =>
    item.request.operation_id === record.request.operation_id ? { ...item, state: "rejected", error } : item,
  ), list => changeComposerSubmissionState(list, record.request.operation_id, "editing"));
}

export async function acknowledgeMessageSubmissionFailure(record: FrozenMessageSubmission): Promise<void> {
  await updateBrowserView<FrozenMessageSubmission[]>(messageSubmissionKey(record.owner), current => current?.map(item =>
    item.request.operation_id === record.request.operation_id && item.state === "rejected"
      ? { ...item, failureAcknowledged: true } : item,
  ));
}

export async function releaseMessageSubmission(record: FrozenMessageSubmission): Promise<void> {
  await updateSubmissionViews(record, current => {
    const remaining = current?.filter(item => item.request.operation_id !== record.request.operation_id);
    return remaining?.length ? remaining : undefined;
  }, list => changeComposerSubmissionState(list, record.request.operation_id, "editing"));
}

export async function acceptMessageSubmission(record: FrozenMessageSubmission,
  receipt: Pick<ComposerInputAccepted, "message_id" | "disposition">,
  source: "receipt" | "observed" = "receipt"): Promise<void> {
  const pending = receipt.disposition === "queued" || receipt.disposition === "pending_steering";
  if (record.composerScope) await acceptComposerInput(record.composerScope, record.request.operation_id,
    receipt.message_id, pending);
  // HTTP 受理可能先于队列镜像；保留本机行直到同一操作的权威行可替换它。
  if (record.composerScope && pending && source === "receipt") return;
  await releaseMessageSubmission(record);
}

/** 失败输入直接交给用户明确的新操作；新冻结和旧记录释放在同一事务完成。 */
export async function resubmitRejectedMessage(record: FrozenMessageSubmission, content: string,
  omitSkills = false, selectionRevision?: number): Promise<FrozenMessageSubmission> {
  if (record.state !== "rejected") throw new Error("结果未知的消息不能改写原输入");
  const request = requestForFrozenSubmission(record.request);
  const next: FrozenMessageSubmission = { ...record, state: "unconfirmed", error: undefined,
    failureAcknowledged: undefined,
    createdAt: new Date().toISOString(), request: { ...request,
      operation_id: `op_${crypto.randomUUID().replaceAll("-", "")}`,
      selection_revision: selectionRevision ?? record.request.selection_revision,
      message: { ...record.request.message, content } } };
  if (omitSkills) delete next.request.message.skill_selection;
  await updateSubmissionViews(record, current => {
    if (!current?.some(item => item.request.operation_id === record.request.operation_id && item.state === "rejected")) {
      throw new Error("原失败输入已由另一窗口处理，请刷新");
    }
    return current.map(item => item.request.operation_id === record.request.operation_id ? next : item);
  }, list => replaceRejectedComposerSubmission(list, record.request.operation_id, next.request, next.createdAt));
  return next;
}
