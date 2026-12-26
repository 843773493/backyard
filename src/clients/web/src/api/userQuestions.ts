import type { APIResponse } from "../types/backend";
import type { UserQuestionPageDTO, UserQuestionSummaryDTO } from "@backyard/protocol/json/workspace/v2/public";
import { validateUserQuestionSummaryDTO } from "../../../../shared/sseRuntimeValidators.js";
import {  defineRealtimeEvent, RealtimeProtocolError } from "../../../../shared/realtime.js";
import { validateSseError } from "../sse/sseRuntimeSchemas";
import { requestJson, unwrapApiData, workspaceHeader } from "./http";
import { workspaceRequestTargetFromKey } from "./workspaceIdentity";
import { sharedRealtimeSnapshot } from "./stream/realtime";

export type { UserQuestionPageDTO, UserQuestionSummaryDTO };
export interface UserQuestionOwner { port: number; workspaceKey: string; sessionId: string; threadId: string }
const path = (owner: UserQuestionOwner) => `/api/v1/sessions/${encodeURIComponent(owner.sessionId)}/threads/${encodeURIComponent(owner.threadId)}/questions`;

export async function listUserQuestions(owner: UserQuestionOwner, signal: AbortSignal, before?: number) {
  return unwrapApiData(await requestJson<APIResponse<UserQuestionPageDTO>>(owner.port,
    path(owner) + (before === undefined ? "" : `?before=${before}`), { signal, headers: workspaceHeader(owner.workspaceKey), cache: "no-store" }));
}
export async function deleteUserQuestions(owner: UserQuestionOwner, signal: AbortSignal, questionId?: string) {
  return unwrapApiData(await requestJson<APIResponse<UserQuestionSummaryDTO>>(owner.port,
    path(owner) + (questionId === undefined ? "" : `/${encodeURIComponent(questionId)}`),
    { method: "DELETE", signal, headers: workspaceHeader(owner.workspaceKey) }));
}

type SummaryListener = { summary(value: UserQuestionSummaryDTO): void; error(error: unknown): void };
const observe = sharedRealtimeSnapshot<UserQuestionSummaryDTO>(value => value.revision);

/** Composer 和标签页共用实时摘要。重连只取新摘要，不补读留言正文或工具历史。 */
export function subscribeUserQuestionSummary(owner: UserQuestionOwner, listener: SummaryListener): () => void {
  const key = JSON.stringify([owner.port, owner.workspaceKey, owner.sessionId, owner.threadId]);
  const target = workspaceRequestTargetFromKey(owner.workspaceKey);
  const controller = new AbortController();
  void observe(owner.port, target, key, controller.signal, value => listener.summary(value), {
    path: path(owner) + '/events', headers: workspaceHeader(target),
  }, accept => ({
    changed: defineRealtimeEvent(data => {
      if (!validateUserQuestionSummaryDTO(data)) throw new RealtimeProtocolError("留言摘要协议无效");
      const summary = data as UserQuestionSummaryDTO;
      if (summary.session_id !== owner.sessionId || summary.thread_id !== owner.threadId) throw new RealtimeProtocolError("留言归属不一致");
      return summary;
    }, accept),
    error: defineRealtimeEvent(data => validateSseError(data), error => { throw new RealtimeProtocolError(error.message); }),
  })).catch(error => { if (!controller.signal.aborted) listener.error(error); });
  return () => controller.abort();
}
