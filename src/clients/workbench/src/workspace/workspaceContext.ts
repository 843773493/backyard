import { gatewayWorkspaceKey, nullableGatewayWorkspaceKey } from "../../../web/src/api/workspaceIdentity.js";
import { getBrowserUiSettings } from "../../../web/src/hooks/settings/browserUiSettings.js";
import type { GatewayWorkspace, GatewayWorkspaceList, WebUiSettings } from '../../../web/src/types/backend.js';
import { Emitter } from '../../upstream/src/vs/base/common/event.js';
import { listGatewayWorkspaces } from '../../../web/src/gatewayApi.js';
import { HttpRequestError } from '../../../web/src/api/http.js';
import { errorMessage } from '../../../web/src/utils/errorMessage.js';
import { browserGatewayId } from '../../../web/src/hooks/settings/browserUiSettings.js';
import { gatewayWorkspaceOwner } from '../../../web/src/api/workspaceIdentity.js';
import { t } from '../../../shared/core/i18n/index.js';
import { createSerialTaskQueue } from '../../../web/src/hooks/runtime/serialTaskQueue.js';
import { olderGatewayWorkspaceDirectory } from '../../../web/src/state/gatewayWorkspaceState.js';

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
    if (next.activeId !== snapshot.activeId || (snapshot.gatewayId !== null && next.gatewayId !== snapshot.gatewayId)) selectionVersion += 1;
    if (next.gatewayId === snapshot.gatewayId && next.workspaces === snapshot.workspaces && next.directoryCursor === snapshot.directoryCursor && next.activeId === snapshot.activeId
      && next.settings === snapshot.settings && next.loading === snapshot.loading && next.error === snapshot.error) return;
    snapshot = next;
    for (const listener of listeners) listener();
  },
  applyDirectory(directory: GatewayWorkspaceList, capturedSelection: number | undefined, gatewayId = snapshot.gatewayId): void {
    // 目录可以独立收口；正切换导航或已经有新选择时，不使用旧回执的活动工作区。
    const initialize = gatewayId !== snapshot.gatewayId;
    if (!initialize && olderGatewayWorkspaceDirectory(directory.directory_cursor, snapshot.directoryCursor)) return;
    const applySelection = initialize || (!navigationSwitching && selectionVersion === capturedSelection);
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
  refresh(): Promise<void> {
    if (refreshing) return refreshing;
    refreshing = this.runDirectoryTask(async () => {
      const before = snapshot;
      const selection = selectionVersion;
      let directory: GatewayWorkspaceList;
      let gatewayId: string;
      try {
        [directory, gatewayId] = await Promise.all([listGatewayWorkspaces(0), browserGatewayId(0)]);
      } catch (cause) {
        if (snapshot === before) this.reportDirectoryFailure(cause);
        return;
      }
      if (snapshot !== before && snapshot.gatewayId !== gatewayId) return;
      this.applyDirectory(directory, selection, gatewayId);
    }).then(async () => {
      const { gatewayId, settings } = snapshot;
      if (!gatewayId || settings || snapshot.error) return;
      const loaded = await getBrowserUiSettings(0);
      if (snapshot.gatewayId === gatewayId && !snapshot.settings) this.publish({ ...snapshot, settings: loaded });
    }).finally(() => { refreshing = undefined; });
    return refreshing;
  },
  async ensureReady(): Promise<WorkspaceSnapshot> {
    const current = this.getSnapshot();
    if (current.loading || current.error || !current.gatewayId) await this.refresh();
    const ready = this.getSnapshot();
    if (ready.error) throw new Error(ready.error);
    if (!ready.gatewayId) throw new Error(t('workbench.resource.gatewayNotLoaded'));
    return ready;
  },
  async ensureGatewayReady(): Promise<void> {
    if (snapshot.gatewayId) return;
    const gatewayId = await browserGatewayId(0);
    if (!snapshot.gatewayId) this.publish({ ...snapshot, gatewayId });
  },
};
