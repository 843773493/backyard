import { formatNumber, t } from "../../../../../shared/core/i18n/index.js";
import React from "react";
import LiveActivityLabel, { RunningToolsContext, type ItemElapsedBaseline } from "./LiveActivityLabel";
import { activityItemsForConversation, activityItemForGroup, earliestActivityItem, type LiveActivityItem } from "../../../state/timeline/liveActivitySummary";
import type { ConversationView } from "../../../types/frontend";
import { TERMINAL_TURN_STATUSES } from "../../../state/conversations/conversationMerge";
import type { RenderGroup, SupplementalInput, WorkItem } from "../../../state/timeline/chatResponseGroups";
import { buildRenderGroups, readImageItemIds, turnBoundaryStatus } from "../../../state/timeline/chatResponseGroups";
import { responseItemsToTimelineItems } from "../../../state/timeline/responseItems";
import { executionStatusLabel } from "./executionStatusLabel";
import type { InternalExecutionRecord } from "../../../state/session/internalExecutionHistory";
import type { ActivityOutline } from "../../../state/session/turnBodyRetention";
import { processGroupMembers, workItemMembers, type ChatTranscriptItem } from "../transcriptItems";
import { encodeNode, nodeKey, nodeAttributes, itemPresentationNode, activityGroupNode, responseNodeMembers, processHeading, type ProcessRef, type ReadingAnchor, type TranscriptNodeKey } from "../../../state/timeline/transcriptNodes";
import { OpenHistoricalNoticeContext, TranscriptControlContext, TranscriptProcessRetentionContext, TranscriptViewContext, TranscriptVisibilityContext, useActivityDisclosure, useTranscriptDisclosure, useDisclosureFocus } from "../TranscriptViewContext";
import { loadProcessOutline, useProcessHistoryEdge, useVisibleHistoryRead } from "../transcriptHistoryReading";
import { captureReadingAnchor, readingProcessItems } from "../transcriptGeometry";
import { renderProcessRows, transcriptScrollerSelector } from "../TranscriptProcessRows";
import MarkdownContent from "../MarkdownContent";
import ContextNotice from "../ContextNotice";
import ToolRow from "../ToolRow";
import { groupSummary } from "../../../state/display/toolActivity";
import { ProgramActivityContext, liveProgramRows } from "../ProgramCalls";
import { errorMessage } from "../../../utils/errorMessage";
import { failureSummary } from "../../../../../shared/core/failurePresentation";
import type { LoadTurnDetails } from "../../../api/session/sessionTurnHistory";
import type { MessageStreamActivity } from "../../../state/messageStream/index";
import { ActivityHistory, ResponsePart } from "./responseStatusParts";
import { MessageSearchLocation, MessageSearchLocationContext } from "../messageSearchLocation";
import { copyItemAction, forkItemActions, responseItemMenuActions, responseItemTarget, useChatItemMenu, useChatHover, OpenModelRequestContext, type ForkItem } from "../itemContextMenu";
import ResponseUsage, { responseUsageDetails, type ResponseUsageProps } from "./ResponseUsage";
import ProgressiveUserMessage from "./ProgressiveUserMessage";
import MessageAttachments from "./MessageAttachments";
import type { AttachmentRef } from "../../../types/backend";
import MessageSkillSnapshots from "./MessageSkillSnapshots";
import { threadExecutionNotice, type ThreadSystemNotice } from "../../../state/threadStatus";
import TooltipButton, { TooltipText } from "../../overlays/TooltipButton";
import PanelFeedback from "../../feedback/PanelFeedback";
import { ReadFileGallery } from "./ReadFileGallery";

type SupplementalMedia = {
  apiPort: number;
  workspaceId?: string | null;
  onOpenAttachment?: (sessionId: string, attachment: AttachmentRef) => void;
};

function SupplementalUserMessage({ input, parent, sessionId, media, onForkItem }: {
  input: SupplementalInput; parent: TranscriptNodeKey; sessionId: string; media?: SupplementalMedia;
  onForkItem?: ForkItem;
}) {
  const item_id = input.supplement_item_id;
  const status = input.steer?.status;
  // 同轮已采用的输入可以直接作为历史展示。原历史携带的回执维持其已结算状态。
  const applied = status === undefined || status === "applied";
  const receiptLabel = status && status !== "pending" ? t(`composer.steer.${status}`) : undefined;
  const userNode = nodeKey({ kind: "item", id: item_id });
  const text = "content" in input ? input.content : input.preview ?? "";
  const target = { itemIds: [{ id: item_id, kind: "user_input" }], messageId: input.message_id };
  const menu = useChatItemMenu(() => [copyItemAction(text), ...forkItemActions(applied && onForkItem
    ? quickDestination => onForkItem(item_id, quickDestination) : undefined)],
  true, () => target);
  return <div className="chat-user-row"><div className="chat-user-bubble"
    data-chat-item-id={item_id} {...nodeAttributes(userNode, parent)} {...menu}>
    {receiptLabel ? <TooltipText className={`chat-supplement-receipt is-${status}`} role="img" aria-label={receiptLabel} tooltip={receiptLabel}>
      <span className={`codicon ${status === "applied" ? "codicon-check" : "codicon-circle-slash"}`} aria-hidden="true" />
    </TooltipText> : null}
    <MessageSearchLocation itemId={item_id} role="user">
      <ProgressiveUserMessage content={text} internalLabel={null} />
    </MessageSearchLocation>
    {media && "attachments" in input && <MessageAttachments apiPort={media.apiPort} workspaceId={media.workspaceId}
      sessionId={sessionId} attachments={input.attachments ?? []}
      onOpenAttachment={media.onOpenAttachment
        ? attachment => media.onOpenAttachment?.(sessionId, attachment) : undefined} />}
    {"metadata" in input && <MessageSkillSnapshots metadata={input.metadata} userNode={userNode}
      target={applied ? target : undefined} />}
  </div></div>;
}

