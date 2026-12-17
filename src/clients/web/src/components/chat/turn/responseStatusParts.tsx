import PanelFeedback from '../../feedback/PanelFeedback.js';
import { ActionButton } from '../../feedback/ActionButton.js';
import { useTranscriptDisclosure, useDisclosureFocus } from "../TranscriptViewContext";
import { nodeAttributes, itemPresentationNode, responseNodeMembers, type TranscriptNodeKey } from "../../../state/timeline/transcriptNodes";
import { t } from "../../../../../shared/core/i18n/index.js";
import React from "react";
import type { MessageStreamActivity } from "../../../state/messageStream/index";
import type { TimelineItem } from "../../../state/timeline/timelineTypes";
import { activityRendererRegistry } from "./activityRenderers";
import MarkdownContent from "../MarkdownContent";
import { TranscriptMedia } from "../TranscriptMedia";
import ContextNotice from "../ContextNotice";
import { responseItemMenuActions, responseItemTarget, useChatHover, useChatItemMenu, type ForkItem } from "../itemContextMenu";
import { MessageSearchLocationContext } from "../messageSearchLocation";
import { errorMessage } from "../../../utils/errorMessage";
import { formatDateTime } from "../../../utils/format";
import { failureSummary } from "../../../../../shared/core/failurePresentation";

export function ActivityHistory({ activities }: { activities: readonly MessageStreamActivity[] }) {
  return <ul className="chat-activity-history" aria-label={t("chat.status.activity")}>
    {activities.map(activity => <li key={activity.activity_id} data-activity-id={activity.activity_id}
      className={`chat-activity-result is-${activity.status}`}>
      <span className={`codicon codicon-${activity.status === "completed" ? "check" : activity.status === "failed" ? "error" : "warning"}`} aria-hidden="true" />
      {activityRendererRegistry.render(activity)}
    </li>)}
  </ul>;
}

export function ResponsePart({
  item,
  onForkItem, parentNode, load,
}: {
  parentNode?: TranscriptNodeKey;
  item: TimelineItem;
  load?: (item: Extract<TimelineItem, {kind: "aggregated_text" | "aggregated_tool"}>) => Promise<void>;
  onForkItem?: ForkItem;
}): React.ReactNode {
  const menu = useChatItemMenu(() => responseItemMenuActions(item, onForkItem), true, () => responseItemTarget(item));
  const lastPart = item.responseSources?.at(-1);
  const replyAt = item.kind === "aggregated_text" && item.partKind === "markdown" && !item.active
    && (lastPart?.final || lastPart?.kind === "final_text") ? lastPart.source.created_at : undefined;
  const timing = replyAt ? { label: t("chat.turn.replyRecordedAt"), value: formatDateTime(replyAt) } : undefined;
  const timingHover = useChatHover(timing ? [timing] : []);
  if (item.kind === "context_event") return <ContextNotice notices={item.notices} parentNode={parentNode} />;
  if (item.kind === "aggregated_text" && item.partKind === "content") {
    return <OutputContentPart item={item} parentNode={parentNode} menu={menu} load={load} />;
  }
  if (item.kind === "aggregated_text" && item.partKind === "markdown") {
    return (
      <div className="chat-response-text" {...nodeAttributes(itemPresentationNode(item), parentNode)}><MarkdownContent
        value={item.text}
        className="chat-response-bubble"
        streaming={item.active}
        preview="tail"
        responseSources={item.responseSources ? JSON.stringify(item.responseSources) : undefined}
        contextMenu={{ ...menu, "aria-label": t("chat.itemMenu.response") }}
        rootRef={timing ? timingHover : undefined}
        description={timing ? `${timing.label}: ${timing.value}` : undefined}
      /></div>
    );
  }
  if (item.kind === "aggregated_text" && item.partKind === "compaction") {
    return <CompactionPart item={item} parentNode={parentNode} menu={menu} load={load} />;
  }
  return null;
}

type PresentableText = Extract<TimelineItem, {kind: "aggregated_text"}>;
type ReadResponseBody = (item: PresentableText) => Promise<void>;

