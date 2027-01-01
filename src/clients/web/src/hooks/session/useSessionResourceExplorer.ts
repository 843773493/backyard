import { t } from '../../../../shared/core/i18n/index.js';
import { workspaceRequestKey, nullableGatewayWorkspaceKey } from "../../api/workspaceIdentity";
import { gatewayWorkspaceKey } from "../../api/workspaceIdentity";
import { searchCatalogView, type CatalogSearchView } from "../../api/gateway/catalogSearch";
import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
import {
  getSessionCatalogBreadcrumb,
  getSessionCatalogExport,
  listSessionCatalogChildren,
  refreshSessionCatalog,
} from "../../api";
import { fetchSessionCatalogSnapshot } from "../../api/session/sessionCatalogOperations";
import {
  createWorkspaceNavigationFolder,
  deleteWorkspaceNavigationFolder,
  getWorkspaceNavigation,
  placeWorkspaceNavigationNode,
  renameWorkspaceNavigationFolder,
} from "../../gatewayApi";
import type {
  SessionCatalogExport,
  SessionCatalogNode,
  SessionCatalogPage,
  WorkspaceNavigationTree,
} from "../../types/backend";
import {
  buildCatalogProjection,
  projectCatalogBranch,
  confirmedNodeToProjected,
  projectCatalogBreadcrumb,
  projectPendingCatalogChildren,
  type CatalogProjectedNode,
  type CatalogProjection,
} from "../../state/session/sessionCatalogProjection";
import {
  catalogOutboxOperationIsTerminal,
  catalogOutboxParentCreation,
  type CatalogOutbox,
  type CatalogOutboxIntent,
} from "../../state/session/sessionCatalogOutbox";
import {
  sessionCatalogOutboxScopeKey,
  type SessionCatalogFailureOwner,
  type SessionCatalogOutboxRuntime,
  type SessionCatalogOutboxSnapshot,
} from "./sessionCatalogOutboxRuntime";
import { CatalogReadSupersededError } from "../sessionResourceExplorer/resourceTreeSync";
import { errorMessage, isErrorReported } from "../../utils/errorMessage";
import { trackInFlightRequest } from "../runtime/inFlightRequests";
import { HttpRequestError, isTransientNetworkError } from "../../api/http";
import { isNavigationBackpressureStatus } from "../../api/session/sessionCatalogOperations";
import {
  requireGatewayWorkspaceRequestTarget,
  type GatewayWorkspaceRequestTarget,
} from "../../api/workspaceIdentity";

export interface CatalogBranchState extends Omit<SessionCatalogPage, "catalog_revision"> {
  /** SQLite catalog 全局版本计数，区别于 lifecycle/runtime generation 与页 revision 摘要；未加载 snapshot 时为空。 */
  catalog_revision?: number;
  /** 未受创建影响的分页内容仍有效，旧版本签发的续页游标需重新取得。 */
  staleCursor?: true;
  loading: boolean;
  error: Error | null;
}

export interface ProjectedCatalogBranchState extends Omit<CatalogBranchState, "items" | "total"> {
  items: CatalogProjectedNode[];
  /** 未提交父 Folder 没有后端计数；其本地子项不进入分页 total。 */
  total: number | null;
  local_pending?: true;
  pending_node_ids: string[];
  locally_removed_node_ids: string[];
}

const emptySearch: CatalogSearchView = {
  items: [],
  workspaces: [],
  limited: false,
};

const CATALOG_RETRY_LIMIT = 3;

/**
 * 目录分支读取是否可重试的唯一判据：只认「明确的错误类型 + 状态码」，不再对错误
 * 文案做正则嗅探——`HttpRequestError` 的消息形如 `请求失败 503 : <detail>`，与
 * 旧正则要求的字面 `HTTP 503` 永不匹配，会让背压重试静默退化为 1 次。
 *
 * - `HttpRequestError` 的背压状态（408/425/429/502/503/504，权威集合见
 *   `NAVIGATION_BACKPRESSURE_STATUSES`）→ 可重试；
 * - fetch 网络层瞬时故障（Gateway/前端热切换窗口内的 TypeError、AbortError
 *   等）→ 复用 `isTransientNetworkError`，不另写一套判据；
 * - 其余错误（4xx 明确拒绝、500 内部故障、超时）一律不重试。
 */
function isRetryableCatalogError(error: unknown): boolean {
  if (error instanceof HttpRequestError) {
    return isNavigationBackpressureStatus(error.status);
  }
  return isTransientNetworkError(error);
}

function catalogRetryDelay(attempt: number): Promise<void> {
  return new Promise((resolve) => {
    // 基础设施计时用 globalThis，与 http.ts、turnLoadSupport 等既有实现一致；
    // 不能依赖 window 全局，否则在无 window 的运行环境里重试退避会直接抛错。
    globalThis.setTimeout(resolve, 250 * (attempt + 1));
  });
}

function branchKey(workspaceId: string, parentNodeId?: string | null): string {
  return `${workspaceId}:${parentNodeId ?? "root"}`;
}

/** 预留 ID 接替本地创建引用时，展开态只迁移到同一节点的新键。 */
function migrateCatalogExpandedIds(
  expandedIds: Set<string>,
  workspaceId: string,
  outbox: CatalogOutbox,
): Set<string> {
  let migrated = expandedIds;
  for (const operation of outbox.operations) {
    if (operation.kind !== "create_folder" || operation.created_node_id === null) continue;
    const localKey = `catalog:${workspaceId}:${operation.client_operation_id}`;
    if (!migrated.has(localKey)) continue;
    if (migrated === expandedIds) migrated = new Set(expandedIds);
    migrated.delete(localKey);
    migrated.add(`catalog:${workspaceId}:${operation.created_node_id}`);
  }
  return migrated;
}

function updateParentNodeChildFlag(
  branches: Map<string, CatalogBranchState>,
  workspaceId: string,
  parentNodeId: string | null | undefined,
  hasChildren: boolean,
  catalogRevision?: number,
): void {
  if (!parentNodeId) {
    return;
  }
  for (const [key, branch] of branches) {
    if (!key.startsWith(`${workspaceId}:`)
      || (catalogRevision !== undefined && branch.catalog_revision !== catalogRevision)) {
      continue;
    }
    const parentIndex = branch.items.findIndex((item) => item.node_id === parentNodeId);
    if (parentIndex < 0 || branch.items[parentIndex].has_children === hasChildren) {
      continue;
    }
    const items = [...branch.items];
    items[parentIndex] = { ...items[parentIndex], has_children: hasChildren };
    branches.set(key, { ...branch, items });
  }
}

/**
 * 读取失败保留上一次的分页快照与原始失败，诊断展开时再格式化。
 */
function branchFailureState(
  branch: CatalogBranchState | undefined,
  parentNodeId: string | null,
  error: unknown,
): CatalogBranchState {
  return {
    revision: branch?.revision ?? "",
    ...(branch?.catalog_revision === undefined
      ? {}
      : { catalog_revision: branch.catalog_revision }),
    parent_node_id: parentNodeId,
    items: branch?.items ?? [],
    cursor: branch?.cursor ?? null,
    staleCursor: branch?.staleCursor,
    total: branch?.total ?? 0,
    consistency_warning: branch?.consistency_warning ?? null,
    sync: branch?.sync,
    loading: false,
    error: error instanceof Error ? error : new Error(errorMessage(error)),
  };
}

