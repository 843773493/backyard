import type { MutableRefObject } from "react";
import type { Session, ThreadSelectionDTO } from "../../../types/backend";
import type { AppState } from "../../../types/frontend";
import type { GatewayWorkspaceRequestTarget } from "../../../api/workspaceIdentity";
import type { SetAppState } from "../../contentViewLoaderTypes";
import type { RequireThreadAction } from "../useThreadActionAvailability";
import type { SessionCatalogOutboxRuntime } from "../sessionCatalogOutboxRuntime";

export type SessionLifecycleContext = {
  onSessionCreated?: (session: Session, workspaceId: string | null) => Promise<void>;
  apiPort: number;
  currentSession: Session | null;
  threadSelection?: ThreadSelectionDTO | null;
  activeGatewayWorkspaceId: string | null;
  currentSessionGatewayWorkspaceId: string | null;
  defaultGatewayWorkspaceId: string | null;
  readState: () => AppState;
  setState: SetAppState;
  abortCurrentStream: () => void;
  invalidateAgentState: () => void;
  sessionCatalogOutboxRuntime?: SessionCatalogOutboxRuntime;

  workspaceRequestTargets: readonly GatewayWorkspaceRequestTarget[];
  requireThreadAction?: RequireThreadAction;
  selectionIntentRef: MutableRefObject<number>;
};
