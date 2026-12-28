import { defineRealtimeEvent, RealtimeProtocolError } from "../../../../shared/realtime.js";
import { validateThreadNoticeState } from "../../../../shared/sseRuntimeValidators.js";
import type { APIResponse } from "../types/backend";
import type { ThreadActivityNoticePage, ThreadNoticeState } from "@backyard/protocol/json/workspace/v2/public";
import { requestJson, unwrapApiData, workspaceHeader } from "./http";
import { consumeRealtimeSubscription } from "./stream/realtime";

export interface ThreadNoticeOwner { port: number; workspaceKey: string; sessionId: string; threadId: string }
export type { ThreadNoticeState };

const path = (owner: ThreadNoticeOwner) => `/api/v1/sessions/${encodeURIComponent(owner.sessionId)}/threads/${encodeURIComponent(owner.threadId)}/status-notices`;
const headers = (owner: ThreadNoticeOwner) => ({ ...workspaceHeader(owner.workspaceKey), "Content-Type": "application/json" });

export type ActivityNoticePageSelector = { after: string } | { before: string } | { turn_id: string; execution_id?: string };

export async function listActivityNotices(owner: ThreadNoticeOwner, source: ActivityNoticePageSelector, signal: AbortSignal) {
  const query = "after" in source ? new URLSearchParams({ after: source.after })
    : "before" in source ? new URLSearchParams({ before: source.before })
      : new URLSearchParams({ turn_id: source.turn_id });
  if ("execution_id" in source && source.execution_id) query.set("execution_id", source.execution_id);
  return unwrapApiData(await requestJson<APIResponse<ThreadActivityNoticePage>>(owner.port,
    `${path(owner)}/activities?${query}`, { headers: workspaceHeader(owner.workspaceKey), signal }));
}

function scopedState(owner: ThreadNoticeOwner, scope: readonly string[], value: ThreadNoticeState): ThreadNoticeState {
  if (!validateThreadNoticeState(value)) throw new RealtimeProtocolError("提示确认快照无效");
  const covered = new Set(value.covered_ids);
  if (value.session_id !== owner.sessionId || value.thread_id !== owner.threadId ||
      value.covered_ids.length !== scope.length || covered.size !== scope.length || scope.some(id => !covered.has(id)) ||
      [...value.acknowledged_ids, ...value.rejected_ids].some(id => !covered.has(id))) throw new RealtimeProtocolError("提示确认范围不一致");
  return value;
}

async function requestThreadNotices(owner: ThreadNoticeOwner, ids: readonly string[], operation: "read" | "acknowledge") {
  const write = operation === "acknowledge";
  const value = unwrapApiData(await requestJson<APIResponse<ThreadNoticeState>>(owner.port,
    `${path(owner)}/${write ? "acknowledged" : "state"}`, {
      method: write ? "PUT" : "POST", operation: write ? "write" : "read", headers: headers(owner), body: JSON.stringify({ notice_ids: ids }),
    }));
  if (!write && value.rejected_ids.length) throw new RealtimeProtocolError("提示确认读取返回了写入拒绝");
  return scopedState(owner, ids, value);
}

export function readThreadNoticeState(owner: ThreadNoticeOwner, ids: readonly string[]) {
  return requestThreadNotices(owner, ids, "read");
}

export function acknowledgeThreadNotices(owner: ThreadNoticeOwner, ids: readonly string[]) {
  return requestThreadNotices(owner, ids, "acknowledge");
}

export function watchThreadNoticeState(owner: ThreadNoticeOwner, ids: readonly string[], signal: AbortSignal,
  receive: (state: ThreadNoticeState) => void, disconnected: (error: unknown) => void) {
  return consumeRealtimeSubscription(owner.port, () => ({
    path: `${path(owner)}/events`, method: "POST", headers: workspaceHeader(owner.workspaceKey), body: JSON.stringify({ notice_ids: ids }),
  }), { signal, onDisconnected: disconnected, events: {
    notice_state: defineRealtimeEvent(value =>
      scopedState(owner, ids, value as ThreadNoticeState), receive),
  } });
}
