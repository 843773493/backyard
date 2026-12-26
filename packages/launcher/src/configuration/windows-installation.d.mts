export interface WindowsVersion {
  version: string;
  manifest_sha256: string;
  commit?: string;
  credential_source_commit?: string;
}

export interface WindowsPending {
  id: string;
  target: WindowsVersion;
  from: WindowsVersion | null;
  home: string;
  receipt: string;
  indexDigest: string | null;
  rollback: boolean;
}

export interface WindowsInstallation {
  protocol: 2;
  edition: 'stable' | 'insiders';
  home: string;
  current: WindowsVersion | null;
  previous: WindowsVersion | null;
  pending: WindowsPending | null;
  skipped_digest?: string | null;
  committed_operation?: string | null;
  trust?: { protocol: number; channel: string; public_key: string; edition?: string } | null;
  failure?: { operation: string; version: string; error: string };
  accepted?: { sequence: number; digest: string } | null;
}

export function windowsVersionRoot(root: string, selected: WindowsVersion): string;
export function readWindowsVersionManifest(root: string, selected: WindowsVersion, edition: string): Promise<{
  protocol: number; version: string; target: string; commit: string;
  components: { id: string; paths: string[]; content_sha256: string; content_bytes: number }[];
}>;
export function verifyWindowsVersion(root: string, selected: WindowsVersion, edition: string): Promise<string>;
export function readWindowsInstallation(root: string): Promise<WindowsInstallation>;
export function readWindowsStartupCredentialSource(root: string, runtime: {
  version: string; edition: string; runtimeRoot: string;
}, backyardHome: string): Promise<string | null>;
export function beginWindowsSwitch(root: string, state: WindowsInstallation, target: WindowsVersion, options?: {
  id?: string; indexDigest?: string | null; rollback?: boolean;
}): Promise<WindowsPending>;
export function settleWindowsSwitch(root: string, state: WindowsInstallation, pending: WindowsPending,
  receipt: Record<string, unknown> | null, options: { accepted: boolean; verifiedRuntime?: boolean; attempted?: boolean; failure?: string }): Promise<WindowsInstallation>;
export function cleanWindowsVersions(root: string, state: WindowsInstallation,
  occupied: (path: string) => Promise<boolean>): Promise<void>;