export function useSessionResourceExplorer({
  apiPort,
  workspaces,
  activeWorkspaceId,
  searchOpen,
  searchQuery,
  currentSessionId,
  currentSessionWorkspaceId,
  currentSessionConnectionId,
  workspaceNavigationSyncKey,
  catalogRefreshVersions,
  sessionCatalogOutboxRuntime,
  sessionCatalogOutboxSnapshot,
}: {
  apiPort: number;
  workspaces: readonly (GatewayWorkspaceRequestTarget & { status?: string })[];
  activeWorkspaceId: string | null;
  searchOpen: boolean;
  searchQuery: string;
  currentSessionId: string;
  currentSessionWorkspaceId: string | null;
  currentSessionConnectionId?: string;
  workspaceNavigationSyncKey: string;
  catalogRefreshVersions: ReadonlyMap<string, number>;
  sessionCatalogOutboxRuntime?: SessionCatalogOutboxRuntime | null;
  sessionCatalogOutboxSnapshot?: SessionCatalogOutboxSnapshot;

}) {
  const [navigation, setNavigation] = useState<WorkspaceNavigationTree | null>(null);
  const navigationRef = useRef(navigation);
  navigationRef.current = navigation;
  const [navigationError, setNavigationError] = useState<Error | null>(null);
  // 定位当前会话失败与「工作区列表不可用」是两个不同层级的问题：前者只是当前会话
  // 没能自动展开，工作区导航本身仍然可用。若写进 navigationError，界面会误报
  // 「无法加载工作区列表」，并把重试指向重新加载工作区列表，用户点它永远不会重试定位。
  const [revealError, setRevealError] = useState<string | null>(null);
  const [branches, setBranches] = useState<Map<string, CatalogBranchState>>(new Map());
  const branchesRef = useRef(branches);
  const updateBranches = useCallback((update: (previous: Map<string, CatalogBranchState>) => Map<string, CatalogBranchState>) => {
    const next = update(branchesRef.current);
    branchesRef.current = next;
    setBranches(next);
  }, []);
  const projectionCommitRef = useRef<{
    branches: Map<string, CatalogBranchState>;
    snapshot: SessionCatalogOutboxSnapshot | undefined;
  } | null>(null);
  const projectionWaitersRef = useRef<Set<() => void>>(new Set());
  const failureRefreshRef = useRef<SessionCatalogFailureOwner["refresh"] | null>(null);
  const applySessionInsertionRef = useRef<NonNullable<SessionCatalogFailureOwner["applySessionInsertion"]> | null>(null);
  const [expandedIds, setExpandedIds] = useState<Set<string>>(new Set());
  const [searchResults, setSearchResults] = useState(emptySearch);
  const [searching, setSearching] = useState(false);
  const [searchError, setSearchError] = useState<string | null>(null);
  const [catalogViewVersion, setCatalogViewVersion] = useState(0);
  const currentSessionRevealKeyRef = useRef<string | null>(null);
  const currentSessionRevealRequestRef = useRef(0);
  const navigationRequestRef = useRef(0);
  const branchRequestRefs = useRef<Map<string, number>>(new Map());
  const branchRequestSequenceRef = useRef(0);
  const catalogRefreshInFlightRef = useRef<Map<string, Promise<SessionCatalogPage[]>>>(new Map());
  // 导航请求的发布闸门：只有最新一次请求能把结果写回，且成功发布必须同时清掉
  // 上一次的导航错误。六处调用点只允许走这一个入口，杜绝「漏清错误」或
  // 「迟到响应覆盖新树」在某个分支被单独写错。
  const publishNavigation = useCallback((requestId: number, next: WorkspaceNavigationTree) => {
    if (navigationRequestRef.current !== requestId) {
      return;
    }
    setNavigation(next);
    setNavigationError(null);
  }, []);

  const branchInFlightRequestsRef = useRef<
    Map<string, Promise<SessionCatalogPage | undefined>>
  >(new Map());
  const catalogRefreshVersionsRef = useRef(catalogRefreshVersions);
  const workspaceReadControllersRef = useRef(new Map<string, AbortController>());

  useLayoutEffect(() => () => {
    navigationRequestRef.current += 1;
    currentSessionRevealRequestRef.current += 1;
    for (const controller of workspaceReadControllersRef.current.values()) {
      controller.abort(new CatalogReadSupersededError(t('navigation.catalog.readOwnerReleased')));
    }
    branchRequestRefs.current.clear();
    branchInFlightRequestsRef.current.clear();
    catalogRefreshInFlightRef.current.clear();
  }, [apiPort]);

  useLayoutEffect(() => {
    const owners = new Set(workspaces.map(gatewayWorkspaceKey));
    const retired = [...workspaceReadControllersRef.current]
      .filter(([owner, controller]) => !owners.has(owner) || controller.signal.aborted)
      .map(([owner]) => owner);
    for (const owner of retired) {
      workspaceReadControllersRef.current.get(owner)!.abort(
        new CatalogReadSupersededError(t('navigation.catalog.registeredOwnerRemoved', owner)),
      );
      workspaceReadControllersRef.current.delete(owner);
      for (const requests of [branchRequestRefs.current, branchInFlightRequestsRef.current]) {
        for (const key of requests.keys()) if (key.startsWith(`${owner}:`)) requests.delete(key);
      }
      for (const key of catalogRefreshInFlightRef.current.keys()) {
        if (key.startsWith(`${owner}\u0000`)) catalogRefreshInFlightRef.current.delete(key);
      }
    }
    if (retired.length > 0) {
      updateBranches(previous => new Map([...previous]
        .filter(([key]) => !retired.some(owner => key.startsWith(`${owner}:`)))));
      setExpandedIds(previous => new Set([...previous].filter(id => !retired.some(owner =>
        id === `workspace:${owner}` || id.startsWith(`catalog:${owner}:`)))));
    }
    for (const owner of owners) {
      if (!workspaceReadControllersRef.current.has(owner)) {
        workspaceReadControllersRef.current.set(owner, new AbortController());
      }
    }
  }, [apiPort, workspaces, updateBranches]);

  const workspaceRequestTarget = useCallback(
    (workspaceId: string) => {
      const target = requireGatewayWorkspaceRequestTarget(workspaces, workspaceId);
      return currentSessionConnectionId && workspaceId === currentSessionWorkspaceId
        ? { ...target, gateway_connection_id: currentSessionConnectionId } : target;
    },
    [workspaces, currentSessionWorkspaceId, currentSessionConnectionId],
  );

  const openCatalogOutbox = useCallback(async (workspaceId: string, route?: GatewayWorkspaceRequestTarget) => {
    if (!sessionCatalogOutboxRuntime) {
      throw new Error(t('navigation.catalog.authNotReadyEdit'));
    }
    return await sessionCatalogOutboxRuntime.openWorkspace(
      route ?? workspaceRequestTarget(workspaceId),
      );
  }, [sessionCatalogOutboxRuntime, workspaceRequestTarget]);

  const readCatalogOutbox = useCallback((workspaceId: string) => {
    if (!sessionCatalogOutboxSnapshot) return null;
    const key = sessionCatalogOutboxScopeKey(workspaceId);
    return sessionCatalogOutboxSnapshot.get(key)?.outbox ?? null;
  }, [sessionCatalogOutboxSnapshot]);

  const catalogReadVersionFor = useCallback((workspaceId: string) => {
    let latest: CatalogBranchState | undefined;
    for (const [key, branch] of branchesRef.current) {
      if (key.startsWith(`${workspaceId}:`) && branch.revision
        && (latest === undefined || (branch.catalog_revision ?? 0) > (latest.catalog_revision ?? 0))) latest = branch;
    }
    return { minimumCatalogRevision: latest?.catalog_revision ?? 0, knownRevision: latest?.revision };
  }, []);

  const catalogRevisionFor = useCallback(async (workspaceId: string): Promise<number> => {
    const known = catalogReadVersionFor(workspaceId);
    if (known.knownRevision !== undefined) return known.minimumCatalogRevision;
    const catalog = await fetchSessionCatalogSnapshot(
      apiPort,
      workspaceRequestTarget(workspaceId),
    );
    return catalog.catalog_revision;
  }, [apiPort, catalogReadVersionFor, workspaceRequestTarget]);

  const confirmedNodeFor = useCallback((workspaceId: string, nodeId: string) => {
    const prefix = `${workspaceId}:`;
    const matches = [...branchesRef.current.entries()]
      .filter(([key]) => key.startsWith(prefix))
      .flatMap(([, branch]) => branch.items)
      .filter((node) => node.node_id === nodeId);
    if (matches.length === 0) {
      throw new Error(t('navigation.catalog.confirmedNodeMissing', workspaceId, nodeId));
    }
    const node = matches[0];
    if (matches.some((item) => item.node_revision !== node.node_revision)) {
      throw new Error(t('navigation.catalog.nodeRevisionConflict', nodeId));
    }
    return node;
  }, []);

  const submitCatalogIntent = useCallback(async (
    workspaceId: string,
    intent: CatalogOutboxIntent,
    options: { expectedRevision?: number | null; baseRevision?: number },
  ) => {
    if (!sessionCatalogOutboxRuntime) {
      throw new Error(t('navigation.catalog.authNotReadyEdit'));
    }
    await openCatalogOutbox(workspaceId);
    const baseCatalogRevision = options.baseRevision ?? await catalogRevisionFor(workspaceId);
    const intentOptions = {
      baseCatalogRevision,
      ...(options.expectedRevision === undefined
        ? {}
        : { expectedRevision: options.expectedRevision }),
    };
    const submitted = await sessionCatalogOutboxRuntime.submit(
      workspaceRequestTarget(workspaceId),
        intent,
      intentOptions,
    );
    return submitted;
  }, [catalogRevisionFor, openCatalogOutbox, sessionCatalogOutboxRuntime, workspaceRequestTarget]);

  const refreshNavigation = useCallback(async () => {
    const requestId = navigationRequestRef.current + 1;
    navigationRequestRef.current = requestId;
    try {
      const next = await getWorkspaceNavigation(apiPort);
      publishNavigation(requestId, next);
      return next;
    } catch (error) {
      if (navigationRequestRef.current === requestId) {
        setNavigationError(error instanceof Error ? error : new Error(errorMessage(error)));
      }
      throw error;
    }
  }, [apiPort, publishNavigation]);

  const readCatalogBranch = useCallback(async (
    workspaceId: string,
    parentNodeId?: string | null,
    append = false,
    confirmedRead: { minimumCatalogRevision?: number; knownRevision?: string; signal?: AbortSignal; refreshRoot?: boolean; route?: GatewayWorkspaceRequestTarget; requiredChildId?: string } = {},
  ): Promise<SessionCatalogPage | undefined> => {
    confirmedRead.signal?.throwIfAborted();
    if (sessionCatalogOutboxRuntime) {
      void openCatalogOutbox(workspaceId, confirmedRead.route).catch((error: unknown) => {
        if (isErrorReported(error)) return;
        sessionCatalogOutboxRuntime.reportError(
          t('navigation.catalog.restoreOutboxFailed', workspaceId, errorMessage(error)),
        );
      });
    }
    const outbox = sessionCatalogOutboxRuntime?.getSnapshot().get(sessionCatalogOutboxScopeKey(workspaceId))?.outbox;
    const parent = outbox ? catalogOutboxParentCreation(outbox, parentNodeId ?? null) : null;
    // acceptance 只预留 ID；提交前的子项全部由本地依赖投影，不请求尚不存在的节点。
    if (parent?.createdBy) return undefined;
    parentNodeId = parent?.parentNodeId ?? parentNodeId;
    const key = branchKey(workspaceId, parentNodeId);
    const target = confirmedRead.route ?? workspaceRequestTarget(workspaceId);
    const refreshRoot = confirmedRead.refreshRoot && parentNodeId == null;
    const requiredChildId = confirmedRead.requiredChildId;
    const requestKey = `${key}:${target.gateway_connection_id ?? ""}:${append ? "append" : "replace"}`
      + `:confirmed:${confirmedRead.minimumCatalogRevision ?? 0}`
      + `:projection:${confirmedRead.knownRevision ?? ""}`
      + `:child:${requiredChildId ?? ""}`
      + (refreshRoot ? ":refresh" : "");
    const inFlight = branchInFlightRequestsRef.current.get(requestKey);
    if (inFlight) {
      return inFlight;
    }
    // 同一 owner 移除后可重新登记，请求编号不能随分支 Map 清理而复用。
    const requestId = ++branchRequestSequenceRef.current;
    branchRequestRefs.current.set(key, requestId);
    const current = branchesRef.current.get(key);
    const continueFromCursor = !!current?.cursor && !current.staleCursor && (append
      || (requiredChildId !== undefined && current.catalog_revision === confirmedRead.minimumCatalogRevision
        && current.revision === confirmedRead.knownRevision));
    const requiredCount = (current?.items.length ?? 0) + (append && !continueFromCursor ? 1 : 0);
    updateBranches((previous) => {
      const next = new Map(previous);
      next.set(key, {
        revision: current?.revision ?? "",
        ...(current?.catalog_revision === undefined
          ? {}
          : { catalog_revision: current.catalog_revision }),
        parent_node_id: parentNodeId ?? null,
        items: current?.items ?? [],
        cursor: current?.cursor ?? null,
        staleCursor: current?.staleCursor,
        total: current?.total ?? 0,
        consistency_warning: current?.consistency_warning ?? null,
        sync: current?.sync,
        loading: true,
        error: null,
      });
      return next;
    });
    const request = (async () => {
      try {
        let page: SessionCatalogPage;
        const items = continueFromCursor ? [...(current?.items ?? [])] : [];
        const visitedCursors = new Set<string>();
        let cursor = continueFromCursor ? current?.cursor ?? null : null;
        let revision = continueFromCursor ? current?.revision : undefined;
        let foundChild = requiredChildId === undefined || items.some(item => item.node_id === requiredChildId);
        while (true) {
          for (let attempt = 0; ; attempt += 1) {
            try {
              confirmedRead.signal?.throwIfAborted();
              page = refreshRoot && cursor === null ? await refreshSessionCatalog(
                apiPort,
                target,
                { signal: confirmedRead.signal, knownRevision: confirmedRead.knownRevision,
                  minimumCatalogRevision: Math.max(confirmedRead.minimumCatalogRevision ?? 0, branchesRef.current.get(key)?.catalog_revision ?? 0) },
              ) : await listSessionCatalogChildren(
                apiPort,
                target,
                parentNodeId,
                cursor,
                { signal: confirmedRead.signal, knownRevision: confirmedRead.knownRevision,
                  minimumCatalogRevision: Math.max(confirmedRead.minimumCatalogRevision ?? 0, branchesRef.current.get(key)?.catalog_revision ?? 0) },
              );
              break;
            } catch (error) {
              if (confirmedRead.signal?.aborted
                || attempt >= CATALOG_RETRY_LIMIT - 1 || !isRetryableCatalogError(error)) {
                throw error;
              }
              await catalogRetryDelay(attempt);
            }
          }
          confirmedRead.signal?.throwIfAborted();
          if (branchRequestRefs.current.get(key) !== requestId) return undefined;
          const minimumRevision = Math.max(
            confirmedRead.minimumCatalogRevision ?? 0,
            branchesRef.current.get(key)?.catalog_revision ?? 0,
          );
          if (!Number.isSafeInteger(page.catalog_revision) || page.catalog_revision < minimumRevision) {
            throw new Error(t('navigation.catalog.branchRevisionBehind', workspaceId, parentNodeId ?? "root", page.catalog_revision, minimumRevision));
          }
          if (revision !== undefined && revision !== page.revision) {
            throw new Error(t('navigation.catalog.pageRevisionMismatch', workspaceId, parentNodeId ?? "root"));
          }
          revision = page.revision;
          items.push(...page.items);
          foundChild ||= page.items.some(item => item.node_id === requiredChildId);
          // 整批对账保留已加载的分页深度，展开下一层不能丢掉父分支刚定位的节点。
          if ((append && continueFromCursor) || !page.cursor || (foundChild && items.length >= requiredCount)) break;
          if (visitedCursors.has(page.cursor)) {
            throw new Error(t('navigation.catalog.cursorCycle', workspaceId, page.cursor));
          }
          visitedCursors.add(page.cursor);
          cursor = page.cursor;
        }
        return { ...page, items };
      } catch (error) {
        if (branchRequestRefs.current.get(key) !== requestId) {
          throw new CatalogReadSupersededError(t('navigation.catalog.branchRefreshSuperseded', workspaceId, parentNodeId ?? "root"));
        }
        throw error;
      }
    })();
    trackInFlightRequest(branchInFlightRequestsRef.current, requestKey, request);
    return request;
  }, [apiPort, openCatalogOutbox, sessionCatalogOutboxRuntime, updateBranches, workspaceRequestTarget]);

  const pruneOutboxAfterBranchRefresh = useCallback(async (
    workspaceId: string,
    pages: readonly SessionCatalogPage[],
    operationIds?: readonly string[],
    route?: GatewayWorkspaceRequestTarget,
  ) => {
    if (!sessionCatalogOutboxRuntime
      || pages.length === 0 || operationIds?.length === 0) return;
    const handle = await openCatalogOutbox(workspaceId, route);
    const operations = handle.driver.current().operations;
    const selectedIds = new Set(operationIds ?? operations.map(
      (operation) => operation.client_operation_id,
    ));
    const minimumRevision = Math.min(...pages.map((page) => {
      if (!Number.isSafeInteger(page.catalog_revision) || page.catalog_revision < 0) {
        throw new Error(t('navigation.catalog.branchRevisionMissing', handle.gatewayWorkspaceId));
      }
      return page.catalog_revision;
    }));
    const maximumRevision = Math.max(...pages.map((page) => page.catalog_revision));
    const pruneableOperationIds = operations
      .filter((operation) => selectedIds.has(operation.client_operation_id)
        && operation.state === "committed"
        && operation.committed_catalog_revision !== null
        && operation.committed_catalog_revision <= minimumRevision)
      .map((operation) => operation.client_operation_id);
    if (pruneableOperationIds.length > 0) {
      // 成功对账可以先于 React 提交清理回执；清理前冻结映射，不能等消失的下一份 snapshot。
      const outbox = handle.driver.current();
      setExpandedIds((previous) => migrateCatalogExpandedIds(previous, workspaceId, outbox));
      await handle.driver.prune(maximumRevision, pruneableOperationIds);
    }
  }, [openCatalogOutbox, sessionCatalogOutboxRuntime]);

  const reconcileCatalogBranches = useCallback(async (
    workspaceId: string,
    parentNodeIds: Array<string | null>,
    operationIds?: readonly string[],
    confirmedRead: {
      minimumCatalogRevision?: number;
      knownRevision?: string;
      signal?: AbortSignal;
      visibleParentIds?: ReadonlySet<string>;
      refreshRoot?: boolean;
      appendParentNodeId?: string | null;
      additionalParentNodeIds?: readonly (string | null)[];
      reuseConfirmedBranches?: boolean;
      revealPath?: ReadonlyMap<string | null, string | undefined>;
      route?: GatewayWorkspaceRequestTarget;
    } = {},
  ) => {
    for (let attempt = 0; ; attempt += 1) {
      const removed = new Map<string, number>();
      const readableParents = [...new Set(parentNodeIds)].filter((parentNodeId) => {
        if (parentNodeId === null || !confirmedRead.visibleParentIds
          || confirmedRead.visibleParentIds.has(parentNodeId)) return true;
        const key = branchKey(workspaceId, parentNodeId);
        const requestId = ++branchRequestSequenceRef.current;
        // 权威节点集已撤销该可见分支；旧在途页不得把缓存重新写回来。
        branchRequestRefs.current.set(key, requestId);
        removed.set(key, requestId);
        return false;
      });
      const results = await Promise.all(readableParents.map(async (parentNodeId) => {
        const key = branchKey(workspaceId, parentNodeId);
        const cached = branchesRef.current.get(key);
        const requiredChildId = confirmedRead.revealPath?.get(parentNodeId);
        if (confirmedRead.reuseConfirmedBranches
          && !confirmedRead.additionalParentNodeIds?.includes(parentNodeId)
          && confirmedRead.minimumCatalogRevision !== undefined
          && cached !== undefined
          && cached.catalog_revision === confirmedRead.minimumCatalogRevision
          && (confirmedRead.knownRevision === undefined || cached.revision === confirmedRead.knownRevision)
          && (requiredChildId === undefined || cached.items.some(item => item.node_id === requiredChildId))
          && !cached.loading && cached.error === null) {
          return {
            key, requestId: branchRequestRefs.current.get(key), parentNodeId,
            page: { ...cached, catalog_revision: confirmedRead.minimumCatalogRevision }, error: null,
          };
        }
        const request = readCatalogBranch(
          workspaceId, parentNodeId,
          confirmedRead.appendParentNodeId !== undefined && confirmedRead.appendParentNodeId === parentNodeId,
          { ...confirmedRead, requiredChildId },
        );
        const requestId = branchRequestRefs.current.get(key);
        try {
          const page = await request;
          if (!page) throw new CatalogReadSupersededError(t('navigation.catalog.branchRefreshSuperseded', workspaceId, parentNodeId ?? "root"));
          return { key, requestId, parentNodeId, page, error: null };
        } catch (error) {
          return { key, requestId, parentNodeId, page: null, error };
        }
      }));
      const assertCurrentBatch = () => {
        confirmedRead.signal?.throwIfAborted();
        if (!results.some(result => result.error instanceof CatalogReadSupersededError
          || branchRequestRefs.current.get(result.key) !== result.requestId)
          && ![...removed].some(([key, requestId]) => branchRequestRefs.current.get(key) !== requestId)) return;

        // 分支打包提交。任一分支失去发布权时，只结束仍归本批次的加载状态。
        updateBranches(previous => {
          const next = new Map(previous);
          for (const { key, requestId } of results) {
            const branch = previous.get(key);
            if (branch?.loading && branchRequestRefs.current.get(key) === requestId) {
              next.set(key, { ...branch, loading: false });
            }
          }
          return next;
        });
        throw new CatalogReadSupersededError(t('navigation.catalog.workspaceRefreshSuperseded', workspaceId));
      };
      assertCurrentBatch();
      const causes = results.flatMap<unknown>((result) => result.error === null ? [] : [result.error]);
      const errors = results.flatMap((result) => result.error === null ? [] : [`${result.parentNodeId ?? "root"}: ${errorMessage(result.error)}`]);
      const pages = results.flatMap((result) => result.page === null ? [] : [result.page]);
      if (pages.some((page) => !Number.isSafeInteger(page.catalog_revision)
        || page.catalog_revision < (confirmedRead.minimumCatalogRevision ?? 0))) {
        errors.push(t('navigation.catalog.authoritativeRevisionBehind'));
      }
      const missingParents = results.filter(({ parentNodeId, error }) => parentNodeId !== null
        && error instanceof HttpRequestError && error.status === 404
        && error.path.startsWith("/api/v1/session-catalog/children?")
        && new URLSearchParams(error.path.split("?")[1]).get("parent_node_id") === parentNodeId);
      const mixedRevisions = new Set(pages.map((page) => page.revision)).size > 1;
      if (mixedRevisions || missingParents.length > 0) {
        const maximumRevision = Math.max(confirmedRead.minimumCatalogRevision ?? 0,
          ...pages.map(page => page.catalog_revision));
        // 仅缺失父分支的精确 404 可进入撤销确认；其它读取、版本或取消错误仍直接失败。
        if (errors.length === missingParents.length && attempt < CATALOG_RETRY_LIMIT - 1) {
          let latest: SessionCatalogExport | undefined;
          try {
            latest = await getSessionCatalogExport(apiPort, confirmedRead.route ?? workspaceRequestTarget(workspaceId), {
              signal: confirmedRead.signal, minimumCatalogRevision: maximumRevision, knownRevision: confirmedRead.knownRevision,
              nodeIds: parentNodeIds.filter((nodeId): nodeId is string => nodeId !== null),
            });
          } catch (error) {
            errors.push(t('navigation.catalog.confirmAdvanceFailed', errorMessage(error)));
            causes.push(error);
          }
          assertCurrentBatch();
          if (latest) {
            if (!Number.isSafeInteger(latest.catalog_revision) || latest.catalog_revision < maximumRevision) {
              errors.push(t('navigation.catalog.fullRevisionBehind', latest.catalog_revision, maximumRevision));
            } else if (latest.catalog_revision > (confirmedRead.minimumCatalogRevision ?? 0)
              && missingParents.every(result => !latest.items.some(node => node.node_id === result.parentNodeId))) {
              // 新快照须同时确认推进及全部 404 父节点已撤销；旧页整批作废，不提前 prune。
              confirmedRead = { ...confirmedRead, minimumCatalogRevision: latest.catalog_revision,
                knownRevision: latest.revision,
                visibleParentIds: new Set(latest.items.map(node => node.node_id)) };
              continue;
            }
          }
        }
        if (mixedRevisions) errors.push(t('navigation.catalog.authoritativeRevisionMismatch', results.filter(result => result.page)
          .map(result => `${result.parentNodeId ?? "root"}=${result.page!.catalog_revision}`).join(", ")));
      }
      if (errors.length > 0) {
        const message = t('navigation.catalog.rereadFailed', errors.join(t('navigation.errorSeparator')));
        const failure = new AggregateError(causes, message);
        updateBranches((previous) => {
          const next = new Map(previous);
          for (const result of results) {
            if (branchRequestRefs.current.get(result.key) !== result.requestId) continue;
            next.set(result.key, branchFailureState(next.get(result.key), result.parentNodeId, failure));
          }
          return next;
        });
        throw failure;
      }
      // 同一批权威页一次进入现有 confirmed，避免外部移动被投影为两处不同 revision 的节点。
      updateBranches((previous) => {
        const next = new Map(previous);
        for (const key of removed.keys()) next.delete(key);
        for (const result of results) {
          if (result.page) next.set(result.key, { ...result.page, loading: false, error: null });
        }
        for (const result of results) {
          if (result.page) updateParentNodeChildFlag(next, workspaceId, result.parentNodeId, result.page.total > 0);
        }
        return next;
      });
      await pruneOutboxAfterBranchRefresh(workspaceId, pages, operationIds, confirmedRead.route);
      return pages;
    }
  }, [apiPort, readCatalogBranch, pruneOutboxAfterBranchRefresh, updateBranches, workspaceRequestTarget]);

  const refreshCatalogWorkspace = useCallback(async (
    workspaceId: string,
    options: {
      additionalParentNodeIds?: readonly (string | null)[];
      operationIds?: readonly string[];
      forceRoot?: boolean;
      outbox?: CatalogOutbox;
      minimumCatalogRevision?: number;
      knownRevision?: string;
      refreshRoot?: boolean;
      appendParentNodeId?: string | null;
      reuseConfirmedBranches?: boolean;
      revealPath?: ReadonlyMap<string | null, string | undefined>;
      route?: GatewayWorkspaceRequestTarget;
    } = {},
  ) => {
    const target = options.route ?? workspaceRequestTarget(workspaceId);
    const lifetime = workspaceReadControllersRef.current.get(workspaceId);
    if (!lifetime || lifetime.signal.aborted) {
      throw new CatalogReadSupersededError(t('navigation.catalog.workspaceReadOwnerReleased', workspaceId));
    }
    // 读取可以被展开、定位和实时对账复用，生命周期由工作区持有。
    const signal = lifetime.signal;
    const parentNodeIds = new Set<string | null>();
    const scopedSnapshotKey = sessionCatalogOutboxScopeKey(workspaceId);
    const currentOutbox = options.outbox ?? (scopedSnapshotKey
      ? sessionCatalogOutboxRuntime?.getSnapshot().get(scopedSnapshotKey)?.outbox
      : null);
    const terminalOperations = (options.revealPath ? [] : currentOutbox?.operations.filter(
      catalogOutboxOperationIsTerminal,
    )) ?? [];
    const operationIds = options.operationIds
      ?? terminalOperations.map((operation) => operation.client_operation_id);
    const targetNodeIds = new Set<string>();
    const createdParentOperationIds = new Set<string>();
    for (const operation of terminalOperations) {
      if (operation.target_node_id) targetNodeIds.add(operation.target_node_id);
      if (operation.kind === "create_folder" && operation.created_by_operation_id !== null) {
        createdParentOperationIds.add(operation.created_by_operation_id);
      }
    }
    const targetParentsByNodeId = new Map<string, (string | null)[]>();
    for (const [key, branch] of branchesRef.current.entries()) {
      if (options.revealPath || !key.startsWith(`${workspaceId}:`)) continue;
      parentNodeIds.add(branch.parent_node_id ?? null);
      if (targetNodeIds.size === 0) continue;
      const unresolvedTargets = new Set(targetNodeIds);
      for (const node of branch.items) {
        if (!unresolvedTargets.delete(node.node_id)) continue;
        const parents = targetParentsByNodeId.get(node.node_id) ?? [];
        parents.push(node.parent_node_id ?? null);
        targetParentsByNodeId.set(node.node_id, parents);
        if (unresolvedTargets.size === 0) break;
      }
    }
    for (const parentNodeId of options.additionalParentNodeIds ?? []) {
      parentNodeIds.add(parentNodeId);
    }
    for (const parentNodeId of options.revealPath?.keys() ?? []) {
      parentNodeIds.add(parentNodeId);
    }
    const createdParentByOperationId = currentOutbox && createdParentOperationIds.size > 0
      ? new Map(currentOutbox.operations
        .filter((operation) => createdParentOperationIds.has(operation.client_operation_id))
        .map((operation) => [operation.client_operation_id, operation] as const))
      : null;
    for (const operation of terminalOperations) {
      if (operation.kind === "create_folder") {
        const createdParent = operation.created_by_operation_id === null
          ? undefined
          : createdParentByOperationId?.get(operation.created_by_operation_id);
        if (operation.created_by_operation_id === null) parentNodeIds.add(operation.parent_node_id);
        else if (createdParent?.created_node_id) parentNodeIds.add(createdParent.created_node_id);
      }
      if (operation.target_node_id) {
        for (const parentNodeId of targetParentsByNodeId.get(operation.target_node_id) ?? []) {
          parentNodeIds.add(parentNodeId);
        }
      }
      if (operation.kind === "move_node") {
        parentNodeIds.add(operation.parent_node_id);
        for (const source of operation.placement?.sources ?? []) parentNodeIds.add(source.parent_node_id);
      }
    }
    const hasTerminalOutboxOperation = terminalOperations.length > 0;
    if (options.forceRoot || hasTerminalOutboxOperation
      || operationIds.length > 0
      || workspaceId === activeWorkspaceId || parentNodeIds.size > 0) {
      parentNodeIds.add(null);
    }
    // 失败创建及其子项没有后端父分支；原创建引用只在 committed 后转成 canonical 键。
    if (currentOutbox) {
      for (const parentNodeId of [...parentNodeIds]) {
        const parent = catalogOutboxParentCreation(currentOutbox, parentNodeId);
        if (!parent) continue;
        parentNodeIds.delete(parentNodeId);
        if (parent.createdBy === null) parentNodeIds.add(parent.parentNodeId);
      }
    }
    const refreshKey = `${workspaceId}\u0000${target.gateway_connection_id ?? ""}\u0000${options.forceRoot ? "root" : ""}\u0000`
      + [...operationIds].sort().join("\u0001")
      + `\u0000${options.minimumCatalogRevision ?? "current"}\u0000${options.refreshRoot ? "refresh" : ""}`
      + `\u0000${options.knownRevision ?? "current"}`
      + `\u0000${[...parentNodeIds].map((id) => id ?? "root").sort().join("\u0001")}`
      + `\u0000${options.appendParentNodeId === undefined ? "replace" : `append:${options.appendParentNodeId ?? "root"}`}`
      + `\u0000${options.reuseConfirmedBranches ? [...(options.additionalParentNodeIds ?? [])].map((id) => id ?? "root").sort().join("\u0001") : "all"}`
      + `\u0000${options.revealPath ? JSON.stringify([...options.revealPath]) : ""}`;
    const inFlight = catalogRefreshInFlightRef.current.get(refreshKey);
    if (inFlight) return await inFlight;
    const rootKey = branchKey(workspaceId, null);
    const rootRequestId = branchRequestRefs.current.get(rootKey);
    const request = (async () => {
      const known = catalogReadVersionFor(workspaceId);
      let knownRevision = options.minimumCatalogRevision !== undefined
        && options.minimumCatalogRevision < known.minimumCatalogRevision
        ? known.knownRevision : options.knownRevision ?? known.knownRevision;
      let minimumCatalogRevision = Math.max(options.minimumCatalogRevision ?? 0,
        known.minimumCatalogRevision,
        ...(currentOutbox?.operations.filter(operation => operation.state === "committed")
          .map(operation => operation.committed_catalog_revision ?? 0) ?? []));
      let visibleParentIds: ReadonlySet<string> | undefined;
      // breadcrumb 已确认同版本的祖先。其它分支只有在已持有同一版本时才能复用该确认。
      const hasCurrentBreadcrumb = options.revealPath && options.knownRevision !== undefined
        && options.minimumCatalogRevision === minimumCatalogRevision
        && (known.minimumCatalogRevision !== minimumCatalogRevision || known.knownRevision === undefined
          || known.knownRevision === options.knownRevision);
      const nonRootParents = [...parentNodeIds].filter((nodeId): nodeId is string => nodeId !== null);
      if (nonRootParents.some(parentNodeId => {
        if (hasCurrentBreadcrumb && options.revealPath?.has(parentNodeId)) return false;
        if (!options.revealPath) return true;
        const cached = branchesRef.current.get(branchKey(workspaceId, parentNodeId));
        return cached?.catalog_revision !== minimumCatalogRevision || cached.revision !== knownRevision;
      })) {
        const catalog = await getSessionCatalogExport(apiPort, target, {
          signal, minimumCatalogRevision, knownRevision, nodeIds: nonRootParents,
        });
        signal.throwIfAborted();
        const floor = Math.max(minimumCatalogRevision, ...[...branchesRef.current.entries()]
          .filter(([key]) => key.startsWith(`${workspaceId}:`))
          .map(([, branch]) => branch.catalog_revision ?? 0));
        if (!Number.isSafeInteger(catalog.catalog_revision) || catalog.catalog_revision < floor) {
          throw new Error(t('navigation.catalog.fullRevisionBehind', catalog.catalog_revision, floor));
        }
        minimumCatalogRevision = catalog.catalog_revision;
        knownRevision = catalog.revision;
        visibleParentIds = new Set(catalog.items.map((node) => node.node_id));
      }
      return await reconcileCatalogBranches(workspaceId, [...parentNodeIds], operationIds, {
        ...options, route: target, signal, minimumCatalogRevision, knownRevision, visibleParentIds,
      });
    })().catch((error: unknown) => {
      signal.throwIfAborted();
      if (error instanceof CatalogReadSupersededError) throw error;
      if (branchRequestRefs.current.get(rootKey) === rootRequestId) {
        updateBranches((previous) => {
          const next = new Map(previous);
          next.set(rootKey, branchFailureState(next.get(rootKey), null, error));
          return next;
        });
      }
      throw error;
    });
    catalogRefreshInFlightRef.current.set(refreshKey, request);
    try {
      return await request;
    } finally {
      if (catalogRefreshInFlightRef.current.get(refreshKey) === request) {
        catalogRefreshInFlightRef.current.delete(refreshKey);
      }
    }
  }, [
    activeWorkspaceId,
    apiPort,
    catalogReadVersionFor,
    reconcileCatalogBranches,
    sessionCatalogOutboxRuntime,
    updateBranches,
    workspaceRequestTarget,
  ]);

  const loadBranch = useCallback(async (
    workspaceId: string,
    parentNodeId?: string | null,
    append = false,
    minimumCatalogRevision?: number,
    signal?: AbortSignal,
    route?: GatewayWorkspaceRequestTarget,
  ): Promise<SessionCatalogPage | undefined> => {
    const outbox = readCatalogOutbox(workspaceId);
    const parent = outbox ? catalogOutboxParentCreation(outbox, parentNodeId ?? null) : null;
    if (parent?.createdBy) return undefined;
    const resolvedParent = parent?.parentNodeId ?? parentNodeId ?? null;
    try {
      signal?.throwIfAborted();
      const pages = await refreshCatalogWorkspace(workspaceId, {
        additionalParentNodeIds: [resolvedParent], reuseConfirmedBranches: true, minimumCatalogRevision, route,
        ...(append ? { appendParentNodeId: resolvedParent } : {}),
      });
      signal?.throwIfAborted();
      return pages.find((page) => page.parent_node_id === resolvedParent);
    } catch (error) {
      // 旧的展开/定位请求已失去发布权，不把它的失败覆盖到更新的 confirmed。
      if (error instanceof CatalogReadSupersededError) return undefined;
      throw error;
    }
  }, [readCatalogOutbox, refreshCatalogWorkspace]);

  failureRefreshRef.current = async (workspaceTarget, outbox, minimumCatalogRevision, signal) => {
    const workspaceId = gatewayWorkspaceKey(workspaceTarget);
    const floor = Math.max(minimumCatalogRevision, catalogReadVersionFor(workspaceId).minimumCatalogRevision);
    const catalog = await fetchSessionCatalogSnapshot(apiPort, workspaceTarget, { signal, minimumCatalogRevision: floor });
    if (signal.aborted) throw new Error(t('navigation.catalog.failureReconcileCancelled'));
    if (catalog.catalog_revision < floor) {
      throw new Error(t('navigation.catalog.snapshotBehind', catalog.catalog_revision, floor));
    }
    await refreshCatalogWorkspace(workspaceId, {
      outbox, forceRoot: true, route: workspaceTarget,
      minimumCatalogRevision: catalog.catalog_revision,
      knownRevision: catalog.projection_revision ?? undefined,
    });
    if (signal.aborted) throw new Error(t('navigation.catalog.confirmedRefreshCancelled'));
    // 目录事件也使原 breadcrumb 和搜索视图失效，业务结果仍由原 API 提供。
    currentSessionRevealKeyRef.current = null;
    currentSessionRevealRequestRef.current += 1;
    setCatalogViewVersion((previous) => previous + 1);
  };

  applySessionInsertionRef.current = async (target, snapshot, signal) => {
    const update = snapshot.node_update;
    const insertion = update ?? snapshot.session_insertion;
    const revision = snapshot.projection_revision;
    if (!insertion || !revision) return false;
    signal.throwIfAborted();
    const workspaceId = gatewayWorkspaceKey(target);
    const version = snapshot.catalog_revision;
    const { node, index } = insertion;
    const parent = node.parent_node_id ?? null;
    const source = update?.replace_existing ? update.previous_parent_node_id ?? null : parent;
    const affected = new Map([[branchKey(workspaceId, parent), parent], [branchKey(workspaceId, source), source]]);
    const paged: (string | null)[] = [];
    for (const [key, branchParent] of affected) {
      const cached = branchesRef.current.get(key);
      if (!cached) continue;
      if (cached.error || cached.loading || cached.catalog_revision === undefined || cached.catalog_revision < version - 1) return false;
      if (cached.catalog_revision !== version - 1) continue;
      if (cached.cursor) {
        paged.push(branchParent);
        continue;
      }
      const present = cached.items.some(item => item.node_id === node.node_id);
      if (cached.total !== cached.items.length || present !== Boolean(update?.replace_existing && branchParent === source)
        || (branchParent === parent && (!Number.isSafeInteger(index) || index < 0 || index > cached.items.length - Number(present)))) return false;
    }
    if (paged.length) {
      const pages = await reconcileCatalogBranches(workspaceId, paged, [], {
        signal, route: target, minimumCatalogRevision: version, knownRevision: revision,
      });
      if (pages.length !== paged.length || pages.some(page => page.catalog_revision !== version)) return false;
    }
    signal.throwIfAborted();
    updateBranches(previous => {
      const next = new Map(previous);
      for (const [branchId, branch] of previous) {
        if (!branchId.startsWith(`${workspaceId}:`) || branch.catalog_revision !== version - 1
          || branch.loading || branch.error) continue;
        if (affected.has(branchId)) {
          const items = branch.items.filter(item => item.node_id !== node.node_id);
          if (affected.get(branchId) === parent) items.splice(index, 0, node);
          next.set(branchId, { ...branch, items, total: items.length, catalog_revision: version, revision });
        } else {
          next.set(branchId, {
            ...branch, catalog_revision: version, revision,
            staleCursor: branch.cursor ? true : undefined,
          });
        }
      }
      if (update) {
        for (const item of update.parents) updateParentNodeChildFlag(next, workspaceId, item.node_id, item.has_children, version);
      } else updateParentNodeChildFlag(next, workspaceId, parent, true, version);
      return next;
    });
    if (update && !update.replace_existing) {
      const pendingKey = `catalog:${workspaceId}:${update.operation_id}`;
      setExpandedIds(previous => {
        if (!previous.has(pendingKey)) return previous;
        const next = new Set(previous);
        next.delete(pendingKey);
        next.add(`catalog:${workspaceId}:${node.node_id}`);
        return next;
      });
    }
    if (searchOpen) {
      setCatalogViewVersion(previous => previous + 1);
    }
    return true;
  };

  useEffect(() => {
    if (!sessionCatalogOutboxRuntime) return;
    const controllers = new Set<AbortController>();
    let active = true;
    const owner: SessionCatalogFailureOwner = {
      async applySessionInsertion(target, snapshot, signal) {
        return active && !!applySessionInsertionRef.current
          && await applySessionInsertionRef.current(target, snapshot, signal);
      },
      async refresh(...args) {
        if (!active || !failureRefreshRef.current) throw new Error(t('navigation.catalog.confirmedOwnerLeft'));
        const controller = new AbortController();
        controllers.add(controller);
        const signal = args[3];
        const abort = () => controller.abort();
        signal.addEventListener("abort", abort, { once: true });
        if (signal.aborted) abort();
        try {
          await failureRefreshRef.current(args[0], args[1], args[2], controller.signal);
        } finally {
          controllers.delete(controller);
          signal.removeEventListener("abort", abort);
        }
      },
      waitForProjection(signal) {
        return new Promise<void>((resolve, reject) => {
          const finish = (error?: Error) => {
            projectionWaitersRef.current.delete(check);
            signal.removeEventListener("abort", check);
            if (error) reject(error);
            else resolve();
          };
          const check = () => {
            if (!active || signal.aborted) {
              finish(new Error(t('navigation.catalog.projectionWaitCancelled')));
              return;
            }
            const commit = projectionCommitRef.current;
            if (commit?.branches === branchesRef.current
              && commit.snapshot === sessionCatalogOutboxRuntime.getSnapshot()) finish();
          };
          projectionWaitersRef.current.add(check);
          signal.addEventListener("abort", check, { once: true });
          check();
        });
      },
    };
    const unregister = sessionCatalogOutboxRuntime.registerFailureOwner(owner);
    return () => {
      active = false;
      unregister();
      for (const controller of controllers) controller.abort();
      for (const check of [...projectionWaitersRef.current]) check();
    };
  }, [sessionCatalogOutboxRuntime]);

  const refreshResourceTree = useCallback(async () => {
    if (activeWorkspaceId && sessionCatalogOutboxRuntime) {
      void openCatalogOutbox(activeWorkspaceId).catch((error: unknown) => {
        if (isErrorReported(error)) return;
        sessionCatalogOutboxRuntime.reportError(
          t('navigation.catalog.restoreOutboxFailed', activeWorkspaceId, errorMessage(error)),
        );
      });
    }
    const navigationPromise = refreshNavigation();
    const catalogPromise = activeWorkspaceId
      ? refreshCatalogWorkspace(activeWorkspaceId, { forceRoot: true, refreshRoot: true })
      : Promise.resolve();
    const [nextNavigation] = await Promise.all([
      navigationPromise,
      catalogPromise,
    ]);
    return nextNavigation;
  }, [
    activeWorkspaceId,
    openCatalogOutbox,
    refreshCatalogWorkspace,
    refreshNavigation,
    sessionCatalogOutboxRuntime,
  ]);

  const toggleExpanded = useCallback((
    id: string,
    workspaceId?: string,
    parentNodeId?: string | null,
  ) => {
    const isExpanded = expandedIds.has(id);
    setExpandedIds((previous) => {
      const next = new Set(previous);
      if (next.has(id)) {
        next.delete(id);
      } else {
        next.add(id);
      }
      return next;
    });
    if (!isExpanded && workspaceId) {
      const key = branchKey(workspaceId, parentNodeId);
      if (!branchesRef.current.has(key)) {
        void loadBranch(workspaceId, parentNodeId).catch(() => {
          // loadBranch 已把错误保存在对应工作区分支中，由该分支提供恢复入口。
        });
      }
    }
  }, [expandedIds, loadBranch]);

  const collapseAll = useCallback(() => setExpandedIds(new Set()), []);

  const createWorkspaceFolder = useCallback(async (
    name: string,
    parentNodeId?: string | null,
  ) => {
    const requestId = navigationRequestRef.current + 1;
    navigationRequestRef.current = requestId;
    const next = await createWorkspaceNavigationFolder(apiPort, name, parentNodeId);
    publishNavigation(requestId, next);
  }, [apiPort, publishNavigation]);

  const revealSearchResult = useCallback(async (
    workspaceId: string,
    breadcrumbNodeIds: string[],
    targetKind: "folder" | "session",
    options: { minimumCatalogRevision?: number; knownRevision?: string; signal?: AbortSignal; route?: GatewayWorkspaceRequestTarget } = {},
  ) => {
    const idsToExpand = new Set<string>([`workspace:${workspaceId}`]);
    const currentNavigation = navigationRef.current;
    const workspaceRef = currentNavigation?.nodes.find(
      (node) => node.kind === "workspace_ref" && nullableGatewayWorkspaceKey(node.workspace) === workspaceId,
    );
    let navigationParentId = workspaceRef?.parent_node_id ?? null;
    while (navigationParentId) {
      idsToExpand.add(`navigation:${navigationParentId}`);
      navigationParentId = currentNavigation?.nodes.find(
        (node) => node.node_id === navigationParentId,
      )?.parent_node_id ?? null;
    }
    const revealPath = new Map<string | null, string | undefined>();
    let parentNodeId: string | null = null;
    for (const [index, nodeId] of breadcrumbNodeIds.entries()) {
      revealPath.set(parentNodeId, nodeId);
      const isTarget = index === breadcrumbNodeIds.length - 1;
      if (!isTarget || targetKind === "folder") {
        idsToExpand.add(`catalog:${workspaceId}:${nodeId}`);
      }
      parentNodeId = nodeId;
    }
    if (targetKind === "folder" && parentNodeId !== null) revealPath.set(parentNodeId, undefined);

    const { signal, ...readOptions } = options;
    signal?.throwIfAborted();
    if (revealPath.size > 0) {
      const pages = await refreshCatalogWorkspace(workspaceId, { ...readOptions, revealPath, reuseConfirmedBranches: true });
      signal?.throwIfAborted();
      const byParent = new Map(pages.map(page => [page.parent_node_id, page]));
      for (const [parent, child] of revealPath) {
        if (child !== undefined && !byParent.get(parent)?.items.some(item => item.node_id === child)) {
          throw new Error(t('navigation.catalog.revealNodeMissing', workspaceId, child));
        }
      }
    }
    setExpandedIds((previous) => new Set([...previous, ...idsToExpand]));
  }, [refreshCatalogWorkspace]);

  const revealWorkspaceFolder = useCallback((breadcrumbNodeIds: string[]) => {
    setExpandedIds((previous) => {
      const next = new Set(previous);
      for (const nodeId of breadcrumbNodeIds) {
        next.add(`navigation:${nodeId}`);
      }
      return next;
    });
  }, []);

  const undoPlacement = useRef<{ route: string; workspaceId: string; operationId: string; revision: number; parents: (string | null)[] }>();
  const trackCatalogIntent = useCallback((
    workspaceId: string,
    handle: Awaited<ReturnType<SessionCatalogOutboxRuntime["openWorkspace"]>>,
    operationId: string,
    parentNodeIds: Array<string | null>,
    onCommit?: (revision: number) => void,
  ) => {
    if (!sessionCatalogOutboxRuntime) return;
    void (async () => {
      let terminalError: unknown = null;
      try {
        const receipt = await sessionCatalogOutboxRuntime.waitForTerminal(handle, operationId);
        if (receipt.state === "committed" && receipt.committed_catalog_revision !== null) onCommit?.(receipt.committed_catalog_revision);
        const confirmed = sessionCatalogOutboxRuntime.confirmedRevision?.(handle.workspaceTarget);
        if (confirmed != null && receipt.committed_catalog_revision !== null
          && confirmed >= receipt.committed_catalog_revision) return;
      } catch (error: unknown) {
        terminalError = error;
      }
      const currentOperation = handle.driver.current().operations.find(
        (operation) => operation.client_operation_id === operationId,
      );
      const committed = currentOperation?.state === "committed";
      let refreshError: unknown = null;
      try {
        await refreshCatalogWorkspace(workspaceId, {
          additionalParentNodeIds: parentNodeIds,
          operationIds: [operationId],
        });
      } catch (error: unknown) {
        if (!(error instanceof CatalogReadSupersededError)) refreshError = error;
      }
      if (terminalError || refreshError) {
        const status = committed
          ? refreshError
            ? t('navigation.catalog.committedRefreshFailed')
            : t('navigation.catalog.committedConfirmationFailed')
          : refreshError
            ? t('navigation.catalog.unconfirmedRefreshFailed')
            : t('navigation.catalog.unconfirmed');
        const details = [terminalError, refreshError]
          .filter((error): error is unknown => error !== null)
          .map(errorMessage)
          .join(t('navigation.errorSeparator'));
        sessionCatalogOutboxRuntime.reportError(
          t('navigation.catalog.operationError', operationId, status, details),
        );
      }
    })();
  }, [refreshCatalogWorkspace, sessionCatalogOutboxRuntime]);

  const createSessionFolder = useCallback(async (
    workspaceId: string,
    name: string,
    parentFolderId?: string | null,
  ) => {
    const handle = await openCatalogOutbox(workspaceId);
    const parent = catalogOutboxParentCreation(
      handle.driver.current(),
      parentFolderId ?? null,
    );
    const result = await submitCatalogIntent(workspaceId, {
      kind: "create_folder",
      name,
      parentNodeId: parent ? parent.parentNodeId : parentFolderId ?? null,
      parentCreatedByOperationId: parent?.createdBy,
    }, {});
    if ("handle" in result) {
      trackCatalogIntent(workspaceId, result.handle, result.operationId, [parent?.createdBy ? null : parentFolderId ?? null]);
    }
  }, [openCatalogOutbox, submitCatalogIntent, trackCatalogIntent]);

  const renameWorkspaceFolder = useCallback(async (nodeId: string, name: string) => {
    const requestId = navigationRequestRef.current + 1;
    navigationRequestRef.current = requestId;
    const next = await renameWorkspaceNavigationFolder(apiPort, nodeId, name);
    publishNavigation(requestId, next);
  }, [apiPort, publishNavigation]);

  const placeWorkspaceNode = useCallback(async (
    nodeId: string,
    parentNodeId: string | null,
    mode: "before" | "after" | "last",
    targetNodeId?: string,
  ) => {
    const requestId = navigationRequestRef.current + 1;
    navigationRequestRef.current = requestId;
    try {
      const next = await placeWorkspaceNavigationNode(apiPort, {
        node_id: nodeId,
        parent_node_id: parentNodeId,
        mode,
        ...(targetNodeId ? { target_node_id: targetNodeId } : {}),
      });
      publishNavigation(requestId, next);
    } catch (operationError) {
      try {
        await refreshNavigation();
      } catch (reconciliationError) {
        throw new Error(
          t('navigation.workspace.reconcileFailed', errorMessage(operationError), errorMessage(reconciliationError)),
        );
      }
      throw operationError;
    }
  }, [apiPort, publishNavigation, refreshNavigation]);

  const deleteWorkspaceFolder = useCallback(async (nodeId: string) => {
    const requestId = navigationRequestRef.current + 1;
    navigationRequestRef.current = requestId;
    const next = await deleteWorkspaceNavigationFolder(apiPort, nodeId);
    publishNavigation(requestId, next);
  }, [apiPort, publishNavigation]);

  const renameCatalogNode = useCallback(async (
    workspaceId: string,
    folderId: string,
    name: string,
    parentFolderId?: string | null,
    waitForConfirmation = false,
  ) => {
    const node = confirmedNodeFor(workspaceId, folderId);
    const result = await submitCatalogIntent(workspaceId, {
      kind: "rename_node",
      targetNodeId: folderId,
      name,
    }, { expectedRevision: node.node_revision });
    if ("handle" in result) {
      if (waitForConfirmation) {
        await sessionCatalogOutboxRuntime!.waitForTerminal(result.handle, result.operationId);
      } else trackCatalogIntent(workspaceId, result.handle, result.operationId, [parentFolderId ?? null]);
    }
  }, [confirmedNodeFor, submitCatalogIntent, trackCatalogIntent, sessionCatalogOutboxRuntime]);

  const deleteSessionFolder = useCallback(async (
    workspaceId: string,
    folderId: string,
    parentFolderId?: string | null,
    expectedRevision?: number,
  ) => {
    let deletedCurrentSession = false;
    const outboxRuntime = sessionCatalogOutboxRuntime;
    if (!outboxRuntime) {
      throw new Error(t('navigation.catalog.outboxNotReady'));
    }
    const handle = await openCatalogOutbox(workspaceId);
    const node = confirmedNodeFor(workspaceId, folderId);
    if (expectedRevision != null && node.node_revision !== expectedRevision) throw new Error(t("tree.changed"));
    if (workspaceId === currentSessionWorkspaceId && currentSessionId) {
      const breadcrumb = await getSessionCatalogBreadcrumb(
        apiPort,
        workspaceRequestTarget(workspaceId),
        currentSessionId,
        { ...catalogReadVersionFor(workspaceId), minimumCatalogRevision: await catalogRevisionFor(workspaceId) },
      );
      const outbox = handle.driver.current();
      const projected = outbox
        ? projectCatalogBreadcrumb(breadcrumb, buildCatalogProjection({ confirmedNodes: breadcrumb.items, outbox }), currentSessionId)
        : breadcrumb;
      deletedCurrentSession = projected.items.some(
        (item) => item.node_id === folderId,
      );
    }
    const result = await submitCatalogIntent(workspaceId, {
      kind: "delete_folder",
      targetNodeId: folderId,
      recursive: true,
    }, { expectedRevision: node.node_revision });
    const completion = (async () => {
      let terminalError: unknown = null;
      try {
        await outboxRuntime.waitForTerminal(handle, result.operationId);
      } catch (error: unknown) {
        terminalError = error;
      }
      const currentOperation = handle.driver.current().operations.find(
        (operation) => operation.client_operation_id === result.operationId,
      );
      const committed = currentOperation?.state === "committed";
      let refreshError: unknown = null;
      try {
        await refreshCatalogWorkspace(workspaceId, {
          additionalParentNodeIds: [parentFolderId ?? null],
          operationIds: [result.operationId],
        });
      } catch (error: unknown) {
        if (!(error instanceof CatalogReadSupersededError)) refreshError = error;
      }
      if (terminalError || refreshError) {
        const status = committed
          ? refreshError
            ? t('navigation.catalog.committedRefreshFailed')
            : t('navigation.catalog.committedConfirmationFailed')
          : refreshError
            ? t('navigation.catalog.unconfirmedRefreshFailed')
            : t('navigation.catalog.unconfirmed');
        const details = [terminalError, refreshError]
          .filter((error): error is unknown => error !== null)
          .map(errorMessage)
          .join(t('navigation.errorSeparator'));
        outboxRuntime.reportError(
          t('navigation.catalog.operationError', result.operationId, status, details),
        );
        if (terminalError && refreshError) {
          throw new Error(`${errorMessage(terminalError)}；${errorMessage(refreshError)}`);
        }
        throw terminalError ?? refreshError;
      }
      return deletedCurrentSession;
    })();
    return { operationId: result.operationId, completion };
  }, [
    apiPort,
    catalogReadVersionFor,
    catalogRevisionFor,
    confirmedNodeFor,
    currentSessionId,
    currentSessionWorkspaceId,
    openCatalogOutbox,
    refreshCatalogWorkspace,
    sessionCatalogOutboxRuntime,
    submitCatalogIntent,
    workspaceRequestTarget,
  ]);

  const canUndoPlacement = useCallback((workspaceId: string) => {
    const undo = undoPlacement.current;
    return !!undo && undo.workspaceId === workspaceId && undo.route === workspaceRequestKey(workspaceRequestTarget(workspaceId))
      && undo.revision === catalogReadVersionFor(workspaceId).minimumCatalogRevision;
  }, [catalogReadVersionFor, workspaceRequestTarget]);

  const placeCatalogNodes = useCallback(async (
    workspaceId: string, sources: readonly { nodeId: string; parentNodeId: string | null; revision?: number }[],
    parentNodeId: string | null,
    position: NonNullable<CatalogOutboxIntent["placement"]>["position"] = "inside",
    anchor?: string, name?: string, baseRevision?: number,
  ) => {
    const target = workspaceRequestTarget(workspaceId);
    if (target.status && target.status !== "ready") throw new Error(t('workbench.sessionAction.workspaceUnavailable', target.status));
    if (sources.length > 200) throw new Error(t("tree.limit"));
    if (position === "inside" && !name && sources.every(item => item.parentNodeId === parentNodeId)) {
      throw new Error(t("tree.noChange"));
    }
    const undo = position === "undo" ? undoPlacement.current : undefined;
    if (position === "undo" && !canUndoPlacement(workspaceId)) {
      throw new Error(t("tree.undoUnavailable"));
    }
    const frozen = sources.map(source => {
      const node = confirmedNodeFor(workspaceId, source.nodeId);
      if ((node.parent_node_id ?? null) !== source.parentNodeId
        || (source.revision !== undefined && source.revision !== node.node_revision)) {
        throw new Error(t("navigation.catalog.nodeRevisionConflict", source.nodeId));
      }
      return { node_id: node.node_id, parent_node_id: source.parentNodeId, expected_revision: node.node_revision };
    });
    const handle = await openCatalogOutbox(workspaceId);
    const parent = catalogOutboxParentCreation(handle.driver.current(), parentNodeId);
    const result = await submitCatalogIntent(workspaceId, {
      kind: "move_node", targetNodeId: frozen[0]?.node_id, name,
      parentNodeId: parent ? parent.parentNodeId : parentNodeId,
      parentCreatedByOperationId: parent?.createdBy,
      placement: { sources: frozen, position, anchor_node_id: anchor, undo_operation_id: undo?.operationId },
    }, { expectedRevision: frozen[0]?.expected_revision, baseRevision: undo?.revision ?? baseRevision });
    const parents = undo?.parents ?? [...new Set([parentNodeId, ...frozen.map(item => item.parent_node_id)])];
    trackCatalogIntent(workspaceId, result.handle, result.operationId, parents, revision => {
      if ((undoPlacement.current?.revision ?? 0) > revision && undoPlacement.current?.workspaceId === workspaceId) return;
      undoPlacement.current = undo ? undefined : { route: workspaceRequestKey(target), workspaceId, operationId: result.operationId, revision, parents };
    });
  }, [canUndoPlacement, workspaceRequestTarget, confirmedNodeFor, openCatalogOutbox, submitCatalogIntent, trackCatalogIntent]);

  const moveCatalogNode = useCallback((
    workspaceId: string, nodeId: string, parentNodeId: string | null = null, previousParentId?: string | null,
  ) => placeCatalogNodes(workspaceId, [{ nodeId, parentNodeId: previousParentId === undefined
    ? confirmedNodeFor(workspaceId, nodeId).parent_node_id ?? null : previousParentId }], parentNodeId),
  [confirmedNodeFor, placeCatalogNodes]);

  const projectedBranches = useMemo(() => {
    const confirmedByWorkspace = new Map<string, Map<string, SessionCatalogNode>>();
    for (const [key, branch] of branches) {
      const workspaceId = key.slice(0, key.indexOf(":"));
      const nodes = confirmedByWorkspace.get(workspaceId) ?? new Map<string, SessionCatalogNode>();
      for (const node of branch.items) {
        const previous = nodes.get(node.node_id);
        if (previous && (previous.node_revision !== node.node_revision
          || previous.parent_node_id !== node.parent_node_id)) {
          throw new Error(t('navigation.catalog.loadedRevisionConflict', workspaceId, node.node_id));
        }
        nodes.set(node.node_id, node);
      }
      confirmedByWorkspace.set(workspaceId, nodes);
    }
    const projectionsByWorkspace = new Map<string, CatalogProjection>();
    for (const [workspaceId, nodes] of confirmedByWorkspace) {
      const outbox = readCatalogOutbox(workspaceId);
      if (outbox) {
        projectionsByWorkspace.set(workspaceId, buildCatalogProjection({
          confirmedNodes: [...nodes.values()], outbox,
        }));
      }
    }
    const projected = new Map<string, ProjectedCatalogBranchState>();
    for (const [key, branch] of branches) {
      const workspaceId = key.slice(0, key.indexOf(":"));
      const nodes = projectionsByWorkspace.get(workspaceId);
      if (nodes && branch.catalog_revision !== undefined) {
        const page: SessionCatalogPage = {
          revision: branch.revision,
          catalog_revision: branch.catalog_revision,
          parent_node_id: branch.parent_node_id,
          items: branch.items,
          cursor: branch.cursor,
          total: branch.total,
          consistency_warning: branch.consistency_warning,
        };
        const projection = projectCatalogBranch(page, nodes);
        projected.set(key, {
          ...branch,
          ...projection,
          loading: branch.loading,
          error: branch.error,
        });
        continue;
      }
      projected.set(key, {
        ...branch,
        items: branch.items.map(confirmedNodeToProjected),
        pending_node_ids: [],
        locally_removed_node_ids: [],
      });
    }
    for (const [workspaceId, confirmedNodes] of confirmedByWorkspace) {
      const outbox = readCatalogOutbox(workspaceId);
      const nodes = projectionsByWorkspace.get(workspaceId);
      if (!outbox || !nodes) continue;
      for (const operation of outbox.operations) {
        if (operation.kind !== "create_folder") continue;
        const nodeId = operation.created_node_id ?? operation.client_operation_id;
        if (confirmedNodes.has(nodeId)) continue;
        projected.set(branchKey(workspaceId, nodeId), {
          ...projectPendingCatalogChildren(nodeId, nodes),
          revision: "", total: null, cursor: null, consistency_warning: null,
          local_pending: true, loading: false, error: null,
        });
      }
    }
    return projected;
  }, [branches, readCatalogOutbox]);

  useLayoutEffect(() => {
    if (sessionCatalogOutboxSnapshot) {
      setExpandedIds((previous) => {
        let migrated = previous;
        for (const [scopeKey, entry] of sessionCatalogOutboxSnapshot) {
          if (scopeKey !== sessionCatalogOutboxScopeKey(entry.gatewayWorkspaceId)) continue;
          migrated = migrateCatalogExpandedIds(migrated, entry.gatewayWorkspaceId, entry.outbox);
        }
        return migrated;
      });
    }
    projectionCommitRef.current = { branches, snapshot: sessionCatalogOutboxSnapshot };
    for (const check of [...projectionWaitersRef.current]) check();
  }, [branches, expandedIds, projectedBranches, sessionCatalogOutboxSnapshot]);

  useEffect(() => {
    void refreshNavigation().catch(() => {
      // refreshNavigation 已将错误写入可见的导航错误状态。
    });
  }, [refreshNavigation, workspaceNavigationSyncKey]);

  useEffect(() => {
    const previous = catalogRefreshVersionsRef.current;
    catalogRefreshVersionsRef.current = catalogRefreshVersions;
    const changed = [...catalogRefreshVersions].filter(([workspaceId, version]) => previous.get(workspaceId) !== version);
    void Promise.all(changed.map(([workspaceId]) => refreshCatalogWorkspace(workspaceId))).catch(() => {
      // 每个分支保留自己的可见错误。
    });
  }, [catalogRefreshVersions, refreshCatalogWorkspace]);


  useEffect(() => {
    if (!activeWorkspaceId) {
      return;
    }
    const id = `workspace:${activeWorkspaceId}`;
    setExpandedIds((previous) => new Set(previous).add(id));
  }, [activeWorkspaceId]);

  useEffect(() => {
    if (!activeWorkspaceId) return;
    const key = branchKey(activeWorkspaceId, null);
    if (!branchesRef.current.has(key)) {
      void loadBranch(activeWorkspaceId, null)
        .catch(() => {
          // loadBranch 已把错误保存在当前工作区分支中。
        });
    }
  }, [activeWorkspaceId, loadBranch]);

  useEffect(() => {
    const normalized = searchQuery.trim();
    if (!searchOpen || !normalized) {
      setSearchResults(emptySearch);
      setSearchError(null);
      setSearching(false);
      return;
    }
    const controller = new AbortController();
    const timer = window.setTimeout(() => {
      setSearching(true);
      setSearchError(null);
      setSearchResults(emptySearch);
      void searchCatalogView(apiPort, normalized, navigation, controller.signal, setSearchResults)
        .catch((error: unknown) => {
          if (!controller.signal.aborted) {
            setSearchError(errorMessage(error));
          }
        })
        .finally(() => {
          if (!controller.signal.aborted) {
            setSearching(false);
          }
        });
    }, 250);
    return () => {
      controller.abort();
      window.clearTimeout(timer);
    };
  }, [apiPort, catalogViewVersion, navigation, searchOpen, searchQuery]);

  useEffect(() => {
    if (!currentSessionWorkspaceId || !currentSessionId || !navigation
      || !workspaceReadControllersRef.current.has(currentSessionWorkspaceId)) {
      currentSessionRevealRequestRef.current += 1;
      currentSessionRevealKeyRef.current = null;
      setRevealError(null);
      return;
    }
    const revealKey = `${currentSessionWorkspaceId}:${currentSessionConnectionId ?? ""}:${currentSessionId}:${catalogViewVersion}`;
    if (currentSessionRevealKeyRef.current === revealKey) {
      return;
    }
    setRevealError(null);
    const currentSessionIsVisible = [...branchesRef.current.entries()].some(([key, branch]) =>
      key.startsWith(`${currentSessionWorkspaceId}:`)
      && branch.items.some((item) => item.session_id === currentSessionId),
    );
    if (currentSessionIsVisible && catalogViewVersion === 0) {
      currentSessionRevealKeyRef.current = revealKey;
      return;
    }
    currentSessionRevealKeyRef.current = revealKey;
    const requestId = currentSessionRevealRequestRef.current + 1;
    currentSessionRevealRequestRef.current = requestId;
    const controller = new AbortController();
    let completed = false;
    void getSessionCatalogBreadcrumb(
      apiPort,
      workspaceRequestTarget(currentSessionWorkspaceId),
      currentSessionId,
      { ...catalogReadVersionFor(currentSessionWorkspaceId), signal: controller.signal },
    )
      .then(async (breadcrumb) => {
        if (currentSessionRevealRequestRef.current !== requestId) {
          return;
        }
        await revealSearchResult(
          currentSessionWorkspaceId,
          breadcrumb.items.map((item) => item.node_id),
          "session",
          { minimumCatalogRevision: breadcrumb.catalog_revision, knownRevision: breadcrumb.revision, signal: controller.signal },
        );
      })
      .catch((error: unknown) => {
        if (!controller.signal.aborted && currentSessionRevealRequestRef.current === requestId) {
          currentSessionRevealKeyRef.current = null;
          if (!(error instanceof CatalogReadSupersededError)) {
            setRevealError(t('navigation.sessions.revealCurrentError', errorMessage(error)));
          }
        }
      })
      .finally(() => { completed = true; });
    return () => {
      controller.abort();
      if (!completed && currentSessionRevealRequestRef.current === requestId) currentSessionRevealKeyRef.current = null;
    };
  }, [
    apiPort,
    catalogReadVersionFor,
    catalogViewVersion,
    currentSessionId,
    currentSessionWorkspaceId,
    currentSessionConnectionId,
    navigation,
    revealSearchResult,
    workspaceRequestTarget,
  ]);

  return useMemo(() => ({
    workspaceRequestTarget,
    navigation,
    navigationError,
    revealError,
    branches: projectedBranches,
    expandedIds,
    searchResults,
    searching,
    searchError,
    refreshNavigation,
    refreshResourceTree,
    loadBranch,
    toggleExpanded,
    collapseAll,
    createWorkspaceFolder,
    revealSearchResult,
    revealWorkspaceFolder,
    createSessionFolder,
    renameWorkspaceFolder,
    placeWorkspaceNode,
    deleteWorkspaceFolder,
    renameCatalogNode,
    placeCatalogNodes,
    canUndoPlacement,
    deleteSessionFolder,
    moveCatalogNode,
    reconcileCatalogBranches,
  }), [
    projectedBranches,
    workspaceRequestTarget,
    createSessionFolder,
    createWorkspaceFolder,
    deleteSessionFolder,
    deleteWorkspaceFolder,
    expandedIds,
    loadBranch,
    navigation,
    navigationError,
    revealError,
    placeWorkspaceNode,
    placeCatalogNodes,
    canUndoPlacement,
    moveCatalogNode,
    refreshNavigation,
    refreshResourceTree,
    renameCatalogNode,
    renameWorkspaceFolder,
    revealSearchResult,
    reconcileCatalogBranches,
    searchError,
    searchResults,
    searching,
    toggleExpanded,
    collapseAll,
  ]);
}

export type SessionResourceExplorerController = ReturnType<
  typeof useSessionResourceExplorer
>;
