import { useMemo } from 'react';
import { t } from '../../../shared/core/i18n/index.js';
import ChatPanel from '../../../web/src/components/panels/ChatPanel.js';
import { ThreadSystemNoticeContext } from '../../../web/src/components/composer/ThreadSystemNotices.js';
import { conversationFromTurn } from '../../../web/src/state/conversations/turnProjection.js';
import type { SessionTurnTimeline } from '../../../web/src/state/session/turnTimeline.js';
import type { ThreadOwner } from '../workspace/agentApi.js';

const cachedOnly = async () => {};
const unavailable = async (): Promise<never> => { throw new Error(t('thread.cache.actionUnavailable')); };

/** 使用原聊天组件显示历史镜像；校准前禁用会改变会话的操作。 */
export function CachedThreadHistory({ owner, timeline }: {
  owner: ThreadOwner; timeline: SessionTurnTimeline;
}) {
  const conversations = useMemo(() => timeline.orderedTurnIds.map(id =>
    conversationFromTurn(timeline.turnsById[id], owner.threadId)), [timeline, owner.threadId]);
  return <div className="native-thread-cached-history">
    <ThreadSystemNoticeContext.Provider value={null}><fieldset disabled className="native-thread-cached-content">
      <ChatPanel apiPort={0} workspaceId={owner.workspaceKey} sessionId={owner.sessionId} threadId={owner.threadId}
        conversations={conversations} internalExecutions={timeline.internalExecutions} expandDetails={false}
        hasActiveSession={false} hasNewerMessages={false} hasOlderMessages={timeline.hasBefore} loadingNewerMessages={false}
        loadingOlderMessages={false} historyLoading projectionState="ready" historyError={null}
        onLoadAroundTurn={cachedOnly} onLoadNewerMessages={cachedOnly} onLoadLatestMessages={cachedOnly} onLoadOlderMessages={cachedOnly}
        onLoadTurnDetails={cachedOnly} onLoadAgentStateMessageRawContent={unavailable} />
    </fieldset></ThreadSystemNoticeContext.Provider>
  </div>;
}
