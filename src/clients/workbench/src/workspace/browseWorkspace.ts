import { Emitter } from '../../upstream/src/vs/base/common/event.js';
import { Disposable, toDisposable } from '../../upstream/src/vs/base/common/lifecycle.js';
import { createDecorator } from '../../upstream/src/vs/platform/instantiation/common/instantiation.js';
import { InstantiationType, registerSingleton } from '../../upstream/src/vs/platform/instantiation/common/extensions.js';
import { IStorageService, StorageScope, StorageTarget } from '../../upstream/src/vs/platform/storage/common/storage.js';
import { Action2, MenuId, registerAction2 } from '../../upstream/src/vs/platform/actions/common/actions.js';
import type { ServicesAccessor } from '../../upstream/src/vs/platform/instantiation/common/instantiation.js';
import { IQuickInputService } from '../../upstream/src/vs/platform/quickinput/common/quickInput.js';
import { Codicon } from '../../upstream/src/vs/base/common/codicons.js';
import { ContextKeyExpr } from '../../upstream/src/vs/platform/contextkey/common/contextkey.js';
import { VIEW_PANE_ID } from '../../upstream/src/vs/workbench/contrib/scm/common/scm.js';
import { t } from '../../../shared/core/i18n/index.js';
import { gatewayWorkspaceKey } from '../../../web/src/api/workspaceIdentity.js';
import { streamWorkspaceFileEvents } from '../../../web/src/api/stream/workspaceFileEvents.js';
import { onGatewayTokenInvalidated } from '../../../web/src/api/http.js';
import type { GatewayWorkspace } from '../../../web/src/types/backend.js';
import type { WorkspaceGitStatusDTO } from '../../../web/src/types/protocol_generated/boxteam/workspace/v2/public.js';
import { workspaceContext } from './workspaceContext.js';
import { gateway } from './agentApi.js';

export const IWorkspaceBrowser = createDecorator<IWorkspaceBrowser>('boxteam.workspaceBrowser');
export type IWorkspaceBrowser = WorkspaceBrowser;
export const selectBrowseWorkspace = 'boxteam.workspaceFiles.selectWorkspace';

type BrowseSnapshot = {
  target?: GatewayWorkspace;
  selectedKey?: string;
  status?: WorkspaceGitStatusDTO;
  selectionError?: string;
  gitError?: string;
};

/** 一个窗口一个浏览选择；仅当前可见的文件／SCM 持有共同观察。 */
class WorkspaceBrowser extends Disposable {
  declare readonly _serviceBrand: undefined;
  private readonly changes = this._register(new Emitter<void>());
  readonly onDidChange = this.changes.event;
  private snapshot: BrowseSnapshot = {};
  private entry?: string;
  private selected?: string;
  private observers = 0;
  private monitoring?: AbortController;

  constructor(@IStorageService private readonly storage: IStorageService) {
    super();
    this._register(toDisposable(workspaceContext.subscribe(() => this.updateTarget())));
    this._register(toDisposable(onGatewayTokenInvalidated(0, () => this.restart())));
    this.updateTarget();
  }

  get state(): BrowseSnapshot { return this.snapshot; }

  select(entry: string, target: GatewayWorkspace): void {
    const current = workspaceContext.getSnapshot();
    if (current.gatewayId !== entry) throw new Error(t('workbench.managementTarget.accessChanged'));
    const key = gatewayWorkspaceKey(target);
    if (!current.workspaces.some(candidate => gatewayWorkspaceKey(candidate) === key)) throw new Error(t('workbench.files.workspaceMissing'));
    this.selected = key;
    this.storage.store('boxteam.files.target:' + entry, key, StorageScope.PROFILE, StorageTarget.MACHINE);
    this.updateTarget();
  }

  expanded(key: string): string[] {
    return this.storage.getObject<string[]>('boxteam.files.expanded:' + key, StorageScope.PROFILE, []);
  }

  storeExpanded(key: string, paths: string[]): void {
    this.storage.store('boxteam.files.expanded:' + key, paths, StorageScope.PROFILE, StorageTarget.MACHINE);
  }

  observe() {
    this.observers++;
    if (this.observers === 1) {
      void workspaceContext.ensureReady().catch(() => this.updateTarget());
      this.restart();
    }
    return toDisposable(() => {
      if (--this.observers === 0) this.restart();
    });
  }

  refresh(): void { this.restart(true); }

  private publish(values: BrowseSnapshot): void {
    this.snapshot = values;
    this.changes.fire();
  }

