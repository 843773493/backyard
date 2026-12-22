import { gatewayWorkspaceKey, workspaceRequestKey } from "../../api/workspaceIdentity";
import { listSessions } from "../../api";
import type { Session } from "../../types/backend";
import type { GatewayWorkspaceRequestTarget } from "../../api/workspaceIdentity";

const generations = new Map<string, number>();
const inFlightRequests = new Map<string, { route: string; request: Promise<WorkspaceSessionListSnapshot> }>();

function workspaceSessionScopeKey(apiPort: number, workspaceId: string): string {
  return `${apiPort}:${workspaceId}`;
}

/** 已提交删除使在途旧列表失效；后续读取必须建立新快照，不能复用删除前请求。 */
export function invalidateWorkspaceSessionListSnapshot(apiPort: number, workspaceId: string): void {
  const scopeKey = workspaceSessionScopeKey(apiPort, workspaceId);
  generations.set(scopeKey, (generations.get(scopeKey) ?? 0) + 1);
  inFlightRequests.delete(scopeKey);
}

export interface WorkspaceSessionListSnapshot {
  apiPort: number;
  workspaceId: string;
  generation: number;
  sessions: Session[];
  complete: boolean;
}

export async function fetchWorkspaceSessionListSnapshot(
  apiPort: number,
  workspaceTarget: GatewayWorkspaceRequestTarget,
  options: { force?: boolean } = {},
): Promise<WorkspaceSessionListSnapshot> {
  const workspaceId = gatewayWorkspaceKey(workspaceTarget);
  const scopeKey = workspaceSessionScopeKey(apiPort, workspaceId);
  const routeKey = workspaceRequestKey(workspaceTarget);
  const current = inFlightRequests.get(scopeKey);
  if (current?.route === routeKey) {
    if (!options.force) {
      return await current.request;
    }
    // 显式刷新等已在路上的同路由读取结束；并发显式刷新复用后续请求。
    await current.request;
    const replacement = inFlightRequests.get(scopeKey);
    if (replacement?.route === routeKey && replacement !== current) {
      return await replacement.request;
    }
  }
  const generation = (generations.get(scopeKey) ?? 0) + 1;
  generations.set(scopeKey, generation);
  const request = (async (): Promise<WorkspaceSessionListSnapshot> => {
    const page = await listSessions(apiPort, routeKey);
    if (typeof page.has_more !== "boolean") {
      throw new Error("会话列表响应缺少 has_more，无法判断本页是否完整");
    }
    return { apiPort, workspaceId, generation, sessions: page.items, complete: !page.has_more };
  })();
  const entry = { route: routeKey, request };
  inFlightRequests.set(scopeKey, entry);
  try { return await request; }
  finally { if (inFlightRequests.get(scopeKey) === entry) inFlightRequests.delete(scopeKey); }
}

export function isCurrentWorkspaceSessionListSnapshot(
  snapshot: WorkspaceSessionListSnapshot,
): boolean {
  return generations.get(workspaceSessionScopeKey(snapshot.apiPort, snapshot.workspaceId))
    === snapshot.generation;
}
