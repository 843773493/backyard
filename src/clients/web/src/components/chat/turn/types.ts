import type { ProcessDetailSelection } from "../../../api/session/sessionTurnHistory";
import type { AttachmentRef, MessageReplayRequest } from "../../../types/backend";
import type { QuickForkDestination } from "../../../types/frontend";
import type { TurnHistoryInclude } from "../../../api/session/sessionTurnHistory";

export type LoadTurnDetails = (
  turnIds: string[],
  requestIdentity?: string | null,
  refreshAfterInFlight?: boolean,
  include?: TurnHistoryInclude[],
  toolCallIds?: string[],
    selection?: ProcessDetailSelection,
) => Promise<void>;


export interface ChatTurnHandlers {
  onForkConversation?: (point: {
    workspaceId: string; sessionId: string; threadId: string; sourceViewId: string; sourceViewRevision: number;
    turnId?: string; itemId?: string; quickDestination?: QuickForkDestination;
  }) => void;
  onReplayTurn?: (
    targetMessageId: string,
    action: MessageReplayRequest["action"],
    displayContent: string,
    content?: string,
    attachments?: AttachmentRef[],
    skillRefs?: string[],
  ) => Promise<void>;
}
