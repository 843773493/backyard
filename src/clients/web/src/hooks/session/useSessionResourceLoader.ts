import { observeSessionResources } from "../../api/workspaceResources";
import { useCallback, useEffect, useRef } from "react";
import {
  controlSessionResource as apiControlSessionResource,
  getSessionResources,
} from "../../api";
import type {
  Session,
  SessionResourceAction,
  SessionResourceKind,
} from "../../types/backend";
import {
  actionLabelForKind,
  resourceActionStatusLabel,
  statusLabel,
} from "../../state/display/resourceDisplay";
import type { RefreshOptions, SetAppState } from "../contentViewLoaderTypes";
import { errorMessage } from "../../utils/errorMessage";

export type SessionResourceRefreshResult = "loaded" | "failed" | "stale";
type SessionResourceRefreshOptions = RefreshOptions & { resourceIds?: ReadonlySet<string> };

/** 可见资源面板只观察 owner 提交，清单通过原读取链刷新。 */
export function useSessionResourceObservation({ apiPort, active, workspaceRequestKey, sessionId, refresh, onStatusChange }: {
  apiPort: number;
  active: boolean;
  workspaceRequestKey: string | null;
  sessionId: string | null;
  refresh: (sessionId: string, options?: SessionResourceRefreshOptions) => Promise<SessionResourceRefreshResult>;
  onStatusChange: (message: string) => void;
}): void {
  useEffect(() => {
    if (!active || !sessionId || !workspaceRequestKey) return;
    const controller = new AbortController();
    let reading = false;
    let needsSnapshot = true;
    let pending: Set<string> | null | undefined;
    const changed = async (ids: string[] | null) => {
      if (ids?.length === 0) return;
      if (ids === null) pending = null;
      else if (pending !== null) {
        pending ??= new Set();
        for (const id of ids) pending.add(id);
        if (pending.size > 128) pending = null;
      }
      if (reading) return;
      reading = true;
      try {
        do {
          const resourceIds = needsSnapshot ? undefined : pending ?? undefined;
          pending = undefined;
          const result = await refresh(sessionId, { silent: true, resourceIds });
          needsSnapshot = result !== "loaded";
          if (result === "failed") onStatusChange("后台连接刷新失败，请查看运行与连接中的错误详情");
        } while (pending !== undefined && !controller.signal.aborted);
      } finally { reading = false; }
    };
    void observeSessionResources(apiPort, workspaceRequestKey, sessionId, controller.signal, ids => void changed(ids)).catch(error => {
      if (!controller.signal.aborted) onStatusChange(errorMessage(error));
    });
    return () => controller.abort();
  }, [apiPort, active, workspaceRequestKey, sessionId, refresh, onStatusChange]);
}


