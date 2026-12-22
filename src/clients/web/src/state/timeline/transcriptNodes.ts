import type { TurnResponseItem } from "../../types/backend";
import type { ContextNoticeAnchorDTO } from "../../types/protocol_generated/backyard/workspace/v2/public";
import type { RenderGroup } from "./chatResponseGroups";
import type { TimelineItem } from "./timelineTypes";

/** scope 由编辑器固定；坐标不包含展示父链、折叠阶段或可变文案。 */
export type ProcessRef = { kind: "turn" | "execution"; id: string };
export type TranscriptSource = ProcessRef
  | { kind: "item"; id: string }
  | { kind: "stream"; id: string; model?: string; block?: number; tool?: string; part_kind?: string }
  | { kind: "context"; id: string; process?: ProcessRef };
export interface TranscriptNodeKey { source_ref: TranscriptSource; slot: string }
export interface ReadingAnchor {
  node_key: TranscriptNodeKey;
  content_position: { block: number; offset_px: number };
  viewport_offset_px: number;
}
export type DisclosureOverrides = Record<string, boolean>;

export function nodeKey(source_ref: TranscriptSource, slot = "body"): TranscriptNodeKey {
  return { source_ref, slot };
}
export function processHeading(process: ProcessRef | {kind: "stream"; id: string}, segment?: string): TranscriptNodeKey {
  return nodeKey(process, segment ? `header:${segment}` : "header");
}
export function readingAnchorAt(anchor: ReadingAnchor, node_key: TranscriptNodeKey): ReadingAnchor {
  return { ...anchor, node_key, content_position: {block: 0, offset_px: 0} };
}
export function contextNode(part: TurnResponseItem): TranscriptNodeKey {
  return nodeKey({kind: "context", id: JSON.stringify([part.context_model_call_id, part.context_anchor]),
    ...(part.source.turn_id ? {process: {kind:"turn" as const, id:part.source.turn_id}}
      : part.source.execution_id ? {process:{kind:"execution" as const, id:part.source.execution_id}} : {})}, "marker");
}
export function encodeNode(key: TranscriptNodeKey): string { return JSON.stringify(key); }
export function contextAnchorReference(id: string): ContextNoticeAnchorDTO | undefined {
  let value: unknown;
  try { value = JSON.parse(id); } catch { return undefined; }
  if (!Array.isArray(value) || value.length !== 2 || typeof value[0] !== "string" || !value[0]
    || !["before_user_message", "before_model_call"].includes(value[1])) return undefined;
  return {model_call_id:value[0],anchor:value[1]};
}
type ResponseSource = { id: string; source: TurnResponseItem["source"]; kind: string; tool_call_id?: string | null };

/** canonical 内容只以 Item 定位；安全视图与工具输入／输出属于客户端 slot。 */
export function responseNode(part: ResponseSource, slot?: string): TranscriptNodeKey {
  slot ??= part.kind === "reasoning_summary" ? "summary" : part.kind === "reasoning_encrypted" ? "protected"
    : part.kind === "tool_call" ? "tool_input" : part.kind === "tool_result" ? "tool_output" : "body";
  return nodeKey(part.source.item_id
    ? { kind: "item", id: part.source.item_id }
    : { kind: "stream", id: part.id, model: part.source.model_call_id,
      block: part.source.content_block_index, tool: part.tool_call_id ?? undefined,
      part_kind: part.kind }, slot);
}

/** 折叠标题只认领实际展示部位，不因 Item 相同吞并其它 slot。 */
export function responseNodeMembers(part: ResponseSource): TranscriptNodeKey[] {
  const body = responseNode(part);
  if (part.kind.startsWith("reasoning") || part.kind === "compaction_summary"
    || part.kind === "tool_call" || part.kind === "tool_result") return [body, responseNode(part, "header")];
  return [body];
}
export function itemPresentationNode(item: TimelineItem, slot?: string): TranscriptNodeKey {
  const source = item.responseSources?.[0];
  return source ? responseNode(source, slot) : nodeKey({ kind: "stream", id: item.id }, slot);
}

export function activityGroupNode(group: Extract<RenderGroup, { kind: "work" }>): TranscriptNodeKey {
  const source = group.items[0].responseSources?.[0];
  return source?.source.activity_group_item_id && group.id === `group:${source.source.activity_group_item_id}`
    ? nodeKey({ kind: "item", id: source.source.activity_group_item_id }, "group")
    : itemPresentationNode(group.items[0], "group");
}
export function nodeAttributes(key: TranscriptNodeKey, parent?: TranscriptNodeKey) {
  return { "data-transcript-node": encodeNode(key),
    ...(parent ? { "data-transcript-parent": encodeNode(parent) } : {}) };
}
export function disclosureKey(key: TranscriptNodeKey, phase?: "live" | "settled"): string {
  return JSON.stringify([key, phase ?? null]);
}
export function readableAnchor(value: unknown): value is ReadingAnchor {
  if (!value || typeof value !== "object") return false;
  const anchor = value as Partial<ReadingAnchor>;
  const source = anchor.node_key?.source_ref;
  return Boolean(source && ["turn", "execution", "item", "context"].includes(source.kind)
    && typeof source.id === "string" && source.id && typeof anchor.node_key?.slot === "string" && anchor.node_key.slot.length > 0
    && (source.kind !== "item" || !("part" in source))
    && (source.kind !== "context" || contextAnchorReference(source.id) !== undefined
      && (!source.process || ["turn", "execution"].includes(source.process.kind) && typeof source.process.id === "string" && source.process.id.length > 0))
    && anchor.content_position && Number.isSafeInteger(anchor.content_position.block) && anchor.content_position.block >= 0
    && Number.isFinite(anchor.content_position.offset_px) && Number.isFinite(anchor.viewport_offset_px));
}

