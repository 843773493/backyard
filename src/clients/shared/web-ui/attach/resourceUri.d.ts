type WorkspaceOwner = { gatewayId: string; workspaceId: string };
export function workspaceResourceUri(owner: WorkspaceOwner): string;
export function runtimeResourceUri(owner: WorkspaceOwner, kind: "terminal" | "browser", id: string, pageId?: string): string;
