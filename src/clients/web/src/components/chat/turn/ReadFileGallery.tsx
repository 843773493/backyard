import { useContext, useState } from "react";
import { failureSummary } from "../../../../../shared/core/failurePresentation";
import { formatNumber, t } from "../../../../../shared/core/i18n/index.js";
import { useReadFileImage } from "../../../hooks/media/useReadFileImage";
import { readImageItemIds, type WorkItem } from "../../../state/timeline/chatResponseGroups";
import { useWorkspaceFileReferenceContext } from "../../workspace/WorkspaceFileReferenceContext";
import { ChatItemOwnerContext } from "../itemContextMenu";
import { useVisibleHistoryRead } from "../transcriptHistoryReading";
import { TranscriptMedia } from "../TranscriptMedia";

type ImageOwner = Omit<Parameters<typeof useReadFileImage>[0], "itemId" | "enabled">;

function ReadImageThumbnail({ owner, itemId, open, index }: {
  owner: ImageOwner; itemId: string; open: boolean; index: number;
}) {
  const [requested, setRequested] = useState(false);
  const [decodeFailed, setDecodeFailed] = useState(false);
  const ref = useVisibleHistoryRead<HTMLDivElement>(itemId, open && !requested, () => setRequested(true));
  const { source, error, unavailable } = useReadFileImage({ ...owner, itemId, enabled: requested });
  const label = t("chat.readImages.preview", formatNumber(index + 1));
  return <div className="chat-read-image" ref={ref}>
    {error || unavailable || decodeFailed ? <span role="alert" className="bkyd-error-notice">
      {error ? failureSummary(error) : t("chat.output.loadFailed")}
    </span> : source ? <TranscriptMedia source={source} name={label} onError={() => setDecodeFailed(true)} />
      : <span className="codicon codicon-file-media" role="img" aria-label={label} />}
  </div>;
}

export function ReadFileGallery({ items }: { items: readonly WorkItem[] }) {
  const [open, setOpen] = useState(true);
  const { sessionId, threadId } = useContext(ChatItemOwnerContext) ?? {};
  const { apiPort, workspaceId } = useWorkspaceFileReferenceContext() ?? {};
  const ids = readImageItemIds(items);
  if (!ids.length || apiPort === undefined || !workspaceId || !sessionId || !threadId) return null;
  const owner = { apiPort, workspaceId, sessionId, threadId };
  return <section className="chat-read-images">
    <button className="chat-thinking-toggle chat-read-images-toggle" type="button"
      aria-expanded={open} onClick={() => setOpen(!open)}>
      <span className="codicon codicon-file-media" aria-hidden="true" />
      <span>{t("chat.readImages.count", formatNumber(ids.length))}</span>
      <span className={`codicon codicon-chevron-${open ? "down" : "right"}`} aria-hidden="true" />
    </button>
    <div className="chat-read-images-strip" hidden={!open}>
      {ids.map((id, index) => <ReadImageThumbnail
        key={JSON.stringify([apiPort, workspaceId, sessionId, threadId, id])}
        owner={owner} itemId={id} open={open} index={index} />)}
    </div>
  </section>;
}
