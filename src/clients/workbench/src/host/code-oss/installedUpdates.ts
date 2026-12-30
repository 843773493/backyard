import { Emitter } from '../../../upstream/src/vs/base/common/event.js';
import { Disposable, toDisposable } from '../../../upstream/src/vs/base/common/lifecycle.js';
import { CommandsRegistry } from '../../../upstream/src/vs/platform/commands/common/commands.js';
import { IUpdateService, State, UpdateType } from '../../../upstream/src/vs/platform/update/common/update.js';
import type { InstalledUpdateState } from '../../../../electron/main/installed-updates.mjs';
import { updateBridge } from './installedUpdateBridge.js';

export function hasInstalledUpdates(): boolean {
  return Boolean(updateBridge());
}

interface PreparationDetails {
  downloadBudget?: number;
  reused?: number;
  error?: string;
  preparing?: boolean;
  backgroundError?: boolean;
}

export function installedUpdateDetails(state: State): PreparationDetails | undefined {
  return (state as State & { backyardPreparation?: PreparationDetails }).backyardPreparation;
}

function toWorkbenchState(value: InstalledUpdateState): State {
  const release = 'release' in value ? { version: value.release.commit, productVersion: value.release.version } : undefined;
  switch (value.phase) {
    case 'idle': return Object.assign(State.Idle(UpdateType.Setup, value.error), {
      backyardPreparation: { backgroundError: value.backgroundError },
    });
    case 'checking': return State.CheckingForUpdates(true);
    case 'cancelling': return State.Cancelling;
    case 'available': return Object.assign(State.AvailableForDownload(release!), {
      backyardPreparation: { downloadBudget: value.release.bytes },
    });
    case 'downloading': return Object.assign(
      State.Downloading(release, true, false, value.progress?.received, value.progress?.planned, value.started),
      { backyardPreparation: { reused: value.progress?.reused } },
    );
    case 'preparing': return Object.assign(State.Updating(release!, true), { backyardPreparation: { preparing: true } });
    case 'ready': return Object.assign(State.Ready(release!, true, false), { backyardPreparation: { error: value.error } });
    case 'restarting': return State.Restarting(release!);
  }
}

export class InstalledUpdateService extends Disposable implements IUpdateService {
  declare readonly _serviceBrand: undefined;
  private readonly bridge = updateBridge()!;
  private readonly updates = this._register(new Emitter<State>());
  readonly onStateChange = this.updates.event;
  private current = State.Uninitialized as State;
  get state() { return this.current; }

  constructor() {
    super();
    let seenEvent = false;
    this._register(toDisposable(this.bridge.observe(value => {
      seenEvent = true;
      this.setState(toWorkbenchState(value));
    })));
    this._register(CommandsRegistry.registerCommand('backyard.update.cancel', () => this.bridge.cancel()));
    void this.bridge.state().then(value => {
      if (!seenEvent) this.setState(toWorkbenchState(value));
    }, error => {
      if (!seenEvent) this.setState(State.Idle(UpdateType.Setup, String(error)));
    });
  }

  private setState(value: State): void {
    this.current = value;
    this.updates.fire(value);
  }

  async checkForUpdates(explicit: boolean): Promise<void> {
    if (explicit && await this.bridge.check()) {
      // 只向发起检查的窗口交付一次提示，共享快照继续表示空闲。
      this.updates.fire(State.Idle(UpdateType.Setup, undefined, true));
    }
  }
  async downloadUpdate(explicit: boolean): Promise<void> {
    if (explicit) await this.bridge.download();
  }
  async applyUpdate(): Promise<void> {}
  quitAndInstall(): Promise<void> { return this.bridge.restart(); }
  async isLatestVersion(): Promise<undefined> { return undefined; }
  // 上游实验组不参与本机更新通道与预下载策略。
  async setEarlyStagingDefault(): Promise<void> {}
  async setInternalOrg(): Promise<void> {}
  async _applySpecificUpdate(): Promise<void> { throw new Error('请用完整 Windows 安装包离线安装。'); }
}