const SECOND = 1_000;
const MINUTE = 60 * SECOND;
const HOUR = 60 * MINUTE;
const DAY = 24 * HOUR;

export function formatActivityDuration(durationMs: number): string {
  const ms = Math.round(durationMs);
  if (ms < SECOND) return t("chat.activity.ms", ms);
  if (ms < MINUTE) return t("chat.activity.seconds", (Math.floor(ms / 100) / 10).toFixed(1));
  const pair = (key: string, major: number, minor: number) =>
    t(key, Math.floor(ms / major), String(Math.floor(ms % major / minor)).padStart(2, "0"));
  if (ms < HOUR) return pair("chat.activity.minutes", MINUTE, SECOND);
  if (ms < DAY) return pair("chat.activity.hours", HOUR, MINUTE);
  return pair("chat.activity.days", DAY, HOUR);
}

function preciseDuration(durationMs: number): string {
  const ms = Math.round(durationMs);
  const parts: string[] = [];
  const add = (unit: string, value: number) => parts.push(formatNumber(value, {
    style: "unit", unit, unitDisplay: "long", minimumFractionDigits: unit === "second" ? 3 : 0,
  }));
  if (ms >= DAY) add("day", Math.floor(ms / DAY));
  if (ms >= HOUR) add("hour", Math.floor(ms % DAY / HOUR));
  if (ms >= MINUTE) add("minute", Math.floor(ms % HOUR / MINUTE));
  add("second", ms % MINUTE / SECOND);
  return parts.join(" ");
}

// 以执行起点对齐下一次跳字，隐藏或长帧后直接追上实际时间。只刷新计时文字。
function ActivityClock({ start }: { start: number }) {
  const visible = React.useContext(TranscriptVisibilityContext);
  const [now, setNow] = React.useState(Date.now);
  React.useEffect(() => {
    if (!visible) return;
    let timer: ReturnType<typeof setTimeout>;
    const tick = () => {
      clearTimeout(timer);
      if (document.visibilityState === "hidden") return;
      const time = Date.now();
      setNow(time);
      const ms = Math.max(0, time - start);
      const step = ms < SECOND ? 50 : ms < MINUTE ? 100 : ms < HOUR ? SECOND : ms < DAY ? MINUTE : HOUR;
      timer = setTimeout(tick, step - ms % step);
    };
    tick();
    document.addEventListener("visibilitychange", tick);
    return () => {
      clearTimeout(timer);
      document.removeEventListener("visibilitychange", tick);
    };
  }, [visible, start]);
  return <>{formatActivityDuration(Math.max(0, now - start))}</>;
}

function ActivityItem({ item, load, onForkItem, parent }: {
  item: Extract<WorkItem,{kind:"aggregated_text"}>; load?: (item: WorkItem) => Promise<void>;
  onForkItem?: ForkItem; parent: TranscriptNodeKey;
}): React.ReactNode {
  const key = itemPresentationNode(item);
  const [open, setOpen] = useTranscriptDisclosure(itemPresentationNode(item, "header"));
  const focus = useDisclosureFocus(open);
  const [loading, setLoading] = React.useState(false);
  const [error, setError] = React.useState<string | null>(null);
  const menu = useChatItemMenu(() => responseItemMenuActions(item, onForkItem), true, () => responseItemTarget(item));
  const { item: locatedItem, tool, message, close, watchDetailFailure } = React.useContext(MessageSearchLocationContext);
  const navigationTarget = locatedItem ?? tool ?? message;
  const targetId = locatedItem?.item_id ?? tool?.item_id ?? message?.reference?.item_id;
  const containsTarget = Boolean(targetId && item.responseSources?.some(part => part.source.item_id === targetId));
  const preview = !item.redacted && item.responseSources?.some(part => part.projection === "summary");
  React.useEffect(() => {
    if (containsTarget) { setError(null); setOpen(true); }
  }, [navigationTarget, containsTarget, setOpen]);
  React.useEffect(() => {
    if (!open || !preview || !load || loading || error) return;
    setLoading(true);
    const report = watchDetailFailure?.([key]);
    void load(item).catch(cause => { setError(errorMessage(cause)); report?.(cause); })
      .finally(() => setLoading(false));
  }, [open, preview, load, item.id, error]);
  const toggle = () => { if (open && containsTarget) close(); setError(null); setOpen(!open); };
  return <section ref={focus.root} className="chat-activity-item" data-chat-item-id={item.id} {...menu}>
    <button ref={focus.header} type="button" className="chat-thinking-toggle" {...nodeAttributes(itemPresentationNode(item, "header"), parent)}
      data-transcript-members={JSON.stringify(item.responseSources?.flatMap(responseNodeMembers) ?? [key])}
      aria-expanded={open} aria-busy={loading} aria-description={loading ? t("chat.activity.loading") : undefined} onClick={toggle}>
      <span className={`codicon ${loading ? "codicon-loading codicon-modifier-spin" : item.redacted ? "codicon-lock" : "codicon-lightbulb"}`} aria-hidden="true" />
      <span className="chat-activity-summary">{t("chat.process.thinking")}</span>
      <span className={`codicon codicon-chevron-${open ? "down" : "right"}`} aria-hidden="true" />
    </button>
    {open ? <div {...nodeAttributes(key, itemPresentationNode(item, "header"))} data-transcript-pending={preview ? loading ? "loading" : "true" : undefined}>
      {error ? <div role="alert" className="chat-inline-error bkyd-error-notice">{failureSummary(error)}</div> : item.redacted ? <span>{t("chat.thinking.redacted")}</span>
        : item.text ? <MarkdownContent value={item.text} renderMode={preview ? "plain" : "progressive"}
          responseSources={JSON.stringify(item.responseSources)} /> : null}
    </div> : null}
  </section>;
}

