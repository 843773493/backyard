import type { ReactNode } from "react";
import type { AttachmentRef } from "../../../types/backend";
import MessageAttachments from "./MessageAttachments";
import ProgressiveUserMessage from "./ProgressiveUserMessage";

interface UserMessageContentProps {
  content: string;
  internalLabel?: string | null;
  attachments?: AttachmentRef[];
  apiPort: number;
  workspaceId?: string | null;
  sessionId: string;
  onOpenAttachment?: (attachment: AttachmentRef) => void;
  skills?: ReactNode;
}

export default function UserMessageContent({
  content, internalLabel = null, attachments, apiPort, workspaceId, sessionId, onOpenAttachment, skills,
}: UserMessageContentProps) {
  return <>
    {content && <ProgressiveUserMessage content={content} internalLabel={internalLabel} />}
    {attachments?.length ? <MessageAttachments attachments={attachments} apiPort={apiPort}
      workspaceId={workspaceId} sessionId={sessionId} onOpenAttachment={onOpenAttachment} /> : null}
    {skills}
  </>;
}
