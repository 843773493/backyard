import { workspaceLabels } from '../../../web/src/components/workspace/workspaceOptions.js';
import { RunOnceScheduler } from '../../upstream/src/vs/base/common/async.js';
import { Emitter } from '../../upstream/src/vs/base/common/event.js';
import { Disposable, toDisposable } from '../../upstream/src/vs/base/common/lifecycle.js';
import { createDecorator } from '../../upstream/src/vs/platform/instantiation/common/instantiation.js';
import { InstantiationType, registerSingleton } from '../../upstream/src/vs/platform/instantiation/common/extensions.js';
import { IStorageService, StorageScope, StorageTarget } from '../../upstream/src/vs/platform/storage/common/storage.js';
import { getActiveElement } from '../../upstream/src/vs/base/browser/dom.js';
import type { AnchorAlignment } from '../../upstream/src/vs/base/browser/ui/contextview/contextview.js';
import { ILayoutService } from '../../upstream/src/vs/platform/layout/browser/layoutService.js';
import { SearchDropdown } from '../controls/searchDropdown.js';
import { IConfigurationService } from '../../upstream/src/vs/platform/configuration/common/configuration.js';
import { INotificationService } from '../../upstream/src/vs/platform/notification/common/notification.js';
import { IMeteredConnectionService } from '../../upstream/src/vs/platform/meteredConnection/common/meteredConnection.js';
import { IHostService } from '../../upstream/src/vs/workbench/services/host/browser/host.js';
import { EditorResourceAccessor, SideBySideEditor } from '../../upstream/src/vs/workbench/common/editor.js';
import { IEditorService } from '../../upstream/src/vs/workbench/services/editor/common/editorService.js';
import { t } from '../../../shared/core/i18n/index.js';
import { gatewayWorkspaceKey, gatewayWorkspaceOwner, workspaceRequestKey } from '../../../web/src/api/workspaceIdentity.js';
import { streamWorkspaceFileEvents } from '../../../web/src/api/stream/workspaceFileEvents.js';
import { onGatewayTokenInvalidated } from '../../../web/src/api/http.js';
import type { GatewayWorkspace } from '../../../web/src/types/backend.js';
import type { WorkspaceGitRepositoryDTO, WorkspaceGitStatusDTO, WorkspaceGitUnsafeRepositoryDTO } from '../../../web/src/types/protocol_generated/backyard/workspace/v2/public.js';
import { resourceFileRootUri } from '../../../web/src/utils/workspaceFileReferences.js';
import { workspaceContext } from './workspaceContext.js';
import { setWorkspaceFileConnection, workspaceFileSource, workspaceFileUri } from './workspaceFiles.js';
import { gitRepositoryForFile } from './gitDecorations.js';
import { gateway } from './agentApi.js';

export const IWorkspaceBrowser = createDecorator<IWorkspaceBrowser>('backyard.workspaceBrowser');
export type IWorkspaceBrowser = WorkspaceBrowser;
const discoverySettings = ['git.openRepositoryInParentFolders', 'git.autoRepositoryDetection',
  'git.repositoryScanMaxDepth', 'git.repositoryScanIgnoredFolders', 'git.scanRepositories',
  'git.detectSubmodules', 'git.detectSubmodulesLimit', 'git.detectWorktrees', 'git.detectWorktreesLimit',
  'git.ignoredRepositories', 'git.ignoreSubmodules', 'git.similarityThreshold', 'git.statusLimit'];

type BrowseSnapshot = {
  target?: GatewayWorkspace;
  targetLabel?: string;
  selectedKey?: string;
  requestKey?: string;
  gatewayConnectionId?: string;
  status?: WorkspaceGitStatusDTO;
  selectionError?: string;
  gitError?: string;
};
type ClosedRepository = Pick<WorkspaceGitRepositoryDTO, 'repository_id' | 'root_uri'>;
type WorkspaceChoice = {
  target: GatewayWorkspace;
  label: string;
  description: string;
  detail?: string;
  connectionId?: string;
  picked: boolean;
};

