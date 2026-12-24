import { useCallback, useEffect, useRef, useState } from "react";
import { getThreadToolApprovals, submitToolApprovals } from "../../api/jobs";
import type { ToolApproval, ToolApprovalCommand, ToolApprovalSubmitRequest } from "../../types/backend";
import type { ConversationView } from "../../types/frontend";
import { isLiveConversationView } from "../../state/trace/traceAggregation";
import { errorMessage } from "../../utils/errorMessage";

export function toolApprovalWaits(conversations: readonly ConversationView[], sessionId: string, threadId: string) {
  return conversations.flatMap(conversation =>
    conversation.sessionId === sessionId && conversation.threadId === threadId
      && isLiveConversationView(conversation) && conversation.status === "running"
      ? (conversation.messageStream?.activities ?? [])
        .filter(activity => activity.kind === "approval.wait" && (activity.status === "running" || activity.status === "waiting"))
        .map(activity => [conversation.jobId, activity.activity_id])
      : []);
}

export function useToolApprovals(port: number, workspaceId: string | null | undefined, sessionId: string, threadId: string, enabled = true) {
  const [approvals, setApprovals] = useState<ToolApproval[]>([]);
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [receipt, setReceipt] = useState<ToolApprovalCommand | null>(null);
  const lifetime = useRef<AbortController | null>(null);
  const submitting = useRef<AbortSignal>();
  const readVersion = useRef(0);
  const refresh = useCallback(async () => {
    const signal = lifetime.current?.signal;
    if (!signal || signal.aborted) return;
    const version = ++readVersion.current;
    const latest = await getThreadToolApprovals(port, workspaceId, sessionId, threadId, signal);
    if (!signal.aborted && version === readVersion.current) setApprovals(latest);
  }, [port, workspaceId, sessionId, threadId]);

  useEffect(() => {
    const controller = new AbortController();
    lifetime.current = controller;
    setApprovals([]);
    setBusy(false);
    setError(null);
    setReceipt(null);
    return () => controller.abort();
  }, [refresh]);

  useEffect(() => {
    const signal = lifetime.current?.signal;
    if (!enabled || !signal || signal.aborted) return;
    void refresh().catch((failure) => {
      if (!signal.aborted) setError(errorMessage(failure));
    });
  }, [enabled, refresh]);

  const submit = useCallback(async (jobId: string, payload: ToolApprovalSubmitRequest) => {
    const signal = lifetime.current?.signal;
    if (!enabled || !signal || signal.aborted || submitting.current === signal) return;
    submitting.current = signal;
    readVersion.current += 1;
    setBusy(true);
    setError(null);
    let reconcile = true;
    try {
      // 审批完成事件可能先关闭表单；卸载不取消已向原 Job 发出的决定。
      const accepted = await submitToolApprovals(port, workspaceId, jobId, payload);
      if (!signal.aborted) setReceipt(accepted);
      reconcile = accepted.status === "rejected";
    } catch (failure) {
      if (!signal.aborted) setError(errorMessage(failure));
    } finally {
      try {
        if (reconcile && !signal.aborted) await refresh();
      } catch (failure) {
        if (!signal.aborted) setError((previous) => [previous, errorMessage(failure)].filter(Boolean).join("；"));
      }
      if (submitting.current === signal) submitting.current = undefined;
      if (!signal.aborted) setBusy(false);
    }
  }, [enabled, port, workspaceId, refresh]);

  const retry = useCallback(async () => {
    if (!enabled) return;
    try { await refresh(); setError(null); }
    catch (failure) { if (!lifetime.current?.signal.aborted) setError(errorMessage(failure)); }
  }, [enabled, refresh]);
  return { approvals, error, busy, receipt, submit, retry };
}
