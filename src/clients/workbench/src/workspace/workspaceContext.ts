import { gatewayWorkspaceOwner, gatewayWorkspaceKey, nullableGatewayWorkspaceKey, workspaceRequestTargetFromKey, workspaceRequestKey, type GatewayWorkspaceRequestTarget } from "../../../web/src/api/workspaceIdentity.js";
import { browserGatewayId, getBrowserUiSettings } from "../../../web/src/hooks/settings/browserUiSettings.js";
import type { GatewayWorkspace, GatewayWorkspaceList, WebUiSettings } from '../../../web/src/types/backend.js';
import { Emitter } from '../../upstream/src/vs/base/common/event.js';
import { listGatewayWorkspaces, watchGatewayWorkspaceDirectory } from '../../../web/src/gatewayApi.js';
import { errorMessage } from '../../../web/src/utils/errorMessage.js';
import { t } from '../../../shared/core/i18n/index.js';
import { createSerialTaskQueue } from '../../../web/src/hooks/runtime/serialTaskQueue.js';
import { olderGatewayWorkspaceDirectory } from '../../../web/src/state/gatewayWorkspaceState.js';

import { HttpRequestError, LIFECYCLE_REQUEST_TIMEOUT_MS, onGatewayTokenInvalidated } from '../../../web/src/api/http.js';
import { abortReason, awaitWithAbort } from '../../../web/src/utils/abortable.js';

interface WorkspaceSnapshot {
  gatewayId: string | null;
  workspaces: GatewayWorkspace[];
  directoryCursor?: string | null;
  activeId: string | null;
  settings: WebUiSettings | null;
  loading: boolean;
  error: string | null;
}

/** 只镜像 Gateway 已返回的工作区选择，供不同原生视图共享；不持有业务 writer。 */
let snapshot: WorkspaceSnapshot = { gatewayId: null, workspaces: [], activeId: null, settings: null, loading: true, error: null };
let navigationSwitching = false;
let selectionVersion = 0;
let refreshing: Promise<void> | undefined;
let refreshingView: Promise<void> | undefined;
let observation: AbortController | undefined;
let credentialVersion = 0;
const waits = new Map<string, { pending: Promise<void>; controller: AbortController; users: number }>();
onGatewayTokenInvalidated(0, reason => {
  if (reason === 'refresh') return;
  credentialVersion += 1;
  const wasObserving = observation !== undefined;
  observation?.abort();
  observation = undefined;
  refreshing = refreshingView = undefined;
  workspaceContext.publish({ gatewayId: null, workspaces: [], activeId: null, settings: null, loading: true, error: null });
  if (wasObserving) {
    const credentials = credentialVersion;
    void workspaceContext.refreshDirectory().catch(cause => {
      if (credentials === credentialVersion) workspaceContext.reportDirectoryFailure(cause);
    });
  }
});

function observeDirectory(): void {
  if (observation) return;
  const controller = observation = new AbortController();
  let pending: { directory: GatewayWorkspaceList; selection: number } | undefined;
  void watchGatewayWorkspaceDirectory(0, directory => {
    const queued = pending !== undefined;
    pending = { directory, selection: selectionVersion };
    if (queued) return;
    void directoryQueue.enqueue(async () => {
      const update = pending;
      pending = undefined;
      if (!update || controller.signal.aborted) return;
      if (update.directory.directory_cursor && update.directory.directory_cursor === snapshot.directoryCursor && !snapshot.error) return;
      // 保留导航当前的选择，除非目标已经不在登记中。
      const stillListed = update.directory.items.some(item => gatewayWorkspaceKey(item) === snapshot.activeId);
      workspaceContext.applyDirectory(update.directory, stillListed ? undefined : update.selection);
    }).catch(cause => { if (!controller.signal.aborted) workspaceContext.reportDirectoryFailure(cause); });
  }, controller.signal).catch(cause => {
    if (!controller.signal.aborted) {
      observation = undefined;
      workspaceContext.reportDirectoryFailure(cause);
    }
  });
}

