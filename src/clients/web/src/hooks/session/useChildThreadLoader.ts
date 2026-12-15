import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { listChildThreads, observeChildThreads } from "../../api/session/sessions";
import type { ChildThreadList, ChildThreadSummary } from "../../types/backend";
import { errorMessage } from "../../utils/errorMessage";
import { sessionScopeKey } from "../../state/session/sessionScope";

export interface ChildThreadSnapshot {
  threads: ChildThreadSummary[];
  teams: ChildThreadList["teams"];
  /** 后端返回的 total；列表被截断时可用于提示“后端共 N 条”。 */
  total: number;
  loading: boolean;
  error: string | null;
  loadedAt: string | null;
}

const EMPTY_SNAPSHOT: ChildThreadSnapshot & { ownerKey: string | null; teamsOnly: boolean } = {
  ownerKey: null,
  teamsOnly: false,
  threads: [],
  teams: [],
  total: 0,
  loading: false,
  error: null,
  loadedAt: null,
};

/**
 * 当前会话 child thread 列表的加载器。
 * 会话/工作区变化时清空并重新加载；请求失败时保留旧数据并透出错误，
 * 列表数据始终以后端返回为准，不做本地伪造。
 */
export function useChildThreadLoader({
  apiPort,
  workspaceId,
  sessionId,
  enabled,
  teamsOnly = false,
  reportThreadId,
}: {
  apiPort: number;
  workspaceId: string | null;
  sessionId: string | null;
  /** 所属编辑器可见时才观察；面板关闭时只加载团队入口。 */
  enabled: boolean;
  teamsOnly?: boolean;
  reportThreadId?: string;
}): ChildThreadSnapshot & {
  refresh: (options?: { silent?: boolean }) => Promise<void>;
} {
  const [snapshot, setSnapshot] = useState(EMPTY_SNAPSHOT);
  const requestIdRef = useRef(0);
  const ownerKey = sessionId ? `${apiPort}::${sessionScopeKey(workspaceId, sessionId)}` : null;
  const view = useMemo(() => ({ ownerKey, enabled, teamsOnly, reportThreadId }), [ownerKey, enabled, teamsOnly, reportThreadId]);
  const currentView = useRef(view);
  currentView.current = view;

  const refresh = useCallback(
    async (options: { silent?: boolean } = {}) => {
      if (!enabled || !sessionId || currentView.current !== view) {
        return;
      }
      const silent = options.silent === true;
      const requestId = requestIdRef.current + 1;
      requestIdRef.current = requestId;

      setSnapshot((prev) => ({
        ...(prev.ownerKey === ownerKey ? prev : EMPTY_SNAPSHOT),
        ownerKey,
        loading: silent && prev.ownerKey === ownerKey ? prev.loading : true,
        error: null,
      }));

      try {
        const result = await listChildThreads(apiPort, sessionId, workspaceId, teamsOnly, reportThreadId);
        // 只有仍然最新的请求才能落地；会话已切换时丢弃过期响应。
        if (requestIdRef.current !== requestId || currentView.current !== view) {
          return;
        }
        setSnapshot({
          ownerKey,
          teamsOnly,
          threads: result.items,
          teams: result.teams,
          total: result.total,
          loading: false,
          error: null,
          loadedAt: new Date().toISOString(),
        });
      } catch (error: unknown) {
        if (requestIdRef.current !== requestId || currentView.current !== view) {
          return;
        }
        // 失败时保留已有数据用于展示，错误透明呈现，等待下次刷新重新获取。
        setSnapshot((prev) => ({
          ...(prev.ownerKey === ownerKey ? prev : EMPTY_SNAPSHOT),
          ownerKey,
          loading: false,
          error: errorMessage(error),
        }));
      }
    },
    [apiPort, ownerKey, sessionId, workspaceId, enabled, teamsOnly, reportThreadId, view],
  );

  useEffect(() => {
    if (!enabled || !sessionId) {
      setSnapshot(EMPTY_SNAPSHOT);
      return;
    }
    const controller = new AbortController();
    let reading = false, dirty = false;
    const changed = async () => {
      if (reading) { dirty = true; return; }
      reading = true;
      try {
        do { dirty = false; await refresh({ silent: true }); } while (dirty && !controller.signal.aborted);
      } finally { reading = false; }
    };
    void observeChildThreads(apiPort, workspaceId, sessionId, controller.signal, () => void changed()).catch(error => {
      if (!controller.signal.aborted && currentView.current === view) setSnapshot(previous => ({
        ...(previous.ownerKey === ownerKey ? previous : EMPTY_SNAPSHOT),
        ownerKey, loading: false, error: errorMessage(error),
      }));
    });
    return () => { controller.abort(); requestIdRef.current++; };
  }, [enabled, refresh, sessionId, workspaceId, apiPort, ownerKey, view]);

  if (!enabled || snapshot.ownerKey !== ownerKey) return { ...EMPTY_SNAPSHOT, refresh };
  if (snapshot.teamsOnly && !teamsOnly) return { ...snapshot, loadedAt: null, loading: !snapshot.error, refresh };
  return { ...snapshot, refresh };
}
