import { gatewayWorkspaceKey } from '../../../web/src/api/workspaceIdentity.js';
import { observeTranscript } from '../../../web/src/hooks/session/useSessionMessageStream.js';
import { readWorkspaceObservationState, subscribeWorkspaceObservation } from '../../../web/src/hooks/workspace/workspaceObservationLifecycle.js';
import { sessionScopeKey } from '../../../web/src/state/session/sessionScope.js';
import { Emitter } from '../../upstream/src/vs/base/common/event.js';
import type { ThreadOwner } from '../workspace/agentApi.js';

// 未读是当前工作台中已打开的 Thread 的阅读态，不写会话、磁盘或后端。
const unread = new Map<string, string>();
const pending = new Set<string>();
const changed = new Emitter<string>();
let sessions: ReadonlySet<string> = new Set();

function publish(key: string) {
  sessions = new Set(unread.values());
  changed.fire(key);
}

const tabKeyPrefix = 'boxteam-thread-key-';

export const threadAttention = {
  onDidChange: changed.event,
  subscribe(listener: () => void): () => void {
    const registration = changed.event(listener);
    return () => registration.dispose();
  },
  unreadSessions: () => sessions,
  has: (key: string) => unread.has(key),
  acknowledge(key: string): void {
    pending.delete(key);
    if (unread.delete(key)) publish(key);
  },
  tabKeyClass: (key: string) => tabKeyPrefix + encodeURIComponent(key),
  acknowledgeTab(event: MouseEvent | KeyboardEvent): void {
    if (!event.isTrusted || event.altKey || event.ctrlKey || event.metaKey || event.shiftKey) return;
    if ('key' in event ? event.key !== 'Enter' && event.key !== ' ' : event.button !== 0) return;
    const target = event.target as Element | null;
    if (!target?.closest || target.closest('.tab-actions')) return;
    const label = target.closest('.tab')?.querySelector('.monaco-icon-label')
      ?? target.closest('.title-label');
    const token = label && Array.from(label.classList).find(name => name.startsWith(tabKeyPrefix));
    if (token) this.acknowledge(decodeURIComponent(token.slice(tabKeyPrefix.length)));
  },
  observe(key: string, owner: ThreadOwner, isFocused: () => boolean, onError: (message: string) => void): () => void {
    const workspaceId = gatewayWorkspaceKey(owner);
    const sessionKey = sessionScopeKey(workspaceId, owner.sessionId);
    let stop: (() => void) | undefined;
    const sync = () => {
      if (readWorkspaceObservationState(workspaceId).paused) {
        stop?.(); stop = undefined;
      } else {
        stop ??= observeTranscript(0, {
          workspaceId, sessionId: owner.sessionId, threadId: owner.threadId, sessionCacheKey: sessionKey,
        }, {
          newOutput: () => {
            if (!isFocused() && !unread.has(key)) pending.add(key);
          },
          settled: () => {
            if (!pending.delete(key)) return;
            unread.set(key, sessionKey);
            publish(key);
          },
          failure: onError,
        });
      }
    };
    const unsubscribe = subscribeWorkspaceObservation(workspaceId, sync);
    sync();
    return () => { unsubscribe(); stop?.(); this.acknowledge(key); };
  },
};
