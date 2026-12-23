import type { WindowsInstallation } from './windows-installation.mjs';

interface Installation {
  root: string;
  versionRoot: string;
  state: WindowsInstallation;
  installed: { version: string; generation: string; commit: string; digests: Map<string, string> };
  trust: NonNullable<WindowsInstallation['trust']>;
  accepted: WindowsInstallation['accepted'];
}

interface AvailableUpdate {
  status: 'available';
  installed: Installation['installed'];
  index: { digest: string; manifest_sha256: string; sequence: number; expires_at: string };
  manifest: { version: string; commit: string };
  bytes: number;
}

export function readWindowsComponentInstallation(root: string): Promise<Installation | null>;

export function windowsUpdateDefaultOrigin(channel?: string): URL | null;

export function checkWindowsUpdate(root: string, settings?: { signal?: AbortSignal; automatic?: boolean; source?: URL | null }): Promise<AvailableUpdate
  | { status: 'current'; installed: { version: string } }
  | { status: 'offline-required' | 'source-required' | 'skipped' }>;

export function stageWindowsUpdate(plan: AvailableUpdate, cache: string, settings?: {
  signal?: AbortSignal;
  id?: string;
  onProgress?: (event: { received: number; planned: number; reused: number }) => void;
}): Promise<{ id: string; folder: string; descriptor: string; received: number }>;