/** 一个窗口一个浏览选择；仅当前可见的文件／SCM 持有共同观察。 */
class WorkspaceBrowser extends Disposable {
  declare readonly _serviceBrand: undefined;
  private readonly changes = this._register(new Emitter<void>());
  readonly onDidChange = this.changes.event;
  private snapshot: BrowseSnapshot = {};
  private entry?: string;
  private selected?: string;
  private gatewayConnectionId?: string;
  private observers = 0;
  // 原生侧栏切换先隐藏旧视图、再显示新视图；同一轮交接不重开订阅。
  private readonly releaseObservation = this._register(new RunOnceScheduler(() => this.restart(), 0));
  private monitoring?: AbortController;
  private autofetch?: { key: string; controller: AbortController };
  private readStatus?: (refresh?: boolean) => Promise<void>;
  private readonly workspaceMenu: SearchDropdown;
  private readonly editorDirectories = new Set<string>();

  constructor(@IStorageService private readonly storage: IStorageService,
    @IConfigurationService private readonly configuration: IConfigurationService,
    @IEditorService private readonly editors: IEditorService,
    @IHostService private readonly host: IHostService,
    @IMeteredConnectionService private readonly metered: IMeteredConnectionService,
    @INotificationService private readonly notifications: INotificationService,
    @ILayoutService layout: ILayoutService,
  ) {
    super();
    this.workspaceMenu = this._register(new SearchDropdown(layout));
    this._register(toDisposable(workspaceContext.subscribe(() => this.updateTarget())));
    this._register(toDisposable(onGatewayTokenInvalidated(0, () => this.restart())));
    this._register(configuration.onDidChangeConfiguration(event => {
      if (discoverySettings.some(setting => event.affectsConfiguration(setting))) void this.readStatus?.();
      if (['git.enabled', 'git.autofetch', 'git.autofetchPeriod', 'git.pruneOnFetch'].some(key => event.affectsConfiguration(key))) {
        this.updateAutoFetch();
      }
    }));
    this._register(host.onDidChangeFocus(() => this.updateAutoFetch()));
    this._register(metered.onDidChangeIsConnectionMetered(() => this.updateAutoFetch()));
    this._register(editors.onDidVisibleEditorsChange(() => {
      if (this.observers && this.collectEditorDirectories()) void this.readStatus?.();
    }));
    this.updateTarget();
  }

  get state(): BrowseSnapshot { return this.snapshot; }

  private async workspaceChoices() {
    const { gatewayId, workspaces } = await workspaceContext.ensureReady();
    if (!gatewayId) throw new Error(t('workbench.managementTarget.gatewayNotReady'));
    const label = workspaceLabels(workspaces);
    const options = workspaces.flatMap<WorkspaceChoice>(target => {
      const row = { target, label: label(target), detail: target.starting ? t('gateway.workspace.startingWorkspace')
        : target.status !== 'ready' ? target.status : undefined };
      const selected = gatewayWorkspaceKey(target) === this.snapshot.selectedKey;
      return target.remote_gateways.length ? target.remote_gateways.map(connection => ({
        ...row, connectionId: connection.gateway_connection_id, description: connection.name,
        picked: selected && connection.gateway_connection_id === this.snapshot.gatewayConnectionId,
      })) : [{ ...row, description: target.gateway_id, picked: selected }];
    });
    return { gatewayId, options };
  }

  async showWorkspaceMenu(anchor?: HTMLElement, align?: AnchorAlignment): Promise<void> {
    anchor?.focus({ preventScroll: true });
    const { gatewayId, options } = await this.workspaceChoices();
    if (anchor && (!anchor.isConnected || getActiveElement() !== anchor)) return;
    const items = options.map(option => ({
      id: workspaceRequestKey({ ...gatewayWorkspaceOwner(option.target), gatewayConnectionId: option.connectionId }),
      label: option.label,
      description: [
        option.connectionId ? option.description : undefined,
        option.detail,
      ].filter(Boolean).join(' · '),
      option,
    }));
    this.workspaceMenu.toggle(anchor ?? { x: window.innerWidth / 2, y: 40 }, {
      label: t('workbench.files.selectWorkspace'), searchLabel: t('workbench.workspace.search'),
      align, items, selected: items.find(item => item.option.picked)?.id,
      onSelect: ({ option }) => {
        try { this.select(gatewayId, option.target, option.connectionId); }
        catch (error) { this.notifications.error(error); }
      },
    });
  }

  closeWorkspaceMenu(): void { this.workspaceMenu.close(); }

