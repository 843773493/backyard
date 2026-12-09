export function windowsTrialPath(root: string): string;
export function readWindowsTrial(root: string, token?: string): {
  id: string;
  to: string;
  boxteamHome: string;
  receipt: string;
  desktopQuitReceipt?: boolean;
} | null;