  private updateTarget(): void {
    const context = workspaceContext.getSnapshot();
    const entry = context.gatewayId ?? undefined;
    if (this.entry !== entry) {
      this.entry = entry;
      this.selected = entry ? this.storage.get('boxteam.files.target:' + entry, StorageScope.PROFILE) : undefined;
    }
    if (!this.selected) {
      const ready = context.workspaces.filter(item => item.status === 'ready');
      const preferred = ready.find(item => gatewayWorkspaceKey(item) === context.activeId)
        ?? ready.find(item => item.gateway_id === entry && item.system_default) ?? ready[0];
      if (preferred) this.selected = gatewayWorkspaceKey(preferred);
    }
    const target = context.workspaces.find(item => gatewayWorkspaceKey(item) === this.selected);
    const error = context.error ?? (!context.loading && (target?.status !== 'ready')
      ? target ? t('workbench.git.workspaceUnavailable', target.status) : t('workbench.files.workspaceMissing') : undefined);
    if (this.selected === this.snapshot.selectedKey && target?.gateway_id === this.snapshot.target?.gateway_id
      && target?.backend_generation === this.snapshot.target?.backend_generation
      && target?.status === this.snapshot.target?.status && error === this.snapshot.selectionError) {
      if (target?.name !== this.snapshot.target?.name) this.publish({ ...this.snapshot, target });
      return;
    }
    this.snapshot = { selectedKey: this.selected, target, selectionError: error };
    this.restart();
  }

  private restart(refresh = false): void {
    this.monitoring?.abort();
    this.monitoring = undefined;
    const { target, selectedKey } = this.snapshot;
    this.publish({ target, selectedKey, selectionError: this.snapshot.selectionError });
    if (!this.observers || target?.status !== 'ready' || !selectedKey || this.snapshot.selectionError) return;
    const controller = this.monitoring = new AbortController();
    let generation = 0, reading = false;
    let connected = false;
    const request = async () => {
      if (controller.signal.aborted) return;
      generation++;
      if (reading || !connected) return;
      reading = true;
      try {
        let captured: number;
        do {
          captured = generation;
          try {
            const params = refresh ? '?refresh=true' : '';
            refresh = false;
            const status = await gateway.request<WorkspaceGitStatusDTO>(
              '/api/v1/workspace/git/status' + params, { signal: controller.signal }, selectedKey);
            if (status.workspace_id !== target.workspace_id) throw new Error(t('workbench.git.ownerMismatch'));
            if (!controller.signal.aborted && connected && captured === generation) this.publish({ ...this.snapshot, status, gitError: undefined });
          } catch (failure) {
            if (!controller.signal.aborted && connected && captured === generation) {
              this.publish({ ...this.snapshot, status: undefined, gitError: String(failure) });
            }
          }
        } while (!controller.signal.aborted && connected && captured !== generation);
      } finally {
        reading = false;
      }
    };
    void streamWorkspaceFileEvents(0, [], {
      workspaceId: selectedKey, gitStatusWorkspaceId: target.workspace_id, signal: controller.signal,
      onReady: () => { connected = true; void request(); },
      onBatch: () => { void request(); },
      onDisconnected: () => {
        if (controller.signal.aborted) return;
        connected = false;
        generation++;
        this.publish({ ...this.snapshot, status: undefined, gitError: t('workbench.files.gitReconnecting') });
      },
    }).catch((failure: unknown) => {
      if (!controller.signal.aborted) {
        connected = false;
        this.publish({ ...this.snapshot, status: undefined, gitError: String(failure) });
      }
    });
  }

  override dispose(): void {
    this.monitoring?.abort();
    super.dispose();
  }
}
registerSingleton(IWorkspaceBrowser, WorkspaceBrowser, InstantiationType.Delayed);

registerAction2(class SelectWorkspace extends Action2 {
  constructor() {
    super({ id: selectBrowseWorkspace, title: { value: t('workbench.files.selectWorkspace'), original: 'Choose Workspace' },
      icon: Codicon.folderOpened, f1: false,
      menu: { id: MenuId.SCMTitle, group: 'navigation', order: 0,
        when: ContextKeyExpr.equals('view', VIEW_PANE_ID) },
    });
  }

  async run(accessor: ServicesAccessor): Promise<void> {
    const browser = accessor.get(IWorkspaceBrowser), quick = accessor.get(IQuickInputService);
    const { gatewayId, workspaces } = await workspaceContext.ensureReady();
    if (!gatewayId) throw new Error(t('workbench.managementTarget.gatewayNotReady'));
    const selected = await quick.pick(workspaces.map(target => ({
      target, label: target.name, description: target.gateway_id,
      detail: target.status !== 'ready' ? target.status : undefined,
      picked: gatewayWorkspaceKey(target) === browser.state.selectedKey,
    })), { title: t('workbench.files.selectWorkspace'), placeHolder: t('workbench.files.choose') });
    if (selected) browser.select(gatewayId, selected.target);
  }
});