  select(entry: string, target: GatewayWorkspace, connectionId?: string): void {
    const current = workspaceContext.getSnapshot();
    if (current.gatewayId !== entry) throw new Error(t('workbench.managementTarget.accessChanged'));
    const key = gatewayWorkspaceKey(target);
    if (!current.workspaces.some(candidate => gatewayWorkspaceKey(candidate) === key)) throw new Error(t('workbench.files.workspaceMissing'));
    this.selected = key;
    this.gatewayConnectionId = connectionId;
    setWorkspaceFileConnection(gatewayWorkspaceOwner(target), connectionId);
    this.storage.store('backyard.files.target:' + entry, key, StorageScope.PROFILE, StorageTarget.MACHINE);
    this.updateTarget();
  }

  expanded(key: string): string[] {
    return this.storage.getObject<string[]>('backyard.files.expanded:' + key, StorageScope.PROFILE, []);
  }

  storeExpanded(key: string, paths: string[]): void {
    this.storage.store('backyard.files.expanded:' + key, paths, StorageScope.PROFILE, StorageTarget.MACHINE);
  }

  observe() {
    this.observers++;
    if (this.observers === 1) {
      if (this.releaseObservation.isScheduled()) this.releaseObservation.cancel();
      else {
        void workspaceContext.ensureReady().catch(() => this.updateTarget());
        this.restart();
      }
    }
    return toDisposable(() => {
      if (--this.observers === 0) this.releaseObservation.schedule();
    });
  }

  async refresh(selectedKey: string, repositoryId: string): Promise<void> {
    if (this.snapshot.selectedKey === selectedKey && this.snapshot.status?.repositories.some(repo => repo.repository_id === repositoryId)) {
      await this.readStatus?.(true);
    }
  }

  async trustRepository(selectedKey: string, candidate: WorkspaceGitUnsafeRepositoryDTO): Promise<void> {
    if (this.snapshot.selectedKey !== selectedKey) throw new Error(t('workbench.managementTarget.accessChanged'));
    const params = new URLSearchParams({ repository_id: candidate.repository_id, repository_root: candidate.root_uri });
    await gateway.request<boolean>('/api/v1/workspace/git/trust-repository?' + params, { method: 'POST' }, this.snapshot.requestKey);
    if (this.snapshot.selectedKey !== selectedKey) return;
    await this.readStatus?.();
    const parent = this.snapshot.status?.parent;
    if (parent?.native_root === candidate.native_root && parent.can_open) {
      await this.openParent(selectedKey, parent.repository_id);
    }
  }

  retry(selectedKey: string | undefined): void {
    if (this.snapshot.selectedKey === selectedKey) this.restart();
  }

  async openParent(selectedKey: string, repositoryId: string): Promise<void> {
    const parent = this.snapshot.status?.parent;
    if (selectedKey !== this.snapshot.selectedKey || parent?.repository_id !== repositoryId || !parent.can_open) return;
    this.storage.store(this.parentPreference(selectedKey, repositoryId), true, StorageScope.PROFILE, StorageTarget.MACHINE);
    await this.reopenRepositories(selectedKey, this.closedRepositories(selectedKey).filter(repo => repo.repository_id === repositoryId)
      .map(repo => repo.root_uri));
  }

  async openRepository(selectedKey: string, root: string, path: string): Promise<void> {
    if (selectedKey !== this.snapshot.selectedKey) throw new Error(t('workbench.managementTarget.accessChanged'));
    if (path !== root && !path.startsWith(root + '/')) throw new Error(t('workbench.git.ownerMismatch'));
    if (path !== root) {
      const key = this.repositoryPreference(selectedKey);
      const relative = path.slice(root.length + 1).split('/').map(decodeURIComponent).join('/');
      const opened = this.storage.getObject<string[]>(key, StorageScope.PROFILE, []);
      this.storage.store(key, [relative, ...opened.filter(value => value !== relative)].slice(0, 128), StorageScope.PROFILE, StorageTarget.MACHINE);
    }
    await this.reopenRepositories(selectedKey, [path]);
  }

  closedRepositories(selectedKey: string): ClosedRepository[] {
    return this.storage.getObject<ClosedRepository[]>('git.closedRepositories:' + selectedKey, StorageScope.PROFILE, []);
  }

