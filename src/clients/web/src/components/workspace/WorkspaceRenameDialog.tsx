import PanelFeedback from '../feedback/PanelFeedback.js';
import { gatewayWorkspaceKey, nullableGatewayWorkspaceKey } from "../../api/workspaceIdentity";
import { useEffect, useRef, useState } from "react";
import { t } from "../../../../shared/core/i18n/index.js";
import ModalDialog from "../overlays/ModalDialog";
import { DialogActions } from "../overlays/WarmActionDialog";
import type { GatewayWorkspace } from "../../types/backend";
import { errorSummary } from "../../utils/errorMessage";

interface WorkspaceRenameDialogProps {
  workspace: GatewayWorkspace | null;
  onClose: () => void;
  onSubmit: (workspaceId: string, name: string) => Promise<string>;
}

export default function WorkspaceRenameDialog({
  workspace,
  onClose,
  onSubmit,
}: WorkspaceRenameDialogProps) {
  const [name, setName] = useState("");
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState<unknown>(null);
  const workspaceId = nullableGatewayWorkspaceKey(workspace);
  const currentTarget = useRef({ key: workspaceId });
  if (currentTarget.current.key !== workspaceId) currentTarget.current = { key: workspaceId };
  const workspaceName = workspace?.name ?? null;

  useEffect(() => {
    if (workspaceId === null || workspaceName === null) {
      return;
    }
    setName(workspaceName);
    setSubmitting(false);
    setError(null);
  }, [workspaceId, workspaceName]);

  if (!workspace) {
    return null;
  }

  const handleSubmit = async () => {
    const snapshot = currentTarget.current;
    const normalizedName = name.trim();
    if (!normalizedName) {
      setError(t("gateway.workspaceRename.nameRequired"));
      return;
    }
    setSubmitting(true);
    setError(null);
    try {
      await onSubmit(gatewayWorkspaceKey(workspace), normalizedName);
      if (currentTarget.current === snapshot) onClose();
    } catch (submitError) {
      if (currentTarget.current === snapshot) setError(submitError);
    } finally {
      if (currentTarget.current === snapshot) setSubmitting(false);
    }
  };

  return (
    <ModalDialog className="workspace-dialog" labelledBy="workspace-rename-dialog-title" initialFocus="input" busy={submitting} onClose={onClose}>
      <form
        onSubmit={(event) => {
          event.preventDefault();
          void handleSubmit();
        }}
      >
        <header className="workspace-dialog-header workspace-dialog-heading">
          <div>
            <h2 id="workspace-rename-dialog-title">{t("gateway.workspaceRename.title")}</h2>
            <p title={workspace.workspace_id}>{workspace.workspace_id}</p>
          </div>
          {error ? <PanelFeedback message={errorSummary(error)} /> : null}
          <button
            type="button"
            className="workspace-dialog-icon-button"
            aria-label={t("gateway.workspaceRename.close")}
            onClick={onClose}
            disabled={submitting}
          >
            ×
          </button>
        </header>
        <div className="workspace-dialog-grid">
          <label className="workspace-dialog-wide">
            <span>{t("gateway.workspaceRename.workspaceName")}</span>
            <input
              value={name}
              onChange={(event) => { setName(event.target.value); setError(null); }}
              disabled={submitting}
            />
          </label>
        </div>
        <DialogActions pending={submitting} disabled={!name.trim()} onClose={onClose} label={t("gateway.workspaceRename.save")} />
      </form>
    </ModalDialog>
  );
}
