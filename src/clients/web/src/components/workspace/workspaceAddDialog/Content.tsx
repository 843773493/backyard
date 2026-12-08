import { useState } from "react";
import ModalDialog from "../../overlays/ModalDialog";
import TooltipButton from "../../overlays/TooltipButton";
import GatewayDirectoryPicker from "../GatewayDirectoryPicker";
import { t } from "../../../../../shared/core/i18n/index.js";

import type { WorkspaceAddDialogProps } from "../WorkspaceAddDialog";
import { buildWorkspaceAddGatewayChoices, type WorkspaceAddGatewayChoice } from "./gatewayChoices";

export default function WorkspaceAddDialogContent({
  apiPort, workspaces, onClose, onOpenConnectionManager, onAdd,
}: WorkspaceAddDialogProps) {
  const [device, setDevice] = useState<WorkspaceAddGatewayChoice | null>(null);
  if (device) {
    return <GatewayDirectoryPicker apiPort={apiPort} connectionId={device.connectionId}
      title={t("gateway.workspaceAdd.selectFolder")} locationLabel={device.name}
      onBack={() => setDevice(null)} onClose={onClose} selectLabel={t("gateway.workspaceAdd.addWorkspace")}
      confirmMissingLabel={t("gateway.workspaceAdd.createDirectoryAndAdd")}
      onSelect={async selection => {
        await onAdd({ gateway_connection_id: device.connectionId, root_path: selection.path, create_directory: selection.missing });
        onClose();
      }} />;
  }
  const closeLabel = t("gateway.workspaceAdd.close");
  return (
    <ModalDialog className="workspace-dialog workspace-add-panel" labelledBy="workspace-add-title"
      onClose={onClose} dismissOnBackdrop initialFocus=".workspace-add-results button">
      <header className="workspace-add-header">
        <h2 id="workspace-add-title">{t("gateway.workspaceAdd.selectDevice")}</h2>
        <TooltipButton type="button" className="workspace-add-icon-button workspace-add-close"
          aria-label={closeLabel} tooltip={closeLabel} onClick={onClose}>
          <span className="codicon codicon-close" aria-hidden="true" />
        </TooltipButton>
      </header>
      <div className="workspace-add-results">
        {buildWorkspaceAddGatewayChoices(workspaces).map(choice => (
          <button type="button" key={choice.key} className="workspace-add-row"
            disabled={choice.status === "offline"} onClick={() => setDevice(choice)}>
            <span className={`codicon codicon-${choice.kind === "local" ? "device-desktop" : "remote"}`} aria-hidden="true" />
            <span className="workspace-add-device-label">
              <strong>{choice.name}</strong>
              {choice.kind === "remote" ? <small>{choice.detail}</small> : null}
            </span>
            {choice.status === "offline" ? <small>{t("gateway.workspaceAdd.sshConnectionError")}</small> :
              <span className="codicon codicon-chevron-right" aria-hidden="true" />}
          </button>
        ))}
      </div>
      <footer className="workspace-add-footer">
        <button type="button" className="workspace-add-connect" onClick={() => {
          onClose();
          onOpenConnectionManager();
        }}>
          <span className="codicon codicon-remote" aria-hidden="true" />
          {t("gateway.workspaceAdd.connectRemoteHost")}
        </button>
      </footer>
    </ModalDialog>
  );
}
