import { useCallback, useLayoutEffect, useMemo, useRef, useState } from "react";
import { t } from "../../../../shared/core/i18n/index.js";
import { observeThreadSelection } from "../../api/session/sessions";
import { mergeThreadSelection } from "../../state/session/sessions";
import type { ThreadSelectionDTO } from "../../types/backend";

type Confirmation = "checking" | "confirmed" | "disconnected" | "failed";
export type ThreadAction = "write" | "submit" | "archive" | "childArchive";
type ConfirmedSelection = ThreadSelectionDTO & { session_node_revision: number; thread_catalog_revision: number };
export type RequireThreadAction = (action: ThreadAction) => ConfirmedSelection;

function hasArchiveRevisions(selection: ThreadSelectionDTO | null): selection is ConfirmedSelection {
  return selection !== null && typeof selection.session_node_revision === "number"
    && typeof selection.thread_catalog_revision === "number"
    && Number.isSafeInteger(selection.session_node_revision) && selection.session_node_revision >= 0
    && Number.isSafeInteger(selection.thread_catalog_revision) && selection.thread_catalog_revision >= 0;
}

function describe(status: Confirmation, selection: ThreadSelectionDTO | null, cachedHistory: boolean) {
  const connection = status === "confirmed" ? null : {
    status,
    message: t(status === "disconnected" ? "thread.connection.disconnected"
      : status === "failed" ? "thread.connection.failed" : "thread.connection.checking"),
  };
  const archived = selection?.session_archived_at ? "session" : selection?.archived_at ? "thread" : null;
  const stopping = [selection?.session_archive_operation, selection?.thread_archive_operation]
    .find(operation => operation?.state === "running");
  const archive = connection ? null : stopping
    ? { message: stopping.error_detail ?? t("thread.archive.stopping"), restore: null }
    : archived ? { message: t(archived === "session" ? "thread.archive.sessionArchived" : "thread.archive.threadArchived"), restore: archived }
    : null;
  const write = connection?.message ?? archive?.message ?? null;
  const history = connection?.message ?? (cachedHistory ? t("thread.cache.actionUnavailable") : null);
  const archiveAction = connection?.message ?? (stopping ? archive?.message ?? null : null);
  return { connection, archived, archive, history, write, submit: write ?? history, archiveAction,
    childArchive: archiveAction ?? (archived === "session" ? t("thread.archive.sessionArchived") : null) };
}

export function useThreadActionAvailability({
  active, workspaceKey, sessionId, threadId, selection, cachedHistory, applySelection, onError,
}: {
  active: boolean; workspaceKey: string; sessionId: string; threadId: string;
  selection: ThreadSelectionDTO | null; cachedHistory: boolean;
  applySelection: (selection: ThreadSelectionDTO) => void;
  onError: (message: string) => void;
}) {
  const selected = selection?.session_id === sessionId && selection.thread_id === threadId ? selection : null;
  const [retry, setRetry] = useState(0);
  const scope = useMemo(() => ({
    signal: undefined as AbortSignal | undefined,
    status: "checking" as Confirmation,
    frame: null as ThreadSelectionDTO | null,
  }), [active, workspaceKey, sessionId, threadId, retry, applySelection, onError]);
  const [, setVersion] = useState(0);
  const committed = useRef<{ scope: typeof scope; selection: ThreadSelectionDTO | null; cachedHistory: boolean }>();
  useLayoutEffect(() => {
    committed.current = { scope, selection: selected, cachedHistory };
  });

  useLayoutEffect(() => {
    scope.status = "checking";
    scope.frame = null;
    if (!active) return;
    const controller = new AbortController();
    scope.signal = controller.signal;
    const publish = (status: Confirmation, frame = scope.frame) => {
      if (controller.signal.aborted) return;
      scope.status = status;
      scope.frame = frame;
      setVersion(version => version + 1);
    };
    void observeThreadSelection(0, workspaceKey, sessionId, threadId, controller.signal, incoming => {
      if (controller.signal.aborted || incoming.session_id !== sessionId || incoming.thread_id !== threadId) return;
      const rendered = committed.current?.scope === scope ? committed.current.selection : null;
      const current = scope.frame ? mergeThreadSelection(rendered, scope.frame) : rendered;
      applySelection(incoming);
      // 重订阅首帧不能用比已观察状态旧的快照恢复写入；等版本也可以重新确认。
      if (hasArchiveRevisions(incoming)
        && (scope.status === "confirmed" || !current || mergeThreadSelection(incoming, current) === incoming)) {
        publish("confirmed", mergeThreadSelection(scope.frame, incoming));
      }
    }, () => publish("disconnected")).catch(error => {
      if (!controller.signal.aborted) {
        publish("failed");
        onError(String(error));
      }
    });
    return () => controller.abort();
  }, [scope, active, workspaceKey, sessionId, threadId, applySelection, onError]);

  const latestSelection = (current: ThreadSelectionDTO | null) =>
    scope.frame ? mergeThreadSelection(current, scope.frame) : current;
  const requireAction: RequireThreadAction = useCallback(action => {
    const current = committed.current;
    if (!scope.signal || scope.signal.aborted || current?.scope !== scope) throw new Error(t("thread.connection.targetChanged"));
    const latest = latestSelection(current.selection);
    const result = describe(scope.status, latest, current.cachedHistory);
    const reason = action === "archive" ? result.archiveAction : result[action];
    if (reason !== null || !hasArchiveRevisions(latest)) throw new Error(reason ?? t("thread.connection.checking"));
    return latest;
  }, [scope]);
  return {
    ...describe(scope.status, latestSelection(selected), cachedHistory),
    requireAction,
    retry: () => {
      if (!scope.signal || scope.signal.aborted) return;
      scope.status = "checking";
      scope.frame = null;
      setRetry(value => value + 1);
    },
  };
}
