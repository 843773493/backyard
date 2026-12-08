import { useEffect } from "react";
import { t } from "../../../../shared/core/i18n/index.js";
import {
  registerWorkspaceObservation,
  useWorkspaceObservationState,
} from "./workspaceObservationLifecycle";

import {
  streamWorkspaceFileEvents,
} from "../../api";
import type { WorkspaceFileStreamBatch } from "../../types/backend";
import { dispatchWorkspaceFileChanges } from "../../state/workspaceFileTreeEvents";
import { errorMessage } from "../../utils/errorMessage";

interface UseWorkspaceFileWatchOptions {
  active: boolean;
  port: number;
  workspaceId: string | null;
  paths: readonly string[];
  onOverflow: (roots: readonly string[]) => void;
  onStatusChange: (message: string) => void;
}


export function useWorkspaceFileWatch({
  active,
  port,
  workspaceId,
  paths,
  onOverflow,
  onStatusChange,
}: UseWorkspaceFileWatchOptions): void {
  const observationState = useWorkspaceObservationState(workspaceId);
  const pathKey = JSON.stringify([...new Set(paths)].sort());

  useEffect(() => {
    if (!active || observationState.paused) {
      return;
    }
    const controller = new AbortController();
    const unregisterObservation = registerWorkspaceObservation(workspaceId, controller);
    const watchPaths = JSON.parse(pathKey) as string[];
    const handleBatch = (batch: WorkspaceFileStreamBatch) => {
      if (batch.overflow) {
        onOverflow(batch.invalidated_roots);
        onStatusChange(t("fileTree.watch.overflow"));
        return;
      }
      if (batch.invalidated_roots.length) onOverflow(batch.invalidated_roots);
      dispatchWorkspaceFileChanges(workspaceId, batch.changes, batch.directories);
    };

    let connected = false;
    const connect = async (): Promise<void> => {
      if (controller.signal.aborted) return;
      try {
        await streamWorkspaceFileEvents(port, ["", ...watchPaths], {
          workspaceId,
          signal: controller.signal,
          onBatch: handleBatch,
          onReady: roots => {
            onOverflow(roots);
            if (connected) onStatusChange(t("fileTree.watch.recovered"));
            connected = true;
          },
        });
        if (!controller.signal.aborted) {
          throw new Error(t("fileTree.watch.ended"));
        }
      } catch (error) {
        if (controller.signal.aborted) {
          return;
        }
        onStatusChange(errorMessage(error));
      }
    };

    void connect();
    return () => {
      unregisterObservation();
      controller.abort();
    };
  }, [active, observationState, onOverflow, onStatusChange, pathKey, port, workspaceId]);
}
