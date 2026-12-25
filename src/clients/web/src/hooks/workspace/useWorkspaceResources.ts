import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { t } from "../../../../shared/core/i18n/index.js";
import { controlWorkspaceResource, createWorkspaceBrowser, createWorkspaceTerminal, listWorkspaceResources, observeWorkspaceResources, openPersistentWorkspaceBrowser, setTerminalAppearance, setWorkspaceBrowserPolicy } from "../../api/workspaceResources";
import type { BrowserResourcePolicy, ResourceAction, ResourceThreadRef, TerminalAppearanceChange, WorkspaceConnectionKind, WorkspaceResourceDTO } from "../../api/workspaceResources";
import { gatewayWorkspaceKey, type WorkspaceRequestSelection } from "../../api/workspaceIdentity";
import { errorMessage } from "../../utils/errorMessage";
import { HttpRequestError } from "../../api/http";
import { resourceOperationError, type DispatchWorkspaceResourceAction } from "./resourceActions";

const CREATE_RESOURCE = Symbol("createResource");
const PERSISTENT_BROWSER = Symbol("persistentBrowser");
type ResourceWriteKey = string | typeof CREATE_RESOURCE | typeof PERSISTENT_BROWSER;
type RetentionScope = "thread" | "workspace";
type WriteAction = ResourceAction | "create" | "openPersistentBrowser" | "setBrowserPolicy" | "terminal-appearance";

interface ResourceOperationError {
  version: number;
  resourceId: ResourceWriteKey;
  action: WriteAction;
  message: string;
}

type RefreshBatch = Pick<ReturnType<typeof Promise.withResolvers<void>>, "promise" | "resolve"> & {
  clearErrorVersion?: number;
  ids: Set<string> | null;
};

function resourceWriteKey(resource: WorkspaceResourceDTO): ResourceWriteKey {
  return resource.kind === "browser" && resource.metadata?.persistent === true ? PERSISTENT_BROWSER : resource.resource_id;
}

function applyResourceReceipts(items: WorkspaceResourceDTO[], receipts: WorkspaceResourceDTO[], retentionScope: RetentionScope | undefined) {
  if (!receipts.length) return items;
  const replacements = new Map(receipts.map(resource => [resource.resource_id, resource]));
  for (const resource of items) {
    const receipt = replacements.get(resource.resource_id);
    if (receipt && (receipt.owner_revision < resource.owner_revision
      || (receipt.owner_revision === resource.owner_revision && receipt.updated_at < resource.updated_at))) {
      replacements.delete(resource.resource_id);
    }
  }
  if (!replacements.size) return items;
  return [
    ...[...replacements.values()].filter(resource => resource.status !== "deleted" && (!retentionScope || resource.retention_scope === retentionScope)),
    ...items.filter(resource => !replacements.has(resource.resource_id)),
  ];
}

interface ResourceListRead {
  batch: RefreshBatch;
  receipts: Map<string, WorkspaceResourceDTO>;
  queued?: RefreshBatch;
}

