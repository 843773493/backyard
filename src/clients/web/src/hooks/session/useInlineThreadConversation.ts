import { gatewayWorkspaceKey, workspaceOwnerFromKey } from "../../api/workspaceIdentity";
import { t } from "../../../../shared/core/i18n/index.js";
import { useCallback, useEffect, useMemo, useRef, useState, useSyncExternalStore } from "react";
import { MessageSubmissionRejectedError, MessageSubmissionUnknownError, reconcileMessageSubmissions, sendUserMessage } from "../../api/session/sessionMessages";
import type { ChildThreadSummary, ComposerInputAccepted } from "../../types/backend";
import { useInlineTurnHistory, type InlineTurnHistoryWindow } from "../sessionTurnHistory/useInlineTurnHistory";
import { useThreadActionAvailability } from "./useThreadActionAvailability";
import { errorMessage } from "../../utils/errorMessage";

interface ChildThreadConversationSnapshot extends InlineTurnHistoryWindow {
  draft: string;
  sending: boolean;
  accepted: ComposerInputAccepted | null;
}

const EMPTY: ChildThreadConversationSnapshot = {
  history: null, report: null, view: "history", draft: "", loading: false,
  sending: false, error: null, accepted: null, paged: false,
};

// 导航列表与 Thread 内来源报告共享已读展示态；最后一个视图释放时清空，不增加持久化。
let readReports: Readonly<Record<string, string>> = {};
const reportReadListeners = new Set<() => void>();
const reportReadSnapshot = () => readReports;
function subscribeReportReads(listener: () => void) {
  reportReadListeners.add(listener);
  return () => {
    reportReadListeners.delete(listener);
    if (reportReadListeners.size === 0) readReports = {};
  };
}

export interface ChildThreadSelectionIntent {
  workspaceId: string;
  sessionId: string;
  threadId: string;
  view: "history" | "report";
  reportTurnId?: string;
  reportExecutionId?: string;
}

