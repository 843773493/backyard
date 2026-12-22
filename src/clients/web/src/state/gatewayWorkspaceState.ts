import { nullableGatewayWorkspaceKey } from "../api/workspaceIdentity";
import type { GatewayWorkspaceList, Session } from "../types/backend";

interface GatewayWorkspaceRemovalState {
  gatewayWorkspaces: GatewayWorkspaceList["items"];
  activeGatewayWorkspaceId: string | null;
  sessionsByWorkspace: Map<string, Session[]>;
  sessionGatewayWorkspaceById: Map<string, string>;
  removingGatewayWorkspaceIds: Set<string>;
  gatewayError: string | null;
  error: string | null;
  status: string;
}

interface GatewayWorkspaceListSlice {
  gatewayWorkspaces: GatewayWorkspaceList["items"];
  gatewayWorkspaceDirectoryCursor?: string | null;
  gatewayWorkspacesStale?: boolean;
}

/** 写入一份新的 Gateway 工作区权威列表：服务端已确认的列表一律清除失效标记，
 * 保证 gatewayWorkspacesStale 只反映最近一次读取结果，不会残留成假阳性。 */
export function withFreshGatewayWorkspaceList<
  State extends GatewayWorkspaceListSlice,
>(state: State, directory: GatewayWorkspaceList): State {
  return { ...state, gatewayWorkspaces: directory.items, gatewayWorkspaceDirectoryCursor: directory.directory_cursor,
    gatewayWorkspacesStale: false };
}

/** 只比较同一 Gateway 运行实例的目录版本。 */
export function olderGatewayWorkspaceDirectory(incoming?: string | null, current?: string | null): boolean {
  if (!incoming || !current) return false;
  const [epoch, sequence] = incoming.split(":");
  const [currentEpoch, currentSequence] = current.split(":");
  return epoch === currentEpoch && Number(sequence) < Number(currentSequence);
}

export function applyGatewayWorkspaceListAfterRemoval<
  State extends GatewayWorkspaceRemovalState,
>(
  state: State,
  removedWorkspaceId: string,
  workspaceList: GatewayWorkspaceList,
  applySelection: boolean,
): State {
  const sessionsByWorkspace = new Map(state.sessionsByWorkspace);
  sessionsByWorkspace.delete(removedWorkspaceId);

  const sessionGatewayWorkspaceById = new Map(
    [...state.sessionGatewayWorkspaceById].filter(
      ([, workspaceId]) => workspaceId !== removedWorkspaceId,
    ),
  );
  const removingGatewayWorkspaceIds = new Set(
    state.removingGatewayWorkspaceIds,
  );
  removingGatewayWorkspaceIds.delete(removedWorkspaceId);

  return {
    ...withFreshGatewayWorkspaceList(state, workspaceList),
    ...(applySelection ? { activeGatewayWorkspaceId: nullableGatewayWorkspaceKey(workspaceList.active_workspace) } : {}),
    sessionsByWorkspace,
    sessionGatewayWorkspaceById,
    removingGatewayWorkspaceIds,
    ...(applySelection ? { gatewayError: null, error: null, status: "工作区已删除" } : {}),
  };
}
