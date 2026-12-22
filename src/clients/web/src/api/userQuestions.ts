import type { APIResponse } from "../types/backend";
import type { UserQuestionPageDTO, UserQuestionSummaryDTO } from "../types/protocol_generated/backyard/workspace/v2/public";
import { validateUserQuestionSummaryDTO } from "../../../../shared/sseRuntimeValidators.js";
import {  defineRealtimeEvent, RealtimeProtocolError } from "../../../../shared/realtime.js";
import { validateSseError } from "../sse/sseRuntimeSchemas";
import { requestJson, unwrapApiData, workspaceHeader } from "./http";
import { consumeRealtimeSubscription } from "./stream/realtime";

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
const observations = new Map<string, {
  controller: AbortController;
  listeners: Set<SummaryListener>;
  latest?: UserQuestionSummaryDTO;
  failure?: { error: unknown };
}>();

/** Composer 和标签页共享当前 Thread 的实时摘要，最后一个观察者离开时释放订阅。 */
export function subscribeUserQuestionSummary(owner: UserQuestionOwner, listener: SummaryListener): () => void {
  const key = JSON.stringify([owner.port, owner.workspaceKey, owner.sessionId, owner.threadId]);
  let entry = observations.get(key);
  if (!entry) {
    entry = { controller: new AbortController(), listeners: new Set() };
    observations.set(key, entry);
    const observation = entry;
    const signal = observation.controller.signal;
    void watchUserQuestions(owner, signal, value => {
      if (signal.aborted || (observation.latest && value.revision < observation.latest.revision)) return;
      observation.latest = value;
      for (const current of observation.listeners) current.summary(value);
    }).catch(error => {
      if (signal.aborted) return;
      observation.failure = { error };
      for (const current of observation.listeners) current.error(error);
    });
  }
  const observation = entry;
  observation.listeners.add(listener);
  if (observation.latest) listener.summary(observation.latest);
  if (observation.failure) listener.error(observation.failure.error);
  return () => {
    if (!observation.listeners.delete(listener) || observation.listeners.size) return;
    observation.controller.abort();
    observations.delete(key);
  };
}

/** 每次重连获得当前摘要，不补读留言正文或工具历史。 */
async function watchUserQuestions(owner: UserQuestionOwner, signal: AbortSignal, onSummary: (value: UserQuestionSummaryDTO) => void) {
  await consumeRealtimeSubscription(owner.port, () => ({ path: path(owner) + '/events', headers: workspaceHeader(owner.workspaceKey) }), { signal, events: {
    changed: defineRealtimeEvent((data, frame) => {
      const value: unknown = data;
      if (!validateUserQuestionSummaryDTO(value)) throw new RealtimeProtocolError("留言摘要协议无效");
      const summary = value as UserQuestionSummaryDTO;
      if (summary.session_id !== owner.sessionId || summary.thread_id !== owner.threadId) throw new RealtimeProtocolError("留言归属不一致");
      return summary;
    }, onSummary),
    error: defineRealtimeEvent((data, frame) => validateSseError(data), error => { throw new RealtimeProtocolError(error.message); }),
  } });
}
