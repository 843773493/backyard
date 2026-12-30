import type { GatewayWorkspace, WorkspaceDirectoryTarget } from "../../../types/backend";
import { t } from "../../../../../shared/core/i18n/index.js";

export interface WorkspaceAddGatewayChoice {
  key: string;
  target?: WorkspaceDirectoryTarget;
  kind: "local" | "remote";
  name: string;
  detail: string;
  status: "ready" | "offline";
}

export function buildWorkspaceAddGatewayChoices(
  workspaces: GatewayWorkspace[],
): WorkspaceAddGatewayChoice[] {
  const remoteGroups = new Map<string, {
    remote: GatewayWorkspace["remote_gateways"][number];
    hasReadyWorkspace: boolean;
  }>();
  for (const workspace of workspaces) {
    for (const remote of workspace.remote_gateways) {
      const connectionId = remote.gateway_connection_id;
      const group = remoteGroups.get(connectionId);
      remoteGroups.set(connectionId, {
        remote: group?.remote ?? remote,
        hasReadyWorkspace: !!group?.hasReadyWorkspace || !workspace.connection_error,
      });
    }
  }

  const choices: WorkspaceAddGatewayChoice[] = [
    {
      key: "local",
      kind: "local",
      name: t("gateway.workspaceAdd.currentComputer"),
      detail: "",
      status: "ready",
    },
  ];
  for (const [connectionId, group] of remoteGroups) {
    const remote = group.remote;
    const sshAlias = remote.ssh_config_host?.trim() ?? "";
    const customName = remote.name.trim();
    const displayName =
      sshAlias ||
      (customName && customName !== remote.host ? customName : "") ||
      `${remote.username}@${remote.host}`;
    const address = `${remote.username}@${remote.host}:${remote.port}`;
    choices.push({
      key: connectionId,
      target: { gateway_id: remote.gateway_id, gateway_connection_id: connectionId },
      kind: "remote",
      name: displayName,
      detail: address,
      status: group.hasReadyWorkspace ? "ready" : "offline",
    });
  }
  return choices;
}
