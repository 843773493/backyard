import { listWorkspaceResources, type ResourceAction, type ResourceThreadRef, type WorkspaceConnectionKind, type WorkspaceResourceDTO } from "../../api/workspaceResources";
import { t } from "../../../../shared/core/i18n/index.js";
import { errorMessage } from "../../utils/errorMessage";
import type { GatewayWorkspaceRequestTarget, WorkspaceRequestSelection } from "../../api/workspaceIdentity";
import { HttpRequestError } from "../../api/http";

const resourceErrorMessages = {
  browser_workspace_logical_limit_exceeded: "resources.errors.browserLogicalCapacity",
  browser_checkpoint_workspace_quota_exceeded: "resources.errors.browserCheckpointCapacity",
  browser_creation_paused_memory_pressure: "resources.errors.browserMemoryCapacity",
  terminal_workspace_execution_limit_exceeded: "resources.errors.terminalCapacity",
  resource_creation_unknown: "resources.errors.creationUnknown",
} as const;

export function resourceOperationError(cause: unknown) {
  if (cause instanceof HttpRequestError && cause.detail && typeof cause.detail === "object" && "code" in cause.detail) {
    const code = cause.detail.code;
    if (typeof code === "string" && Object.hasOwn(resourceErrorMessages, code)) {
      return t(resourceErrorMessages[code as keyof typeof resourceErrorMessages]);
    }
  }
  return errorMessage(cause);
}

export const resourceActionMessageKeys = {
  promote: "resources.keep", attach: "resources.attachThread", detach: "resources.detach",
  stop: "resources.stopResource", delete: "resources.deleteResource",
} as const satisfies Record<ResourceAction, string>;
export const resourceActionLabels = Object.fromEntries(Object.entries(resourceActionMessageKeys)
  .map(([action, key]) => [action, t(key)])) as Record<ResourceAction, string>;

export function workspaceResourceName(resource: WorkspaceResourceDTO): string {
  const title = resource.metadata?.title;
  return typeof title === "string" && title ? title : resource.resource_id;
}

/** 句柄只属于发起 Hook 的资源快照，命令不得把旧按钮转投到新范围。 */
export interface WorkspaceResourceActionSource {
  workspaceKey: string;
  route?: GatewayWorkspaceRequestTarget;
  resource: WorkspaceResourceDTO;
  run(action: ResourceAction, thread?: ResourceThreadRef): Promise<WorkspaceResourceDTO>;
}
export type DispatchWorkspaceResourceAction = (action: ResourceAction, source: WorkspaceResourceActionSource,
  thread?: ResourceThreadRef) => Promise<WorkspaceResourceDTO | undefined>;

/** 成功只用完整回执；失败向原 owner 回读，不重放结果未知的写入。 */
export async function settleWorkspaceResourceOperation(apiPort: number, workspace: WorkspaceRequestSelection, kind: WorkspaceConnectionKind,
  operation: () => Promise<WorkspaceResourceDTO>, canRead: () => boolean, retentionScope?: WorkspaceResourceDTO["retention_scope"]) {
  try { return { succeeded: true as const, resource: await operation() }; }
  catch (cause) {
    let error = resourceOperationError(cause);
    if (!canRead()) return { succeeded: false as const, cause, error, snapshot: null };
    try {
      const snapshot = await listWorkspaceResources(apiPort, workspace, kind, undefined, retentionScope);
      return { succeeded: false as const, cause, error, snapshot };
    } catch (refreshCause) {
      error = t("resources.errors.operationAndRefreshFailed", error, errorMessage(refreshCause));
      return { succeeded: false as const, cause, error, snapshot: null };
    }
  }
}
