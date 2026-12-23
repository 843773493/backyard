import type { InstalledUpdateState } from '../../../../electron/main/installed-updates.mjs';
import type { InstallationUpdateSnapshot } from '../../shell/installationUpdateView.js';

export interface InstalledUpdateSource {
  defaultUrl: string | null;
  sourceUrl: string | null;
}

interface InstalledUpdateBridge {
  installation(): Promise<InstallationUpdateSnapshot>;
  state(): Promise<InstalledUpdateState>;
  check(): Promise<boolean>;
  download(): Promise<void>;
  restart(): Promise<void>;
  retry(): Promise<boolean>;
  rollback(version: string): Promise<void>;
  cancel(): Promise<void>;
  source(): Promise<InstalledUpdateSource>;
  setSource(value: string | null): Promise<InstalledUpdateSource>;
  observe(receive: (value: InstalledUpdateState, recovered?: boolean) => void): () => void;
}

export function updateBridge() {
  return (globalThis.window as (Window & { backyardInstalledUpdates?: InstalledUpdateBridge }) | undefined)?.backyardInstalledUpdates;
}