function ToolActivityItem({item, showRawDetails, onForkItem, parent, load}: {
  item: Extract<WorkItem, {kind:"aggregated_tool"}>; showRawDetails:boolean;
  onForkItem?: ForkItem; parent:TranscriptNodeKey; load?: (item:WorkItem, itemId?: string) => Promise<void>;
}) {
  const menu = useChatItemMenu(() => responseItemMenuActions(item, onForkItem), true, () => responseItemTarget(item));
  const loadDetails = React.useCallback(async (itemId?: string) => { await load?.(item, itemId); }, [load,item]);
  return <div className="chat-activity-item" data-chat-item-id={item.id} {...menu}><ToolRow item={item} showRawDetails={showRawDetails}
    onLoadDetails={load ? loadDetails : undefined} parentNode={parent} onForkItem={onForkItem} /></div>;
}

function ActivityDetails({ items, showRawDetails, onForkItem, parent, load }: {
  items: WorkItem[]; showRawDetails: boolean;
  onForkItem?: ForkItem; parent: TranscriptNodeKey; load?: (item: WorkItem) => Promise<void>;
}): React.ReactNode {
  return renderProcessRows(items, workItemMembers, item => item.kind === "aggregated_tool"
    ? <ToolActivityItem item={item} showRawDetails={showRawDetails}
      load={load} parent={parent} onForkItem={onForkItem} />
    : <ActivityItem item={item} parent={parent} load={load} onForkItem={onForkItem} />);
}

function ActivityGroup({ group, counts, parent, showRawDetails, load, onForkItem, activeItem, itemRunning, itemStatus, baseline, showThinkingCount, partial }: {
  partial: boolean;
  group: Extract<RenderGroup, {kind: "work"}>; parent: TranscriptNodeKey; showRawDetails: boolean;
  showThinkingCount: boolean;
  counts?: NonNullable<ConversationView["activityStats"]>["counts"];
  activeItem?: LiveActivityItem; itemRunning: boolean; itemStatus?: string;
  baseline?: React.MutableRefObject<ItemElapsedBaseline | undefined>;
  load?: (item: WorkItem) => Promise<void>; onForkItem?: ForkItem;
}) {
  const key = activityGroupNode(group);
  const [open, setOpen] = useActivityDisclosure(key, group.items[0].responseSources?.[0]);
  const focus = useDisclosureFocus(open);
  const location = React.useContext(MessageSearchLocationContext);
  const navigationTarget = location.item ?? location.tool ?? location.message;
  const target = location.item?.item_id ?? location.tool?.item_id ?? location.message?.reference?.item_id;
  const containsTarget = Boolean(target && group.items.some(item => item.responseSources?.some(part => part.source.item_id === target)));
  React.useEffect(() => { if (containsTarget) setOpen(true); }, [navigationTarget, containsTarget, setOpen]);
  const pending = counts ? group.items.filter(item => !item.responseSources?.some(part =>
    part.source.activity_group_item_id && part.source.item_id)) : group.items;
  const pendingThinking = pending.filter(item => item.kind === "aggregated_text").length;
  const thinking = (counts?.reasoning_count ?? 0) + pendingThinking;
  const tools = (counts?.tool_count ?? 0) + pending.length - pendingThinking;
  const summary = groupSummary(group.items);
  const activities = React.useContext(ProgramActivityContext);
  const committedChildren = counts ? counts.subcall_count + groupSummary(pending).children : summary.children;
  const childCount = committedChildren + group.items.reduce((count, item) => {
    if (item.kind !== "aggregated_tool" || !item.active || item.ui?.program) return count;
    const attempt = item.toolAttemptId;
    return count + liveProgramRows(activities, attempt).length;
  }, 0);
  const hover = useChatHover(summary.text ? [{label: t("chat.process.activity"), value: summary.text}] : []);
  let label = t("chat.process.thinking");
  if (thinking && (counts || showThinkingCount)) {
    label = tools ? t("chat.process.group", formatNumber(thinking), formatNumber(tools))
      : t("chat.process.thinkingCount", formatNumber(thinking));
  } else if (tools) {
    label = t("chat.process.toolCount", formatNumber(tools));
  }
  if (childCount) label += t("chat.action.childCount", childCount);
  const waiting = group.items.filter(item => item.kind === "aggregated_tool" && item.declared
    && item.responseSources?.[0]?.status === "pending").length;
  if (waiting && !partial) {
    const completed = group.items.filter(item => item.kind === "aggregated_tool" && item.succeeded).length;
    label += " · " + t("chat.action.waitCounts", formatNumber(completed), formatNumber(waiting));
  }
  if (partial) label += " · " + t("chat.action.partial");
  const menu = useChatItemMenu(() => {
    if (!onForkItem) return [];
    return (["tool_call", "tool_result"] as const).flatMap(kind => {
      const parts = group.items.flatMap(item => item.kind === "aggregated_tool"
        ? item.responseSources?.filter(part => part.kind === kind) ?? [] : []);
      const modelCall = parts[0]?.source.model_call_id;
      const ids = parts.flatMap(({ source }) => source.item_id ? [source.item_id] : []);
      if (parts.length < 2 || ids.length !== parts.length || !modelCall
        || parts.some(({ source, status, projection }) => source.model_call_id !== modelCall
          || !source.fork_point && (projection === "streaming" || status !== "completed"))) return [];
      // 结果沿调用卡片排列，较晚提交的结果可能显示在前面。用最新发布的 view，截点交给来源 owner。
      const view = parts.reduce<Parameters<ForkItem>[2]>((latest, { source }) => {
        const point = source.fork_point;
        return point && (!latest || point.view_revision > latest.view_revision) ? point : latest;
      }, undefined);
      const label = t(kind === "tool_call" ? "chat.itemMenu.toolArgumentsGroup" : "chat.itemMenu.toolResultsGroup");
      return forkItemActions(destination => onForkItem(ids, destination, view)).map(action => ({
        ...action, id: `${kind}:${action.id}`, label: t("chat.itemMenu.toolGroupAction", label, action.label),
      }));
    });
  }, Boolean(onForkItem) && tools > 1);
  return <section ref={focus.root} className="chat-activity-group">
    <button {...menu} ref={focus.header} className="chat-thinking-toggle" type="button" {...nodeAttributes(key, parent)} data-transcript-members={JSON.stringify(group.items.flatMap(workItemMembers))} aria-expanded={open} onClick={() => { if (open && containsTarget) location.close(); setOpen(!open); }}>
      <span className="codicon codicon-list-tree" aria-hidden="true" />
      <span className="chat-activity-summary">{label}</span>
      {activeItem ? <LiveActivityLabel item={activeItem} running={itemRunning} status={itemStatus} baseline={baseline} />
        : <span className="chat-live-activity" ref={hover}><span className="chat-live-activity-description">{summary.text}</span></span>}
      <span className={`codicon codicon-chevron-${open ? "down" : "right"}`} aria-hidden="true" />
    </button>
    {open ? <div className="chat-thinking-body"><ActivityDetails items={group.items} parent={key} showRawDetails={showRawDetails} load={load} onForkItem={onForkItem} /></div> : null}
  </section>;
}

