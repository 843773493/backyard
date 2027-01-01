import type { AttachmentRef, Message, TurnResponseItem } from "../../types/backend";

/** 所有响应种类在此声明展示角色与默认阅读位置。新增一种必须显式选择。 */
export const responsePresentation = {
  text: { role: "answer", slot: "body" },
  final_text: { role: "answer", slot: "body" },
  content: { role: "answer", slot: "body" },
  reasoning: { role: "thinking", slot: "body" },
  reasoning_summary: { role: "thinking", slot: "summary" },
  reasoning_encrypted: { role: "thinking", slot: "protected" },
  compaction_summary: { role: "compaction", slot: "body" },
  tool_call: { role: "tool", slot: "tool_input" },
  tool_result: { role: "tool", slot: "tool_output" },
  context_notice: { role: "context", slot: "body" },
} as const satisfies Record<TurnResponseItem["kind"], { role: string; slot: string }>;

export type TimelineItem = {
  responseSources?: Array<{ id: string; kind: TurnResponseItem["kind"]; source: TurnResponseItem["source"]; projection?: TurnResponseItem["projection"]; status?: TurnResponseItem["status"]; final?: boolean; tool_call_id?: string | null; bodyEvicted?: true; carrier_type?: TurnResponseItem["carrier_type"] }>;
} & (
  | { kind: "context_event"; id: string; notices: TurnResponseItem[]; position: TurnResponseItem }
  | {
      kind: "message";
      id: string;
      role: Message["role"];
      content: string;
      attachments: AttachmentRef[];
      createdAt: string | null;
      metadata: Record<string, unknown>;
    }
  | {
      kind: "trace";
      id: string;
      eventType: string;
      payload: Record<string, unknown>;
      timestamp: string | null;
    }
  | {
      kind: "status";
      id: string;
      title: string;
      detail: string;
      timestamp: string | null;
    }
  | {
      kind: "aggregated_text";
      id: string;
      text: string;
      partKind: "markdown" | "reasoning" | "compaction" | "content";
      content?: TurnResponseItem["content"];
      carrierType?: string | null;
      truncated?: boolean;
      media?: { kind: "image" | "audio" | "video"; source: string };
      /**
       * reasoning 的稳定语义类别；不暴露 Provider carrier，但保留
       * detail、summary 和 encrypted/redacted 的边界供展示与诊断使用。
       */
      reasoningKind?: "reasoning" | "reasoning_summary" | "reasoning_encrypted";
      redacted?: boolean;
      active: boolean;
      timestamp: string | null;
      eventCount: number;
      rawEvents: Array<{ type: string; payload: Record<string, unknown> }>;
    }
  | {
      kind: "aggregated_tool";
      id: string;
      toolName: string;
      toolCallId?: string;
      toolAttemptId?: string;
      toolElapsedMs?: number;
      ui?: TurnResponseItem["ui"];
      succeeded?: boolean;
      toolDetailState?: string | null;
      inputText: string;
      resultText: string;
      timestamp: string | null;
      rawStart: Record<string, unknown>;
      rawEnd: Record<string, unknown>;
      active: boolean;
      detailsLoaded?: boolean;
      /** 只有调用声明；不把声明完整误认为已执行成功。 */
      declared?: boolean;
      failed?: boolean;
      incomplete?: boolean;
      outcomeUnknown?: boolean;
    }
  | {
      kind: "skill_summary";
      id: string;
      acceptedSkillLoads: string[];
      toolResults: Array<{
        toolName: string;
        skillNames: string[];
        invocationToolName?: string;
        resultText: string;
      }>;
      finalText: string;
      timestamp: string | null;
    }
  | {
      kind: "conversation_marker";
      id: string;
      label: string;
      jobId: string | null;
    });