  async closeRepositories(selectedKey: string, repositories: readonly ClosedRepository[]): Promise<void> {
    if (selectedKey !== this.snapshot.selectedKey) throw new Error(t('workbench.managementTarget.accessChanged'));
    const closed = new Map(this.closedRepositories(selectedKey).map(repo => [repo.repository_id, repo]));
    for (const { repository_id, root_uri } of repositories) closed.set(repository_id, { repository_id, root_uri });
    this.storeClosedRepositories(selectedKey, [...closed.values()].slice(-128));
    await this.readStatus?.();
  }

  async reopenRepositories(selectedKey: string, roots: readonly string[]): Promise<void> {
    if (selectedKey !== this.snapshot.selectedKey) throw new Error(t('workbench.managementTarget.accessChanged'));
    const closed = this.closedRepositories(selectedKey);
    const remaining = closed.filter(repo => !roots.includes(repo.root_uri));
    if (remaining.length !== closed.length) this.storeClosedRepositories(selectedKey, remaining);
    // 显式打开仓库时，未启用实时观察的共享快照可能已落后于磁盘。
    await this.readStatus?.(true);
  }

  private storeClosedRepositories(selectedKey: string, repositories: readonly ClosedRepository[]): void {
    this.storage.store('git.closedRepositories:' + selectedKey, repositories, StorageScope.PROFILE, StorageTarget.MACHINE);
  }

  private repositoryPreference(selectedKey: string): string {
    return 'git.explicitRepositories:' + selectedKey;
  }

  private parentPreference(selectedKey: string, repositoryId: string): string {
    return `git.parentRepository:${JSON.stringify([selectedKey, repositoryId])}`;
  }

  private openedParent(selectedKey: string, status: WorkspaceGitStatusDTO | undefined): string | undefined {
    const parent = status?.parent;
    if (parent?.can_open && (this.configuration.getValue('git.openRepositoryInParentFolders') === 'always'
      || this.storage.getBoolean(this.parentPreference(selectedKey, parent.repository_id), StorageScope.PROFILE))) {
      return parent.repository_id;
    }
    return undefined;
  }

  private publish(values: BrowseSnapshot): void {
    this.snapshot = values;
    this.changes.fire();
    this.updateAutoFetch();
  }

  private updateAutoFetch(): void {
    const { status, target, selectedKey, requestKey } = this.snapshot;
    const focused = this.host.hasFocus;
    const repositories = target && selectedKey && !this.metered.isConnectionMetered && this.configuration.getValue<boolean>('git.enabled')
      ? status?.repositories.flatMap(repo => {
        const resource = workspaceFileUri(gatewayWorkspaceOwner(target), repo.root_uri, resourceFileRootUri(repo.root_uri)!);
        const mode = this.configuration.getValue<boolean | 'all'>('git.autofetch', { resource });
        if (mode !== true && mode !== 'all') return [];
        const period = this.configuration.getValue<number>('git.autofetchPeriod', { resource });
        return [{ repository_id: repo.repository_id, mode: mode === 'all' ? 'all' as const : 'default' as const,
          period_seconds: Number.isFinite(period) ? Math.min(86400, Math.max(1, period)) : 180,
          prune: this.configuration.getValue<boolean>('git.pruneOnFetch', { resource }) === true }];
      }) ?? [] : [];
    const key = JSON.stringify([requestKey, target?.backend_generation, focused, repositories]);
    if (this.autofetch?.key === key) return;
    const previous = this.autofetch;
    this.autofetch = undefined;
    if (!selectedKey || !target || !repositories.length) {
      previous?.controller.abort();
      return;
    }
    const controller = new AbortController();
    this.autofetch = { key, controller };
    // 先接通新意图再释放旧意图，避免焦点交接启动第二次 Fetch。
    const release = () => previous?.controller.abort();
    controller.signal.addEventListener('abort', release, { once: true });
    void streamWorkspaceFileEvents(0, [], { workspaceId: requestKey, signal: controller.signal,
      gitAutoFetch: { workspaceId: target.workspace_id, focused, repositories }, onReady: release,
    }).catch(error => {
      release();
      if (!controller.signal.aborted) this.notifications.error(String(error));
    });
  }

