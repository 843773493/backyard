import { requestJson, unwrapApiData, workspaceHeader } from "./http";
import { getWorkspaceFileRoots } from "./workspaceFilesystem";
import { workspaceOwnerFromKey } from "./workspaceIdentity";
import type { APIResponse } from "../types/backend";
import type { ComposerSkillDTO, ResourceNavigationResultDTO } from "../types/protocol_generated/backyard/workspace/v2/public";

export type ComposerSkill = Pick<ComposerSkillDTO, "id" | "name">;

export function messageSkills(metadata: Record<string, unknown> | undefined): ComposerSkill[] {
  const value = metadata?.message_skills;
  return Array.isArray(value) ? value.filter((item): item is ComposerSkill =>
    item !== null && typeof item === "object" && typeof item.id === "string" && typeof item.name === "string") : [];
}

export async function listComposerSkills(port: number, workspace: string, query: string, signal: AbortSignal) {
  return unwrapApiData(await requestJson<APIResponse<ComposerSkillDTO[]>>(port,
    `/api/v1/resources/composer-skills?${new URLSearchParams({ query })}`, { headers: workspaceHeader(workspace), signal }));
}

export async function searchComposerFiles(port: number, workspace: string, query: string, signal: AbortSignal) {
  const roots = await getWorkspaceFileRoots(port, workspace, signal);
  return searchWorkspaceFileNames(port, workspace, roots.workspace_uri, query, signal, 20);
}

export async function searchWorkspaceFileNames(port: number, workspace: string, uri: string,
  query: string, signal: AbortSignal, limit: number) {
  const { workspaceId } = workspaceOwnerFromKey(workspace);
  return unwrapApiData(await requestJson<APIResponse<ResourceNavigationResultDTO>>(port,
    `/api/v1/workspaces/${encodeURIComponent(workspaceId)}/resources/navigation`, {
      method: "POST", headers: workspaceHeader(workspace), signal,
      body: JSON.stringify({ uri, operation: "search", query, search_mode: "fuzzy",
        search_options: { files_only: true }, limit, timeout_ms: 5000 }),
    }));
}
