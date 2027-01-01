import { useCallback, useLayoutEffect, useMemo, useRef, useState } from "react";
import { t } from "../../../../shared/core/i18n/index.js";
import { ObservationInvalidatedError } from "../../api/stream/sharedObservation";
import { HttpRequestError } from "../../api/http";
import { revokeSessionDirectories } from "./useSessionDirectory";
import { observeThreadSelection } from "../../api/session/sessions";
import { mergeThreadSelection } from "../../state/session/sessions";
import type { ThreadSelectionDTO } from "../../types/backend";

type Confirmation = "checking" | "confirmed" | "disconnected" | "failed" | "denied";
export type ThreadAction = "write" | "submit" | "archive" | "childArchive" | "delete";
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
      : status === "denied" ? "thread.connection.denied"
        : status === "failed" ? "thread.connection.failed" : "thread.connection.checking"),
  };
  const archived = selection?.session_archived_at ? "session" : selection?.archived_at ? "thread" : null;
  const stopping = [selection?.session_archive_operation, selection?.thread_archive_operation]
    .find(operation => operation?.state === "running");
  const deletion = selection?.thread_delete_operation;
  const deletedMessage = deletion ? deletion.error_detail
    ?? t(deletion.state === "completed" ? "thread.deletion.completed" : "thread.deletion.deleting") : null;
  const archive = deletedMessage ? { message: deletedMessage, restore: null } : connection ? null : stopping
    ? { message: stopping.error_detail ?? t("thread.archive.stopping"), restore: null }
    : archived ? { message: t(archived === "session" ? "thread.archive.sessionArchived" : "thread.archive.threadArchived"), restore: archived }
    : null;
  const write = connection?.message ?? archive?.message ?? null;
  const history = deletedMessage ?? connection?.message ?? (cachedHistory ? t("thread.cache.actionUnavailable") : null);
  const archiveAction = connection?.message ?? (stopping ? archive?.message ?? null : null);
  return { connection, archived, archive, deletion, history, write, submit: write ?? history, archiveAction,
    delete: connection?.message ?? (stopping ? archive?.message ?? null : null),
    childArchive: archiveAction ?? (archived === "session" ? t("thread.archive.sessionArchived") : null) };
}

export function useThreadActionAvailability({
  active, apiPort = 0, workspaceKey, sessionId, threadId, selection, cachedHistory, applySelection, onError,
}: {
  active: boolean; apiPort?: number; workspaceKey: string | null; sessionId: string | null; threadId: string | null;
  selection: ThreadSelectionDTO | null; cachedHistory: boolean;
  applySelection?: (selection: ThreadSelectionDTO) => void;
  onError: (message: string) => void;
}) {
  const selected = selection?.session_id === sessionId && selection.thread_id === threadId ? selection : null;
  const [retry, setRetry] = useState(0);
  const owner = JSON.stringify([workspaceKey, sessionId, threadId]);
  const [deniedOwner, setDeniedOwner] = useState<string>();
  const scope = useMemo(() => ({
    signal: undefined as AbortSignal | undefined,
    status: "checking" as Confirmation,
    frame: null as ThreadSelectionDTO | null,
  }), [active, apiPort, workspaceKey, sessionId, threadId, retry, applySelection, onError]);
  const [, setVersion] = useState(0);
  const committed = useRef<{ scope: typeof scope; selection: ThreadSelectionDTO | null; cachedHistory: boolean }>();
  useLayoutEffect(() => {
    committed.current = { scope, selection: selected, cachedHistory };
  });

  const denyAccess = useCallback((error: Error) => {
    if (!workspaceKey || !sessionId || !scope.signal || scope.signal.aborted || scope.status === "denied") return;
    revokeSessionDirectories({ port: apiPort, workspaceId: workspaceKey, sessionId }, String(error));
    scope.status = "denied";
    setDeniedOwner(owner);
    onError(String(error));
  }, [apiPort, workspaceKey, sessionId, scope, owner, onError]);
  useLayoutEffect(() => {
    scope.status = "checking";
    scope.frame = null;
    if (!active || !workspaceKey || !sessionId || !threadId) return;
    const controller = new AbortController();
    scope.signal = controller.signal;
    const publish = (status: Confirmation, frame = scope.frame) => {
      if (controller.signal.aborted) return;
      scope.status = status;
      scope.frame = frame;
      setVersion(version => version + 1);
    };
    void observeThreadSelection(apiPort, workspaceKey, sessionId, threadId, controller.signal, incoming => {
      if (controller.signal.aborted || scope.status === "denied" || incoming.session_id !== sessionId || incoming.thread_id !== threadId) return;
      const rendered = committed.current?.scope === scope ? committed.current.selection : null;
      const current = scope.frame ? mergeThreadSelection(rendered, scope.frame) : rendered;
      applySelection?.(incoming);
      // 重订阅首帧不能用比已观察状态旧的快照恢复写入；等版本也可以重新确认。
      if (hasArchiveRevisions(incoming)
        && (scope.status === "confirmed" || !current || mergeThreadSelection(incoming, current) === incoming)) {
        setDeniedOwner(previous => previous === owner ? undefined : previous);
        publish("confirmed", mergeThreadSelection(scope.frame, incoming));
      }
    }, () => publish("disconnected")).catch(error => {
      if (!controller.signal.aborted) {
        const denied = error instanceof ObservationInvalidatedError
          || error instanceof HttpRequestError && (error.status === 401 || error.status === 403);
        if (denied) return denyAccess(error);
        publish("failed");
        onError(String(error));
      }
    });
    return () => controller.abort();
  }, [scope, active, apiPort, workspaceKey, sessionId, threadId, owner, applySelection, onError, denyAccess]);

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
    accessDenied: deniedOwner === owner,
    denyAccess,
    requireAction,
    retry: () => {
      if (!scope.signal || scope.signal.aborted) return;
      scope.status = "checking";
      scope.frame = null;
      setRetry(value => value + 1);
    },
  };
}
