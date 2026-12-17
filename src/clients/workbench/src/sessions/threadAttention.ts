import { gatewayWorkspaceKey, workspaceRequestKey } from '../../../web/src/api/workspaceIdentity.js';
import { observeThreadExecution } from '../../../web/src/api/jobs.js';
import { observeTranscript } from '../../../web/src/hooks/session/useSessionMessageStream.js';
import { readWorkspaceObservationState, subscribeWorkspaceObservation } from '../../../web/src/hooks/workspace/workspaceObservationLifecycle.js';
import { sessionScopeKey } from '../../../web/src/state/session/sessionScope.js';
import { errorMessage } from '../../../web/src/utils/errorMessage.js';
import { Emitter } from '../../upstream/src/vs/base/common/event.js';
import type { ThreadOwner } from '../workspace/agentApi.js';

// 未读是当前工作台中已打开的 Thread 的阅读态，不写会话、磁盘或后端。
const unread = new Map<string, string>();
const running = new Map<string, string>();
const pending = new Set<string>();
const changed = new Emitter<string>();
const activityChanged = new Emitter<void>();
let activity: { unread: ReadonlySet<string>; running: ReadonlySet<string> } = {
  unread: new Set(), running: new Set(),
};

function publish(key: string) {
  activity = { ...activity, unread: new Set(unread.values()) };
  changed.fire(key);
  activityChanged.fire();
}

function setRunning(key: string, sessionKey: string | null) {
  if (sessionKey === null) {
    if (!running.delete(key)) return;
  } else {
    if (running.get(key) === sessionKey) return;
    running.set(key, sessionKey);
  }
  activity = { ...activity, running: new Set(running.values()) };
  activityChanged.fire();
}

const tabKeyPrefix = 'boxteam-thread-key-';

export const threadAttention = {
  onDidChange: changed.event,
  subscribe(listener: () => void): () => void {
    const registration = activityChanged.event(listener);
    return () => registration.dispose();
  },
  activity: () => activity,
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
    const workspaceKey = gatewayWorkspaceKey(owner);
    const sessionKey = sessionScopeKey(workspaceKey, owner.sessionId);
    const requestKey = workspaceRequestKey(owner);
    let stop: (() => void) | undefined;
    const sync = () => {
      if (readWorkspaceObservationState(workspaceKey).paused) {
        stop?.(); stop = undefined;
        return;
      }
      if (stop) return;
      const stopTranscript = observeTranscript(0, {
        workspaceRequestKey: requestKey, sessionId: owner.sessionId, threadId: owner.threadId,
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
      const controller = new AbortController();
      stop = () => {
        stopTranscript();
        controller.abort();
        setRunning(key, null);
      };
      void observeThreadExecution(0, requestKey, owner.sessionId, owner.threadId, {
        control: snapshot => setRunning(key, snapshot.state === 'running' ? sessionKey : null),
        disconnected: () => setRunning(key, null),
      }, controller.signal).catch(error => {
        if (controller.signal.aborted) return;
        setRunning(key, null);
        onError(errorMessage(error));
      });
    };
    const unsubscribe = subscribeWorkspaceObservation(workspaceKey, sync);
    sync();
    return () => { unsubscribe(); stop?.(); };
  },
};
