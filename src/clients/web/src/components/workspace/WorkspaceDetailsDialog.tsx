import { useEffect, useRef, useState } from "react";
import { t } from "../../../../shared/core/i18n/index.js";
import { gatewayWorkspaceKey, workspaceOwnerFromKey, workspaceResourceUri } from "../../api/workspaceIdentity";
import { getWorkspace } from "../../api/workspace";
import type { GatewayWorkspace } from "../../types/backend";
import { errorDiagnostic, errorSummary } from "../../utils/errorMessage";
import { failureSummary } from "../../../../shared/core/failurePresentation";
import CopyButton from "../feedback/CopyButton";
import PathLabel from "../feedback/PathLabel";
import { ActionButton } from "../feedback/ActionButton";
import PanelFeedback from "../feedback/PanelFeedback";
import { TooltipText } from "../overlays/TooltipButton";
import ModalDialog from "../overlays/ModalDialog";

export interface WorkspaceDetailsTarget { workspaceKey: string; entryGatewayId: string }

interface WorkspaceDetailsDialogProps {
  target: WorkspaceDetailsTarget;
  workspaces: GatewayWorkspace[];
  onClose: () => void;
  onOpen: (workspaceKey: string) => Promise<void>;
  onRename: (workspace: GatewayWorkspace) => void;
  onRemove: (workspaceKey: string, name: string) => void;
  onOpenSettings: (workspace: GatewayWorkspace, connectionId?: string) => Promise<void>;
  onOpenLogs: (workspace: GatewayWorkspace, connectionId?: string) => Promise<void>;
}

