import type { ConversationView } from "../../types/frontend";
import type {
  InternalExecutionDisplayItem,
} from "../../types/backend";
import { conversationTurnKey } from "../../state/session/turnIdentity";
import { responseItemsToTimelineItems } from "../../state/timeline/responseItems";
import type { TurnResponseItem } from "../../types/backend";
import type { InternalExecutionRecord } from "../../state/session/internalExecutionHistory";
import { activityGroupNode, contextAnchorReference, contextNode, encodeNode, itemPresentationNode,
  nodeKey, processHeading, readingAnchorAt, responseNode, type ReadingAnchor, type TranscriptNodeKey } from "../../state/timeline/transcriptNodes";
import { buildRenderGroups, responseItemsForConversation } from "../../state/timeline/chatResponseGroups";
import type { TurnItemNavigation } from "../../api/session/sessionTurnHistory";

export type ChatTranscriptItem =
  | { kind: "execution_header"; key: string; executionId: string; status: InternalExecutionRecord["status"]; empty: boolean }
  | { kind: "context_event"; key: string; notices: TurnResponseItem[] }
  | {
      kind: "turn";
      key: string;
      conversation: ConversationView;
    }
  | {
      kind: "internal_execution";
      key: string;
      executionId: string;
      displayPart: InternalExecutionDisplayItem & { bodyEvicted?: true };
    }
  | {
      kind: "execution_response";
      key: string;
      executionId: string;
      itemId: string;
      parts: InternalExecutionRecord["response_items"];
      bodyEvicted: boolean;
      firstSegment: boolean;
    };

/** 虚拟行和实际渲染共用过程标题坐标，执行分段不能仅凭 execution id 命中。 */
export function transcriptProcessHeading(item: ChatTranscriptItem): TranscriptNodeKey | undefined {
  if (item.kind === "turn" && item.conversation.turnId) return processHeading({kind:"turn", id:item.conversation.turnId});
  if (item.kind === "execution_header" || item.kind === "execution_response") {
    return processHeading({kind:"execution", id:item.executionId}, item.kind === "execution_response" ? item.itemId : undefined);
  }
}

function transcriptParts(item: ChatTranscriptItem) {
  return item.kind === "turn" ? item.conversation.responseItems : item.kind === "execution_response" ? item.parts : undefined;
}

export function turnUserNode(conversation: ConversationView): TranscriptNodeKey {
  return nodeKey(conversation.turnId ? {kind:"turn",id:conversation.turnId}
    : {kind:"stream",id:conversation.conversationId}, "user");
}

function transcriptRowNode(item: ChatTranscriptItem, key: TranscriptNodeKey): TranscriptNodeKey | undefined {
  const source = key.source_ref;
  if (source.kind === "turn") {
    if (item.kind !== "turn" || item.conversation.turnId !== source.id) return;
    if (key.slot === "header" || key.slot === "user") return key;
    if (key.slot === "status") return transcriptProcessHeading(item);
    return;
  }
  if (source.kind === "execution") {
    if ((item.kind !== "execution_response" && item.kind !== "execution_header") || item.executionId !== source.id) return;
    const header = transcriptProcessHeading(item);
    // 旧 status 未携带分段坐标；当前页中第一个分段未必是真实首段。
    return key.slot === header?.slot || key.slot === "status" && item.kind === "execution_header" ? header : undefined;
  }
  if (source.kind === "context") {
    const parts = item.kind === "turn" ? item.conversation.responseItems : item.kind === "context_event" ? item.notices : undefined;
    return parts?.some(part => part.kind === "context_notice" && encodeNode(contextNode(part)) === encodeNode(key)) ? key : undefined;
  }
  if (source.kind === "stream" && item.kind === "turn" && !item.conversation.turnId
    && item.conversation.conversationId === source.id && (key.slot === "header" || key.slot === "user")) return key;
  if (source.kind !== "item" && source.kind !== "stream") return;
  if (item.kind === "internal_execution") return item.displayPart.item_id === source.id && key.slot === "notice" ? key : undefined;
  if (source.kind === "item" && item.kind === "turn" && key.slot === "body" &&
    item.conversation.supplementalInputs?.some(input => input.supplement_item_id === source.id)) return key;
  const parts = transcriptParts(item);
  if (!parts?.some(part => (source.kind === "stream" ? !part.source.item_id && part.id === source.id : part.source.item_id === source.id) ||
    key.slot === "group" && part.source.activity_group_item_id === source.id)) return;

  const encoded = encodeNode(key);
  if (item.kind === "execution_response" && item.parts.some(part => part.bodyEvicted &&
    encodeNode(responseNode(part)) === encoded)) return key;
  const conversation = item.kind === "turn" ? item.conversation : undefined;
  const groups = buildRenderGroups(conversation ? responseItemsForConversation(conversation) : responseItemsToTimelineItems(parts), conversation);
  for (const group of groups) {
    if (group.kind === "supplemental") continue;
    if (group.kind === "work" && encodeNode(activityGroupNode(group)) === encoded) return key;
    for (const entry of group.kind === "work" ? group.items : [group.item]) {
      if (key.slot === "header") {
        if (entry.kind !== "aggregated_tool" && !(entry.kind === "aggregated_text" &&
          (entry.partKind === "reasoning" || entry.partKind === "compaction"))) continue;
        const header = itemPresentationNode(entry, "header");
        if (encodeNode(header) === encoded) return key;
        // 单独回执曾有自己的标题；合行后只允许按实际配对落到原调用标题。
        if (entry.kind === "aggregated_tool" && entry.responseSources?.some(part => part.kind === "tool_result" &&
          part.source.item_id === source.id)) return header;
      } else if (entry.kind === "aggregated_tool" ? entry.responseSources?.some(part =>
        encodeNode(responseNode(part)) === encoded) : entry.kind === "aggregated_text" &&
        encodeNode(itemPresentationNode(entry)) === encoded) return key;
    }
  }
}

