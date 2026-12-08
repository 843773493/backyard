import { gatewayWorkspaceKey } from "../../../api/workspaceIdentity";
import { t } from "../../../../../shared/core/i18n/index.js";
import { useContext, useMemo, useState } from "react";
import type { GatewayWorkspace } from "../../../types/backend";
import { errorDiagnostic, errorMessage } from "../../../utils/errorMessage";
import { failureSummary } from "../../../../../shared/core/failurePresentation";
import { ComposerDiagnosticsContext } from "../../composer/ComposerDiagnosticsContext";
import TooltipButton from "../../overlays/TooltipButton";
import { copyTextToClipboard } from "../../../utils/clipboard";

export interface GatewayBackendRuntimeActions {
  onStart: (id: string) => Promise<void>;
  onStop: (id: string) => Promise<void>;
  onSafeRestart: (id: string) => Promise<void>;
  onForceRestart: (id: string) => Promise<void>;
}

export default function GatewayBackendRuntimePanel({
  workspaces, workspaceKey, onStart, onStop, onSafeRestart, onForceRestart,
}: GatewayBackendRuntimeActions & { workspaces: GatewayWorkspace[]; workspaceKey?: string }) {
  const diagnostics = useContext(ComposerDiagnosticsContext);
  const [actionBusy, setActionBusy] = useState(false);
  const [actionError, setActionError] = useState<string | null>(null);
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
  const visibleGroups = runtimeGroups.filter(group => !workspaceKey || group.memberWorkspaceIds.some(id =>
    gatewayWorkspaceKey({ gateway_id: group.groupTarget.gateway_id, workspace_id: id }) === workspaceKey));
  const runRuntimeAction = async (target: GatewayWorkspace, runtimeAction: () => Promise<void>) => {
    setActionBusy(true);
    setActionError(null);
    try { await runtimeAction(); }
    catch (failure) {
      setActionError(errorMessage(failure));
      diagnostics(`Gateway=${target.gateway_id} workspace=${target.workspace_id}\n${errorDiagnostic(failure)}`);
    }
    finally { setActionBusy(false); }
  };
  return <section aria-label={t("gateway.runtime.section")}>
    {actionError ? <div className="gateway-console-alert failure-summary bt-error-notice" role="alert">{failureSummary(actionError)}</div> : null}
    {visibleGroups.map((runtimeGroup) => {
      const {
        groupKey,
        groupTarget,
        memberWorkspaceIds,
        memberWorkspaces,
        allMembersReady,
      } = runtimeGroup;
      const selected = (workspaceKey && workspaceById.get(workspaceKey)) || groupTarget;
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
              setActionError(null);
              void copyTextToClipboard([
                `Gateway: ${groupTarget.gateway_id}`,
                `Backend generation: ${groupTarget.backend_generation ?? "-"}`,
                ...memberWorkspaceIds.map((id, index) => `${memberWorkspaces[index]?.name ?? "Workspace"}: ${id}`),
              ].join("\n")).then(() => setCopiedGroup(groupKey), failure => setActionError(failureSummary(failure)));
            }}><span className={`codicon codicon-${copied ? "check" : "copy"}`} aria-hidden="true" /></TooltipButton>
        </header>
        {memberWorkspaceIds.length > 1 ? <ul className="gateway-runtime-members" aria-label={t("gateway.runtime.currentMembers")}>
          {memberWorkspaceIds.map((id, index) => <li key={id}>
            {memberWorkspaces[index]?.name ?? t("gateway.runtime.unavailableWorkspace")}
          </li>)}
        </ul> : null}
        <div className="gateway-control-actions">
          <button type="button" disabled={actionBusy || allMembersReady} onClick={() => void runRuntimeAction(groupTarget, () => onStart(gatewayWorkspaceKey(groupTarget)))}>
            {t(groupTarget.backend_generation && memberWorkspaceIds.length > 1 ? "gateway.runtime.startGroup" : "gateway.workspace.startAction")}
          </button>
          <button type="button" disabled={actionBusy || selected.status !== "ready" || selected.system_default || !selected.removable}
            onClick={() => void runRuntimeAction(selected, () => onStop(gatewayWorkspaceKey(selected)))}>{t("gateway.workspace.stopAction")}</button>
          <button type="button" disabled={actionBusy || !groupTarget.backend_generation} onClick={() => void runRuntimeAction(groupTarget, () => onSafeRestart(gatewayWorkspaceKey(groupTarget)))}>{t("gateway.runtime.safeRestart")}</button>
          <button type="button" className="danger-soft" disabled={actionBusy || !groupTarget.backend_generation} onClick={() => void runRuntimeAction(groupTarget, () => onForceRestart(gatewayWorkspaceKey(groupTarget)))}>{t("gateway.runtime.forceRestart")}</button>
        </div>
      </article>;
    })}
    {visibleGroups.length === 0 ? <p>{t("gateway.runtime.noManagedWorkspaces")}</p> : null}
    {actionBusy ? <p role="status">{t("gateway.runtime.waitForGroup")}</p> : null}
  </section>;
}