export default function WorkspaceDetailsDialog({ target, workspaces, onClose, onOpen,
  onRename, onRemove, onOpenSettings, onOpenLogs,
}: WorkspaceDetailsDialogProps) {
  const [pending, setPending] = useState<string>();
  const busy = pending !== undefined;
  const [error, setError] = useState<unknown>();
  const currentTarget = useRef({ key: target.workspaceKey });
  if (currentTarget.current.key !== target.workspaceKey) currentTarget.current = { key: target.workspaceKey };
  const owner = workspaceOwnerFromKey(target.workspaceKey);
  const uri = workspaceResourceUri(owner);
  const workspace = workspaces.find(item => gatewayWorkspaceKey(item) === target.workspaceKey);
  const [storage, setStorage] = useState<{ workspaceKey: string; directory?: string; error?: unknown }>();
  useEffect(() => { setError(undefined); setPending(undefined); }, [target.workspaceKey]);
  useEffect(() => {
    if (workspace?.status !== "ready") return;
    const controller = new AbortController(), workspaceKey = target.workspaceKey;
    void getWorkspace(0, workspaceKey, controller.signal).then(info => {
      if (info.workspace_id !== workspaceOwnerFromKey(workspaceKey).workspaceId) throw new Error(t("gateway.workspaceDetails.ownerChanged"));
      if (!controller.signal.aborted) setStorage({ workspaceKey, directory: info.data_directory ?? undefined });
    }).catch(cause => {
      if (!controller.signal.aborted) setStorage({ workspaceKey, error: cause });
    });
    return () => controller.abort();
  }, [target.workspaceKey, workspace?.status]);
  const run = async (key: string, operation: () => Promise<void>) => {
    const snapshot = currentTarget.current;
    setPending(key); setError(undefined);
    try { await operation(); if (currentTarget.current === snapshot) onClose(); }
    catch (cause) {
      if (currentTarget.current === snapshot) setError(cause);
    } finally { if (currentTarget.current === snapshot) setPending(undefined); }
  };
  // 原生来源选择器挂在工作台根，不能让模态层在它上方截获键盘和鼠标。
  if (pending === "settings") return null;
  const action = (key: string, label: string, operation: () => Promise<void>, reason?: string) => {
    const button = <ActionButton label={label} disabled={busy || !!reason} busy={pending === key}
      onClick={() => void run(key, operation)} />;
    return reason ? <TooltipText tooltip={reason}>{button}</TooltipText> : button;
  };
  const problem = [error && t("gateway.workspaceDetails.actionFailed", owner.gatewayId, owner.workspaceId, errorDiagnostic(error)),
    workspace?.connection_error].filter(Boolean).join("\n");
  const offline = workspace?.status !== "ready" ? t("gateway.workspaceDetails.offlineHint") : undefined;
  return <ModalDialog aria-busy={busy} className="workspace-dialog workspace-details-dialog" labelledBy="workspace-details-title" onClose={onClose}>
      <header className="workspace-dialog-header workspace-dialog-heading dialog-heading">
        <div><h2 id="workspace-details-title">{t("gateway.workspaceDetails.title")}</h2><p>{workspace?.name ?? owner.workspaceId}</p></div>
        {problem && <PanelFeedback summary={error ? errorSummary(error) : failureSummary(problem)} message={problem} />}
        <button type="button" className="workspace-dialog-icon-button" aria-label={t("gateway.workspaceDetails.close")} onClick={onClose}>×</button>
      </header>
      <div className="dialog-scroll-body">
        <dl className="workspace-dialog-grid property-list">
          <div><dt>{t("gateway.workspaceDetails.entryGateway")}</dt><dd><code>{target.entryGatewayId}</code></dd></div>
          <div><dt>{t("gateway.workspaceDetails.targetGateway")}</dt><dd><code>{owner.gatewayId}</code></dd></div>
          <div className="workspace-dialog-wide"><dt>{t("gateway.workspaceDetails.id")}</dt><dd><code>{owner.workspaceId}</code></dd></div>
          <div className="workspace-dialog-wide"><dt>{t("gateway.workspaceDetails.uri")}</dt><dd className="workspace-storage-path">
            <code>{uri}</code>
            <CopyButton iconOnly className="workspace-dialog-icon-button" label={t("navigation.clipboard.copyUri")} text={uri} />
          </dd></div>
          {workspace ? <>
            <div><dt>{t("gateway.workspaceDetails.status")}</dt><dd>{t(workspace.status === "ready" ? "gateway.control.available" : "gateway.runtime.offlineOrError")}</dd></div>
            <div><dt>{t("gateway.workspaceDetails.backend")}</dt><dd><code>{workspace.backend_id ?? t("gateway.workspaceDetails.unassigned")}</code></dd></div>
            <div className="workspace-dialog-wide"><dt>{t("gateway.workspaceDetails.generation")}</dt><dd><code>{workspace.backend_generation ?? t("gateway.workspaceDetails.unassigned")}</code></dd></div>
            <div className="workspace-dialog-wide"><dt>{t("gateway.workspaceDetails.endpoint")}</dt><dd><code>{workspace.backend_url}</code></dd></div>
            <div className="workspace-dialog-wide"><dt>{t("gateway.workspaceDetails.dataDirectory")}</dt><dd className="workspace-storage-path">
              {storage?.workspaceKey !== target.workspaceKey
                ? t(workspace.status === "ready" ? "gateway.diagnostics.loading" : "gateway.storage.unreported")
                : storage.error ? <PanelFeedback summary={errorSummary(storage.error)} message={errorDiagnostic(storage.error)} />
                : storage.directory ? <>
                  <PathLabel path={storage.directory} />
                  <CopyButton iconOnly className="workspace-dialog-icon-button" label={t("fileTree.menu.copyAbsolutePath")} text={storage.directory} />
                </> : t("gateway.storage.unreported")}
            </dd></div>
            <div className="workspace-dialog-wide"><dt>{t("gateway.workspaceDetails.members")}</dt><dd><ul>{workspace.affected_workspace_ids.map(id => {
              const member = workspaces.find(item => item.gateway_id === owner.gatewayId && item.workspace_id === id);
              return <li key={id}>{member?.name} <code>{id}</code></li>;
            })}</ul></dd></div>
            <div><dt>{t("gateway.workspaceDetails.registration")}</dt><dd>{t(workspace.managed ? "gateway.workspaceDetails.managed" : "gateway.workspaceDetails.external")}{workspace.system_default ? ` · ${t("gateway.workspaceDetails.systemDefault")}` : ""}</dd></div>
            <div><dt>{t("gateway.workspaceDetails.checkedAt")}</dt><dd>{workspace.checked_at}</dd></div>
            <div className="workspace-dialog-wide"><dt>{t("gateway.workspaceDetails.connections")}</dt><dd>
              {t(workspace.connection_kind === "remote_gateway" ? "gateway.workspaceDetails.remote" : "gateway.workspaceDetails.local")}
              {workspace.remote_gateways.map(connection => <div className="workspace-details-connection" key={connection.gateway_connection_id}>
                {connection.name} <code>{connection.gateway_connection_id}</code> · {connection.username}@{connection.host}:{connection.port}
                <div className="gateway-control-actions">
                  {action("settings", t("gateway.workspaceDetails.settings"), () => onOpenSettings(workspace, connection.gateway_connection_id))}
                  {action("logs:" + connection.gateway_connection_id, t("gateway.workspaceDetails.logs"), () => onOpenLogs(workspace, connection.gateway_connection_id))}
                </div>
              </div>)}
            </dd></div>
          </> : null}
        </dl>
        {!workspace ? <p className="workspace-dialog-error bkyd-error-notice" role="alert">{t("gateway.workspaceDetails.unavailable")}</p> : null}
        <details className="workspace-details-help">
          <summary>{t("gateway.workspaceDetails.help")}</summary>
          <p>{t("gateway.workspaceDetails.rootBinding")}</p>
          <p>{t("gateway.workspaceDetails.removeBoundary")}</p>
          <p>{t("gateway.storage.pathBoundary")}</p>
        </details>
      </div>
      <footer className="workspace-dialog-actions">
        {workspace ? <>
          {action("open", t("gateway.workspaceDetails.open"), () => onOpen(target.workspaceKey), offline)}
          <button type="button" disabled={busy} onClick={() => { onRename(workspace); onClose(); }}>{t("navigation.rename")}</button>
          {workspace.connection_kind !== "remote_gateway" ? <>
            {action("settings", t("gateway.workspaceDetails.settings"), () => onOpenSettings(workspace), offline)}
            {action("logs", t("gateway.workspaceDetails.logs"), () => onOpenLogs(workspace))}
          </> : null}
          {workspace.removable ? <button type="button" className="workspace-dialog-danger" disabled={busy} onClick={() => { onClose(); onRemove(target.workspaceKey, workspace.name); }}>{t("navigation.workspace.delete")}</button> : null}
        </> : null}
        <button type="button" onClick={onClose}>{t("gateway.workspaceDetails.close")}</button>
      </footer>
  </ModalDialog>;
}
