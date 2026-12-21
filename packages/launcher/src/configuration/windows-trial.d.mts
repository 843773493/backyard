export function windowsTrialPath(root: string): string;
export function waitForWindowsUpdateExecutor(runRoot: string): Promise<void>;
export function readWindowsTrial(root: string, token?: string): {
  id: string;
  to: string;
  backyardHome: string;
  indexDigest: string;
  receipt: string;
  desktopQuitReceipt?: boolean;
} | null;
export function waitForWindowsUpdateCommit(
  root: string, trial: NonNullable<ReturnType<typeof readWindowsTrial>>, signal?: AbortSignal,
): Promise<string | null>;
export function readWindowsInstalledHome(root: string): string | null;