export function useWorkspaceResources(apiPort: number, workspaceId: WorkspaceRequestSelection | null, kind: WorkspaceConnectionKind, enabled: boolean,
  dispatchControl: DispatchWorkspaceResourceAction, retentionScope?: RetentionScope) {
  const [items, setItems] = useState<WorkspaceResourceDTO[]>([]);
  const [loading, setLoading] = useState(false);
  const [pendingOperations, setPendingOperations] = useState<ReadonlySet<ResourceWriteKey>>(new Set());
  const [readError, setReadError] = useState<string | null>(null);
  const [operationError, setOperationError] = useState<ResourceOperationError | null>(null);
  const operationErrorVersion = useRef(0);
  const writes = useMemo(() => new Set<ResourceWriteKey>(), [apiPort, workspaceId, kind]);
  const scope = useMemo(() => ({ retentionScope, writes, observer: null as AbortController | null,
    retry: undefined as ReturnType<typeof setTimeout> | undefined,
    pending: null as ResourceListRead | null, needsSnapshot: true }), [writes, retentionScope, enabled]);
  const scopeRef = useRef(scope);
  scopeRef.current = scope;
  const readList = useCallback(async (batch: RefreshBatch, attempt = 0): Promise<void> => {
    if (!workspaceId || scopeRef.current !== scope || !scope.observer) {
      batch.resolve();
      return;
    }
    const read: ResourceListRead = { batch, receipts: new Map() };
    scope.pending = read;
    setLoading(true);
    try {
      const result = await listWorkspaceResources(apiPort, workspaceId, kind, scope.observer.signal, retentionScope, batch.ids ?? undefined);
      if (scopeRef.current === scope && scope.pending === read) {
        // 只合并读取期间收到的回执；同一授权版本下，外观按 owner 更新时间排序。
        const ids = batch.ids;
        const receipts = [...read.receipts.values()].reverse();
        setItems(previous => {
          const observed = ids ? [...result.items, ...previous.filter(item => !ids.has(item.resource_id))]
            .sort((left, right) => right.updated_at.localeCompare(left.updated_at)) : result.items;
          return applyResourceReceipts(observed, receipts, retentionScope);
        });
        scope.needsSnapshot = false;
        setReadError(null);
        setOperationError(error => error?.version === batch.clearErrorVersion ? null : error);
      }
    } catch (cause) {
      if (scopeRef.current === scope && scope.pending === read) {
        setReadError(errorMessage(cause));
        scope.needsSnapshot = true;
        if (read.queued) read.queued.ids = null;
        // 只恢复失败的读取，最多两次；写入不重放，也不恢复周期轮询。
        if (!read.queued && attempt < 2 && (!(cause instanceof HttpRequestError)
          || cause.status === 409 || cause.status >= 500)) {
          scope.retry = setTimeout(() => void readList({
            ...Promise.withResolvers<void>(), clearErrorVersion: batch.clearErrorVersion, ids: null,
          }, attempt + 1), 1000 * 2 ** attempt);
        }
      }
    } finally {
      if (scope.pending === read) {
        scope.pending = null;
        if (read.queued) void readList(read.queued);
        else if (scopeRef.current === scope) setLoading(false);
      }
      batch.resolve();
    }
  }, [apiPort, scope, workspaceId, kind, retentionScope]);
  const refresh = useCallback((manual = true, resourceIds: string[] | null = null): Promise<void> => {
    if (scopeRef.current !== scope || !scope.observer) return Promise.resolve();
    if (resourceIds?.length === 0) return Promise.resolve();
    // 有失败重试时下一次读取补全基线，不能用一次无关的局部读掩盖它。
    const ids = resourceIds && resourceIds.length <= 128 && !scope.needsSnapshot ? new Set(resourceIds) : null;
    clearTimeout(scope.retry);
    scope.retry = undefined;
    const read = scope.pending;
    const batch: RefreshBatch = read?.queued ?? { ...Promise.withResolvers<void>(), ids };
    if (read?.queued) {
      if (!ids) batch.ids = null;
      else if (batch.ids) {
        for (const id of ids) batch.ids.add(id);
        if (batch.ids.size > 128) batch.ids = null;
      }
    }
    if (manual) batch.clearErrorVersion = operationErrorVersion.current;
    if (read) read.queued = batch;
    else void readList(batch);
    return batch.promise;
  }, [readList, scope]);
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
    const controller = new AbortController();
    scope.observer = controller;
    setLoading(true);
    const observe = async () => {
      try {
        await observeWorkspaceResources(apiPort, workspaceId, ids => void refresh(false, ids), controller.signal, kind);
        if (!controller.signal.aborted) throw new Error("资源观察流已结束");
      } catch (cause) {
        if (!controller.signal.aborted && scopeRef.current === scope) {
          setReadError(errorMessage(cause));
          setLoading(false);
        }
      }
    };
    void observe();
    return () => {
      const read = scope.pending;
      scope.pending = null;
      scope.observer = null;
      clearTimeout(scope.retry);
      controller.abort();
      read?.batch.resolve();
      read?.queued?.resolve();
    };
  }, [enabled, refresh, scope, workspaceId, kind, apiPort]);
  const writeResource = useCallback(async (key: ResourceWriteKey, resourceId: ResourceWriteKey, action: WriteAction,
    operation: () => Promise<WorkspaceResourceDTO>) => {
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
          setOperationError({ resourceId, action, version: ++operationErrorVersion.current, message: resourceOperationError(cause) });
          await refreshRef.current(false);
        }
        throw cause;
      }
      const current = scopeRef.current;
      if (current.writes !== writes) throw new Error(t("resources.errors.workspaceChanged"));
      const receipts = current.pending?.receipts;
      if (receipts && result.owner_revision >= (receipts.get(result.resource_id)?.owner_revision ?? 0)) {
        receipts.set(result.resource_id, result);
      }
      setItems(items => applyResourceReceipts(items, [result], current.retentionScope));
      setOperationError(error => error?.resourceId === resourceId && error.action === action ? null : error);
      return result;
    } finally {
      writes.delete(key);
      if (scopeRef.current.writes === writes) setPendingOperations(new Set(writes));
    }
  }, [workspaceId, writes]);
  const runResourceAction = useCallback(async (resource: WorkspaceResourceDTO, action: ResourceAction, thread?: ResourceThreadRef) => {
    const run = (selected: ResourceAction, ref?: ResourceThreadRef) =>
      writeResource(resourceWriteKey(resource), resource.resource_id, selected,
        () => controlWorkspaceResource(apiPort, workspaceId!, resource, selected, ref));
    const route = typeof workspaceId === "string" ? undefined : workspaceId ?? undefined;
    const workspaceKey = route ? gatewayWorkspaceKey(route) : workspaceId as string;
    const result = await dispatchControl(action, { workspaceKey, route, resource, run }, thread);
    // 原组件只在写入确已执行时消费完整回执；命令取消不伪造资源。
    if (!result) throw new Error(t("resources.errors.operationCancelled"));
    return result;
  }, [apiPort, dispatchControl, writeResource, workspaceId]);
  const createResource = useCallback((thread: ResourceThreadRef | null, retentionScope: RetentionScope) =>
    writeResource(CREATE_RESOURCE, CREATE_RESOURCE, "create",
      () => (kind === "terminal" ? createWorkspaceTerminal : createWorkspaceBrowser)(apiPort, workspaceId!, thread, retentionScope)),
    [apiPort, writeResource, workspaceId, kind]);
  const openPersistentBrowser = useCallback(() => writeResource(PERSISTENT_BROWSER, PERSISTENT_BROWSER, "openPersistentBrowser",
    () => openPersistentWorkspaceBrowser(apiPort, workspaceId!)),
    [apiPort, writeResource, workspaceId]);
  const setBrowserPolicy = useCallback((resource: WorkspaceResourceDTO, policy: BrowserResourcePolicy) =>
    writeResource(resourceWriteKey(resource), resource.resource_id, "setBrowserPolicy",
      () => setWorkspaceBrowserPolicy(apiPort, workspaceId!, resource, policy)), [apiPort, writeResource, workspaceId]);
  const changeTerminalAppearance = useCallback((resource: WorkspaceResourceDTO, change: TerminalAppearanceChange) =>
    writeResource(resourceWriteKey(resource), resource.resource_id, "terminal-appearance",
      () => setTerminalAppearance(apiPort, workspaceId!, resource, change)), [apiPort, writeResource, workspaceId]);
  return { items, loading, error: [operationError?.message, readError].filter(Boolean).join("；") || null,
    isResourceBusy: (resource: WorkspaceResourceDTO) => pendingOperations.has(resourceWriteKey(resource)),
    isCreatePending: pendingOperations.has(CREATE_RESOURCE),
    isPersistentBrowserPending: pendingOperations.has(PERSISTENT_BROWSER),
    refresh, runResourceAction, createResource, openPersistentBrowser, setBrowserPolicy, changeTerminalAppearance };
}

export type WorkspaceResourcesController = ReturnType<typeof useWorkspaceResources>;
