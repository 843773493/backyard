import type { APIResponse } from "../../types/backend";
import type { SessionTeamDirectoryDTO, TeamBoardDTO, TeamCreateRequest, TeamEventDTO } from "@backyard/protocol/json/workspace/v2/public";
import { requestJson, unwrapApiData, workspaceHeader } from "../http";

export async function listSessionTeams(port: number, workspaceId: string, sessionId: string, details: boolean, signal: AbortSignal) {
  const directory = unwrapApiData(await requestJson<APIResponse<SessionTeamDirectoryDTO>>(
    port, `/api/v1/sessions/${encodeURIComponent(sessionId)}/teams${details ? "?include_details=true" : ""}`,
    { headers: workspaceHeader(workspaceId), signal },
  ));
  if (directory.session_id !== sessionId || !directory.generation || !Number.isSafeInteger(directory.revision)
    || !Array.isArray(directory.items) || !Array.isArray(directory.threads)
    || directory.items.some(team => team.session_id !== sessionId || !team.team_id || !team.coordinator_thread_id
      || !team.name || !Number.isInteger(team.version) || !Array.isArray(team.members) || !Array.isArray(team.tasks))) {
    throw new Error("团队目录缺少面板字段或会话不匹配");
  }
  return directory;
}

export async function createSessionTeam(
  port: number, workspaceId: string, sessionId: string, payload: TeamCreateRequest,
): Promise<TeamBoardDTO> {
  return unwrapApiData(await requestJson<APIResponse<TeamBoardDTO>>(
    port,
    `/api/v1/sessions/${encodeURIComponent(sessionId)}/teams`,
    { method: "POST", headers: workspaceHeader(workspaceId), body: JSON.stringify(payload) },
  ));
}

export async function changeTeamMembership(
  port: number, workspaceId: string, sessionId: string, threadId: string,
  teamId: string, action: "join" | "leave",
): Promise<void> {
  await requestJson<APIResponse<unknown>>(
    port,
    `/api/v1/sessions/${encodeURIComponent(sessionId)}/teams/${encodeURIComponent(teamId)}/members/${encodeURIComponent(threadId)}/${action}`,
    { method: "POST", headers: workspaceHeader(workspaceId) },
  );
}

export async function cancelTeamTask(
  port: number, workspaceId: string, sessionId: string, teamId: string,
  taskId: string, executionId: string | null,
): Promise<void> {
  await requestJson<APIResponse<unknown>>(
    port,
    `/api/v1/sessions/${encodeURIComponent(sessionId)}/teams/${encodeURIComponent(teamId)}/tasks/${encodeURIComponent(taskId)}/control/cancel`,
    { method: "POST", headers: workspaceHeader(workspaceId), body: JSON.stringify({ expected_execution_id: executionId }) },
  );
}

export async function listTeamMembershipChanges(
  port: number, workspaceId: string, sessionId: string, teamId: string, signal: AbortSignal,
) {
  const events = unwrapApiData(await requestJson<APIResponse<TeamEventDTO[]>>(
    port, `/api/v1/sessions/${encodeURIComponent(sessionId)}/teams/${encodeURIComponent(teamId)}/membership-events`,
    { headers: workspaceHeader(workspaceId), signal },
  ));
  return events.slice().reverse().map(event => {
    const threadId: unknown = event.payload?.thread_id;
    if (event.session_id !== sessionId || event.team_id !== teamId || typeof threadId !== "string"
      || !event.created_at || (event.type !== "member.joined" && event.type !== "member.left")) {
      throw new Error("团队成员变更响应缺少事件身份或归属不匹配");
    }
    return { id: event.event_id, threadId, joined: event.type === "member.joined", at: event.created_at };
  });
}