  private updateTarget(): void {
    const context = workspaceContext.getSnapshot();
    const entry = context.gatewayId ?? undefined;
    if (this.entry !== entry) {
      this.entry = entry;
      this.gatewayConnectionId = undefined;
      this.selected = entry ? this.storage.get('backyard.files.target:' + entry, StorageScope.PROFILE) : undefined;
    }
    if (!this.selected) {
      const ready = context.workspaces.filter(item => item.status === 'ready');
      const preferred = context.workspaces.find(item => (item.starting || item.status === 'ready')
        && gatewayWorkspaceKey(item) === context.activeId)
        ?? ready.find(item => item.gateway_id === entry && item.system_default) ?? ready[0];
      if (preferred) this.selected = gatewayWorkspaceKey(preferred);
    }
    const target = context.workspaces.find(item => gatewayWorkspaceKey(item) === this.selected);
    const targetLabel = target && workspaceLabels(context.workspaces)(target);
    const requestKey = target && workspaceRequestKey({ ...gatewayWorkspaceOwner(target), gatewayConnectionId: this.gatewayConnectionId });
    const error = context.error ?? (!context.loading && (!target || !this.gatewayConnectionId && !target.starting && target.status !== 'ready')
      ? target ? t('workbench.git.workspaceUnavailable', target.status) : t('workbench.files.workspaceMissing') : undefined);
    if (this.selected === this.snapshot.selectedKey && requestKey === this.snapshot.requestKey && target?.gateway_id === this.snapshot.target?.gateway_id
      && target?.backend_generation === this.snapshot.target?.backend_generation
      && target?.status === this.snapshot.target?.status && target?.starting === this.snapshot.target?.starting
      && error === this.snapshot.selectionError) {
      if (targetLabel !== this.snapshot.targetLabel) this.publish({ ...this.snapshot, target, targetLabel });
      return;
    }
    this.snapshot = { selectedKey: this.selected, requestKey, gatewayConnectionId: this.gatewayConnectionId, target, targetLabel, selectionError: error };
    this.editorDirectories.clear();
    this.restart();
  }

  private collectEditorDirectories(): boolean {
    const detection = this.configuration.getValue<boolean | string>('git.autoRepositoryDetection');
    const { target, status } = this.snapshot;
    if (!target || (detection !== true && detection !== 'openEditors')) return false;
    const before = this.editorDirectories.size;
    for (const editor of this.editors.visibleEditors) {
      const uri = EditorResourceAccessor.getCanonicalUri(editor, { supportSideBySide: SideBySideEditor.PRIMARY });
      if (uri?.scheme !== 'backyard-file') continue;
      const file = workspaceFileSource(uri);
      if (file.gatewayId !== target.gateway_id || file.workspaceId !== target.workspace_id
        || !file.root.endsWith('/resources/files/root') || gitRepositoryForFile(status?.repositories ?? [], file.path)) continue;
      const relative = file.path.slice(file.root.length + 1).split('/');
      if (relative.length > 1) this.editorDirectories.add(relative.slice(0, -1).map(decodeURIComponent).join('/'));
    }
    return this.editorDirectories.size !== before;
  }