function isFinalResponse(group: RenderGroup | undefined): boolean {
  return group?.kind === "response" && group.item.kind === "aggregated_text" &&
    group.item.responseSources?.some(part => part.final || part.kind === "final_text") === true;
}

function HistoryGapNotice({ user = false }: { user?: boolean }) {
  return <div className="chat-history-notice" data-history-gap="" role="note">
    <span className="codicon codicon-warning" aria-hidden="true" /> {t(user ? "chat.history.userGap" : "chat.history.gap")}
  </div>;
}

/** 普通 Turn 与内部 execution 使用同一过程展示；阶段只取所属过程的真实状态。 */
export function ProcessActivity({ process, groups, settled, executionId, stats, startedAt, sourceLabel, usage, status, systemNotice, binding, loadDetails, showRawDetails, onForkItem, segment, outline, truncated, showTiming = true, history = settled, activityItems = [], itemRunning = false, itemStatus, terminalActivities = [], defaultOpen = !settled, renderSupplemental }: {
  process: ProcessRef | {kind: "stream"; id: string}; groups: RenderGroup[]; settled: boolean;
  executionId?: string;
  stats?: Partial<NonNullable<ConversationView["activityStats"]>>; startedAt?: string; sourceLabel?: string;
  usage?: ResponseUsageProps; status?: {title:string;detail?:string;icon:string;kind?:string;role?:"status"|"alert"} | null; showRawDetails: boolean;
  systemNotice?: ThreadSystemNotice | null;
  binding?: { sourceViewId: string; sourceViewRevision: number }; loadDetails?: LoadTurnDetails;
  onForkItem?: ForkItem; segment?: string;
  outline?: ActivityOutline;
  history?: boolean;
  activityItems?: LiveActivityItem[]; itemRunning?: boolean; itemStatus?: string;
  terminalActivities?: readonly MessageStreamActivity[];
  truncated?: boolean;
  showTiming?: boolean;
  defaultOpen?: boolean;
  renderSupplemental?: (input: SupplementalInput, parent: TranscriptNodeKey) => React.ReactNode;
}): React.ReactNode {
  const header = processHeading(process, segment);
  const [open, setOpen] = useTranscriptDisclosure(header, defaultOpen, settled ? "settled" : "live");
  // 只交接当前 Item 的基线；时钟仍由当前可见的标题局部维护。
  const itemBaseline = React.useRef<ItemElapsedBaseline>();
  const activeItem = settled ? undefined : earliestActivityItem(activityItems);
  const focus = useDisclosureFocus(open);
  const [loading, setLoading] = React.useState(false);
  const [error, setError] = React.useState<string | null>(null);
  const requestActive = React.useRef(false);
  const transcriptView = React.useContext(TranscriptViewContext);
  const processReadingKey = JSON.stringify([process.kind, process.id, segment]);
  const restoreOnOpen = React.useRef<ReadingAnchor>();
  const processAnchor = transcriptView?.readProcessAnchor(processReadingKey);
  const anchorSource = processAnchor?.node_key?.source_ref;
  const anchorItemId = anchorSource?.kind === "item" ? anchorSource.id : undefined;
  const visible = React.useContext(TranscriptVisibilityContext);
  const retainProcess = React.useContext(TranscriptProcessRetentionContext);
  const { item, tool, message, close } = React.useContext(MessageSearchLocationContext);
  const navigationTarget = item ?? tool ?? message;
  const target = item?.item_id ?? tool?.item_id ?? message?.reference?.item_id;
  const targetRef = React.useRef(target);
  targetRef.current = target;
  React.useLayoutEffect(() => {
    if (!retainProcess || process.kind === "stream") return;
    const root = focus.root.current;
    const scroller = root?.closest<HTMLElement>(transcriptScrollerSelector);
    const { dispose, readingChanged } = retainProcess(`${process.kind}:${process.id}`, open, () => {
      const ids = root && scroller ? readingProcessItems(scroller, root) : new Set<string>();
      if (targetRef.current) ids.add(targetRef.current);
      return ids;
    });
    if (!open || !root || !scroller) return dispose;
    scroller.addEventListener("scrollend", readingChanged);
    root.addEventListener("focusout", readingChanged);
    root.ownerDocument.addEventListener("selectionchange", readingChanged);
    return () => {
      dispose();
      scroller.removeEventListener("scrollend", readingChanged);
      root.removeEventListener("focusout", readingChanged);
      root.ownerDocument.removeEventListener("selectionchange", readingChanged);
    };
  }, [retainProcess, process.kind, process.id, open, focus.root]);
  // 只把连续位于末尾的最终响应留在折叠外，避免把中途正文挪过后续活动。
  let finalStart = groups.length;
  while (finalStart > 0 && (isFinalResponse(groups[finalStart - 1]) || groups[finalStart - 1].kind === "history_gap")) finalStart--;
  const processGroups = groups.slice(0, finalStart);
  // 同一个历史组可能被新补充消息分开。此时无法给两段各套一次完整组计数。
  const groupCounts = new Map<string, NonNullable<ConversationView["activityStats"]>["counts"]>();
  for (const group of processGroups) {
    if (group.kind !== "work") continue;
    const key = group.items[0]?.responseSources?.[0]?.source.activity_group_item_id;
    if (key) groupCounts.set(key, groupCounts.has(key) ? undefined : stats?.groups?.[key]);
  }
  const foldedGap = !open && processGroups.find(group => group.kind === "history_gap");
  const imageGroups = new Map<string, string[]>();
  let latestImageGroup: string | undefined;
  if (open) {
    for (const group of processGroups) {
      if (group.kind !== "work") continue;
      const ids = readImageItemIds(group.items);
      if (!ids.length) continue;
      imageGroups.set(group.id, ids);
      latestImageGroup = group.id;
    }
  }
  const itemCount = stats?.item_count != null
    ? stats.item_count + processGroups.filter(group => group.kind === "supplemental").length
    : undefined;
  const memberNodes = processGroups.flatMap(processGroupMembers);
  const containsTarget = Boolean(target && memberNodes.some(node => node.source_ref.kind === "item" && node.source_ref.id === target));
  React.useEffect(() => {
    if (containsTarget) setOpen(true);
  }, [navigationTarget, containsTarget, setOpen]);
  React.useLayoutEffect(() => {
    const anchor = restoreOnOpen.current;
    if (!visible || !open || !anchor) return;
    const key = encodeNode(anchor.node_key);
    if (!memberNodes.some(node => encodeNode(node) === key)) return;
    restoreOnOpen.current = undefined;
    transcriptView?.restoreProcessAnchor?.(anchor);
  });
  const fetchOutline = async (selection: { beforeCursor?: string; afterCursor?: string; anchorItemId?: string } = {}, beforeApply?: () => void) => {
    if (!loadDetails || !binding || requestActive.current || process.kind === "stream") return;
    requestActive.current = true;
    setLoading(true); setError(null);
    try {
      await loadProcessOutline(loadDetails, process.kind === "turn" ? process.id : undefined,
        { ...binding, ...selection, executionId: process.kind === "execution" ? process.id : undefined }, beforeApply);
    } catch (cause) { setError(errorMessage(cause)); }
    finally { requestActive.current = false; setLoading(false); }
  };
  // 重连后的摘要页可能只有统计。展开时只补一次当前视图缺失的轮廓，后续流帧不触发逐项读取。
  const missingGroups = process.kind === "turn" && !!stats?.groups
    && Object.keys(stats.groups).some(key => !groupCounts.has(key));
  React.useEffect(() => {
    if (visible && open && (settled || anchorItemId || missingGroups) && !outline && !error && !target
      && (process.kind !== "execution" || showTiming && groups.length > 0)) {
      void fetchOutline({ anchorItemId });
    }
  }, [visible, open, settled, anchorItemId, missingGroups, outline, error, target, binding?.sourceViewId, binding?.sourceViewRevision]);
  const load = React.useCallback(async (entry: WorkItem, itemId?: string) => {
    if (!loadDetails) return;
    const ids = itemId ? [itemId] : [...new Set(entry.responseSources?.flatMap(part => part.source.item_id ? [part.source.item_id] : []) ?? [])];
    const committed = entry.responseSources?.reduce<NonNullable<WorkItem["responseSources"]>[number]["source"]["fork_point"]>((latest, part) => {
      const point = part.source.fork_point;
      return point && (!latest || point.view_revision > latest.view_revision) ? point : latest;
    }, undefined);
    const source = committed && !settled && process.kind === "turn"
      ? { sourceViewId: committed.view_id, sourceViewRevision: committed.view_revision, committedItem: true } : binding;
    if (!ids.length || !source) return;
    await loadDetails(process.kind === "turn" ? [process.id] : [], `items:${ids.join(",")}`, false,
      ["text", "reasoning_detail", "reasoning_summary", "encrypted_reasoning_meta", "tool_call", "tool_result",
        ...(entry.responseSources?.some(part => part.final || part.kind === "final_text") ? ["final_response" as const] : []),
        ...(process.kind === "execution" ? ["internal" as const] : [])], undefined,
      { ...source, executionId: process.kind === "execution" ? process.id : undefined, itemIds: ids });
  }, [loadDetails, binding?.sourceViewId, binding?.sourceViewRevision, process.kind, process.id, settled]);
  const hasContents = processGroups.length > 0 || (stats?.item_count ?? 0) > 0 || terminalActivities.length > 0;
  const toggle = () => {
    if (open) {
      restoreOnOpen.current = undefined;
      if (containsTarget) close();
      const root = focus.root.current;
      const body = root?.querySelector<HTMLElement>(":scope > .chat-thinking-body");
      const scroller = root?.closest<HTMLElement>(transcriptScrollerSelector);
      const anchor = body && scroller ? captureReadingAnchor(scroller, body) : undefined;
      if (anchor?.node_key.source_ref.kind === "item") transcriptView?.rememberProcessAnchor(processReadingKey, anchor);
    } else {
      // 缓存仍驻留时也需恢复阅读位置，折叠期间正文 DOM 已卸载。
      if (processAnchor?.node_key && transcriptView?.restoreProcessAnchor) restoreOnOpen.current = processAnchor;
      setError(null);
    }
    setOpen(!open);
  };
  const control = React.useContext(TranscriptControlContext);
  const timing = executionId && control?.execution_id === executionId ? control : undefined;
  const start = showTiming && !settled && startedAt ? Date.parse(startedAt) + (timing?.paused_duration_ms ?? 0) : NaN;
  const frozen = timing?.paused_at && Number.isFinite(start) ? Date.parse(timing.paused_at) - start : NaN;
  const durationMs = Number.isFinite(frozen) ? Math.max(0, frozen) : stats?.duration_ms;
  const runningClock = Number.isFinite(start) && !timing?.paused_at;
  const duration = !showTiming || runningClock ? undefined : durationMs != null
    ? formatActivityDuration(durationMs) : !settled ? t("chat.activity.running") : undefined;
  const openHistoricalNotice = React.useContext(OpenHistoricalNoticeContext);
  const showFailure = openHistoricalNotice && systemNotice ? () => openHistoricalNotice(systemNotice) : undefined;
  const detail = showFailure ? undefined : status?.detail;
  const statusMenu = useChatItemMenu(() => detail ? [copyItemAction(errorMessage(detail))] : [], status?.role === "alert" && Boolean(detail));
  const details = [status?.title, duration, itemCount === undefined ? undefined : t("chat.activity.items", formatNumber(itemCount)), usage ? responseUsageDetails(usage) : undefined].filter(Boolean).join("\n");
  const openRequest = React.useContext(OpenModelRequestContext);
  const requestTarget = usage?.settled ? usage.target : undefined;
  const requestAction = openRequest && requestTarget
    ? { label: t("chat.request.openLog"), run: () => openRequest(requestTarget) } : undefined;
  const requestMenu = useChatItemMenu(
    () => requestAction
      ? [{ id: "openModelRequest", tooltip: t("chat.request.openLogHint"), ...requestAction }]
      : [],
    Boolean(requestAction),
  );
  const hover = useChatHover([
    ...(status ? [{label:t("chat.process.status"),value:status.title}] : []),
    ...(runningClock || duration ? [{
      label: t("chat.process.duration"),
      get value() {
        const ms = runningClock ? Math.max(0, Date.now() - start) : durationMs;
        return ms == null ? t("chat.activity.running") : preciseDuration(ms);
      },
    }] : []),
    ...(itemCount === undefined ? [] : [{label:t("chat.process.items"),value:formatNumber(itemCount)}]),
    ...(usage ? [{label:t("chat.process.usage"),value:responseUsageDetails(usage)}] : []),
  ], undefined, requestAction);
  const bindHeader = React.useCallback((element: HTMLButtonElement | null) => { focus.header.current = element; hover(element); }, [hover]);
  const canRead = Boolean(loadDetails && binding && process.kind !== "stream");
  const beforeCursor = showTiming ? outline?.beforeCursor : undefined;
  const afterCursor = showTiming ? outline?.afterCursor : undefined;
  // 轻量历史可能省略思考正文 Item，加载轮廓后再显示思考数量。
  const showThinkingCount = !history || !canRead || Boolean(outline);
  const beforeEdge = useProcessHistoryEdge(canRead && beforeCursor && !loading
    ? beforeApply => { void fetchOutline({ beforeCursor }, beforeApply); } : undefined);
  const afterEdge = useProcessHistoryEdge(canRead && afterCursor && !loading
    ? beforeApply => { void fetchOutline({ afterCursor }, beforeApply); } : undefined);
  const finalGroups = groups.slice(finalStart);
  // 有来源的正文占位由 ResponsePart 定点补读。只有缺少过程页且标记了截断时才读末页。
  const needsTail = canRead && settled && !hasContents && !outline && truncated && !target
    && finalGroups.length > 0 && !finalGroups.some(group =>
      group.kind === "response" && group.item.responseSources?.some(part => part.projection === "summary"));
  const finalRef = useVisibleHistoryRead<HTMLDivElement>(
    needsTail ? JSON.stringify([binding, process.id]) : undefined, Boolean(needsTail), () => void fetchOutline());
  const historyError = error ? <div role="alert" className="chat-inline-error bkyd-error-notice">{failureSummary(error)}</div> : null;
  const finalResponses = finalGroups.map(group => group.kind === "history_gap"
    ? <HistoryGapNotice key={group.id} user={group.user} />
    : group.kind === "response" ? <ResponsePart key={group.id} item={group.item} onForkItem={onForkItem} load={load} /> : null);
  return <>
    {hasContents || status || runningClock || duration || usage || sourceLabel ? <section ref={focus.root} data-status-kind={status?.kind} data-item-count={itemCount} data-duration-ms={durationMs ?? undefined} className={`chat-thinking chat-turn-activity ${open ? "is-open" : "is-complete"}`}>
      <div className="chat-process-header">
        {showFailure ? <TooltipButton type="button" className="chat-process-notice-link"
          aria-label={t("thread.status.viewFailure")} tooltip={t("thread.status.viewFailure")} onClick={showFailure}>
          <span className={`codicon ${status?.icon ?? "codicon-error"}`} aria-hidden="true" />
        </TooltipButton> : null}
        <button ref={bindHeader} className={`chat-thinking-toggle${!open && activeItem ? " has-live-activity" : ""}`} type="button" {...nodeAttributes(header)} data-transcript-members={JSON.stringify(memberNodes)} aria-expanded={hasContents ? open : undefined}
          {...requestMenu} aria-description={details} aria-busy={loading} onClick={hasContents ? toggle : undefined} aria-disabled={!hasContents && !requestAction} disabled={!hasContents && !usage}>
          {showFailure || detail ? null : <span className={`codicon ${loading || !settled && !open ? "codicon-loading codicon-modifier-spin" : !settled ? "codicon-circle-filled" : status?.icon ?? "codicon-check"}`} aria-hidden="true" />}
          <span className="chat-activity-summary">
            {runningClock || duration ? <span className="chat-activity-duration"
              data-measure-hours={formatActivityDuration(23 * HOUR + 59 * MINUTE)}
              data-measure-minutes={formatActivityDuration(59 * MINUTE + 59 * SECOND)}>
              <span className="chat-activity-duration-text">{runningClock ? <ActivityClock start={start} /> : duration}</span>
            </span> : null}
            {itemCount === undefined ? null : <span className="chat-activity-items">{t("chat.activity.items", formatNumber(itemCount))}</span>}
            {status ? <span className="chat-activity-status">{status.title}</span> : null}
            {sourceLabel ? <span className="chat-activity-status">{sourceLabel}</span> : null}
            {usage ? <ResponseUsage {...usage} /> : null}
          </span>
          {!open && activeItem ? <LiveActivityLabel item={activeItem} running={itemRunning} status={itemStatus} baseline={itemBaseline} /> : null}
          {hasContents ? <span className={`codicon codicon-chevron-${open ? "down" : "right"}`} aria-hidden="true" /> : null}
        </button>
      </div>
      {foldedGap && <HistoryGapNotice user={foldedGap.user} />}
      {detail ? <details className="chat-process-failure">
        <summary className="chat-process-notice-link" aria-label={`${status?.title} · ${t("chat.process.detail")}`}
          {...nodeAttributes(nodeKey(process, "status"), header)}>
          <span className={`codicon ${status?.icon ?? "codicon-error"}`} aria-hidden="true" />
        </summary>
        <div className="chat-process-failure-detail" {...statusMenu}>{errorMessage(detail)}</div>
      </details> : null}
      {open && hasContents ? <div className="chat-thinking-body">
        {canRead && beforeCursor ? <div ref={beforeEdge} data-process-history-edge="before" style={{ height: 1 }} aria-hidden="true" /> : null}
        {historyError}
        <RunningToolsContext.Provider value={itemRunning && !settled
          ? new Map(activityItems.filter(item => item.kind === "tool").map(item => [item.id, item])) : undefined}>
        {renderProcessRows(processGroups, processGroupMembers, group => {
          if (group.kind === "history_gap") return <HistoryGapNotice user={group.user} />;
          if (group.kind === "supplemental") return renderSupplemental?.(group.input, header);
          if (group.kind === "response") return <ResponsePart item={group.item} parentNode={header} onForkItem={onForkItem} load={load} />;
          const member = settled ? undefined : activityItemForGroup(group, groups, activityItems);
          const images = imageGroups.get(group.id);
          return <><ActivityGroup group={group} activeItem={member}
            partial={Boolean(beforeCursor && group === groups[0] || afterCursor && group === groups.at(-1) || !outline && truncated)}
            baseline={member && member.id === activeItem?.id ? itemBaseline : undefined}
            itemRunning={itemRunning && !settled} itemStatus={itemStatus} parent={header}
            counts={groupCounts.get(group.items[0]?.responseSources?.[0]?.source.activity_group_item_id ?? "")}
            showThinkingCount={showThinkingCount} showRawDetails={showRawDetails} load={load} onForkItem={onForkItem} />
            {images && <ReadFileGallery group={group} ids={images}
              defaultOpen={process.kind === "execution" || !outline?.afterCursor && group.id === latestImageGroup} />}
          </>;
        })}
        </RunningToolsContext.Provider>
        {terminalActivities.length > 0 && <ActivityHistory activities={terminalActivities} />}
        {canRead && afterCursor ? <div ref={afterEdge} data-process-history-edge="after" style={{ height: 1 }} aria-hidden="true" /> : null}
      </div> : null}
    </section> : null}
    {finalResponses.length ? <div className="chat-final-responses" ref={element => {
      finalRef.current = element;
      if (!hasContents) beforeEdge(element);
    }} data-process-history-edge={!hasContents && canRead && beforeCursor ? "before" : undefined} aria-busy={!hasContents && loading || undefined}>
      {!hasContents && error ? <PanelFeedback message={error} summary={failureSummary(error)} retry={() => fetchOutline(beforeCursor ? { beforeCursor } : {})} /> : null}
      {finalResponses}
    </div> : hasContents ? null : historyError}
  </>;
}