export function useSessionResourceLoader({
  apiPort,
  currentSession,
  workspaceRequestKey,
  setState,
}: {
  apiPort: number;
  currentSession: Session | null;
  workspaceRequestKey: string | null;
  setState: SetAppState;
}) {
  const requestIdRef = useRef(0);
  const ownerRef = useRef({ apiPort, workspaceRequestKey, sessionId: currentSession?.session_id });
  const inFlightRefreshRef = useRef<{
    key: string;
    promise: Promise<SessionResourceRefreshResult>;
  } | null>(null);

  if (
    ownerRef.current.apiPort !== apiPort
    || ownerRef.current.workspaceRequestKey !== workspaceRequestKey
    || ownerRef.current.sessionId !== currentSession?.session_id
  ) {
    ownerRef.current = { apiPort, workspaceRequestKey, sessionId: currentSession?.session_id };
    requestIdRef.current += 1;
    inFlightRefreshRef.current = null;
  }

  const invalidateSessionResources = useCallback(() => {
    ownerRef.current = { ...ownerRef.current };
    requestIdRef.current += 1;
    inFlightRefreshRef.current = null;
  }, []);

  const readSessionResources = useCallback(
    async (sessionId: string, options: SessionResourceRefreshOptions, failureStatus: string | null) => {
      const owner = ownerRef.current;
      if (owner.sessionId !== sessionId || owner.apiPort !== apiPort || owner.workspaceRequestKey !== workspaceRequestKey) return "stale" as const;
      const { resourceIds } = options;
      const requestKey = JSON.stringify([workspaceRequestKey, sessionId, resourceIds ? [...resourceIds].sort() : null]);
      const existing = inFlightRefreshRef.current;
      // 控制失败必须新读 owner，不能复用动作之前已经在途的旧结果。
      if (failureStatus === null && !options.force && existing?.key === requestKey) {
        return existing.promise;
      }
      if (resourceIds && existing) {
        await existing.promise;
        if (ownerRef.current !== owner) return "stale";
      }
      const silent = options.silent === true;
      const requestId = requestIdRef.current + 1;
      requestIdRef.current = requestId;

      const request = (async (): Promise<SessionResourceRefreshResult> => {
        setState((prev) => {
          if (ownerRef.current !== owner || prev.currentSession?.session_id !== sessionId) return prev;
          return {
            ...prev,
            sessionResourcesLoading: silent ? prev.sessionResourcesLoading : true,
            sessionResourcesError: null,
            status: failureStatus ?? (silent ? prev.status : "正在读取后台连接"),
          };
        });

        try {
          const resources = await getSessionResources(apiPort, sessionId, workspaceRequestKey, resourceIds);
          if (ownerRef.current !== owner || requestId !== requestIdRef.current) return "stale";
          setState((prev) => {
            if (
              ownerRef.current !== owner ||
              requestId !== requestIdRef.current ||
              prev.currentSession?.session_id !== sessionId
            ) {
              return prev;
            }
            const previousCount = prev.sessionResources.length;
            const items = resourceIds ? [...prev.sessionResources.filter(item => item.kind === "background_task"
              || !resourceIds.has(item.resource_id)), ...resources.items].sort((left, right) => right.created_at.localeCompare(left.created_at)) : resources.items;
            const nextCount = items.length;
            const status =
              silent && previousCount === nextCount
                ? prev.status
                : silent
                  ? `后台连接已更新 (${nextCount} 个)`
                  : `后台连接已加载 (${nextCount} 个)`;
            return {
              ...prev,
              sessionResources: items,
              sessionResourcesLoadedAt: new Date().toISOString(),
              sessionResourcesLoading: false,
              sessionResourcesError: null,
              status: failureStatus ?? status,
            };
          });
          return "loaded";
        } catch (error) {
          const message = errorMessage(error);
          if (ownerRef.current !== owner || requestId !== requestIdRef.current) return "stale";
          setState((prev) => {
            if (
              ownerRef.current !== owner ||
              requestId !== requestIdRef.current ||
              prev.currentSession?.session_id !== sessionId
            ) {
              return prev;
            }
            return {
              ...prev,
              sessionResourcesLoading: false,
              sessionResourcesError: message,
              status: failureStatus ?? (silent ? prev.status : `后台连接加载失败: ${message}`),
            };
          });
          return "failed";
        }
      })();
      inFlightRefreshRef.current = { key: requestKey, promise: request };
      try {
        return await request;
      } finally {
        if (inFlightRefreshRef.current?.promise === request) {
          inFlightRefreshRef.current = null;
        }
      }
    },
    [apiPort, workspaceRequestKey, setState],
  );

  const refreshSessionResources = useCallback(
    (sessionId: string, options: SessionResourceRefreshOptions = {}) => readSessionResources(sessionId, options, null),
    [readSessionResources],
  );

  const controlSessionResource = useCallback(
    async (
      kind: SessionResourceKind,
      resourceId: string,
      action: SessionResourceAction,
    ) => {
      if (!currentSession) {
        throw new Error("当前没有可控制资源的会话");
      }

      const sessionId = currentSession.session_id;
      const owner = ownerRef.current;
      if (owner.sessionId !== sessionId || owner.apiPort !== apiPort || owner.workspaceRequestKey !== workspaceRequestKey) {
        throw new Error("当前会话资源请求已失效");
      }
      const actionLabel = actionLabelForKind(kind, action);
      setState((prev) => ({
        ...prev,
        status: `正在${actionLabel}`,
      }));

      let result: Awaited<ReturnType<typeof apiControlSessionResource>>;
      try {
        result = await apiControlSessionResource(
          apiPort,
          sessionId,
          kind,
          resourceId,
          action,
          workspaceRequestKey,
        );
      } catch (error) {
        const message = errorMessage(error);
        const failureStatus = `${actionLabel}失败: ${message}`;
        if (ownerRef.current === owner) {
          // 权威重读完成前保持原控制错误；重读失败另存完整读取诊断。
          await readSessionResources(sessionId, {}, failureStatus);
        }
        throw error;
      }

      if (ownerRef.current !== owner) return;
      // 完整控制回执已经更新 owner，之前发出的清单不得再覆盖它。
      const interruptedRead = inFlightRefreshRef.current !== null;
      requestIdRef.current += 1;
      inFlightRefreshRef.current = null;
      setState((prev) => {
        if (ownerRef.current !== owner || prev.currentSession?.session_id !== sessionId) {
          return prev;
        }
        const nextResources = prev.sessionResources.flatMap((resource) => {
          const isTarget =
            resource.kind === kind && resource.resource_id === resourceId;
          if (!isTarget) {
            return [resource];
          }
          if (result.resource) {
            return [result.resource];
          }
          return action === "delete" ? [] : [resource];
        });
        return {
          ...prev,
          sessionResources: nextResources,
          sessionResourcesLoadedAt: new Date().toISOString(),
          sessionResourcesLoading: false,
          sessionResourcesError: null,
          status: `${resourceActionStatusLabel(kind, action)}完成：${statusLabel(result.status)}，当前 ${nextResources.length} 个资源`,
        };
      });
      // 被作废的清单可能还承载其它资源的提交通知，沿原入口补一次当前快照。
      if (interruptedRead) await readSessionResources(sessionId, { silent: true }, null);
    },
    [apiPort, currentSession, workspaceRequestKey, setState, readSessionResources],
  );

  return {
    controlSessionResource,
    invalidateSessionResources,
    refreshSessionResources,
  };
}