  private restart(): void {
    this.releaseObservation.cancel();
    this.monitoring?.abort();
    this.monitoring = undefined;
    this.readStatus = undefined;
    const { target, selectedKey, requestKey } = this.snapshot;
    this.publish({ ...this.snapshot, status: undefined, gitError: undefined });
    if (!this.observers || !target || target.starting || !selectedKey || !requestKey || this.snapshot.selectionError) return;
    const controller = this.monitoring = new AbortController();
    let generation = 0, inFlight: Promise<void> | undefined;
    let connected = false;
    let disconnected = false;
    let refresh = false;
    let baselineQuery: string | undefined;
    const request = this.readStatus = async (force = false) => {
      if (controller.signal.aborted) return;
      refresh ||= force;
      generation++;
      return inFlight ??= (async () => {
        let captured: number;
        do {
          captured = generation;
          try {
            const parent = this.openedParent(selectedKey, this.snapshot.status);
            const params = new URLSearchParams();
            if (parent) params.set('parent_repository_id', parent);
            for (const closed of this.closedRepositories(selectedKey)) params.append('closed_repository_id', closed.repository_id);
            for (const path of this.configuration.getValue<string[]>('git.ignoredRepositories').slice(0, 128)) {
              params.append('ignored_repository', path);
            }
            if (this.configuration.getValue<boolean>('git.ignoreSubmodules')) params.set('ignore_submodules', 'true');
            const similarity = this.configuration.getValue<number>('git.similarityThreshold');
            if (similarity > 0 && similarity <= 100 && similarity !== 50) {
              params.set('similarity_threshold', String(Math.trunc(similarity)));
            }
            const statusLimit = this.configuration.getValue<number>('git.statusLimit');
            if (Number.isFinite(statusLimit) && statusLimit >= 0 && statusLimit !== 10000) {
              params.set('status_limit', String(Math.trunc(statusLimit)));
            }
            const submoduleLimit = this.configuration.getValue<boolean>('git.detectSubmodules')
              ? Math.max(0, Math.trunc(this.configuration.getValue<number>('git.detectSubmodulesLimit'))) : 0;
            if (submoduleLimit !== 10) params.set('submodule_limit', String(submoduleLimit));
            if (this.configuration.getValue<boolean>('git.detectWorktrees')) {
              params.set('worktree_limit', String(Math.max(0, Math.trunc(this.configuration.getValue<number>('git.detectWorktreesLimit')))));
            }
            const detection = this.configuration.getValue<boolean | 'subFolders' | 'openEditors'>('git.autoRepositoryDetection');
            if (detection === true || detection === 'subFolders') {
              const depth = this.configuration.getValue<number>('git.repositoryScanMaxDepth');
              if (depth !== 1) params.set('scan_depth', String(depth));
              for (const folder of this.configuration.getValue<string[]>('git.repositoryScanIgnoredFolders')) params.append('ignored_folder', folder);
              for (const path of this.configuration.getValue<string[]>('git.scanRepositories')) params.append('scan_path', path);
            } else params.set('scan_depth', '0');
            if (detection === true || detection === 'openEditors') {
              this.collectEditorDirectories();
              for (const directory of this.editorDirectories) {
                if (!params.getAll('scan_path').includes(directory)) params.append('scan_path', directory);
              }
            }
            const paths = new Set([
              ...this.storage.getObject<string[]>(this.repositoryPreference(selectedKey), StorageScope.PROFILE, []),
              ...params.getAll('scan_path'),
            ]);
            params.delete('scan_path');
            for (const path of [...paths].slice(0, 128)) params.append('scan_path', path);
            const query = params.toString();
            const baseline = this.snapshot.status;
            const cursor = !refresh && query === baselineQuery ? baseline?.status_cursor : undefined;
            if (refresh) params.set('refresh', 'true');
            if (cursor) params.set('since', cursor);
            refresh = false;
            let status = await gateway.request<WorkspaceGitStatusDTO>(
              '/api/v1/workspace/git/status' + (params.size ? '?' + params : ''), { signal: controller.signal }, requestKey);
            if (status.workspace_id !== target.workspace_id) throw new Error(t('workbench.git.ownerMismatch'));
            if (!controller.signal.aborted && captured === generation) {
              if (status.partial) {
                if (!cursor || !baseline) throw new Error(t('workbench.git.ownerMismatch'));
                const changed = new Map(status.repositories.map(repository => [repository.repository_id, repository]));
                status = { ...status, partial: false, repositories: baseline.repositories.map(repository =>
                  changed.get(repository.repository_id) ?? repository) };
              }
              baselineQuery = query;
              this.publish({ ...this.snapshot, status, gitError: disconnected ? t('workbench.files.gitReconnecting') : undefined });
              if (this.openedParent(selectedKey, status) !== parent) generation++;
            }
          } catch (failure) {
            if (!controller.signal.aborted && captured === generation) {
              this.publish({ ...this.snapshot, gitError: String(failure) });
            }
          }
        } while (!controller.signal.aborted && captured !== generation);
      })().finally(() => { inFlight = undefined; });
    };
    void streamWorkspaceFileEvents(0, [], {
      workspaceId: requestKey, gitStatusWorkspaceId: target.workspace_id, signal: controller.signal,
      onReady: () => {
        disconnected = false;
        void request(connected);
        connected = true;
      },
      onBatch: () => { void request(); },
      onDisconnected: () => {
        if (controller.signal.aborted) return;
        disconnected = true;
        this.publish({ ...this.snapshot, gitError: t('workbench.files.gitReconnecting') });
      },
    }).catch((failure: unknown) => {
      if (!controller.signal.aborted) {
        this.publish({ ...this.snapshot, gitError: String(failure) });
      }
    });
  }

  override dispose(): void {
    this.monitoring?.abort();
    this.autofetch?.controller.abort();
    super.dispose();
  }
}
registerSingleton(IWorkspaceBrowser, WorkspaceBrowser, InstantiationType.Delayed);
