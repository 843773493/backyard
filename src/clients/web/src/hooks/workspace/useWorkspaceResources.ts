import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { t } from "../../../../shared/core/i18n/index.js";
import { controlWorkspaceResource, createWorkspaceBrowser, createWorkspaceTerminal, listWorkspaceResources, observeWorkspaceResources, openPersistentWorkspaceBrowser, setWorkspaceBrowserPolicy } from "../../api/workspaceResources";
import type { BrowserResourcePolicy, ResourceAction, ResourceThreadRef, WorkspaceConnectionKind, WorkspaceResourceDTO } from "../../api/workspaceResources";
import { gatewayWorkspaceKey, type WorkspaceRequestSelection } from "../../api/workspaceIdentity";
import { errorMessage } from "../../utils/errorMessage";
import { HttpRequestError } from "../../api/http";
import { resourceOperationError, type DispatchWorkspaceResourceAction } from "./resourceActions";

const CREATE_RESOURCE = Symbol("createResource");
const PERSISTENT_BROWSER = Symbol("persistentBrowser");
type ResourceWriteKey = string | typeof CREATE_RESOURCE | typeof PERSISTENT_BROWSER;
type RetentionScope = "thread" | "workspace";

function resourceWriteKey(resource: WorkspaceResourceDTO): ResourceWriteKey {
  return resource.kind === "browser" && resource.metadata?.persistent === true ? PERSISTENT_BROWSER : resource.resource_id;
}

function applyResourceReceipts(items: WorkspaceResourceDTO[], receipts: WorkspaceResourceDTO[], retentionScope: RetentionScope | undefined) {
  if (!receipts.length) return items;
  const changedIds = new Set(receipts.map(resource => resource.resource_id));
  return [
    ...receipts.filter(resource => resource.status !== "deleted" && (!retentionScope || resource.retention_scope === retentionScope)),
    ...items.filter(resource => !changedIds.has(resource.resource_id)),
  ];
}

interface ResourceListRead {
  receipts: Map<string, WorkspaceResourceDTO>;
  queuedRefresh?: "manual" | "automatic";
}