/** 源归属、目标部位及同一投影中可证明的替代，不依赖挂载状态。 */
export function resolveTranscriptNode(items: readonly ChatTranscriptItem[], key: TranscriptNodeKey) {
  for (const [index, row] of items.entries()) {
    const node = transcriptRowNode(row, key);
    if (node) return {index, node, row};
  }
}

export function readerAddress(key: TranscriptNodeKey) {
  const source = key.source_ref;
  if (source.kind === "turn") return {turnId:source.id};
  if (source.kind === "item") return {turnId:"", item: key.slot === "header" || key.slot === "group"
    ? {item_id:source.id, heading:true} : {item_id:source.id}};
  if (source.kind === "execution") return key.slot.startsWith("header:")
    ? {turnId:"",item:{item_id:key.slot.slice("header:".length),heading:true}}
    : {turnId:"",executionId:source.id};
  if (source.kind === "context" && source.process) {
    const context = contextAnchorReference(source.id);
    if (context) return source.process.kind === "turn" ? {turnId:source.process.id, context}
      : {turnId:"", executionId:source.process.id, context};
  }
}

export function locatedItemNode(items: readonly ChatTranscriptItem[], location: TurnItemNavigation): TranscriptNodeKey {
  const source = {kind:"item",id:location.item_id} as const;
  if (location.semantic_kind === "user_input" && location.turn_scope === "turn_root" && location.turn_id)
    return nodeKey({kind:"turn",id:location.turn_id},"user");
  for (const row of items) {
    if (row.kind === "internal_execution" && row.displayPart.item_id === source.id) return nodeKey(source,"notice");
    const part = transcriptParts(row)?.find(part => part.source.item_id === source.id);
    if (part) return responseNode(part);
  }
  return nodeKey(source, location.semantic_kind === "tool_call" ? "tool_input"
    : location.semantic_kind === "tool_result" ? "tool_output" : undefined);
}

/** 流式精确落位需要原 producer 的唯一提交坐标，不能比对文案。 */
export function committedTranscriptAnchor(items: readonly ChatTranscriptItem[], anchor: ReadingAnchor): ReadingAnchor | undefined {
  const source = anchor.node_key.source_ref;
  if (source.kind !== "stream" || !source.model) return;
  const candidates = items.flatMap(row => transcriptParts(row) ?? []).filter(part => part.source.item_id
    && part.source.model_call_id === source.model
    && (part.kind === source.part_kind || source.part_kind === "text" && part.kind === "final_text")
    && (source.tool ? part.tool_call_id === source.tool : source.block !== undefined && part.source.content_block_index === source.block));
  if (candidates.length === 1) return {...anchor,node_key:responseNode(candidates[0],anchor.node_key.slot)};
}

