import type { APIResponse } from '../types/backend';
import { requestJson, unwrapApiData, workspaceHeader } from './http';

export async function listVoices(workspace: string, signal: AbortSignal) {
  return unwrapApiData(await requestJson<APIResponse<{ voices: string[] }>>(0, '/api/v1/voice/calls/voices', {
    headers: workspaceHeader(workspace), signal,
  })).voices;
}

export async function previewVoice(workspace: string, sdp: string, voice?: string) {
  return unwrapApiData(await requestJson<APIResponse<{ call_id: string; sdp: string }>>(0, '/api/v1/voice/calls/preview', {
    method: 'POST', headers: workspaceHeader(workspace), body: JSON.stringify({ sdp, voice }), timeoutMs: 45_000,
  }));
}
