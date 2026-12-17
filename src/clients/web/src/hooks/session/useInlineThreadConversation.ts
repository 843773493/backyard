import { gatewayWorkspaceKey, workspaceOwnerFromKey } from "../../api/workspaceIdentity";
import { observeThreadHistory } from "../../api/session/sessions";
import { t } from "../../../../shared/core/i18n/index.js";
import { useCallback, useEffect, useMemo, useRef, useState, useSyncExternalStore } from "react";
import { loadSessionHistory, StaleTurnCursorHttpError, type LoadTurnDetails } from "../../api/session/sessionTurnHistory";
import { MessageSubmissionRejectedError, MessageSubmissionUnknownError, reconcileMessageSubmissions, sendUserMessage } from "../../api/session/sessionMessages";
import type { ChildThreadSummary, ComposerInputAccepted, TurnHistoryPage } from "../../types/backend";
import { compactInternalExecutionBodies } from "../../state/session/turnBodyRetention";
import type { ExecutionItemReference } from "../../state/session/internalExecutionHistory";
import type { ChildThreadHistoryPage } from "../../state/session/childThreadHistory";
import { mergeChildThreadHistory } from "../../state/session/childThreadHistory";
import { processDetailQuery, restoreExecutionItemBodies } from "../sessionTurnHistory/details";
import { decideTurnProjectionEpoch } from "../../state/session/turnTimeline";
import { useThreadActionAvailability } from "./useThreadActionAvailability";
import { errorMessage } from "../../utils/errorMessage";

export interface ChildThreadConversationSnapshot {
  history: ChildThreadHistoryPage | null;
  report: ChildThreadHistoryPage | null;
  bodyWindow?: Partial<Record<"history" | "report", string[]>>;
  view: "history" | "report";
  draft: string;
  loading: boolean;
  sending: boolean;
  error: string | null;
  accepted: ComposerInputAccepted | null;
  paged: boolean;
}

const EMPTY: ChildThreadConversationSnapshot = {
  history: null, report: null, view: "history", draft: "", loading: false,
  sending: false, error: null, accepted: null, paged: false,
};
const INCLUDE = ["user", "metadata", "reasoning_summary", "tool_summary", "final_response", "internal"] as const;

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

function retainPageBodies(page: ChildThreadHistoryPage, retainedIds?: string[]): ChildThreadHistoryPage {
  return retainedIds ? { ...page,
    internal_executions: compactInternalExecutionBodies(page.internal_executions ?? [], retainedIds),
  } : page;
}

function sameHistoryRevision(previous: TurnHistoryPage | null, next: TurnHistoryPage): boolean {
  return previous !== null
    && typeof previous.source_view_id === "string"
    && previous.source_view_id === next.source_view_id
    && typeof previous.source_view_revision === "number"
    && previous.source_view_revision === next.source_view_revision
    && previous.thread_id === next.thread_id
    && previous.projection_epoch === next.projection_epoch;
}

export interface ChildThreadSelectionIntent {
  workspaceId: string;
  sessionId: string;
  threadId: string;
  view: "history" | "report";
  reportTurnId?: string;
}