const listeners = new Set<() => void>();
const directoryChanged = new Emitter<{ directory: GatewayWorkspaceList; applySelection: boolean }>();
const directoryQueue = createSerialTaskQueue();
export const workspaceContext = {
  getSnapshot: () => snapshot,
  runDirectoryTask: directoryQueue.enqueue,
  selectionVersion: () => selectionVersion,
  invalidateSelection(): void { selectionVersion += 1; },
  setNavigationSwitching(switching: boolean): void {
    if (switching !== navigationSwitching) selectionVersion += 1;
    navigationSwitching = switching;
  },
  onDidApplyDirectory: directoryChanged.event,
  ownerFor(workspaceKey: string, workspaceId: string) {
    const target = snapshot.workspaces.find(item => gatewayWorkspaceKey(item) === workspaceKey);
    if (!snapshot.gatewayId || !target) throw new Error(t('navigation.catalog.editorOwnerMissing'));
    const owner = gatewayWorkspaceOwner(target);
    if (owner.workspaceId !== workspaceId) throw new Error(t('workbench.panel.ownerChanged'));
    return { ...owner, workspaceKey };
  },
  subscribe(listener: () => void): () => void { listeners.add(listener); return () => { listeners.delete(listener); }; },
  publish(next: WorkspaceSnapshot): void {
    // 首次识别入口身份不会使并行读取的首份工作区目录失效。
    const switched = snapshot.gatewayId !== null && next.gatewayId !== snapshot.gatewayId;
    if (switched) refreshing = refreshingView = undefined;
    if (next.activeId !== snapshot.activeId || switched) selectionVersion += 1;
    if (next.gatewayId === snapshot.gatewayId && next.workspaces === snapshot.workspaces && next.directoryCursor === snapshot.directoryCursor && next.activeId === snapshot.activeId
      && next.settings === snapshot.settings && next.loading === snapshot.loading && next.error === snapshot.error) return;
    snapshot = next;
    for (const listener of listeners) listener();
  },
  applyDirectory(directory: GatewayWorkspaceList, capturedSelection: number | undefined, gatewayId = snapshot.gatewayId,
    navigationRefresh = false): void {
    // 目录可以独立收口；正切换导航或已经有新选择时，不使用旧回执的活动工作区。
    const initialize = gatewayId !== snapshot.gatewayId;
    if (!initialize && olderGatewayWorkspaceDirectory(directory.directory_cursor, snapshot.directoryCursor)) return;
    const applySelection = initialize || (selectionVersion === capturedSelection && (navigationRefresh || !navigationSwitching));
    this.publish({ ...snapshot, gatewayId, workspaces: directory.items, directoryCursor: directory.directory_cursor,
      settings: initialize ? null : snapshot.settings, loading: false, error: null,
      activeId: applySelection ? nullableGatewayWorkspaceKey(directory.active_workspace) : snapshot.activeId });
    directoryChanged.fire({ directory, applySelection });
  },
  reportDirectoryFailure(cause: unknown): void {
    const denied = cause instanceof HttpRequestError && (cause.status === 401 || cause.status === 403);
    this.publish({ ...snapshot, ...(denied ? { workspaces: [], directoryCursor: null, activeId: null } : {}),
      loading: false, error: errorMessage(cause) });
  },
  refreshDirectory(isCurrentNavigation?: () => boolean): Promise<void> {
    if (!isCurrentNavigation && refreshing) return refreshing;
    const credentials = credentialVersion;
    const read = this.runDirectoryTask(async () => {
      if (isCurrentNavigation && !isCurrentNavigation()) return;
      const entry = snapshot.gatewayId;
      const selection = selectionVersion;
      let directory: GatewayWorkspaceList;
      let gatewayId: string;
      try {
        [directory, gatewayId] = await Promise.all([listGatewayWorkspaces(0), browserGatewayId(0)]);
      } catch (cause) {
        if (credentialVersion === credentials && snapshot.gatewayId === entry && (!isCurrentNavigation || isCurrentNavigation())) {
          this.reportDirectoryFailure(cause);
        }
        if (isCurrentNavigation) throw cause;
        return;
      }
      if (credentialVersion !== credentials) throw new Error(t('quickAccess.resource.identityChanged'));
      if (isCurrentNavigation && !isCurrentNavigation()) return;
      // 允许并发确认同一个入口。入口已经切换时，旧目录及其活动选择均不能发布。
      if (snapshot.gatewayId !== entry && (entry !== null || snapshot.gatewayId !== gatewayId)) return;
      // 只有仍持有导航意图的补读可以在切换期间发布 Gateway 已确认的活动工作区。
      this.applyDirectory(directory, selection, gatewayId, Boolean(isCurrentNavigation));
      observeDirectory();
    }).finally(() => { if (refreshing === read) refreshing = undefined; });
    if (!isCurrentNavigation) refreshing = read;
    return read;
  },
  refresh(): Promise<void> {
    if (refreshingView) return refreshingView;
    const credentials = credentialVersion;
    const directory = snapshot.loading || snapshot.error || !snapshot.gatewayId ? this.refreshDirectory() : Promise.resolve();
    const read = directory.then(async () => {
      const { gatewayId, settings, loading, error } = snapshot;
      if (credentials !== credentialVersion || !gatewayId || settings || loading || error) return;
      const loaded = await getBrowserUiSettings(0);
      if (credentials === credentialVersion && snapshot.gatewayId === gatewayId && !snapshot.settings) {
        this.publish({ ...snapshot, settings: loaded });
      }
    }).finally(() => { if (refreshingView === read) refreshingView = undefined; });
    refreshingView = read;
    return read;
  },
  async ensureReady(signal?: AbortSignal): Promise<WorkspaceSnapshot> {
    if (snapshot.loading || snapshot.error || !snapshot.gatewayId) {
      await awaitWithAbort(this.refreshDirectory(), signal);
    }
    signal?.throwIfAborted();
    if (snapshot.error) throw new Error(snapshot.error);
    if (!snapshot.gatewayId) throw new Error(t('workbench.resource.gatewayNotLoaded'));
    return snapshot;
  },
  async readDirectory(signal?: AbortSignal): Promise<GatewayWorkspaceList> {
    const current = await this.ensureReady(signal);
    return { items: current.workspaces, active_workspace: current.activeId
      ? workspaceRequestTargetFromKey(current.activeId) : null, directory_cursor: current.directoryCursor ?? undefined };
  },
  async ensureGatewayReady(): Promise<void> {
    if (snapshot.gatewayId) return;
    const credentials = credentialVersion;
    const gatewayId = await browserGatewayId(0);
    if (credentials !== credentialVersion) throw new Error(t('quickAccess.resource.identityChanged'));
    if (!snapshot.gatewayId) this.publish({ ...snapshot, gatewayId });
  },
};

