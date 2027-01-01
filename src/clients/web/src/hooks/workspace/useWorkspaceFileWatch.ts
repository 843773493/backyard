import { useEffect, useLayoutEffect, useRef, useState } from "react";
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
  onOverflow: (roots: readonly string[], exact?: boolean) => void;
  onStatusChange: (message: string) => void;
}


export function useWorkspaceFileWatch({
  active,
  port,
  workspaceId,
  paths,
  onOverflow,
  onStatusChange,
}: UseWorkspaceFileWatchOptions) {
  // 展示错误会触发重渲染，回调身份变化不能重建订阅或重置重试预算。
  const handlers = useRef({ onOverflow, onStatusChange });
  useLayoutEffect(() => { handlers.current = { onOverflow, onStatusChange }; });
  const [failure, setFailure] = useState<string>();
  const [revision, setRevision] = useState(0);
  const observationState = useWorkspaceObservationState(workspaceId);
  const pathKey = JSON.stringify([...new Set(paths)].sort());

  useEffect(() => {
    setFailure(undefined);
    if (!active || observationState.paused) {
      return;
    }
    const watchPaths = JSON.parse(pathKey) as string[];
    if (!watchPaths.length) return;
    const controller = new AbortController();
    const unregisterObservation = registerWorkspaceObservation(workspaceId, controller);
    // 目录提交通知可能先于同次操作的完整回执。合并短时间内的版本，
    // 让原目录缓存先采用回执快照；连续写入也不会延后首批的核对。
    const revisions = new Map<string, WorkspaceFileStreamBatch["directories"][number]>();
    let flush: ReturnType<typeof setTimeout> | undefined;
    const handleBatch = (batch: WorkspaceFileStreamBatch) => {
      if (controller.signal.aborted) return;
      if (batch.overflow) {
        handlers.current.onOverflow(batch.invalidated_roots);
        handlers.current.onStatusChange(t("fileTree.watch.overflow"));
        return;
      }
      if (batch.invalidated_roots.length) handlers.current.onOverflow(batch.invalidated_roots);
      if (!batch.changes.length && batch.directories.length && batch.directories.every(item => item.exists)) {
        for (const item of batch.directories) {
          const path = item.directory_key.path;
          if ((revisions.get(path)?.directory_revision ?? 0) < item.directory_revision) revisions.set(path, item);
        }
        flush ??= setTimeout(() => {
          flush = undefined;
          dispatchWorkspaceFileChanges(workspaceId, [], [...revisions.values()]);
          revisions.clear();
        }, 100);
        return;
      }
      for (const item of batch.directories) revisions.delete(item.directory_key.path);
      dispatchWorkspaceFileChanges(workspaceId, batch.changes, batch.directories);
    };

    const connect = async (paths: string[]): Promise<void> => {
      let connected = false;
      if (controller.signal.aborted) return;
      try {
        await streamWorkspaceFileEvents(port, paths, {
          workspaceId,
          signal: controller.signal,
          onBatch: handleBatch,
          onReady: roots => {
            if (controller.signal.aborted) return;
            handlers.current.onOverflow(roots, true);
            if (connected) handlers.current.onStatusChange(t("fileTree.watch.recovered"));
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
        setFailure(errorMessage(error));
        handlers.current.onStatusChange(errorMessage(error));
      }
    };

    // 协议每份订阅最多 100 个路径，按实际展开目录分组，不回落到根目录递归。
    for (let start = 0; start < watchPaths.length; start += 100) {
      void connect(watchPaths.slice(start, start + 100));
    }
    return () => {
      if (flush !== undefined) clearTimeout(flush);
      unregisterObservation();
      controller.abort();
    };
  }, [active, observationState, pathKey, port, workspaceId, revision]);
  return { failure, retry: () => setRevision(value => value + 1) };
}
