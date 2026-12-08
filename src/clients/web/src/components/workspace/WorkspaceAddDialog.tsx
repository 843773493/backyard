import { lazy, Suspense } from "react";
import { t } from "../../../../shared/core/i18n/index.js";
import ModalDialog from "../overlays/ModalDialog";

import type {
  AddManagedGatewayWorkspaceRequest,
  GatewayWorkspace,
} from "../../types/backend";

export interface WorkspaceAddDialogProps {
  open: boolean;
  apiPort: number;
  workspaces: GatewayWorkspace[];
  onClose: () => void;
  onOpenConnectionManager: () => void;
  onAdd: (payload: AddManagedGatewayWorkspaceRequest) => Promise<void>;
}

const WorkspaceAddDialogContent = lazy(() => import("./workspaceAddDialog/Content"));

function WorkspaceAddDialogLoading({ onClose }: Pick<WorkspaceAddDialogProps, "onClose">) {
  return (
    <ModalDialog className="workspace-dialog workspace-add-panel" labelledBy="workspace-add-title" aria-busy="true"
      onClose={onClose} dismissOnBackdrop>
        <header className="workspace-add-header">
            <h2 id="workspace-add-title">{t("gateway.workspaceAdd.selectDevice")}</h2>
            <button
              type="button"
              className="workspace-add-icon-button workspace-add-close"
              aria-label={t("gateway.workspaceAdd.close")}
              onClick={onClose}
            >
              <span className="codicon codicon-close" aria-hidden="true" />
            </button>
        </header>
        <div className="workspace-add-results" role="status">
          <div className="workspace-add-state">{t("gateway.workspaceAdd.preparingSelector")}</div>
        </div>
    </ModalDialog>
  );
}

export default function WorkspaceAddDialog(props: WorkspaceAddDialogProps) {
  if (!props.open) return null;
  return (
    <Suspense fallback={<WorkspaceAddDialogLoading onClose={props.onClose} />}>
      <WorkspaceAddDialogContent {...props} />
    </Suspense>
  );
}