/** 子线程对话只读取精确 owner 的冷历史；缓存与草稿属于展示态。 */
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
  const readRef = useRef<AbortController | null>(null);
  const refreshAfterRead = useRef<(() => void) | null>(null);
  const sendingRef = useRef(new Set<string>());
  const selectionIntent: ChildThreadSelectionIntent | null = selection?.scope === scope && workspaceId && sessionId
    ? { workspaceId, sessionId, threadId: selection.threadId, view: selection.view,
      ...(selection.reportTurnId ? { reportTurnId: selection.reportTurnId } : {}) } : null;
  const selectedThread = selectionIntent
    ? threads.find((thread) => thread.thread_id === selectionIntent.threadId) ?? null : null;
  const threadId = selectedThread?.thread_id ?? null;
  const reportTurnId = selectionIntent?.reportTurnId ?? selectedThread?.report_turn_id;
  const key = threadId ? JSON.stringify([scope, threadId]) : null;
  const selectionToken = JSON.stringify([apiPort, workspaceId, key, selectionIntent?.view, reportTurnId]);
  const selectionTokenRef = useRef(selectionToken);
  selectionTokenRef.current = selectionToken;
  const activeKeyRef = useRef(key);
  activeKeyRef.current = key;
  const snapshot = key ? snapshots[key] ?? EMPTY : EMPTY;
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
    setSnapshots((prior) => ({ ...prior, [targetKey]: transform(prior[targetKey] ?? EMPTY) }));
  }, []);

  const onSelectionError = useCallback((error: string) => {
    if (key && activeKeyRef.current === key) update(key, prior => ({ ...prior, error }));
  }, [key, update]);
  const { submit: submitBlocked, requireAction } = useThreadActionAvailability({
    active: enabled, apiPort, workspaceKey: workspaceId, sessionId, threadId,
    selection: null, cachedHistory: false, onError: onSelectionError,
  });

  const read = useCallback(async function read(view: "history" | "report", older = false, silent = false): Promise<void> {
    if (!sessionId || !threadId || !key || activeKeyRef.current !== key) return;
    if (view === "report" && !reportTurnId) return;
    const previous = latestRef.current;
    const cursor = older ? previous[view]?.before_cursor : null;
    if (older && !cursor) return;
    readRef.current?.abort();
    const controller = new AbortController();
    readRef.current = controller;
    const current = latestRef.current;
    if (!silent || current.view !== view || current.loading || current.error !== null) {
      update(key, (prior) => ({ ...prior, view, loading: !silent, error: null }));
    }
    try {
      const page = await loadSessionHistory(apiPort, sessionId, {
        direction: older ? "before" : "tail",
        cursor: cursor ?? undefined,
        ...(view === "report" && reportTurnId ? { turn_ids: [reportTurnId] } : { turns: 10 }),
        include: [...INCLUDE],
      }, workspaceId, controller.signal, threadId);
      if (controller.signal.aborted || readRef.current !== controller || selectionTokenRef.current !== selectionToken) return;
      // page 属于请求的真实容器；继承的历史成员保留其原 Session/Thread scope。
      if (page.thread_id !== threadId) {
        throw new Error(t("child.historyOwnerMismatch"));
      }
      if (view === "report" && !page.items.some(turn => turn.turn_id === reportTurnId)) {
        throw new Error(t("child.reportMissing"));
      }
      const current = latestRef.current;
      const epoch = decideTurnProjectionEpoch(current[view]?.projection_epoch ?? null, page.projection_epoch);
      if (epoch === "discard_older") {
        update(key, prior => ({ ...prior, loading: false }));
        return;
      }
      if (older && epoch === "refresh_bootstrap") {
        await read(view, false, silent);
        return;
      }
      if (
        older
        || current.loading
        || current.error !== null
        || current.view !== view
        || current.paged
        || !sameHistoryRevision(current[view], page)
      ) {
        update(key, (prior) => ({
          ...prior, [view]: retainPageBodies(mergeChildThreadHistory(older ? prior[view] : null, page), prior.bodyWindow?.[view]),
          view, loading: false, error: null, paged: view === "history" && older,
        }));
      }
      if (view === "report" && reportTurnId === selectedThread?.report_turn_id && selectedThread?.report_status) {
        const reportKey = JSON.stringify([apiPort, scope, threadId]);
        const revision = `${selectedThread.report_execution_id}:${selectedThread.report_status}`;
        if (readReports[reportKey] !== revision) {
          readReports = { ...readReports, [reportKey]: revision };
          for (const listener of reportReadListeners) listener();
        }
      }
    } catch (error) {
      if (controller.signal.aborted || readRef.current !== controller || selectionTokenRef.current !== selectionToken) return;
      if (older && error instanceof StaleTurnCursorHttpError) {
        await read(view, false, silent);
        return;
      }
      update(key, (prior) => ({ ...prior, loading: false, error: errorMessage(error) }));
    }
  }, [apiPort, key, scope, reportTurnId, selectionToken, selectedThread?.report_turn_id, selectedThread?.report_execution_id, selectedThread?.report_status, sessionId, threadId, update, workspaceId]);

  useEffect(() => {
    readRef.current?.abort();
    if (enabled && threadId) void read(selection?.view ?? "history");
    return () => readRef.current?.abort();
  }, [enabled, threadId, scope, read, selection?.view]);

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

  useEffect(() => {
    if (!enabled || !sessionId || !threadId || !key) return;
    const controller = new AbortController();
    let scheduled: ReturnType<typeof setTimeout> | undefined, reading = false, dirty = false;
    let latestVersion: { projection_epoch: number; history_view_revision: number } | undefined;
    const refresh = async () => {
      if (reading) { dirty = true; return; }
      reading = true;
      try {
        do {
          dirty = false;
          const { history, error, loading, paged, view } = latestRef.current;
          if (view !== "history") return;
          if (paged && history?.projection_epoch === latestVersion?.projection_epoch) return;
          if (loading) {
            refreshAfterRead.current = schedule;
            return;
          }
          if (error === null && history && latestVersion
            && history.projection_epoch === latestVersion.projection_epoch
            && (history.source_view_revision ?? -1) >= latestVersion.history_view_revision) continue;
          await read("history", false, true);
        } while (dirty && !controller.signal.aborted);
      } finally { reading = false; }
    };
    const schedule = () => {
      if (scheduled !== undefined) return;
      scheduled = setTimeout(() => { scheduled = undefined; void refresh(); }, 120);
    };
    void observeThreadHistory(apiPort, workspaceId, sessionId, threadId, controller.signal, version => {
      latestVersion = version;
      schedule();
    }).catch(error => { if (!controller.signal.aborted) update(key, prior => ({ ...prior, error: errorMessage(error) })); });
    return () => {
      controller.abort();
      clearTimeout(scheduled);
      if (refreshAfterRead.current === schedule) refreshAfterRead.current = null;
    };
  }, [apiPort, enabled, key, read, sessionId, threadId, update, workspaceId]);

  useEffect(() => {
    if (snapshot.loading) return;
    const refresh = refreshAfterRead.current;
    refreshAfterRead.current = null;
    refresh?.();
  }, [snapshot.loading]);

  const details = useMemo(() => ({
    controller: new AbortController(), pending: new Map<string, Promise<void>>(),
  }), [apiPort, key, selectionToken, snapshot.view]);
  useEffect(() => () => details.controller.abort(), [details]);
  const loadProcessDetails = useCallback<LoadTurnDetails>(async (turnIds, _identity, _refresh, include, _tools, selection) => {
    if (!selection || !key || !sessionId || !threadId || !workspaceId) throw new Error("子 Thread 详情缺少精确 owner");
    const token = selectionTokenRef.current;
    const view = latestRef.current.view;
    const signal = details.controller.signal;
    if (signal.aborted || token !== selectionToken) return;
    const query = processDetailQuery(selection, turnIds, include);
    const identity = JSON.stringify(query);
    const previousRequest = details.pending.get(identity);
    if (previousRequest) return previousRequest;
    const request = (async () => {
      let response;
      try {
        response = await loadSessionHistory(apiPort, sessionId, query, workspaceId, signal, threadId);
      } catch (error) {
        if (signal.aborted || selectionTokenRef.current !== token) return;
        if (!(error instanceof StaleTurnCursorHttpError)) throw error;
        await read(view);
        return;
      }
      if (signal.aborted || selectionTokenRef.current !== token) return;
      update(key, prior => {
        const current = prior[view];
        if (!current || current.source_view_id !== selection.sourceViewId
          || current.source_view_revision !== selection.sourceViewRevision) return prior;
        return {...prior, [view]: retainPageBodies(
          mergeChildThreadHistory(current, response, true, include?.includes("activity_outline")),
          prior.bodyWindow?.[view],
        )};
      });
    })();
    details.pending.set(identity, request);
    try { await request; }
    finally { details.pending.delete(identity); }
  }, [apiPort, details, key, read, selectionToken, sessionId, threadId, update, workspaceId]);
  const executionBodyWindow = useRef<readonly string[]>([]);
  const retainExecutionBodies = useCallback(async (_turnIds: string[], items: ExecutionItemReference[] = []) => {
    if (!key || details.controller.signal.aborted || selectionTokenRef.current !== selectionToken) return;
    const view = latestRef.current.view;
    const page = latestRef.current[view];
    const retainedIds = items.map(item => item.itemId);
    executionBodyWindow.current = retainedIds;
    update(key, prior => ({ ...prior, [view]: prior[view] ? retainPageBodies(prior[view], retainedIds) : null,
      bodyWindow: { ...prior.bodyWindow, [view]: retainedIds } }));
    await restoreExecutionItemBodies(page?.internal_executions ?? [], items, () => executionBodyWindow.current,
      details.controller.signal, loadProcessDetails);
  }, [details, key, loadProcessDetails, selectionToken, update]);
  const reportHistoryError = useCallback((error: unknown) => {
    if (key) update(key, prior => ({ ...prior, error: errorMessage(error) }));
  }, [key, update]);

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
  ) => {
    const ownerScope = JSON.stringify([gatewayWorkspaceKey(workspaceOwnerFromKey(owner.workspaceId)), owner.sessionId]);
    setSelection((prior) => prior?.scope === ownerScope && prior.threadId === id && prior.view === view
      && prior.reportTurnId === reportTurnId
      ? prior : { scope: ownerScope, threadId: id, view, ...(reportTurnId ? { reportTurnId } : {}) });
  }, []);
  const selectThread = useCallback((id: string, view: "history" | "report" = "history") => {
    if (!workspaceId || !sessionId) return;
    selectThreadForOwner({ workspaceId, sessionId }, id, view);
  }, [selectThreadForOwner, sessionId, workspaceId]);
  const close = useCallback(() => {
    readRef.current?.abort();
    setSelection(null);
  }, []);

  return {
    selectedThread, selectionIntent, snapshot, submitBlocked, retainExecutionBodies, reportHistoryError, loadProcessDetails,
    media,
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
      && seen[JSON.stringify([apiPort, scope, thread.thread_id])] !== `${thread.report_execution_id}:${thread.report_status}`),
  };
}