function admissionError(status: number, detail: string): HttpRequestError {
  return new HttpRequestError(status, "Workspace unavailable", detail, "/api/gateway/workspaces", null);
}

/** 所有编辑器观察同一个目录。关闭一个编辑器只移除自己的等待引用。 */
export async function waitForWorkspaceStartup(
  requested: GatewayWorkspaceRequestTarget | undefined,
  signal: AbortSignal | undefined,
  deadline: number,
  rejected?: { cursor: string; failure: HttpRequestError },
): Promise<void> {
  const initial = await workspaceContext.ensureReady(signal);
  const target = requested ?? (initial.activeId ? workspaceRequestTargetFromKey(initial.activeId) : undefined);
  if (!target) return; // Gateway 处理没有活动工作区时的原错误。
  const credentials = credentialVersion;
  const key = gatewayWorkspaceKey(target);
  const inspect = (waiting: boolean) => {
    if (credentials !== credentialVersion || snapshot.gatewayId !== initial.gatewayId
      || (!requested && snapshot.activeId !== key)) throw new Error(t('quickAccess.resource.identityChanged'));
    if (snapshot.error) throw new Error(snapshot.error);
    const item = snapshot.workspaces.find(workspace => gatewayWorkspaceKey(workspace) === key);
    if (!item) {
      // 新登记的提交回执可能先于目录推送，普通首读沿 Gateway 原准入。
      if (!waiting) return true;
      throw admissionError(404, t('navigation.catalog.editorOwnerMissing'));
    }
    const connection = target.gateway_connection_id;
    if (connection && !item.remote_gateways.some(route => route.gateway_connection_id === connection)) {
      throw admissionError(404, t('quickAccess.resource.identityChanged'));
    }
    if (rejected) {
      // Relay 的目录游标属于目标 Gateway，不能和本机镜像比较。
      if (target.gateway_id !== snapshot.gatewayId) throw rejected.failure;
      if (snapshot.directoryCursor === rejected.cursor || olderGatewayWorkspaceDirectory(snapshot.directoryCursor, rejected.cursor)) return false;
    }
    if (item.starting) return false;
    // 失败及权限仍由真实代理响应交付，并保留请求标识。
    return true;
  };

  if (inspect(Boolean(rejected))) return;
  const waitKey = JSON.stringify([credentials, workspaceRequestKey(target), Boolean(requested), rejected?.cursor ?? null]);
  let wait = waits.get(waitKey);
  if (!wait) {
    const controller = new AbortController();
    const lifetime = AbortSignal.any([controller.signal, AbortSignal.timeout(LIFECYCLE_REQUEST_TIMEOUT_MS)]);
    const pending = new Promise<void>((resolve, reject) => {
      const dispose = workspaceContext.subscribe(check);
      const cancel = () => settle(abortReason(lifetime));
      function settle(error?: unknown): void {
        dispose();
        lifetime.removeEventListener("abort", cancel);
        if (error !== undefined) reject(error);
        else resolve();
      }
      function check(): void {
        try {
          if (inspect(true)) settle();
        } catch (error) { settle(error); }
      }
      lifetime.addEventListener("abort", cancel, { once: true });
      check();
    });
    wait = { pending, controller, users: 0 };
    waits.set(waitKey, wait);
  }
  wait.users += 1;
  try {
    const timeout = AbortSignal.timeout(Math.max(0, Math.ceil(deadline - performance.now())));
    await awaitWithAbort(wait.pending, signal ? AbortSignal.any([signal, timeout]) : timeout);
  } catch (cause) {
    if (cause instanceof DOMException && cause.name === "TimeoutError") {
      throw new Error(`${t('gateway.workspace.startingWorkspace')}：${target.gateway_id}/${target.workspace_id}（${cause.message}）`, { cause });
    }
    throw cause;
  } finally {
    if (--wait.users === 0) {
      waits.delete(waitKey);
      wait.controller.abort();
    }
  }
}