export function InternalExecutionActivity({ execution, item, loadDetails, showRawDetails, report = false }: {
  execution: InternalExecutionRecord;
  item: Extract<ChatTranscriptItem, {kind: "execution_response" | "execution_header" | "execution_gap"}>;
  loadDetails?: LoadTurnDetails;
  showRawDetails: boolean;
  report?: boolean;
}) {
  if (item.kind === "execution_gap") return <HistoryGapNotice />;
  const settled = execution.terminal_commit_id != null;
  const interrupted = execution.status === "interrupted" || execution.status === "cancelled";
  const uncertain = execution.status === "execution_lost" || execution.status === "unknown";
  const failed = execution.status === "failed" || Boolean(execution.failure);
  const first = item.kind === "execution_header" || item.firstSegment;
  const parts = item.kind === "execution_response" ? item.parts : [];
  const duration = first
    ? (settled ? Date.parse(execution.updated_at) : Date.now()) - Date.parse(execution.created_at)
    : null;
  // 独立执行的分页只交付当前页成员，不能从这一页推断整段活动数量。
  const durationMs = duration !== null && Number.isFinite(duration) ? Math.max(0, duration) : null;
  return <ProcessActivity process={{kind: "execution", id: execution.execution_id}} settled={settled}
    defaultOpen={report || !settled}
    segment={item.kind === "execution_response" ? item.itemId : undefined}
    groups={buildRenderGroups(responseItemsToTimelineItems(parts, {
      terminalFailure: settled && !interrupted && (failed || uncertain),
      terminalCancellation: settled && interrupted,
    }), undefined, item.kind === "execution_response" ? item.historyGaps : undefined)}
    showTiming={first} stats={{duration_ms: durationMs, groups: execution.groups}} showRawDetails={showRawDetails} loadDetails={loadDetails}
    systemNotice={first && execution.failure ? { ...execution.failure, id: execution.execution_id, kind: "execution", location:
      processHeading({ kind: "execution", id: execution.execution_id }, item.kind === "execution_response" ? item.itemId : undefined) } : null}
    outline={execution.activityOutline}
    status={first ? {
      title: settled ? t("chat.process.backgroundStatus", executionStatusLabel(execution.status)) : t("chat.process.background"),
      detail: execution.failure?.message,
      kind: settled ? execution.status : "running",
      icon: failed ? "codicon-error" : interrupted ? "codicon-debug-stop" : uncertain ? "codicon-question" : "codicon-check",
    } : undefined}
    binding={execution.sourceViewId && execution.sourceViewRevision !== undefined
      ? {sourceViewId: execution.sourceViewId, sourceViewRevision: execution.sourceViewRevision} : undefined} />;
}

