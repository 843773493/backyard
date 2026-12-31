import type { WorkspaceResourceDTO } from "../../api/workspaceResources";
import type { ResourceDisplay } from "./resourceDisplay";
// 只生成行展示，不另存 owner 生命周期事实。
export function workspaceResourceDisplay(resource: WorkspaceResourceDTO): ResourceDisplay<"stop" | "delete"> {
  if (resource.kind !== "browser" && resource.kind !== "terminal") throw new Error("资源类型不支持连接展示");
  const { recent_activity: _activity, ...metadata } = resource.metadata ?? {};
  return {
    resource_id: resource.resource_id, kind: resource.kind,
    session_id: resource.source_thread?.session_id,
    name: typeof resource.metadata?.title === "string" ? resource.metadata.title : resource.resource_id,
    status: resource.status, created_at: resource.created_at, updated_at: resource.updated_at,
    available_actions: resource.available_actions.filter(action => action === "stop" || action === "delete"),
    metadata: { ...resource, metadata: undefined, ...metadata },
  };
}