export function persistentTranscriptAnchor(items: readonly ChatTranscriptItem[], anchor: ReadingAnchor,
  ancestors: readonly TranscriptNodeKey[]): ReadingAnchor | null {
  for (const node of [anchor.node_key, ...ancestors]) {
    if (node.source_ref.kind === "stream" || node.slot === "status") continue;
    const resolved = resolveTranscriptNode(items,node);
    if (resolved && readerAddress(resolved.node))
      return encodeNode(resolved.node) === encodeNode(anchor.node_key) ? anchor : readingAnchorAt(anchor,resolved.node);
  }
  return null;
}

/** 缺失 slot 由补读后的投影判定；虚拟卸载或等待水合不代表已不可用。 */
export function transcriptSlotUnavailable(items: readonly ChatTranscriptItem[], key: TranscriptNodeKey): boolean {
  const source = key.source_ref;
  if (source.kind === "execution" && (key.slot === "header" || key.slot === "status"))
    return items.some(row => row.kind === "execution_response" && row.executionId === source.id);
  return source.kind === "item" && items.some(row =>
    transcriptParts(row)?.some(part => part.source.item_id === source.id && !("bodyEvicted" in part && part.bodyEvicted)
      && (part.projection === "detail" || key.slot === "header" || key.slot === "group")));
}

function logicalItemOrdinal(value: number | undefined, field: string): number {
  if (!Number.isSafeInteger(value) || value === undefined || value < 0) {
    throw new Error(`history projection integrity: ${field} 缺少有效的 membership ordinal`);
  }
  return value;
}

function turnOrdinal(value: number | undefined): number {
  if (!Number.isSafeInteger(value) || value === undefined || value < 1) {
    throw new Error("history projection integrity: Turn 缺少有效的 ordinal");
  }
  return value;
}

