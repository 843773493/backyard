import type { WorkspaceResourceDTO } from "../../api/workspaceResources";
import type { ResourceDisplay } from "./resourceDisplay";
import type { ResourceThreadRef } from "../../api/workspaceResources";

export function resourceThreadAssociations(resource: ResourceDisplay): ResourceThreadRef[] {
  if (!["terminal", "browser"].includes(resource.kind)) return [];
  const threadAssociations = resource.metadata.thread_associations;
  if (!Array.isArray(threadAssociations)) throw new Error("资源投影缺少权威 Thread 关联集合");
  return threadAssociations.map((association: unknown) => {
    assertResourceThreadAssociation(association);
    return { session_id: association.session_id, thread_id: association.thread_id };
  });
}

export function resourcePreviewThread(resource: ResourceDisplay, sessionId: string): ResourceThreadRef | undefined {
  if (resource.metadata.retention_scope === "workspace") return undefined;
  if (!["terminal", "browser"].includes(resource.kind)) {
    throw new Error("临时资源没有当前会话的有效 Thread 关联，请在资源入口重新关联或保留");
  }
  const threadAssociations = resource.metadata.thread_associations;
  if (!Array.isArray(threadAssociations)) throw new Error("资源投影缺少权威 Thread 关联集合");
  let matchingAssociation: ResourceThreadRef | undefined;
  for (const association of threadAssociations) {
    assertResourceThreadAssociation(association);
    if (!matchingAssociation && association.session_id === sessionId) {
      matchingAssociation = {
        session_id: association.session_id,
        thread_id: association.thread_id,
      };
    }
  }
  if (!matchingAssociation) throw new Error("临时资源没有当前会话的有效 Thread 关联，请在资源入口重新关联或保留");
  return matchingAssociation;
}

function assertResourceThreadAssociation(value: unknown): asserts value is ResourceThreadRef {
  if (!value || typeof value !== "object" || !("session_id" in value) || !("thread_id" in value)
    || typeof value.session_id !== "string" || typeof value.thread_id !== "string") {
    throw new Error("资源投影包含无效的 Thread 关联");
  }
}

export function currentThreadAttachOption(resource: WorkspaceResourceDTO, thread: ResourceThreadRef | null) {
  if (!thread) return "unavailable";
  if (resource.thread_associations.some(ref => ref.session_id === thread.session_id && ref.thread_id === thread.thread_id)) {
    return "associated";
  }
  return resource.available_actions.includes("attach") && (resource.retention_scope === "workspace"
    || resource.source_thread?.session_id === thread.session_id && resource.source_thread.thread_id === thread.thread_id)
    ? "available" : "unavailable";
}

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
