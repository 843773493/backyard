import type { InstalledUpdateState } from '../../../../electron/main/installed-updates.mjs';

export interface InstalledUpdateSource {
  defaultUrl: string | null;
  sourceUrl: string | null;
}

interface InstalledUpdateBridge {
  state(): Promise<InstalledUpdateState>;
  check(): Promise<boolean>;
  download(): Promise<void>;
  restart(): Promise<void>;
  cancel(): Promise<void>;
  source(): Promise<InstalledUpdateSource>;
  setSource(value: string | null): Promise<InstalledUpdateSource>;
  observe(receive: (value: InstalledUpdateState) => void): () => void;
}

export function updateBridge() {
  return (globalThis.window as (Window & { backyardInstalledUpdates?: InstalledUpdateBridge }) | undefined)?.backyardInstalledUpdates;
}