export function chatTranscriptItems(
  conversations: readonly ConversationView[],
  executions: readonly InternalExecutionRecord[],
  includeExecutionResponses = false,
): ChatTranscriptItem[] {
  const historyTurns: Extract<ChatTranscriptItem, { kind: "turn" }>[] = [];
  const otherTurns: Extract<ChatTranscriptItem, { kind: "turn" }>[] = [];
  for (const conversation of conversations) {
    const item: Extract<ChatTranscriptItem, { kind: "turn" }> = {
      kind: "turn",
      key: conversationTurnKey(conversation),
      conversation,
    };
    if (conversation.displayMode === "history" && !conversation.pending) {
      historyTurns.push(item);
    } else {
      otherTurns.push(item);
    }
  }
  const sharedOrdinals = new Map<number, string>();
  const turnsByOrdinal = historyTurns
    .map((item) => ({
      item,
      ordinal: turnOrdinal(item.conversation.turnOrdinal),
      rootOrdinal: null as number | null,
    }))
    .sort((left, right) => left.ordinal - right.ordinal);
  let previousTurnOrdinal = 0;
  let previousRootOrdinal = -1;
  for (const turn of turnsByOrdinal) {
    const { item, ordinal: currentTurnOrdinal } = turn;
    const rootOrdinal = logicalItemOrdinal(
      item.conversation.rootLogicalItemOrdinal,
      "root_logical_item_ordinal",
    );
    if (currentTurnOrdinal <= previousTurnOrdinal) {
      throw new Error("history projection integrity: Turn ordinal 重复或顺序冲突");
    }
    if (rootOrdinal === previousRootOrdinal) {
      throw new Error(
        `history projection integrity: root membership ordinal 重复: ${rootOrdinal}`,
      );
    }
    if (rootOrdinal < previousRootOrdinal) {
      throw new Error(
        "history projection integrity: Turn ordinal 与 root membership ordinal 顺序冲突",
      );
    }
    sharedOrdinals.set(rootOrdinal, `Turn ${item.conversation.turnId ?? item.key}`);
    turn.rootOrdinal = rootOrdinal;
    previousTurnOrdinal = currentTurnOrdinal;
    previousRootOrdinal = rootOrdinal;
  }
  const orderedHistory: Array<{ item: ChatTranscriptItem; ordinal: number; callOrder?: number }> =
    turnsByOrdinal.map(({ item, rootOrdinal }) => ({ item, ordinal: rootOrdinal! }));
  const displayItemIds = new Set<string>();
  const displayItemSequences = new Set<number>();
  for (const execution of executions) {
    if (includeExecutionResponses && execution.response_items.every(part => part.kind === "context_notice")) {
      let firstOrdinal = Infinity;
      for (const part of execution.display_items) firstOrdinal = Math.min(firstOrdinal, part.logical_item_ordinal);
      for (const part of execution.response_items) firstOrdinal = Math.min(firstOrdinal,
        (part.kind === "context_notice" ? part.context_anchor_ordinal : part.source.logical_item_ordinal) ?? Infinity);
      orderedHistory.push({ item: { kind: "execution_header", key: `execution:${execution.execution_id}`,
        executionId: execution.execution_id, status: execution.status,
        empty: execution.display_items.length === 0 && execution.response_items.length === 0 }, ordinal: firstOrdinal });
    }
    for (const event of responseItemsToTimelineItems(execution.response_items)) {
      if (event.kind !== "context_event") continue;
      orderedHistory.push({ item: { kind: "context_event", key: event.id, notices: event.notices },
        ordinal: logicalItemOrdinal(event.position.context_anchor_ordinal, "context_notice.anchor_ordinal"),
        callOrder: event.position.context_call_order });
    }
    for (const displayPart of execution.display_items) {
      if (!displayPart.item_id || !Number.isSafeInteger(displayPart.item_sequence)
        || displayPart.item_sequence < 1) {
        throw new Error("history projection integrity: internal display 缺少有效的 canonical item 坐标");
      }
      if (displayItemIds.has(displayPart.item_id)) {
        throw new Error(
          `history projection integrity: display item identity 重复: ${displayPart.item_id}`,
        );
      }
      if (displayItemSequences.has(displayPart.item_sequence)) {
        throw new Error(
          `history projection integrity: display item_sequence 重复: ${displayPart.item_sequence}`,
        );
      }
      displayItemIds.add(displayPart.item_id);
      displayItemSequences.add(displayPart.item_sequence);
      const ordinal = logicalItemOrdinal(
        displayPart.logical_item_ordinal,
        "logical_item_ordinal",
      );
      const previousIdentity = sharedOrdinals.get(ordinal);
      if (previousIdentity !== undefined) {
        throw new Error(
          `history projection integrity: membership ordinal ${ordinal} 同时属于 ${previousIdentity} 与 display item ${displayPart.item_id}`,
        );
      }
      sharedOrdinals.set(ordinal, `display item ${displayPart.item_id}`);
      orderedHistory.push({
        item: {
          kind: "internal_execution",
          key: `internal:${displayPart.item_id}`,
          executionId: execution.execution_id,
          displayPart,
        },
        ordinal,
      });
    }
    if (includeExecutionResponses) {
      const partsByItem = new Map<string, InternalExecutionRecord["response_items"]>();
      for (const part of execution.response_items) {
        if (part.kind === "context_notice") continue;
        const itemId = part.source.item_id;
        if (!itemId) throw new Error("internal execution response part 缺少 canonical item_id");
        const parts = partsByItem.get(itemId) ?? [];
        parts.push(part);
        partsByItem.set(itemId, parts);
      }
      for (const [itemId, parts] of partsByItem) {
        orderedHistory.push({ item: { kind: "execution_response", key: `response:${parts[0].source.process_segment_item_id ?? itemId}`,
          executionId: execution.execution_id, itemId: parts[0].source.process_segment_item_id ?? itemId, parts,
          bodyEvicted: parts.some(part => part.bodyEvicted), firstSegment: false },
          ordinal: logicalItemOrdinal(parts[0].source.logical_item_ordinal, "response_part.logical_item_ordinal") });
      }
    }
  }
  const positionAtBoundary = (item: ChatTranscriptItem) => item.kind === "execution_header" ? 0 : item.kind === "context_event" ? 1 : 2;
  orderedHistory.sort((left, right) => left.ordinal - right.ordinal
    || positionAtBoundary(left.item) - positionAtBoundary(right.item)
    || (left.callOrder ?? 0) - (right.callOrder ?? 0));
  const segments: ChatTranscriptItem[] = [];
  const shownExecutions = new Set<string>();
  for (const {item} of orderedHistory) {
    const previous = segments.at(-1);
    if (item.kind === "execution_response" && previous?.kind === "execution_response" && item.executionId === previous.executionId && item.itemId === previous.itemId) {
      segments[segments.length-1] = {...previous, parts:[...previous.parts, ...item.parts], bodyEvicted: previous.bodyEvicted || item.bodyEvicted};
    } else if (item.kind === "execution_response") {
      segments.push({...item, firstSegment: !shownExecutions.has(item.executionId)});
      shownExecutions.add(item.executionId);
    } else segments.push(item);
  }
  return [...segments, ...otherTurns];
}
