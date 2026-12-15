import { gatewayWorkspaceKey } from "../../../api/workspaceIdentity";
import { t } from "../../../../../shared/core/i18n/index.js";
import { useMemo, useState } from "react";
import type { GatewayWorkspace } from "../../../types/backend";
import { failureSummary } from "../../../../../shared/core/failurePresentation";
import TooltipButton, { TooltipText } from "../../overlays/TooltipButton";
import { copyTextToClipboard } from "../../../utils/clipboard";

interface GatewayBackendRuntimeActions {
  onViewLogs?: () => void;
  onLoadWorkspace: (workspaceKey: string) => Promise<void>;
  onUnloadWorkspace: (workspaceKey: string) => Promise<void>;
  onSafeRestartBackend: (workspaceKey: string) => Promise<void>;
  onForceRestartBackend: (workspaceKey: string) => Promise<void>;
  onShowForceRestart: (anchor: HTMLElement, run: () => Promise<void>) => void;
}

export default function GatewayBackendRuntimePanel({
  workspaces, workspaceKey, gatewayConnectionId, onLoadWorkspace, onUnloadWorkspace,
  onSafeRestartBackend, onForceRestartBackend, onShowForceRestart, onViewLogs,
}: GatewayBackendRuntimeActions & { workspaces: GatewayWorkspace[]; workspaceKey: string; gatewayConnectionId?: string }) {
  const [query, setQuery] = useState("");
  const [actionBusy, setActionBusy] = useState(false);
  const [copyError, setCopyError] = useState<string | null>(null);
  const [copiedBackendKey, setCopiedBackendKey] = useState<string>();
  const workspaceByKey = useMemo(() => {
    const index = new Map<string, GatewayWorkspace>();
    for (const workspace of workspaces) {
      index.set(gatewayWorkspaceKey(workspace), workspace);
    }
    return index;
  }, [workspaces]);
  const backendRuntimes = useMemo(() => {
    const workspacesByBackend = new Map<string, GatewayWorkspace[]>();
    for (const workspace of workspaces) {
      if (!workspace.managed) continue;
      const backendKey = JSON.stringify([workspace.gateway_id, workspace.backend_generation ?? workspace.workspace_id]);
      const backendWorkspaces = workspacesByBackend.get(backendKey) ?? [];
      backendWorkspaces.push(workspace);
      workspacesByBackend.set(backendKey, backendWorkspaces);
    }
    return [...workspacesByBackend.entries()].map(([backendKey, backendWorkspaces]) => {
      const representativeWorkspace = backendWorkspaces.find((workspace) => workspace.system_default) ?? backendWorkspaces[0];
      const backendWorkspaceIds = representativeWorkspace.backend_generation
        ? representativeWorkspace.affected_workspace_ids
        : [representativeWorkspace.workspace_id];
      const associatedWorkspaces = backendWorkspaceIds.map(workspace_id => ({
        id: workspace_id,
        workspace: workspaceByKey.get(gatewayWorkspaceKey({ gateway_id: representativeWorkspace.gateway_id, workspace_id })),
      }));
      return {
        backendKey,
        representativeWorkspace,
        associatedWorkspaces,
        allWorkspacesReady: backendWorkspaces.every((workspace) => workspace.status === "ready"),
      };
    });
  }, [workspaces, workspaceByKey]);
  const visibleBackends = backendRuntimes.filter(backend => backend.associatedWorkspaces.some(({ id }) =>
    gatewayWorkspaceKey({ gateway_id: backend.representativeWorkspace.gateway_id, workspace_id: id }) === workspaceKey));
  const runRuntimeAction = async (runtimeAction: () => Promise<void>) => {
    setActionBusy(true);
    try { await runtimeAction(); }
    finally { setActionBusy(false); }
  };
  return <section aria-label={t("gateway.control.runtime")}>
    {copyError ? <div className="gateway-console-alert failure-summary bt-error-notice" role="alert">{copyError}</div> : null}
    {visibleBackends.map(({ backendKey, representativeWorkspace, associatedWorkspaces, allWorkspacesReady }) => {
      const selectedWorkspace = workspaceByKey.get(workspaceKey) ?? representativeWorkspace;
      const selectedWorkspaceKey = gatewayWorkspaceKey(selectedWorkspace);
      const backendGeneration = representativeWorkspace.backend_generation;
      // 多路由目录未探测所选连接，不能把它的 offline 当作进程已停。
      const routeUnconfirmed = Boolean(gatewayConnectionId && selectedWorkspace.remote_gateways.length > 1);
      const backendReady = !routeUnconfirmed && allWorkspacesReady;
      const workspacesLoaded = backendReady && associatedWorkspaces.every(({ workspace }) => workspace?.status === "ready");
      const loadsTogether = Boolean(backendGeneration && associatedWorkspaces.length > 1);
      const unloadRestricted = selectedWorkspace.system_default || !selectedWorkspace.removable;
      const unloadUnavailable = selectedWorkspace.status !== "ready" && !(routeUnconfirmed && selectedWorkspace.backend_generation);
      const unloadLabel = t("gateway.workspace.unloadAction");
      const term = associatedWorkspaces.length > 1 ? query.trim().toLowerCase() : "";
      const visible = associatedWorkspaces.filter(({ id, workspace }) => !term || [id, workspace?.name].some(value => value?.toLowerCase().includes(term)));
      const copied = copiedBackendKey === backendKey;
      const copyLabel = t(copied ? "gateway.connection.copied" : "gateway.runtime.copyDiagnostic");
      return <article className="gateway-runtime-summary" key={backendKey}>
        <header>
          <h2>{t("gateway.control.runtime")}</h2>
          <span className="gateway-runtime-state">
            <span className={`codicon codicon-${backendReady ? "pass" : "circle-outline"}`} aria-hidden="true" />
            {t(routeUnconfirmed ? "resources.status.unknown" : backendReady ? "gateway.runtime.running" : "gateway.runtime.offlineOrError")}
          </span>
          <TooltipText className="gateway-runtime-workspace-count" tooltip={t("gateway.runtime.backendWorkspacesHint")}>
            {t(workspacesLoaded ? "gateway.runtime.loadedWorkspaceCount" : "gateway.runtime.associatedWorkspaceCount", associatedWorkspaces.length)}
          </TooltipText>
          {associatedWorkspaces.length > 1 && <input type="search" className="gateway-panel-search"
            aria-label={t("gateway.runtime.search")} placeholder={t("gateway.runtime.search")} value={query}
            onChange={event => setQuery(event.currentTarget.value)} />}
          <div className="gateway-control-actions gateway-runtime-backend-actions" role="group" aria-label={t("gateway.runtime.backendActions")}>
            {onViewLogs && <TooltipButton type="button" tooltip={selectedWorkspace.name} onClick={onViewLogs}>
              <span className="codicon codicon-output" aria-hidden="true" />{t("gateway.runtime.viewLogs")}
            </TooltipButton>}
            {loadsTogether && !allWorkspacesReady ? <TooltipButton type="button" disabled={actionBusy}
              tooltip={t("gateway.workspace.startBackendDetail")}
              onClick={() => void runRuntimeAction(() => onLoadWorkspace(gatewayWorkspaceKey(representativeWorkspace)))}>
              {t("gateway.runtime.startBackend")}
            </TooltipButton> : null}
            <TooltipButton type="button" disabled={actionBusy || !backendGeneration}
              tooltip={t("gateway.workspace.safeRestartDetail")}
              onClick={() => void runRuntimeAction(() => onSafeRestartBackend(selectedWorkspaceKey))}>
              {t("gateway.workspace.safeRestartAction")}
            </TooltipButton>
            <TooltipButton type="button" className="icon-only" disabled={actionBusy || !backendGeneration}
              aria-haspopup="menu" aria-label={t("gateway.runtime.moreActions")} tooltip={t("gateway.runtime.moreActionsHint")}
              onClick={event => onShowForceRestart(event.currentTarget, () => runRuntimeAction(() => onForceRestartBackend(selectedWorkspaceKey)))}>
              <span className="codicon codicon-ellipsis" aria-hidden="true" />
            </TooltipButton>
            <TooltipButton type="button" className="icon-only" aria-label={copyLabel} tooltip={copyLabel}
              onClick={() => {
                setCopyError(null);
                void copyTextToClipboard([
                  `Gateway: ${representativeWorkspace.gateway_id}`,
                  `Backend generation: ${backendGeneration ?? "-"}`,
                  ...associatedWorkspaces.map(({ id, workspace }) => `${workspace?.name ?? "Workspace"}: ${id}`),
                ].join("\n")).then(() => setCopiedBackendKey(backendKey), failure => setCopyError(failureSummary(failure)));
              }}><span className={`codicon codicon-${copied ? "check" : "copy"}`} aria-hidden="true" /></TooltipButton>
          </div>
        </header>
        <ul className="gateway-runtime-workspaces" aria-label={t("gateway.runtime.backendWorkspaces")}>
          {!visible.length && <li>{t("gateway.diagnostics.noMatch")}</li>}
          {visible.map(({ id, workspace }) => <li key={id} aria-current={id === selectedWorkspace.workspace_id || undefined}>
            <TooltipText className="gateway-runtime-name" tooltip={`${workspace?.name ?? ""} · ${id}`}>{workspace?.name ?? t("gateway.runtime.unavailableWorkspace")}</TooltipText>
            {id === selectedWorkspace.workspace_id && <small>{t("gateway.runtime.current")}</small>}
            <span>{t(routeUnconfirmed || !workspace ? "resources.status.unknown" : workspace.status === "ready"
              ? "gateway.runtime.ready" : workspace.status === "offline" ? "gateway.runtime.offline" : "resources.status.unknown")}</span>
            {id === selectedWorkspace.workspace_id ? <div className="gateway-control-actions" role="group" aria-label={t("gateway.runtime.workspaceActions")}>
              {!loadsTogether ? <TooltipButton type="button" disabled={actionBusy || allWorkspacesReady}
                tooltip={t("gateway.runtime.loadWorkspaceHint")}
                onClick={() => void runRuntimeAction(() => onLoadWorkspace(selectedWorkspaceKey))}>
                {t("gateway.workspace.loadAction")}
              </TooltipButton> : null}
              {unloadRestricted
                ? <TooltipText className="gateway-runtime-disabled-action" tooltip={t("gateway.runtime.unloadProtectedWorkspaceHint")}>
                  <button type="button" disabled>{unloadLabel}</button>
                </TooltipText>
                : <TooltipButton type="button" disabled={actionBusy || unloadUnavailable}
                  tooltip={t("gateway.runtime.unloadWorkspaceHint", selectedWorkspace.name)}
                  onClick={() => void runRuntimeAction(() => onUnloadWorkspace(selectedWorkspaceKey))}>{unloadLabel}</TooltipButton>}
            </div> : null}
          </li>)}
        </ul>
      </article>;
    })}
    {visibleBackends.length === 0 ? <p>{t("gateway.runtime.selectedWorkspaceNotManaged")}</p> : null}
    {actionBusy ? <p role="status">{t("gateway.runtime.actionPending")}</p> : null}
  </section>;
}
