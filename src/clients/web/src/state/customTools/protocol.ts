import type { ToolDiagnostics } from "@backyard/protocol/json/workspace/v2/public";
import { isRecord } from "../../utils/jsonDisplay";

export function customToolCallName(value: unknown): string {
  if (!isRecord(value)) {
    return "";
  }
  if (typeof value.name === "string") {
    return value.name;
  }
  if (isRecord(value.function) && typeof value.function.name === "string") {
    return value.function.name;
  }
  return "";
}

export function customToolCallId(value: unknown): string {
  if (!isRecord(value)) {
    return "";
  }
  if (typeof value.tool_call_id === "string") {
    return value.tool_call_id;
  }
  if (typeof value.id === "string") {
    return value.id;
  }
  return "";
}

/** 只关联后端识别的请求意图，跨日志只用相同入口和调用 ID 配对。 */
export class ExtensionRequests {
  readonly names = new Set<string>();
  private readonly targets = new Map<string, string>();

  add(diagnostics?: ToolDiagnostics): void {
    const entry = diagnostics?.extension_entry;
    if (!entry) return;
    for (const { call_id, target } of diagnostics.requested_targets) {
      if (target) this.names.add(target);
      if (!call_id) continue;
      const key = JSON.stringify([entry, call_id]);
      const name = target || "invalid_custom_tool_call";
      const previous = this.targets.get(key);
      this.targets.set(key, previous && previous !== name ? "unknown_custom_tool" : name);
    }
  }

  target(entry: string, callId: string): string {
    return this.targets.get(JSON.stringify([entry, callId])) ?? "unknown_custom_tool";
  }
}