/** 占位不是正文。仅打开折叠或导航确实需要当前正文时，沿该 Item 的原 reader 水合。 */
function useResponseBody(item: PresentableText, disclosureOpen: boolean | undefined, load?: ReadResponseBody) {
  const [loading, setLoading] = React.useState(false);
  const [error, setError] = React.useState<string | null>(null);
  const { watchDetailFailure } = React.useContext(MessageSearchLocationContext);
  const key = itemPresentationNode(item);
  const pending = item.responseSources?.some(source => source.projection === "summary") === true;
  const report = pending ? watchDetailFailure?.([key]) : undefined;
  const read = async () => {
    if (!load || loading) return;
    setLoading(true); setError(null);
    try { await load(item); }
    catch (cause) { setError(errorMessage(cause)); report?.(cause); }
    finally { setLoading(false); }
  };
  const shouldRead = pending && (disclosureOpen ?? Boolean(report));
  React.useEffect(() => { if (shouldRead) void read(); }, [shouldRead, load]);
  return {key, pending, loading, error, read};
}

function OutputContentPart({item, parentNode, menu, load}: {
  item: PresentableText; parentNode?: TranscriptNodeKey;
  menu: ReturnType<typeof useChatItemMenu>; load?: ReadResponseBody;
}) {
  const [mediaError, setMediaError] = React.useState(false);
  React.useEffect(() => setMediaError(false), [item.media?.source]);
  const {key, pending, loading, error, read} = useResponseBody(item, undefined, load);
  return <section className="chat-response-bubble chat-output-content" {...nodeAttributes(key, parentNode)} {...menu} aria-busy={loading}
    data-transcript-pending={pending ? loading ? "loading" : "true" : undefined}>
    {pending ? <ActionButton disabled={!load} busy={loading} onClick={() => void read()} label={t("chat.output.load")} progress={t("chat.activity.loading")} />
      : item.truncated ? <p role="status">{t("chat.output.tooLarge")}</p>
        : item.media ? <TranscriptMedia kind={item.media.kind} source={item.media.source}
          name={t(item.media.kind === "image" ? "chat.output.image" : item.media.kind === "audio" ? "chat.output.audio" : "chat.output.video")}
          onError={() => setMediaError(true)} />
          : item.content ? <details><summary>{t("chat.output.structured")}</summary><pre>{JSON.stringify(item.content, null, 2)}</pre></details>
            : <p role="status">{t("chat.output.pending")}</p>}
    {error && <PanelFeedback message={error} summary={failureSummary(error)} retry={read} />}
    {!error && mediaError && <span className="feedback-corner"><PanelFeedback message={t("chat.output.loadFailed")} /></span>}
  </section>;
}

function CompactionPart({item, parentNode, menu, load}: {
  item: PresentableText; parentNode?: TranscriptNodeKey;
  menu: ReturnType<typeof useChatItemMenu>; load?: ReadResponseBody;
}) {
  const key = itemPresentationNode(item, "header");
  const [open, setOpen] = useTranscriptDisclosure(key);
  const {key: bodyKey, pending, loading, error, read} = useResponseBody(item, open, load);
  const focus = useDisclosureFocus(open);
  const location = React.useContext(MessageSearchLocationContext);
  const navigationTarget = location.item ?? location.tool ?? location.message;
  const target = location.item?.item_id ?? location.tool?.item_id ?? location.message?.reference?.item_id;
  const containsTarget = Boolean(target && item.responseSources?.some(part => part.source.item_id === target));
  React.useEffect(() => { if (containsTarget) setOpen(true); }, [navigationTarget, containsTarget, setOpen]);
  return <section ref={focus.root} className="chat-compaction-summary" {...menu}>
    <button ref={focus.header} type="button" {...nodeAttributes(key, parentNode)} data-transcript-members={JSON.stringify(item.responseSources?.flatMap(responseNodeMembers) ?? [key])}
      aria-expanded={open} aria-busy={loading} onClick={() => { if (open && containsTarget) location.close(); setOpen(!open); }}>{t("chat.status.compactionSummary")}</button>
    {open ? <div {...nodeAttributes(bodyKey, key)} data-transcript-pending={pending ? loading ? "loading" : "true" : undefined}>
      {pending ? <ActionButton disabled={!load} busy={loading} onClick={() => void read()} label={t("chat.output.load")} progress={t("chat.activity.loading")} />
        : <MarkdownContent value={item.text} renderMode="plain" />}
      {error && <PanelFeedback message={error} summary={failureSummary(error)} retry={read} />}
    </div> : null}
  </section>;
}
