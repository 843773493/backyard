import type { ClientActionReadyDTO, ClientActionReplyDTO, ClientActionRequestDTO } from "@backyard/protocol/json/workspace/v2/public";
import { defineRealtimeEvent } from "../../../../shared/realtime.js";
import type { APIResponse } from "../types/backend";
import { validateClientActionReadyDTO, validateClientActionRequestDTO } from "../../../../shared/sseRuntimeValidators.js";
import { requestJson, unwrapApiDataOrNull, workspaceHeader } from "./http";
import { consumeRealtimeSubscription } from "./stream/realtime";

type Data = Record<string, unknown>;
export interface ClientActionContext {
  signal: AbortSignal;
  port: number;
  headers: Headers;
  begin(): Promise<void>;
}
type Handler = (payload: Data, context: ClientActionContext) => Promise<Data>;
const handlers = new Map<string, Handler>();
const channels = new Map<string, { key: string; sent: Set<string> }>();
const identity = (port: number, route: string) => JSON.stringify([port, route]);

export function registerClientAction(kind: string, handler: Handler): () => void {
  if (handlers.has(kind)) throw new Error("客户端动作已登记");
  handlers.set(kind, handler);
  return () => { handlers.delete(kind); };
}

/** 只有本窗口实际发出的操作可请求本地动作。窗口绑定只保存在内存中。 */
export function clientActionHeaders(port: number, route: string | null | undefined, session: string,
  thread: string | undefined, operation: string): Record<string, string> {
  const channel = route && channels.get(identity(port, route));
  if (!channel || !thread) return {};
  if (channel.sent.size >= 256) channel.sent.delete(channel.sent.values().next().value!);
  channel.sent.add(JSON.stringify([session, thread, operation]));
  return { "X-Backyard-Client-Channel": channel.key };
}

function decodeRequest(value: unknown): ClientActionRequestDTO {
  if (!validateClientActionRequestDTO(value)) throw new Error("客户端动作格式错误");
  return value as ClientActionRequestDTO;
}

export function observeClientActions(port: number, route: string, report: (error: unknown) => void): () => void {
  const owner = identity(port, route);
  const controller = new AbortController();
  const headers = workspaceHeader(route);
  const reset = () => { channels.delete(owner); };
  async function handle(request: ClientActionRequestDTO, signal: AbortSignal) {
    const channel = channels.get(owner);
    if (!channel?.sent.has(JSON.stringify([request.session_id, request.thread_id, request.operation_id])))
      throw new Error("该操作并非由当前窗口发起");
    const reply = async (phase: "begin" | "finish", result: Data) => {
      signal.throwIfAborted();
      const body: ClientActionReplyDTO = { channel: channel.key, action_id: request.action_id, phase, result };
      unwrapApiDataOrNull(await requestJson<APIResponse<null>>(port, "/api/v1/sessions/client-actions/reply",
        { method: "POST", headers, signal, body: JSON.stringify(body) }));
    };
    let result: Data;
    let started = false;
    try {
      const handler = handlers.get(request.kind);
      result = handler ? await handler(request.payload!, {
        signal, port, headers: new Headers(headers),
        async begin() {
          await reply("begin", {});
          started = true;
          signal.throwIfAborted();
        },
      }) : { state: "unsupported" };
    } catch (error) {
      if (signal.aborted) return;
      report(error);
      result = { state: started ? "unknown" : "failed" };
    }
    await reply("finish", result);
  }
  void consumeRealtimeSubscription(port, () => ({
    path: "/api/v1/sessions/client-actions/events", headers,
  }), {
    signal: controller.signal, onDisconnected: reset,
    events: {
      ready: defineRealtimeEvent(value => {
        if (!validateClientActionReadyDTO(value))
          throw new Error("客户端动作订阅身份无效");
        return (value as ClientActionReadyDTO).channel;
      }, key => channels.set(owner, { key, sent: new Set() })),
      action: defineRealtimeEvent(decodeRequest, (request, _, signal) => {
        void handle(request, signal).catch(error => { if (!signal.aborted) report(error); });
      }),
    },
  }).catch(error => {
    if (!controller.signal.aborted) { reset(); report(error); }
  });
  return () => { controller.abort(); reset(); };
}
