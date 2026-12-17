import { Emitter } from '../../../upstream/src/vs/base/common/event.js';
import { Disposable, toDisposable } from '../../../upstream/src/vs/base/common/lifecycle.js';
import { CommandsRegistry } from '../../../upstream/src/vs/platform/commands/common/commands.js';
import { InstantiationType, registerSingleton } from '../../../upstream/src/vs/platform/instantiation/common/extensions.js';
import { IUpdateService, State, UpdateType } from '../../../upstream/src/vs/platform/update/common/update.js';
import type { InstalledUpdateState } from '../../../../electron/main/installed-updates.mjs';

interface InstalledUpdateBridge {
  state(): Promise<InstalledUpdateState>;
  check(): Promise<void>;
  download(): Promise<void>;
  install(): Promise<void>;
  cancel(): Promise<void>;
  observe(receive: (value: InstalledUpdateState) => void): () => void;
}

function updateBridge() {
  return (window as Window & { boxteamInstalledUpdates?: InstalledUpdateBridge }).boxteamInstalledUpdates;
}

export function hasInstalledUpdates(): boolean {
  return Boolean(updateBridge());
}

interface PreparationDetails {
  downloadBudget?: number;
  reused?: number;
  error?: string;
}

export function installedUpdateDetails(state: State): PreparationDetails | undefined {
  return (state as State & { boxteamPreparation?: PreparationDetails }).boxteamPreparation;
}

function toWorkbenchState(value: InstalledUpdateState): State {
  const release = 'release' in value ? { version: value.release.commit, productVersion: value.release.version } : undefined;
  switch (value.phase) {
    case 'idle': return State.Idle(UpdateType.Setup, value.error, value.current);
    case 'checking': return State.CheckingForUpdates(true);
    case 'cancelling': return State.Cancelling;
    case 'available': return Object.assign(State.AvailableForDownload(release!), {
      boxteamPreparation: { downloadBudget: value.release.bytes },
    });
    case 'downloading': return Object.assign(
      State.Downloading(release, true, false, value.progress?.received, value.progress?.planned, value.started),
      { boxteamPreparation: { reused: value.progress?.reused } },
    );
    case 'ready': return Object.assign(State.Downloaded(release!, true, false), { boxteamPreparation: { error: value.error } });
    case 'installing': return State.Updating(release!, true);
  }
}

class InstalledUpdateService extends Disposable implements IUpdateService {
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
    this._register(CommandsRegistry.registerCommand('boxteam.update.cancel', () => this.bridge.cancel()));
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
    if (explicit) await this.bridge.check();
  }
  async downloadUpdate(explicit: boolean): Promise<void> {
    if (explicit) await this.bridge.download();
  }
  applyUpdate(): Promise<void> { return this.bridge.install(); }
  quitAndInstall(): Promise<void> { return this.applyUpdate(); }
  async isLatestVersion(): Promise<undefined> { return undefined; }
  async setInternalOrg(): Promise<void> {}
  async _applySpecificUpdate(): Promise<void> { throw new Error('请用完整 Windows 安装包离线安装。'); }
}

export function registerInstalledUpdateService(): void {
  if (hasInstalledUpdates()) registerSingleton(IUpdateService, InstalledUpdateService, InstantiationType.Delayed);
}