export function useWorkspaceResources(apiPort: number, workspaceId: WorkspaceRequestSelection | null, kind: WorkspaceConnectionKind, enabled: boolean,
  dispatchControl: DispatchWorkspaceResourceAction, retentionScope?: RetentionScope) {
  const [items, setItems] = useState<WorkspaceResourceDTO[]>([]);
  const [loading, setLoading] = useState(false);
  const [pendingOperations, setPendingOperations] = useState<ReadonlySet<ResourceWriteKey>>(new Set());
  const [readError, setReadError] = useState<string | null>(null);
  const [operationError, setOperationError] = useState<string | null>(null);
  const operationErrorVersion = useRef(0);
  const writes = useMemo(() => new Set<ResourceWriteKey>(), [apiPort, workspaceId, kind]);
  const scope = useMemo(() => ({ retentionScope, writes, observing: false,
    retry: undefined as ReturnType<typeof setTimeout> | undefined,
    pending: null as ResourceListRead | null }), [writes, retentionScope]);
  const scopeRef = useRef(scope);
  scopeRef.current = scope;
  const refresh = useCallback(async (manual = true, attempt = 0): Promise<void> => {
    if (!workspaceId || scopeRef.current !== scope) return;
    clearTimeout(scope.retry);
    if (scope.pending) {
      if (manual) scope.pending.queuedRefresh = "manual";
      else scope.pending.queuedRefresh ??= "automatic";
      return;
    }
    const errorVersion = operationErrorVersion.current;
    const read: ResourceListRead = { receipts: new Map() };
    scope.pending = read;
    setLoading(true);
    try {
      const result = await listWorkspaceResources(apiPort, workspaceId, kind, undefined, retentionScope);
      if (scopeRef.current === scope && scope.pending === read) {
        // 清单可以和写入并行。只在本次读取中收到的完整写回执覆盖这份清单。
        setItems(applyResourceReceipts(result.items, [...read.receipts.values()].reverse(), retentionScope));
        setReadError(null);
        if (manual && operationErrorVersion.current === errorVersion) setOperationError(null);
      }
    } catch (cause) {
      if (scopeRef.current === scope && scope.pending === read) {
        setReadError(errorMessage(cause));
        // 只恢复失败的读取，最多两次；写入不重放，也不恢复周期轮询。
        if (scope.observing && attempt < 2 && (!(cause instanceof HttpRequestError)
          || cause.status === 409 || cause.status >= 500)) {
          scope.retry = setTimeout(() => void refresh(manual, attempt + 1), 1000 * 2 ** attempt);
        }
      }
    } finally {
      if (scope.pending === read) {
        scope.pending = null;
        if (scopeRef.current === scope) {
          setLoading(false);
          if (read.queuedRefresh) void refresh(read.queuedRefresh === "manual");
        }
      }
    }
  }, [apiPort, scope, workspaceId, kind, retentionScope]);
  const refreshRef = useRef(refresh);
  refreshRef.current = refresh;
  const [renderedScope, setRenderedScope] = useState(scope);
  if (renderedScope !== scope) {
    setRenderedScope(scope);
    setReadError(null);
    setLoading(false);
    if (renderedScope.writes !== writes) {
      setItems([]);
      setOperationError(null);
      setPendingOperations(new Set());
    } else if (retentionScope) setItems(items => items.filter(item => item.retention_scope === retentionScope));
  }
  useEffect(() => {
    if (!enabled || !workspaceId) return;
    scope.observing = true;
    const controller = new AbortController();
    const observe = async () => {
      try {
        await observeWorkspaceResources(apiPort, workspaceId, () => void refresh(false), controller.signal, kind);
        if (!controller.signal.aborted) throw new Error("资源观察流已结束");
      } catch (cause) {
        if (!controller.signal.aborted && scopeRef.current === scope) setReadError(errorMessage(cause));
      }
    };
    void observe();
    return () => { scope.pending = null; scope.observing = false; clearTimeout(scope.retry); controller.abort(); };
  }, [enabled, refresh, scope, workspaceId, kind, apiPort]);
  const writeResource = useCallback(async (key: ResourceWriteKey, operation: () => Promise<WorkspaceResourceDTO>) => {
    if (!workspaceId || scopeRef.current.writes !== writes) throw new Error(t("resources.errors.missingWorkspace"));
    if (writes.has(key)) throw new Error(t("resources.errors.operationInProgress"));
    writes.add(key);
    setPendingOperations(new Set(writes));
    try {
      let result: WorkspaceResourceDTO;
      try {
        result = await operation();
      } catch (cause) {
        if (scopeRef.current.writes === writes) {
          ++operationErrorVersion.current;
          setOperationError(resourceOperationError(cause));
          await refreshRef.current(false);
        }
        throw cause;
      }
      const current = scopeRef.current;
      if (current.writes !== writes) throw new Error(t("resources.errors.workspaceChanged"));
      current.pending?.receipts.set(result.resource_id, result);
      setItems(items => applyResourceReceipts(items, [result], current.retentionScope));
      return result;
    } finally {
      writes.delete(key);
      if (scopeRef.current.writes === writes) setPendingOperations(new Set(writes));
    }
  }, [workspaceId, writes]);
  const runResourceAction = useCallback(async (resource: WorkspaceResourceDTO, action: ResourceAction, thread?: ResourceThreadRef) => {
    const run = (selected: ResourceAction, ref?: ResourceThreadRef) =>
      writeResource(resourceWriteKey(resource), () => controlWorkspaceResource(apiPort, workspaceId!, resource, selected, ref));
    const route = typeof workspaceId === "string" ? undefined : workspaceId ?? undefined;
    const workspaceKey = route ? gatewayWorkspaceKey(route) : workspaceId as string;
    const result = await dispatchControl(action, { workspaceKey, route, resource, run }, thread);
    // 原组件只在写入确已执行时消费完整回执；命令取消不伪造资源。
    if (!result) throw new Error(t("resources.errors.operationCancelled"));
    return result;
  }, [apiPort, dispatchControl, writeResource, workspaceId]);
  const createResource = useCallback((thread: ResourceThreadRef | null, retentionScope: RetentionScope) =>
    writeResource(CREATE_RESOURCE, () => (kind === "terminal" ? createWorkspaceTerminal : createWorkspaceBrowser)(apiPort, workspaceId!, thread, retentionScope)),
    [apiPort, writeResource, workspaceId, kind]);
  const openPersistentBrowser = useCallback(() => writeResource(PERSISTENT_BROWSER, () => openPersistentWorkspaceBrowser(apiPort, workspaceId!)),
    [apiPort, writeResource, workspaceId]);
  const setBrowserPolicy = useCallback((resource: WorkspaceResourceDTO, policy: BrowserResourcePolicy) =>
    writeResource(resourceWriteKey(resource), () => setWorkspaceBrowserPolicy(apiPort, workspaceId!, resource, policy)), [apiPort, writeResource, workspaceId]);
  return { items, loading, error: [operationError, readError].filter(Boolean).join("；") || null,
    isResourceBusy: (resource: WorkspaceResourceDTO) => pendingOperations.has(resourceWriteKey(resource)),
    isCreatePending: pendingOperations.has(CREATE_RESOURCE),
    isPersistentBrowserPending: pendingOperations.has(PERSISTENT_BROWSER),
    refresh, runResourceAction, createResource, openPersistentBrowser, setBrowserPolicy };
}

export type WorkspaceResourcesController = ReturnType<typeof useWorkspaceResources>;