export function TurnActivitySummary({ conversation, groups, usage, showRawDetails, onLoadTurnDetails, onForkItem, supplementalMedia }: {
  conversation: ConversationView; groups: RenderGroup[]; usage?: ResponseUsageProps;
  showRawDetails: boolean; onLoadTurnDetails?: LoadTurnDetails; onForkItem?: ForkItem;
  supplementalMedia?: SupplementalMedia;
}): React.ReactNode {
  const systemNotice = threadExecutionNotice(conversation);
  const boundaryStatus = turnBoundaryStatus(conversation);
  const turnStatus = conversation.turnStatus ?? "";
  const succeeded = turnStatus === "completed" || turnStatus === "succeeded";
  const hasFinal = isFinalResponse(groups.findLast(group => group.kind !== "history_gap"));
  const streamCompleted = conversation.messageStream?.streamStatus === "completed";
  // 有最终回答时等权威正文到达，再同时显示成功和折叠过程。
  const settled = Boolean(boundaryStatus || systemNotice?.recovery)
    || (!turnStatus || succeeded) && streamCompleted
      && (conversation.messageStream?.terminalOutcome !== "completed" || hasFinal)
    || TERMINAL_TURN_STATUSES.has(turnStatus) && (!succeeded || conversation.displayMode === "history" || hasFinal);
  const terminalActivities = settled ? conversation.messageStream?.activities?.filter(activity =>
    activity.kind !== "program.call" && (activity.status === "completed" || activity.status === "failed" || activity.status === "unknown")) : undefined;
  const activityItems = activityItemsForConversation(conversation);
  const root = conversation.rootLogicalItemOrdinal;
  // 紧跟原始用户输入的独立标记不属于思考折叠。只按 owner 给出的边界取前缀，
  // 不能用「本页看不到更早过程」或「恰好是首个标记」把中途来源提升到此处。
  let openingCount = 0;
  const opening = [];
  for (const group of groups) {
    if (group.kind === "history_gap" && group.user) {
      opening.push(<HistoryGapNotice key={group.id} user />);
    } else if (root != null && group.kind === "response" && group.item.kind === "context_event"
      && group.item.position.context_anchor_ordinal === root + 1) {
      opening.push(<ContextNotice key={group.id} notices={group.item.notices} taskTrigger={conversation.taskTrigger} />);
    } else break;
    openingCount++;
  }
  return <ProgramActivityContext.Provider value={conversation.messageStream?.activities}>{opening}<ProcessActivity process={{ kind: conversation.turnId ? "turn" : "stream", id: conversation.turnId ?? conversation.conversationId }} settled={settled}
    activityItems={activityItems} terminalActivities={terminalActivities}
    itemRunning={conversation.messageStream?.connectionStatus === "connected"
      && conversation.messageStream.streamStatus === "open"
      && !conversation.messageStream.recovery}
    itemStatus={conversation.messageStream?.connectionStatus !== "connected" ? t("chat.activity.connectionUnconfirmed")
      : conversation.messageStream.streamStatus === "interrupting" ? t("chat.activity.stopping")
      : conversation.messageStream.recovery ? t("chat.activity.connectionUnconfirmed") : undefined}
    executionId={conversation.executionId ?? undefined} groups={openingCount ? groups.slice(openingCount) : groups} stats={conversation.activityStats} startedAt={conversation.turnStartedAt}
    sourceLabel={conversation.taskTrigger ? t(`chat.turn.source.${conversation.taskTrigger}`) : undefined}
    status={boundaryStatus ?? (systemNotice?.recovery
      ? { title: t("chat.status.turnFailed"), icon: "codicon-error", kind: "turn-failed" } : null)}
    systemNotice={systemNotice} usage={usage}
    outline={conversation.activityOutline} history={conversation.displayMode === "history"}
    truncated={conversation.historyTruncated}
    renderSupplemental={(input, parent) => <SupplementalUserMessage input={input} parent={parent}
      sessionId={conversation.sessionId} media={supplementalMedia}
      onForkItem={conversation.sourceViewId ? onForkItem : undefined} />}
    binding={conversation.sourceViewId && conversation.sourceViewRevision !== undefined ? { sourceViewId: conversation.sourceViewId, sourceViewRevision: conversation.sourceViewRevision } : undefined}
    loadDetails={onLoadTurnDetails} showRawDetails={showRawDetails} onForkItem={onForkItem} /></ProgramActivityContext.Provider>;
}
