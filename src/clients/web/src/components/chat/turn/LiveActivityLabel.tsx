import React from "react";
import { actionLabel } from "../../../state/display/toolActivity";
import { ProgramActivityContext, liveProgramRows } from "../ProgramCalls";
import { t } from "../../../../../shared/core/i18n/index.js";
import type { LiveActivityItem } from "../../../state/timeline/liveActivitySummary";
import { TranscriptVisibilityContext } from "../TranscriptViewContext";
import { useChatHover } from "../itemContextMenu";

export function formatItemDuration(elapsed: number): string {
  const seconds = Math.floor(elapsed / 1000);
  const hours = Math.floor(seconds / 3600);
  const minutes = Math.floor(seconds / 60) % 60;
  const rest = seconds % 60;
  const pad = (value: number) => String(value).padStart(2, "0");
  return (hours ? t("chat.activity.itemHours", hours) : "")
    + (hours || minutes ? t("chat.activity.itemMinutes", hours ? pad(minutes) : minutes) : "")
    + t("chat.activity.itemSeconds", hours || minutes ? pad(rest) : rest);
}

export type ItemElapsedBaseline = {id: string; elapsed: number; at: number};

export const RunningToolsContext = React.createContext<ReadonlyMap<string, LiveActivityItem> | undefined>(undefined);

// 展开的工具行与过程标题共用页面时钟，最后一个可见读者退出即释放。
const ticks = new Set<() => void>();
let timer: ReturnType<typeof setInterval> | undefined;
function tick() { for (const update of ticks) update(); }
function visibilityChanged() {
  if (timer !== undefined) clearInterval(timer);
  timer = undefined;
  if (document.visibilityState !== "hidden") { tick(); timer = setInterval(tick, 1000); }
}

/** 折叠切换可沿用过程内的临时基线。 */
function useItemElapsed(item: LiveActivityItem | undefined, running: boolean,
  sharedBaseline?: React.MutableRefObject<ItemElapsedBaseline | undefined>): number | undefined {
  const [clock, setClock] = React.useState<{id: string; elapsed: number}>();
  const localBaseline = React.useRef<ItemElapsedBaseline>();
  const baseline = sharedBaseline ?? localBaseline;
  React.useEffect(() => {
    if (!running || !item) { baseline.current = undefined; setClock(undefined); return; }
    if (baseline.current?.id !== item.id) { baseline.current = undefined; setClock(undefined); }
    if (item.sampleCurrent && item.elapsed && item.receivedAt !== undefined) {
      baseline.current = {id: item.id, elapsed: item.elapsed.elapsed_ms, at: item.receivedAt};
    }
    if (!baseline.current) return;
    const update = () => {
      const current = baseline.current;
      if (current) setClock({id: current.id, elapsed: current.elapsed + performance.now() - current.at});
    };
    ticks.add(update);
    if (ticks.size === 1) {
      document.addEventListener("visibilitychange", visibilityChanged);
      visibilityChanged();
    } else if (timer !== undefined) update();
    return () => {
      ticks.delete(update);
      if (ticks.size) return;
      if (timer !== undefined) clearInterval(timer);
      timer = undefined;
      document.removeEventListener("visibilitychange", visibilityChanged);
    };
  }, [baseline, item?.id, item?.elapsed, item?.receivedAt, item?.sampleCurrent, running]);
  return running && clock?.id === item?.id ? clock?.elapsed : undefined;
}

export function ToolDuration({ attempt }: { attempt: string }) {
  const item = React.useContext(RunningToolsContext)?.get(attempt);
  const visible = React.useContext(TranscriptVisibilityContext);
  const elapsed = useItemElapsed(item, visible && !!item);
  return elapsed === undefined ? null : <span className="chat-live-activity-duration">{formatItemDuration(elapsed)}</span>;
}

/** 秒级更新仅发生在标题的这个小区域，不重渲染详情或时间线。 */
export default function LiveActivityLabel({item, running, status, baseline}: {
  item?: LiveActivityItem; running: boolean; status?: string;
  baseline?: React.MutableRefObject<ItemElapsedBaseline | undefined>;
}): React.ReactNode {
  const visible = React.useContext(TranscriptVisibilityContext);
  const itemStatus = item?.status === "waiting" ? t("chat.activity.waiting")
    : item?.status === "stopping" ? t("chat.activity.stopping")
      : ["paused", "unknown"].includes(item?.status ?? "") ? t("chat.activity.connectionUnconfirmed") : undefined;
  const elapsed = useItemElapsed(item, running && visible && !itemStatus, baseline);
  const activities = React.useContext(ProgramActivityContext);
  const children = item?.ui?.activity?.category === "program"
    ? liveProgramRows(activities, item.id).filter(row => row.status === "running") : [];
  const description = !item ? undefined : status || itemStatus ? status ?? itemStatus : item.kind === "thinking"
    ? t("chat.process.thinkingRunning")
    : children.length ? t("chat.action.program") + " · " + (children.length === 1
      ? actionLabel(children[0].ui, children[0].tool_name, true) : t("chat.action.concurrent", children.length))
      : actionLabel(item.ui, item.toolName, true);
  const duration = children.length || elapsed === undefined ? undefined : formatItemDuration(elapsed);
  const hover = useChatHover([
    ...(description ? [{label:t("chat.process.activity"),value:description}] : []),
    ...(item?.toolName ? [{label:t("chat.activity.tool"),value:item.toolName}] : []),
    ...(duration ? [{label:t("chat.activity.itemDuration"),value:duration}] : []),
  ]);
  return <span className="chat-live-activity" ref={hover}>
    {description ? <span className="chat-live-activity-description">{description}</span> : null}
    {duration ? <span className="chat-live-activity-duration">{duration}</span> : null}
  </span>;
}
