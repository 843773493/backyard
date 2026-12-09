import type {
  APIResponse,
  SessionResourceAction,
  SessionResourceControlResult,
  SessionResourceKind,
  SessionResourceList,
} from "../../types/backend";
import { requestJson, unwrapApiData, workspaceHeader } from "../http";

export async function getSessionResources(
  port: number,
  sessionId: string,
  workspaceId?: string | null,
): Promise<SessionResourceList> {
  const data = await requestJson<APIResponse<SessionResourceList>>(
    port,
    `/api/v1/sessions/${encodeURIComponent(sessionId)}/resources`,
    { headers: workspaceHeader(workspaceId) },
  );
  return unwrapApiData(data);
}

export async function controlSessionResource(
  port: number,
  sessionId: string,
  kind: SessionResourceKind,
  resourceId: string,
  action: SessionResourceAction,
  workspaceId?: string | null,
): Promise<SessionResourceControlResult> {
  const data = await requestJson<APIResponse<SessionResourceControlResult>>(
    port,
    `/api/v1/sessions/${encodeURIComponent(sessionId)}/resources/${encodeURIComponent(kind)}/${encodeURIComponent(resourceId)}/control`,
    {
      method: "POST",
      headers: workspaceHeader(workspaceId),
      body: JSON.stringify({ action }),
    },
  );
  return unwrapApiData(data);
}