/** 子线程对话消费精确 owner 的共享正文；缓存与草稿属于展示态。 */
export function useInlineThreadConversation({
  apiPort, workspaceId, sessionId, threads, enabled,
}: {
  apiPort: number; workspaceId: string | null; sessionId: string | null;
  threads: ChildThreadSummary[]; enabled: boolean;
}) {
  const workspaceKey = workspaceId ? gatewayWorkspaceKey(workspaceOwnerFromKey(workspaceId)) : null;
  const scope = JSON.stringify([workspaceKey, sessionId]);
  const media = useMemo(() => ({ apiPort, workspaceId }), [apiPort, workspaceId]);
  const [selection, setSelection] = useState<(Omit<ChildThreadSelectionIntent, "workspaceId" | "sessionId"> & { scope: string }) | null>(null);
  const [snapshots, setSnapshots] = useState<Record<string, ChildThreadConversationSnapshot>>({});
  const seen = useSyncExternalStore(subscribeReportReads, reportReadSnapshot, reportReadSnapshot);
  const sendingRef = useRef(new Set<string>());
  const selectionIntent: ChildThreadSelectionIntent | null = selection?.scope === scope && workspaceId && sessionId
    ? { workspaceId, sessionId, threadId: selection.threadId, view: selection.view,
      ...(selection.reportTurnId ? { reportTurnId: selection.reportTurnId } : {}),
      ...(selection.reportExecutionId ? { reportExecutionId: selection.reportExecutionId } : {}) } : null;
  const selectedThread = selectionIntent
    ? threads.find((thread) => thread.thread_id === selectionIntent.threadId) ?? null : null;
  const threadId = selectedThread?.thread_id ?? null;
  const reportTurnId = selectionIntent?.view === "report" ? selectionIntent.reportTurnId : undefined;
  const reportKey = reportTurnId ? JSON.stringify([reportTurnId, selectionIntent?.reportExecutionId]) : undefined;
  const key = threadId ? JSON.stringify([scope, threadId]) : null;
  const selectionToken = JSON.stringify([apiPort, workspaceId, key, selectionIntent?.view, reportKey]);
  const selectionTokenRef = useRef(selectionToken);
  selectionTokenRef.current = selectionToken;
  const activeKeyRef = useRef(key);
  activeKeyRef.current = key;
  const stored = key ? snapshots[key] ?? EMPTY : EMPTY;
  const view = selectionIntent?.view ?? "history";
  const snapshot = stored.view === view && (view !== "report" || stored.reportKey === reportKey)
    ? stored
    : { ...stored, view, loading: enabled, error: null, ...(view === "report" ? { report: null } : {}) };
  const selectedThreadRef = useRef(selectedThread);
  selectedThreadRef.current = selectedThread;
  const latestRef = useRef(snapshot);
  latestRef.current = snapshot;

  useEffect(() => {
    setSnapshots(prior => {
      const evicted = Object.entries(prior).filter(([id, value]) => id !== key && (value.history || value.report));
      if (!evicted.length) return prior;
      const next = { ...prior };
      for (const [id, value] of evicted) next[id] = { ...value, history: null, report: null, bodyWindow: undefined, paged: false };
      return next;
    });
  }, [key]);

  const update = useCallback((targetKey: string, transform: (prior: ChildThreadConversationSnapshot) => ChildThreadConversationSnapshot) => {
    setSnapshots(prior => {
      const current = prior[targetKey] ?? EMPTY;
      const next = transform(current);
      return next === current ? prior : { ...prior, [targetKey]: next };
    });
  }, []);

  const onSelectionError = useCallback((error: string) => {
    if (key && activeKeyRef.current === key) update(key, prior => ({ ...prior, error }));
  }, [key, update]);
  const { submit: submitBlocked, requireAction } = useThreadActionAvailability({
    active: enabled, apiPort, workspaceKey: workspaceId, sessionId, threadId,
    selection: null, cachedHistory: false, onError: onSelectionError,
  });

  const onReportRead = useCallback(() => {
    const selected = selectedThreadRef.current;
    if (!threadId || reportTurnId !== selected?.report_turn_id || !selected?.report_status
      || (selectionIntent?.reportExecutionId && selectionIntent.reportExecutionId !== selected.report_execution_id)) return;
    const readKey = JSON.stringify([apiPort, scope, threadId]);
    const revision = JSON.stringify([selected.report_turn_id, selected.report_execution_id, selected.report_status]);
    if (readReports[readKey] !== revision) {
      readReports = { ...readReports, [readKey]: revision };
      for (const listener of reportReadListeners) listener();
    }
  }, [apiPort, scope, threadId, reportTurnId, selectionIntent?.reportExecutionId]);
  const updateHistory = useCallback((key: string, transform: (prior: InlineTurnHistoryWindow) => InlineTurnHistoryWindow) => {
    update(key, prior => {
      const next = transform(prior);
      return next === prior ? prior : { ...prior, ...next };
    });
  }, [update]);
  const { read, cancelRead, loadProcessDetails, retainExecutionBodies, reportHistoryError, retainProcess, streams, streamFailure } = useInlineTurnHistory({
    apiPort, enabled, workspaceId, sessionId, threadId, key, view, reportTurnId, reportKey, selectionToken,
    selectionTokenRef, activeKeyRef, latestRef, update: updateHistory, onReportRead,
  });

  useEffect(() => {
    if (!enabled || !workspaceId || !sessionId || !threadId || !key) return;
    const controller = new AbortController();
    void reconcileMessageSubmissions(apiPort, { workspaceKey: workspaceId, sessionId, threadId }, controller.signal)
      .then(results => {
        if (!controller.signal.aborted && latestRef.current.view === "history" && results.some(result => result.accepted)) {
          void read("history", false, true);
        }
      }).catch(error => {
        if (!controller.signal.aborted) update(key, prior => ({ ...prior, error: errorMessage(error) }));
      });
    return () => controller.abort();
  }, [apiPort, enabled, key, read, sessionId, threadId, update, workspaceId]);

  const send = useCallback(async () => {
    if (!sessionId || !threadId || !key || sendingRef.current.has(key)) return;
    const content = latestRef.current.draft.trim();
    if (!content) return;
    let failure: string | null = null;
    sendingRef.current.add(key);
    update(key, (prior) => ({ ...prior, sending: true, error: null }));
    try {
      const selection = requireAction("submit");
      const accepted = await sendUserMessage(apiPort, sessionId, content, undefined, [], workspaceId, "after_execution", threadId,
        undefined, selection.revision, [], () => { requireAction("submit"); });
      if (accepted.thread_id !== threadId) throw new Error(t("child.messageOwnerMismatch"));
      update(key, (prior) => ({ ...prior, accepted, draft: prior.draft.trim() === content ? "" : prior.draft }));
    } catch (error) {
      failure = errorMessage(error);
      update(key, (prior) => ({ ...prior, error: failure,
        // 未确认输入已独立冻结；清掉原文本，下一次发送不能误用新身份重复提交。
        draft: (error instanceof MessageSubmissionUnknownError || error instanceof MessageSubmissionRejectedError)
          && prior.draft.trim() === content ? "" : prior.draft }));
    } finally {
      // key 冻结原工作区/Session/child；切换视图后仍须结算原请求，不能留下发送中。
      sendingRef.current.delete(key);
      update(key, (prior) => ({ ...prior, sending: false }));
    }
    if (activeKeyRef.current !== key) return;
    if (selectionTokenRef.current === selectionToken && latestRef.current.view === "history") {
      await read("history", false, true);
    }
    if (failure !== null) update(key, (prior) => ({ ...prior, error: prior.error ? t("child.refreshFailed", failure, prior.error) : failure }));
  }, [apiPort, key, read, requireAction, selectionToken, sessionId, threadId, update, workspaceId]);

  const selectThreadForOwner = useCallback((
    owner: { workspaceId: string; sessionId: string },
    id: string,
    view: "history" | "report" = "history",
    reportTurnId?: string,
    reportExecutionId?: string,
  ) => {
    const ownerScope = JSON.stringify([gatewayWorkspaceKey(workspaceOwnerFromKey(owner.workspaceId)), owner.sessionId]);
    setSelection((prior) => prior?.scope === ownerScope && prior.threadId === id && prior.view === view
      && prior.reportTurnId === reportTurnId && prior.reportExecutionId === reportExecutionId
      ? prior : { scope: ownerScope, threadId: id, view, reportTurnId, reportExecutionId });
  }, []);
  const selectThread = useCallback((id: string, view: "history" | "report" = "history") => {
    if (!workspaceId || !sessionId) return;
    const report = view === "report" ? threads.find(item => item.thread_id === id) : undefined;
    if (view === "report" && !report?.report_turn_id) return;
    if (view === "report" && id === threadId && report?.report_turn_id === reportTurnId
      && (report?.report_execution_id ?? undefined) === selectionIntent?.reportExecutionId
      && latestRef.current.error !== null && !latestRef.current.loading) {
      void read("report");
      return;
    }
    selectThreadForOwner({ workspaceId, sessionId }, id, view, report?.report_turn_id ?? undefined, report?.report_execution_id ?? undefined);
  }, [read, reportTurnId, selectThreadForOwner, selectionIntent?.reportExecutionId, sessionId, threadId, threads, workspaceId]);
  const close = useCallback(() => {
    cancelRead();
    setSelection(null);
  }, [cancelRead]);

  return {
    selectedThread, selectionIntent, snapshot, submitBlocked, retainExecutionBodies, reportHistoryError, loadProcessDetails, retainProcess,
    media, streams, streamFailure,
    owner: sessionId && threadId ? { sessionId, threadId } : null,
    submissionRecovery: enabled && workspaceId && sessionId && threadId
      ? { port: apiPort, owner: { workspaceKey: workspaceId, sessionId, threadId },
        backendBlocked: submitBlocked !== null, requireWrite: () => { requireAction("submit"); } } : null,
    selectThread,
    selectThreadForOwner,
    close,
    setDraft: (draft: string) => { if (key) update(key, (prior) => ({ ...prior, draft })); },
    refresh: async () => {
      if (threadId && selectionIntent?.view === "report") selectThread(threadId, "history");
      else await read("history");
    },
    refreshAfterSubmission: () => latestRef.current.view === "history" ? read("history", false, true) : undefined,
    openReport: () => { if (threadId) selectThread(threadId, "report"); },
    loadEarlier: () => read(snapshot.view, true),
    send,
    isUnread: (thread: ChildThreadSummary) => Boolean(thread.report_turn_id && thread.report_execution_id && thread.report_status
      && thread.report_status !== "unknown"
      && seen[JSON.stringify([apiPort, scope, thread.thread_id])] !== JSON.stringify([thread.report_turn_id, thread.report_execution_id, thread.report_status])),
  };
}
