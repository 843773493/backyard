export function windowsTrialPath(root: string): string;
export function readWindowsTrial(root: string, token?: string): {
  id: string;
  to: string;
  boxteamHome: string;
  indexDigest: string;
  receipt: string;
  desktopQuitReceipt?: boolean;
} | null;
export function clearCommittedWindowsDownload(
  root: string, trial: NonNullable<ReturnType<typeof readWindowsTrial>>, signal?: AbortSignal,
): Promise<void>;
export function readWindowsInstalledHome(root: string): string | null;
