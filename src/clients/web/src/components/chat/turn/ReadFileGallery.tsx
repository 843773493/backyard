import { Component, useContext, useState, type ContextType, type ReactNode, type RefObject } from "react";
import { failureSummary } from "../../../../../shared/core/failurePresentation";
import { formatNumber, t } from "../../../../../shared/core/i18n/index.js";
import { useReadFileImage } from "../../../hooks/media/useReadFileImage";
import type { RenderGroup } from "../../../state/timeline/chatResponseGroups";
import { modelToolAssociationKey } from "../../../state/timeline/responseItems";
import { activityGroupNode, nodeKey } from "../../../state/timeline/transcriptNodes";
import { useWorkspaceFileReferenceContext } from "../../workspace/WorkspaceFileReferenceContext";
import { ChatItemOwnerContext } from "../itemContextMenu";
import { useVisibleHistoryRead } from "../transcriptHistoryReading";
import { TranscriptMedia } from "../TranscriptMedia";
import { TranscriptLayoutContext, useDisclosureFocus, useTranscriptDisclosure } from "../TranscriptViewContext";

type ImageOwner = Omit<Parameters<typeof useReadFileImage>[0], "itemId" | "enabled">;

type GalleryLayoutProps = { root: RefObject<HTMLElement>; open: boolean; children: ReactNode };

class ReadFileGalleryLayout extends Component<GalleryLayoutProps, Record<string, never>, (() => void) | null> {
  static contextType = TranscriptLayoutContext;
  declare context: ContextType<typeof TranscriptLayoutContext>;

  getSnapshotBeforeUpdate(previous: GalleryLayoutProps) {
    const { root, open } = this.props;
    return previous.open && !open && root.current ? this.context?.(root.current, "content-resize") ?? null : null;
  }

  componentDidUpdate(_previous: GalleryLayoutProps, _state: unknown, restore: (() => void) | null) {
    restore?.();
  }

  render() {
    return <section className="chat-read-images" ref={this.props.root}>{this.props.children}</section>;
  }
}

function ReadImageThumbnail({ owner, itemId, index }: {
  owner: ImageOwner; itemId: string; index: number;
}) {
  const [requested, setRequested] = useState(false);
  const [decodeFailed, setDecodeFailed] = useState(false);
  const { source, error, unavailable } = useReadFileImage({ ...owner, itemId, enabled: requested });
  const ref = useVisibleHistoryRead<HTMLDivElement>(itemId, !requested && !source, () => setRequested(true));
  const label = t("chat.readImages.preview", formatNumber(index + 1));
  return <div className="chat-read-image" ref={ref}>
    {error || unavailable || decodeFailed ? <span role="alert" className="bkyd-error-notice">
      {error ? failureSummary(error) : t("chat.output.loadFailed")}
    </span> : source ? <TranscriptMedia source={source} name={label} onError={() => setDecodeFailed(true)} />
      : <span className="codicon codicon-file-media" role="img" aria-label={label} />}
  </div>;
}

export function ReadFileGallery({ group, ids, defaultOpen }: {
  group: Extract<RenderGroup, {kind: "work"}>; ids: readonly string[]; defaultOpen: boolean;
}) {
  // 以已经声明的首个读取调用定位，后续并发图片完成与实时结果转为历史 Item 时不重置开合。
  const firstRead = group.items.find(item => item.kind === "aggregated_tool" && item.toolName === "read_file")?.responseSources?.[0];
  const call = firstRead && modelToolAssociationKey(firstRead);
  const key = nodeKey(call ? { kind: "stream", id: call } : activityGroupNode(group).source_ref, "read_images");
  const [open, setOpen] = useTranscriptDisclosure(key, defaultOpen, undefined, true);
  const focus = useDisclosureFocus(open);
  const { sessionId, threadId } = useContext(ChatItemOwnerContext) ?? {};
  const { apiPort, workspaceId } = useWorkspaceFileReferenceContext() ?? {};
  if (apiPort === undefined || !workspaceId || !sessionId || !threadId) return null;
  const owner = { apiPort, workspaceId, sessionId, threadId };
  return <ReadFileGalleryLayout root={focus.root} open={open}>
    <button className="chat-thinking-toggle chat-read-images-toggle" type="button" ref={focus.header}
      aria-expanded={open} onClick={() => setOpen(!open)}>
      <span className="codicon codicon-file-media" aria-hidden="true" />
      <span>{t("chat.readImages.count", formatNumber(ids.length))}</span>
      <span className={`codicon codicon-chevron-${open ? "down" : "right"}`} aria-hidden="true" />
    </button>
    {open && <div className="chat-read-images-strip">
      {ids.map((id, index) => <ReadImageThumbnail
        key={JSON.stringify([apiPort, workspaceId, sessionId, threadId, id])}
        owner={owner} itemId={id} index={index} />)}
    </div>}
  </ReadFileGalleryLayout>;
}
