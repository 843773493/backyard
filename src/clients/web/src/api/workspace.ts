import type { Agent, APIResponse, ModelPlans, WorkspaceInfo } from "../types/backend";
import { workspaceOwnerFromKey, type GatewayWorkspaceRequestTarget } from "./workspaceIdentity";
import {
  gatewayWorkspaceRequestHeaders,
  requestJson,
  unwrapApiData,
  workspaceHeader,
} from "./http";

type AgentWorkspaceTarget = string | GatewayWorkspaceRequestTarget;
const agentHeaders = (target?: AgentWorkspaceTarget | null) => typeof target === "object" && target !== null
  ? gatewayWorkspaceRequestHeaders(target) : workspaceHeader(target);

export async function getWorkspace(
  port: number,
  workspaceId?: string | null,
  signal?: AbortSignal,
): Promise<WorkspaceInfo> {
  return unwrapApiData(
    await requestJson<APIResponse<WorkspaceInfo>>(
      port,
      "/api/v1/workspace",
      { headers: workspaceHeader(workspaceId), signal },
    ),
  );
}

export async function listAgents(
  port: number,
  workspaceId?: AgentWorkspaceTarget | null,
  signal?: AbortSignal,
): Promise<Agent[]> {
  return unwrapApiData(
    await requestJson<APIResponse<Agent[]>>(
      port,
      "/api/v1/agents",
      { headers: agentHeaders(workspaceId), signal },
    ),
  );
}

export async function setWorkspaceDefaultAgent(
  port: number,
  agentId: string | null,
  workspaceId: AgentWorkspaceTarget,
): Promise<Agent[]> {
  return unwrapApiData(
    await requestJson<APIResponse<Agent[]>>(
      port,
      "/api/v1/agents/workspace-default",
      {
        method: agentId === null ? "DELETE" : "PUT",
        headers: agentHeaders(workspaceId),
        body: agentId === null ? undefined : JSON.stringify({ agent_id: agentId }),
      },
    ),
  );
}

export async function setWorkspaceDefaultModelPlan(
  port: number,
  agentId: string,
  modelPlanId: string | null,
  workspaceId: AgentWorkspaceTarget,
): Promise<Agent[]> {
  return unwrapApiData(
    await requestJson<APIResponse<Agent[]>>(
      port,
      `/api/v1/agents/${encodeURIComponent(agentId)}/workspace-default-model-plan`,
      {
        method: modelPlanId === null ? "DELETE" : "PUT",
        headers: agentHeaders(workspaceId),
        body: modelPlanId === null ? undefined : JSON.stringify({ model_plan_id: modelPlanId }),
      },
    ),
  );
}

export async function listModelPlans(
  port: number,
  target: AgentWorkspaceTarget,
  includeModels = false,
  signal?: AbortSignal,
): Promise<ModelPlans> {
  const workspaceId = typeof target === "string" ? workspaceOwnerFromKey(target).workspaceId : target.workspace_id;
  const path = `/api/v1/workspaces/${encodeURIComponent(workspaceId)}/model-plans${includeModels ? "?include_models=true" : ""}`;
  const result = unwrapApiData(await requestJson<APIResponse<ModelPlans>>(port, path, {
    headers: agentHeaders(target), signal,
  }));
  if (result.workspace_id !== workspaceId) throw new Error("模型方案目录归属不匹配");
  return result;
}
