import type { WindowsInstallation, WindowsVersion } from './windows-installation.mjs';

export function refreshWindowsRegistration(root: string, selected: Pick<WindowsInstallation, 'edition'> & { current: WindowsVersion }): void;
export function windowsTrialPath(root: string): string;
export function recoverWindowsTrial(root: string): void;
export function readWindowsTrial(root: string, token?: string, closing?: boolean): {
  id: string;
  to: string;
  from?: string;
  manifestSha256: string;
  backyardHome: string;
  indexDigest: string | null;
  receipt: string;
  desktopQuitReceipt?: boolean;
} | null;
export function waitForWindowsUpdateCommit(
  root: string, trial: NonNullable<ReturnType<typeof readWindowsTrial>>, signal?: AbortSignal,
): Promise<string | null>;
export function readWindowsInstalledHome(root: string): string | null;
