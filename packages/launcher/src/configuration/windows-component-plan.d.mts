interface AvailableUpdate {
  status: 'available';
  installed: { version: string };
  manifest: { version: string };
  bytes: number;
}

export function checkWindowsUpdate(root: string, settings?: { signal?: AbortSignal }): Promise<AvailableUpdate
  | { status: 'current'; installed: { version: string } }
  | { status: 'offline-required' }>;

export function stageWindowsUpdate(plan: AvailableUpdate, cache: string, settings?: {
  signal?: AbortSignal;
  onProgress?: (event: { component: string; received: number; planned: number }) => void;
}): Promise<{ folder: string; descriptor: string; received: number }>;
