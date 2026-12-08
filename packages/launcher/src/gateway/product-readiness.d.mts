export function verifyInstalledWorkspace(url: string): Promise<{
  gateway: unknown;
  workspace: unknown;
  workspaceId: string;
  requestId: string;
}>;
