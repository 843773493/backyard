import { useMemo } from 'react';
import { workspaceRequestKey } from '../../../web/src/api/workspaceIdentity.js';
import ChatPanel from '../../../web/src/components/panels/ChatPanel.js';
import { ContextNoticeContinuationContext, OpenChatItemContentContext, OpenModelRequestContext, TranscriptEditorContext } from '../../../web/src/components/chat/itemContextMenu.js';
import { conversationFromTurn } from '../../../web/src/state/conversations/turnProjection.js';
import type { SessionTurnTimeline } from '../../../web/src/state/session/turnTimeline.js';
import type { ThreadOwner } from '../workspace/agentApi.js';

const cachedOnly = async () => {};

/** 使用原聊天组件显示历史镜像；校准前禁用会改变会话的操作。 */
export function CachedThreadHistory({ owner, timeline }: {
  owner: ThreadOwner; timeline: SessionTurnTimeline;
}) {
  const conversations = useMemo(() => timeline.orderedTurnIds.map(id =>
    conversationFromTurn(timeline.turnsById[id], owner.threadId)), [timeline, owner.threadId]);
  return <div className="native-thread-cached-history">
    <OpenChatItemContentContext.Provider value={null}><OpenModelRequestContext.Provider value={null}>
    <TranscriptEditorContext.Provider value={null}><ContextNoticeContinuationContext.Provider value={null}>
      <ChatPanel apiPort={0} workspaceId={workspaceRequestKey(owner)} sessionId={owner.sessionId} threadId={owner.threadId}
        conversations={conversations} internalExecutions={timeline.internalExecutions} expandDetails={false}
        hasActiveSession={false} hasNewerMessages={false} hasOlderMessages={false} loadingNewerMessages={false}
        loadingOlderMessages={false} historyLoading projectionState="ready" historyError={null}
        onLoadAroundTurn={cachedOnly} onLoadNewerMessages={cachedOnly} onLoadLatestMessages={cachedOnly} onLoadOlderMessages={cachedOnly} />
    </ContextNoticeContinuationContext.Provider></TranscriptEditorContext.Provider>
    </OpenModelRequestContext.Provider></OpenChatItemContentContext.Provider>
  </div>;
}
