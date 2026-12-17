import { gatewayWorkspaceKey, nullableGatewayWorkspaceKey } from "../../api/workspaceIdentity";
import { useCallback, type MutableRefObject } from "react";
import { DEFAULT_BACKEND_PORT } from "../../api";
import {
  listGatewayWorkspaces as apiListGatewayWorkspaces,
  probeExternalGatewayWorkspace as apiProbeExternalGatewayWorkspace,
  reconnectGatewayWorkspace as apiReconnectGatewayWorkspace,
} from "../../gatewayApi";
import type {
  GatewayWorkspaceList,
} from "../../types/backend";
import type { FinishWorkspaceRefresh, RunGatewayWorkspaceListTask, SetAppState } from "../contentViewLoaderTypes";
import { withFreshGatewayWorkspaceList } from "../../state/gatewayWorkspaceState";
import { errorMessage } from "../../utils/errorMessage";
import { activeGatewayWorkspaceFields } from "./activeGatewayWorkspaceFields";
import { t } from "../../../../shared/core/i18n/index.js";

type ReconnectOutcome =
  | { kind: "connected"; workspaces: GatewayWorkspaceList }
  | { kind: "readback"; postError: unknown; workspaces: GatewayWorkspaceList }
  | { kind: "readback-failed"; postError: unknown; readbackError: unknown };

