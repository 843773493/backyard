import { useContext, useId, type ReactNode } from "react";
import { t } from "../../../../shared/core/i18n/index.js";
import type { nodeAttributes, TranscriptNodeKey } from "../../state/timeline/transcriptNodes";
import TooltipButton from "../overlays/TooltipButton";
import { ChatItemOwnerContext, OpenChatItemContentContext, useChatItemMenu, type ChatItemTarget } from "./itemContextMenu";
import { useDisclosureFocus, useTranscriptDisclosure } from "./TranscriptViewContext";

type SourceEntry = { id: string; label: string; detail?: string; target?: ChatItemTarget; contentName?: string };

/** 展开只显示来源元数据；选择条目才交给宿主打开冻结正文。 */
export default function TranscriptSourceDisclosure({
  node, label, tooltip = label, title, entries, className, markerClass, rule, markerAttributes, contextMarker, contextTarget, children,
}: {
  node: TranscriptNodeKey; label: string; tooltip?: string; title: string; entries: readonly SourceEntry[];
  className: string; markerClass: string; rule: ReactNode;
  markerAttributes?: ReturnType<typeof nodeAttributes>; contextMarker?: string;
  contextTarget?: ChatItemTarget; children?: ReactNode;
}) {
  const [expanded, setExpanded] = useTranscriptDisclosure(node);
  const focus = useDisclosureFocus(expanded);
  const detailsId = useId();
  const owner = useContext(ChatItemOwnerContext);
  const open = useContext(OpenChatItemContentContext);
  // 气泡内的 Skill 保留外层用户消息自己的右键菜单。
  const menu = useChatItemMenu(() => [
    { id: "toggleContext", label: t(expanded ? "chat.contextNotice.collapse" : "chat.contextNotice.expand"),
      tooltip: t(expanded ? "chat.contextNotice.collapseHint" : "chat.contextNotice.expandHint"), run: () => setExpanded(!expanded) },
  ], !!contextTarget, () => contextTarget);
  return <section ref={focus.root} className={`chat-source-disclosure ${className}`} data-context-marker={contextMarker} {...menu}>
    <TooltipButton ref={focus.header} type="button" className={markerClass} {...menu} {...markerAttributes}
      aria-label={label} tooltip={expanded ? undefined : tooltip} aria-expanded={expanded} aria-controls={expanded ? detailsId : undefined}
      onClick={() => setExpanded(!expanded)}>
      {rule}
    </TooltipButton>
    {expanded && <div className="chat-source-details" role="region" id={detailsId} aria-label={title}>
      {entries.map(({ id, label, detail, target, contentName }) => {
        const heading = <><span className="chat-source-name">{label}</span>
          {detail && <span className="chat-source-detail">{detail}</span>}</>;
        return <div className="chat-context-source" key={id}>
          {owner && open && target
            ? <button type="button" className="chat-context-heading" onClick={() => open({ ...target, ...owner }, contentName)}>{heading}</button>
            : <span className="chat-context-heading">{heading}</span>}
        </div>;
      })}
    </div>}
    {children}
  </section>;
}
