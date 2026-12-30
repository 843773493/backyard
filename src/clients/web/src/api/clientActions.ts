import type { ClientActionReadyDTO, ClientActionReplyDTO, ClientActionRequestDTO, ClientWindowDTO } from "@backyard/protocol/json/gateway/v2/public";
import { defineRealtimeEvent } from "../../../../shared/realtime.js";
import type { APIResponse } from "../types/backend";
import { validateClientActionReadyDTO, validateClientActionRequestDTO } from "../../../../shared/sseRuntimeValidators.js";
import { requestJson, unwrapApiDataOrNull } from "./http";
import { consumeRealtimeSubscription } from "./stream/realtime";

type Data = Record<string, unknown>;
export interface ClientActionContext {
  signal: AbortSignal;
  operationId: string;
  begin(): Promise<void>;
}
type Handler = (payload: Data, context: ClientActionContext) => Promise<Data>;
const handlers = new Map<string, Handler>();
export function registerClientAction(kind: string, handler: Handler): () => void {
  if (handlers.has(kind)) throw new Error("客户端动作已登记");
  handlers.set(kind, handler);
  return () => { handlers.delete(kind); };
}

function decodeRequest(value: unknown): ClientActionRequestDTO {
  if (!validateClientActionRequestDTO(value)) throw new Error("客户端动作格式错误");
  return value as ClientActionRequestDTO;
}

export function observeClientActions(port: number, description: ClientWindowDTO, report: (error: unknown) => void): () => void {
  const controller = new AbortController();
  let channel: string | undefined;
  const reset = () => { channel = undefined; };
  async function handle(request: ClientActionRequestDTO, signal: AbortSignal) {
    const key = channel;
    if (!key) throw new Error("工作台连接已失效");
    const reply = async (phase: "begin" | "finish", result: Data) => {
      signal.throwIfAborted();
      const body: ClientActionReplyDTO = { channel: key, action_id: request.action_id, phase, result };
      unwrapApiDataOrNull(await requestJson<APIResponse<null>>(port, "/api/gateway/client-actions/reply",
        { method: "POST", signal, body: JSON.stringify(body) }));
    };
    let result: Data;
    let started = false;
    try {
      const handler = handlers.get(request.kind);
      result = handler ? await handler(request.payload!, {
        signal, operationId: request.operation_id,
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
    path: "/api/gateway/client-actions/events", method: "POST", body: JSON.stringify(description),
  }), {
    signal: controller.signal, onDisconnected: reset,
    events: {
      ready: defineRealtimeEvent(value => {
        if (!validateClientActionReadyDTO(value))
          throw new Error("客户端动作订阅身份无效");
        return (value as ClientActionReadyDTO).channel;
      }, key => { channel = key; }),
      action: defineRealtimeEvent(decodeRequest, (request, _, signal) => {
        void handle(request, signal).catch(error => { if (!signal.aborted) report(error); });
      }),
    },
  }).catch(error => {
    if (!controller.signal.aborted) { reset(); report(error); }
  });
  return () => { controller.abort(); reset(); };
}
