import { useCallback, useEffect, useMemo, useRef, type MutableRefObject } from "react";
import { loadSessionHistory, StaleTurnCursorHttpError, type LoadTurnDetails } from "../../api/session/sessionTurnHistory";
import { observeThreadHistory } from "../../api/session/sessions";
import { t } from "../../../../shared/core/i18n/index.js";
import type { TurnHistoryPage } from "../../types/backend";
import { compactInternalExecutionBodies } from "../../state/session/turnBodyRetention";
import type { ExecutionItemReference } from "../../state/session/internalExecutionHistory";
import { mergeChildThreadHistory, type ChildThreadHistoryPage } from "../../state/session/childThreadHistory";
import { processDetailQuery, restoreExecutionItemBodies } from "./details";
import { decideTurnProjectionEpoch } from "../../state/session/turnTimeline";
import { errorMessage } from "../../utils/errorMessage";

export interface InlineTurnHistoryWindow {
  history: ChildThreadHistoryPage | null;
  report: ChildThreadHistoryPage | null;
  reportKey?: string;
  bodyWindow?: Partial<Record<"history" | "report", string[]>>;
  view: "history" | "report";
  loading: boolean;
  error: string | null;
  paged: boolean;
}

const INCLUDE = ["user", "metadata", "reasoning_summary", "tool_summary", "final_response", "internal"] as const;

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

/** 内嵌阅读复用 Turn 读取规则，保有本地有界窗口。 */
export function useInlineTurnHistory({
  apiPort, enabled, workspaceId, sessionId, threadId, key, view, reportTurnId, reportKey,
  selectionToken, selectionTokenRef, activeKeyRef, latestRef, update, onReportRead,
}: {
  apiPort: number; enabled: boolean; workspaceId: string | null; sessionId: string | null;
  threadId: string | null; key: string | null; view: InlineTurnHistoryWindow["view"];
  reportTurnId?: string; reportKey?: string; selectionToken: string;
  selectionTokenRef: MutableRefObject<string>; activeKeyRef: MutableRefObject<string | null>;
  latestRef: MutableRefObject<InlineTurnHistoryWindow>;
  update: (key: string, transform: (prior: InlineTurnHistoryWindow) => InlineTurnHistoryWindow) => void;
  onReportRead: () => void;
}) {
  const readRef = useRef<AbortController | null>(null);
  const refreshAfterRead = useRef<(() => void) | null>(null);
  const snapshot = latestRef.current;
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
      update(key, (prior) => ({
        ...prior, view, loading: !silent, error: null,
        ...(view === "report" && prior.reportKey !== reportKey
          ? { report: null, reportKey, bodyWindow: { ...prior.bodyWindow, report: undefined } } : {}),
      }));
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
      if (view === "report") onReportRead();
    } catch (error) {
      if (controller.signal.aborted || readRef.current !== controller || selectionTokenRef.current !== selectionToken) return;
      if (older && error instanceof StaleTurnCursorHttpError) {
        await read(view, false, silent);
        return;
      }
      update(key, (prior) => ({ ...prior, loading: false, error: errorMessage(error) }));
    }
  }, [apiPort, activeKeyRef, key, latestRef, onReportRead, reportTurnId, reportKey, selectionToken, selectionTokenRef, sessionId, threadId, update, workspaceId]);

  useEffect(() => {
    readRef.current?.abort();
    if (enabled && threadId) void read(view);
    return () => readRef.current?.abort();
  }, [enabled, threadId, read, view]);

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
  }, [apiPort, enabled, key, latestRef, read, sessionId, threadId, update, workspaceId]);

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
  const loadProcessDetails = useCallback<LoadTurnDetails>(async (turnIds, _identity, _refresh, include, _tools, selection, beforeApply) => {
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
      const current = latestRef.current[view];
      if (!current || current.source_view_id !== selection.sourceViewId
        || current.source_view_revision !== selection.sourceViewRevision) return;
      beforeApply?.();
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
  }, [apiPort, details, key, latestRef, read, selectionToken, selectionTokenRef, sessionId, threadId, update, workspaceId]);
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
  }, [details, key, latestRef, loadProcessDetails, selectionToken, selectionTokenRef, update]);
  const cancelRead = useCallback(() => readRef.current?.abort(), []);
  const reportHistoryError = useCallback((error: unknown) => {
    if (key) update(key, prior => ({ ...prior, error: errorMessage(error) }));
  }, [key, update]);

  return { read, cancelRead, loadProcessDetails, retainExecutionBodies, reportHistoryError };
}
