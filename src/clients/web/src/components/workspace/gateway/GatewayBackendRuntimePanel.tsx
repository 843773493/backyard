import { gatewayWorkspaceKey } from "../../../api/workspaceIdentity";
import { t } from "../../../../../shared/core/i18n/index.js";
import { useMemo, useState } from "react";
import type { GatewayWorkspace } from "../../../types/backend";
import { failureSummary } from "../../../../../shared/core/failurePresentation";
import TooltipButton from "../../overlays/TooltipButton";
import { copyTextToClipboard } from "../../../utils/clipboard";

interface GatewayBackendRuntimeActions {
  onStart: (id: string) => Promise<void>;
  onStop: (id: string) => Promise<void>;
  onSafeRestart: (id: string) => Promise<void>;
  onForceRestart: (id: string) => Promise<void>;
  onShowForceRestart: (anchor: HTMLElement, run: () => Promise<void>) => void;
}

export default function GatewayBackendRuntimePanel({
  workspaces, workspaceKey, onStart, onStop, onSafeRestart, onForceRestart, onShowForceRestart,
}: GatewayBackendRuntimeActions & { workspaces: GatewayWorkspace[]; workspaceKey: string }) {
  const [actionBusy, setActionBusy] = useState(false);
  const [copyError, setCopyError] = useState<string | null>(null);
  const [copiedGroup, setCopiedGroup] = useState<string>();
  const workspaceById = useMemo(() => {
    const index = new Map<string, GatewayWorkspace>();
    for (const workspace of workspaces) {
      index.set(gatewayWorkspaceKey(workspace), workspace);
    }
    return index;
  }, [workspaces]);
  const managedWorkspaces = useMemo(
    () => workspaces.filter((workspace) => workspace.managed),
    [workspaces],
  );
  const runtimeGroups = useMemo(() => {
    const groups = new Map<string, GatewayWorkspace[]>();
    for (const workspace of managedWorkspaces) {
      const groupKey = JSON.stringify([workspace.gateway_id, workspace.backend_generation ?? workspace.workspace_id]);
      const groupMembers = groups.get(groupKey) ?? [];
      groupMembers.push(workspace);
      groups.set(groupKey, groupMembers);
    }
    return [...groups.entries()].map(([groupKey, groupMembers]) => {
      const groupTarget = groupMembers.find((workspace) => workspace.system_default) ?? groupMembers[0];
      const memberWorkspaceIds = groupTarget.backend_generation
        ? groupTarget.affected_workspace_ids
        : [groupTarget.workspace_id];
      const memberWorkspaces = memberWorkspaceIds.map((workspaceId) => workspaceById.get(gatewayWorkspaceKey({ gateway_id: groupTarget.gateway_id, workspace_id: workspaceId })));
      return {
        groupKey,
        groupTarget,
        memberWorkspaceIds,
        memberWorkspaces,
        allMembersReady: groupMembers.every((workspace) => workspace.status === "ready"),
      };
    });
  }, [managedWorkspaces, workspaceById]);
  const visibleGroups = runtimeGroups.filter(group => group.memberWorkspaceIds.some(id =>
    gatewayWorkspaceKey({ gateway_id: group.groupTarget.gateway_id, workspace_id: id }) === workspaceKey));
  const runRuntimeAction = async (runtimeAction: () => Promise<void>) => {
    setActionBusy(true);
    try { await runtimeAction(); }
    finally { setActionBusy(false); }
  };
  return <section aria-label={t("gateway.runtime.section")}>
    {copyError ? <div className="gateway-console-alert failure-summary bt-error-notice" role="alert">{copyError}</div> : null}
    {visibleGroups.map((runtimeGroup) => {
      const {
        groupKey,
        groupTarget,
        memberWorkspaceIds,
        memberWorkspaces,
        allMembersReady,
      } = runtimeGroup;
      const selected = workspaceById.get(workspaceKey) ?? groupTarget;
      const copied = copiedGroup === groupKey;
      const copyLabel = t(copied ? "gateway.connection.copied" : "gateway.runtime.copyDiagnostic");
      return <article className="gateway-connection-section gateway-runtime-summary" key={groupKey}>
        <header>
          <h2>{groupTarget.name}</h2>
          <span className="gateway-runtime-state">
            <span className={`codicon codicon-${allMembersReady ? "pass" : "circle-outline"}`} aria-hidden="true" />
            {t(allMembersReady ? "gateway.runtime.running" : "gateway.runtime.offlineOrError")}
            {" · "}{t("gateway.runtime.sharedWorkspaceCount", memberWorkspaceIds.length)}
          </span>
          <TooltipButton type="button" className="workspace-add-icon-button" aria-label={copyLabel} tooltip={copyLabel}
            onClick={() => {
              setCopyError(null);
              void copyTextToClipboard([
                `Gateway: ${groupTarget.gateway_id}`,
                `Backend generation: ${groupTarget.backend_generation ?? "-"}`,
                ...memberWorkspaceIds.map((id, index) => `${memberWorkspaces[index]?.name ?? "Workspace"}: ${id}`),
              ].join("\n")).then(() => setCopiedGroup(groupKey), failure => setCopyError(failureSummary(failure)));
            }}><span className={`codicon codicon-${copied ? "check" : "copy"}`} aria-hidden="true" /></TooltipButton>
        </header>
        {memberWorkspaceIds.length > 1 ? <ul className="gateway-runtime-members" aria-label={t("gateway.runtime.currentMembers")}>
          {memberWorkspaceIds.map((id, index) => <li key={id}>
            {memberWorkspaces[index]?.name ?? t("gateway.runtime.unavailableWorkspace")}
          </li>)}
        </ul> : null}
        <div className="gateway-control-actions">
          <button type="button" disabled={actionBusy || allMembersReady} onClick={() => void runRuntimeAction(() => onStart(gatewayWorkspaceKey(groupTarget)))}>
            {t(groupTarget.backend_generation && memberWorkspaceIds.length > 1 ? "gateway.runtime.startGroup" : "gateway.workspace.startAction")}
          </button>
          <button type="button" disabled={actionBusy || selected.status !== "ready" || selected.system_default || !selected.removable}
            onClick={() => void runRuntimeAction(() => onStop(gatewayWorkspaceKey(selected)))}>{t("gateway.workspace.stopAction")}</button>
          <button type="button" disabled={actionBusy || !groupTarget.backend_generation} onClick={() => void runRuntimeAction(() => onSafeRestart(gatewayWorkspaceKey(groupTarget)))}>{t("gateway.runtime.safeRestart")}</button>
          <TooltipButton type="button" className="icon-only" disabled={actionBusy || !groupTarget.backend_generation}
            aria-haspopup="menu" aria-label={t("gateway.runtime.moreActions")} tooltip={t("gateway.runtime.moreActions")}
            onClick={event => onShowForceRestart(event.currentTarget, () => runRuntimeAction(() => onForceRestart(gatewayWorkspaceKey(groupTarget))))}>
            <span className="codicon codicon-ellipsis" aria-hidden="true" />
          </TooltipButton>
        </div>
      </article>;
    })}
    {visibleGroups.length === 0 ? <p>{t("gateway.runtime.selectedWorkspaceNotManaged")}</p> : null}
    {actionBusy ? <p role="status">{t("gateway.runtime.waitForGroup")}</p> : null}
  </section>;
}