export function useGatewayWorkspaceRuntimeLifecycle({
  apiPort,
  currentSessionId,
  finishWorkspaceRefresh,
  setState,
  gatewayListRequestRef,
  runGatewayWorkspaceListTask,
  selectionIntentRef,
}: {
  apiPort: number | null;
  currentSessionId: string | null;
  finishWorkspaceRefresh: FinishWorkspaceRefresh;
  setState: SetAppState;
  gatewayListRequestRef: MutableRefObject<number>;
  runGatewayWorkspaceListTask: RunGatewayWorkspaceListTask;
  selectionIntentRef: MutableRefObject<number>;
}) {
  const reconnectGatewayWorkspace = useCallback(async (workspaceId: string) => {
    const listRequest = ++gatewayListRequestRef.current;
    const selectionIntent = selectionIntentRef.current;
    const resolvedApiPort = apiPort ?? DEFAULT_BACKEND_PORT;
    const generationIsCurrent = () => listRequest === gatewayListRequestRef.current;
    const selectionIsCurrent = () => selectionIntent === selectionIntentRef.current;
    const requestIsCurrent = () => generationIsCurrent() && selectionIsCurrent();

    setState((prev) => requestIsCurrent() ? ({
      ...prev,
      gatewayError: null,
      status: t("gateway.workspace.reconnectingWorkspace"),
    }) : prev);

    const outcome = await runGatewayWorkspaceListTask<ReconnectOutcome>(async () => {
      try {
        return {
          kind: "connected",
          workspaces: await apiReconnectGatewayWorkspace(resolvedApiPort, workspaceId),
        };
      } catch (postError) {
        try {
          return {
            kind: "readback",
            postError,
            workspaces: await apiListGatewayWorkspaces(resolvedApiPort),
          };
        } catch (readbackError) {
          return { kind: "readback-failed", postError, readbackError };
        }
      }
    }, (result) => {
      if (result.kind === "readback-failed") {
        setState((prev) => generationIsCurrent()
          ? { ...prev, gatewayWorkspacesStale: true }
          : prev);
        return;
      }

      const { workspaces } = result;
      const activeWorkspaceIsListed = nullableGatewayWorkspaceKey(workspaces.active_workspace) === null
        || workspaces.items.some((item) => gatewayWorkspaceKey(item) === nullableGatewayWorkspaceKey(workspaces.active_workspace));
      setState((prev) => {
        if (!generationIsCurrent()) return prev;
        return {
          ...withFreshGatewayWorkspaceList(prev, workspaces.items),
          ...(activeWorkspaceIsListed && selectionIsCurrent() ? activeGatewayWorkspaceFields(workspaces) : {}),
          ...(!activeWorkspaceIsListed ? { gatewayWorkspacesStale: true } : {}),
        };
      });
    });

    if (outcome.kind === "readback-failed") {
      const message = t("gateway.workspace.operationAndListReadFailed", errorMessage(outcome.postError), errorMessage(outcome.readbackError));
      setState((prev) => {
        if (!requestIsCurrent()) {
          const scopedFailure = t("gateway.workspace.reconnectFailed", message);
          return { ...prev, status: prev.status ? `${prev.status}${t("gateway.workspace.blockerSeparator")}${scopedFailure}` : scopedFailure };
        }
        return {
          ...prev,
          gatewayWorkspacesStale: true,
          workspaceSwitching: false,
          gatewayError: message,
          status: t("gateway.workspace.reconnectFailed", message),
        };
      });
      throw outcome.postError;
    }

    const { workspaces } = outcome;
    const activeWorkspaceIsListed = nullableGatewayWorkspaceKey(workspaces.active_workspace) === null
      || workspaces.items.some((item) => gatewayWorkspaceKey(item) === nullableGatewayWorkspaceKey(workspaces.active_workspace));
    if (!activeWorkspaceIsListed) {
      const detail = t("gateway.workspace.activeWorkspaceMissingFromList", nullableGatewayWorkspaceKey(workspaces.active_workspace));
      if (outcome.kind === "readback") {
        const message = t("gateway.workspace.operationAndListReadFailed", errorMessage(outcome.postError), detail);
        setState((prev) => {
          if (!requestIsCurrent()) {
            const scopedFailure = t("gateway.workspace.reconnectFailed", message);
            return { ...prev, status: prev.status ? `${prev.status}${t("gateway.workspace.blockerSeparator")}${scopedFailure}` : scopedFailure };
          }
          return {
            ...prev,
            gatewayWorkspacesStale: true,
            workspaceSwitching: false,
            gatewayError: message,
            status: t("gateway.workspace.reconnectFailed", message),
          };
        });
        throw outcome.postError;
      }
      const message = t("gateway.workspace.reconnectedButSyncFailed", detail);
      setState((prev) => requestIsCurrent() ? ({
        ...prev,
        gatewayWorkspacesStale: true,
        workspaceSwitching: false,
        gatewayError: message,
        status: message,
      }) : prev);
      throw new Error(message);
    }

    if (!requestIsCurrent()) {
      if (outcome.kind === "readback") throw outcome.postError;
      return;
    }

    let expectedListRequest = listRequest;
    let finishError: unknown;
    let finishFailed = false;
    try {
      const refresh = finishWorkspaceRefresh(currentSessionId, { selectionIntent });
      expectedListRequest = gatewayListRequestRef.current;
      const appliedWorkspaceId = await refresh;
      if (appliedWorkspaceId === null) {
        throw new Error(t("gateway.workspace.refreshSuperseded"));
      }
      if (appliedWorkspaceId !== nullableGatewayWorkspaceKey(workspaces.active_workspace)) {
        throw new Error(t("gateway.workspace.refreshActiveWorkspaceMismatch", appliedWorkspaceId));
      }
      if (expectedListRequest !== gatewayListRequestRef.current || !selectionIsCurrent()) {
        throw new Error(t("gateway.workspace.refreshResultReplaced"));
      }
    } catch (error) {
      finishError = error;
      finishFailed = true;
    }

    if (finishFailed) {
      const detail = errorMessage(finishError);
      if (outcome.kind === "readback") {
        const message = t("gateway.workspace.operationAndSyncFailed", errorMessage(outcome.postError), detail);
        setState((prev) => {
          if (expectedListRequest !== gatewayListRequestRef.current || !selectionIsCurrent()) {
            const scopedFailure = t("gateway.workspace.reconnectFailed", message);
            return { ...prev, status: prev.status ? `${prev.status}${t("gateway.workspace.blockerSeparator")}${scopedFailure}` : scopedFailure };
          }
          return {
            ...prev,
            workspaceSwitching: false,
            gatewayError: message,
            status: t("gateway.workspace.reconnectFailed", message),
          };
        });
        throw outcome.postError;
      }
      const message = t("gateway.workspace.reconnectedButSyncFailed", detail);
      setState((prev) => {
        if (expectedListRequest !== gatewayListRequestRef.current || !selectionIsCurrent()) {
          return { ...prev, status: prev.status ? `${prev.status}${t("gateway.workspace.blockerSeparator")}${message}` : message };
        }
        return {
          ...prev,
          workspaceSwitching: false,
          gatewayError: message,
          status: message,
        };
      });
      throw new Error(message);
    }

    if (outcome.kind === "readback") {
      const message = t("gateway.workspace.reconnectRejectedButLatestStateRead", errorMessage(outcome.postError));
      setState((prev) => expectedListRequest === gatewayListRequestRef.current && selectionIsCurrent() ? ({
        ...prev,
        workspaceSwitching: false,
        gatewayError: errorMessage(outcome.postError),
        status: message,
      }) : prev);
      throw outcome.postError;
    }
  }, [apiPort, currentSessionId, finishWorkspaceRefresh, gatewayListRequestRef, runGatewayWorkspaceListTask, selectionIntentRef, setState]);

  const probeExternalGatewayWorkspace = useCallback(
    async (workspaceId: string): Promise<void> => {
      gatewayListRequestRef.current += 1;
      const selectionIntent = selectionIntentRef.current;
      const resolvedApiPort = apiPort ?? DEFAULT_BACKEND_PORT;
      setState((prev) => ({
        ...prev,
        gatewayError: null,
        status: t("gateway.workspace.probingExternalBackend"),
      }));
      try {
        await runGatewayWorkspaceListTask(() => apiProbeExternalGatewayWorkspace(resolvedApiPort, workspaceId), (workspaces) => {
          setState((prev) => ({
            ...withFreshGatewayWorkspaceList(prev, workspaces.items),
            ...(selectionIntent === selectionIntentRef.current ? activeGatewayWorkspaceFields(workspaces) : {}),
          }));
        });
        await finishWorkspaceRefresh(currentSessionId, { selectionIntent });
      } catch (error) {
        const message = errorMessage(error);
        setState((prev) => selectionIntent === selectionIntentRef.current ? ({
          ...prev,
          gatewayError: message,
          status: t("gateway.workspace.probeExternalBackendFailed", message),
        }) : prev);
        throw error;
      }
    }, [apiPort, currentSessionId, finishWorkspaceRefresh, setState],
  );

  return {
    reconnectGatewayWorkspace,
    probeExternalGatewayWorkspace,
  };
}
