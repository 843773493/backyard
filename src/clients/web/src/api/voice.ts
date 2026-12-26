import type { ConfigDTO } from "@backyard/protocol/json/workspace/v2/public";
import type { APIResponse } from "../types/backend";
import { watchConfigChanges } from "./configSources";
import { requestGatewayContent, requestJson, unwrapApiData, workspaceHeader } from "./http";
import { sharedObservation } from "./stream/sharedObservation";
import { workspaceRequestTargetFromKey } from "./workspaceIdentity";

export type VoiceTarget = { port: number; workspace: string; session: string; thread: string };
type Selection = { voice?: ConfigDTO["voice"]; error?: unknown };
const observe = sharedObservation<(selection: Selection) => void, { current?: Selection }>(
  () => ({}), (state, listener) => { if (state.current) listener(state.current); },
);

export function observeVoice(port: number, workspace: string, signal: AbortSignal, changed: (selection: Selection) => void) {
  return observe(JSON.stringify([port, workspace]), changed, signal, (source, state, notify) => {
    let revision = -1;
    let requested = -1;
    let loading = false;
    const publish = (selection: Selection) => {
      state.current = selection;
      notify(listener => listener(selection));
    };
    const read = async () => {
      loading = true;
      try {
        // 建连时可能重放多次历史发布。一次在途读取覆盖其快照已包含的所有版本。
        do {
          const expected = requested;
          const config = unwrapApiData(await requestJson<APIResponse<ConfigDTO>>(port, "/api/v1/config", {
            headers: workspaceHeader(workspace), signal: source,
          }));
          if (source.aborted) return;
          const reload = config.metadata?.reload as { active_revision?: number } | undefined;
          revision = reload?.active_revision ?? expected;
          if (requested <= revision || requested === expected) {
            publish({ voice: config.voice });
            break;
          }
        } while (!source.aborted);
      } catch (error) {
        if (!source.aborted) publish({ error });
      } finally { loading = false; }
    };
    return watchConfigChanges(workspaceRequestTargetFromKey(workspace), source, event => {
      if (event && (event.result !== "applied" || !event.applied_paths.some(path =>
        path === "/" || path === "/settings/workspace" || /\/(voice|llm)(\/|$)/.test(path)))) return;
      if (event?.active_revision != null && event.active_revision <= revision) return;
      requested = event?.active_revision ?? -1;
      if (!loading) void read();
    });
  });
}

export function transcribe({ port, workspace }: VoiceTarget, audio: Blob, signal: AbortSignal) {
  return requestGatewayContent(port, "/api/v1/voice/transcriptions", {
    method: "POST", headers: { ...workspaceHeader(workspace), "Content-Type": audio.type }, signal, body: audio,
  }, async response => unwrapApiData<{ text: string }>(await response.json()).text);
}

export async function createCall({ port, workspace, session, thread }: VoiceTarget, sdp: string, voice?: string) {
  return unwrapApiData(await requestJson<APIResponse<{ call_id: string; sdp: string }>>(port, "/api/v1/voice/calls", {
    method: "POST", headers: workspaceHeader(workspace), timeoutMs: 45_000,
    body: JSON.stringify({ session_id: session, thread_id: thread, sdp, voice }),
  }));
}

export async function closeCall({ port, workspace }: Pick<VoiceTarget, "port" | "workspace">, call: string) {
  return unwrapApiData(await requestJson<APIResponse<{ closed: true }>>(port, "/api/v1/voice/calls/" + encodeURIComponent(call), {
    method: "DELETE", headers: workspaceHeader(workspace),
  }));
}
