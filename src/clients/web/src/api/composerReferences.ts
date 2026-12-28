import { requestJson, unwrapApiData, workspaceHeader } from "./http";
import { getWorkspaceFileRoots } from "./workspaceFilesystem";
import { workspaceOwnerFromKey } from "./workspaceIdentity";
import type { APIResponse } from "../types/backend";
import type { ComposerSkillDTO, MessageSkillSelection, ResourceNavigationResultDTO } from "@backyard/protocol/json/workspace/v2/public";

export type ComposerSkill = Pick<ComposerSkillDTO, "id" | "name">;

export function messageSkills(metadata: Record<string, unknown> | undefined): ComposerSkill[] {
  return [metadata?.message_skills, metadata?.message_plugins].flatMap(value =>
    Array.isArray(value) ? value.filter((item): item is ComposerSkill =>
      item !== null && typeof item === "object" && typeof item.id === "string" && typeof item.name === "string") : []);
}

export function referenceLabel(item: ComposerSkill) {
  return (item.id.startsWith("plugin:") ? "@@" : "$") + item.name;
}

export function messageSelection(ids: readonly string[]): MessageSkillSelection {
  return { skill_refs: ids.filter(id => !id.startsWith("plugin:")), plugin_refs: ids.filter(id => id.startsWith("plugin:")) };
}

export async function listComposerReferences(port: number, workspace: string, kind: "skills" | "plugins",
  query: string, signal: AbortSignal) {
  return unwrapApiData(await requestJson<APIResponse<ComposerSkillDTO[]>>(port,
    `/api/v1/resources/composer-${kind}?${new URLSearchParams({ query })}`, { headers: workspaceHeader(workspace), signal }));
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
      method: "POST", operation: "read", headers: workspaceHeader(workspace), signal,
      body: JSON.stringify({ uri, operation: "search", query, search_mode: "fuzzy",
        search_options: { files_only: true }, limit, timeout_ms: 5000 }),
    }));
}

export async function resolveSetupSkill(port: number, workspace: string,
  plugin: Omit<import("@backyard/protocol/json/gateway/v2/skill_sources").PluginSkillSourceDTO, "tool_bindings">,
  signal: AbortSignal): Promise<ComposerSkill> {
  const { id, name } = unwrapApiData(await requestJson<APIResponse<ComposerSkillDTO>>(port,
    "/api/v1/resources/composer-skills/setup", {
      method: "POST", operation: "read", headers: workspaceHeader(workspace), signal,
      body: JSON.stringify({ ...plugin, package_digest: plugin.package_digest.replace(/^sha256:/, "") }),
    }));
  return { id, name };
}
