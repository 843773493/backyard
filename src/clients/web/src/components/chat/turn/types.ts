import type { AttachmentRef, MessageReplayRequest } from "../../../types/backend";
import type { QuickForkDestination } from "../../../types/frontend";

export interface ChatTurnHandlers {
  onForkConversation?: (point: {
    workspaceId: string; sessionId: string; threadId: string; sourceViewId: string; sourceViewRevision: number;
    turnId?: string; itemId?: string; upperBoundItemId?: string; groupItemIds?: readonly string[];
    quickDestination?: QuickForkDestination;
  }) => void;
  onReplayTurn?: (
    targetTurnId: string,
    action: MessageReplayRequest["action"],
    content?: string,
    attachments?: AttachmentRef[],
    skillRefs?: string[],
  ) => Promise<void>;
}
