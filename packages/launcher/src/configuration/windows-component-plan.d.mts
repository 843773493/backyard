interface AvailableUpdate {
  status: 'available';
  installed: { version: string; generation: string };
  index: { digest: string; expires_at: string };
  manifest: { version: string; commit: string };
  bytes: number;
}

export function readWindowsComponentInstallation(root: string): Promise<{ trust: { channel: string } } | null>;

export function windowsUpdateDefaultOrigin(channel?: string): URL | null;

export function checkWindowsUpdate(root: string, settings?: { signal?: AbortSignal; source?: URL | null }): Promise<AvailableUpdate
  | { status: 'current'; installed: { version: string } }
  | { status: 'offline-required' | 'source-required' }>;

export function stageWindowsUpdate(plan: AvailableUpdate, cache: string, settings?: {
  signal?: AbortSignal;
  onProgress?: (event: { received: number; planned: number; reused: number }) => void;
}): Promise<{ id: string; folder: string; descriptor: string; received: number }>;
