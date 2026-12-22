import { gatewayWorkspaceKey, workspaceRequestKey, workspaceRequestTargetFromKey } from '../../../web/src/api/workspaceIdentity.js';
import { observeThreadExecution } from '../../../web/src/api/jobs.js';
import { subscribeUserQuestionSummary } from '../../../web/src/api/userQuestions.js';
import { observeTranscript } from '../../../web/src/hooks/session/useSessionMessageStream.js';
import { readWorkspaceObservationState, subscribeWorkspaceObservation } from '../../../web/src/hooks/workspace/workspaceObservationLifecycle.js';
import { sessionScopeKey } from '../../../web/src/state/session/sessionScope.js';
import { errorMessage } from '../../../web/src/utils/errorMessage.js';
import { Emitter } from '../../upstream/src/vs/base/common/event.js';
import type { ThreadOwner } from '../workspace/agentApi.js';
import { ThreadCatalog } from './threadCatalog.js';

// 未读是当前工作台中已打开的 Thread 的阅读态，不写会话、磁盘或后端。
const unread = new Map<string, string>();
const questions = new Map<string, { sessionKey: string; count: number }>();
const running = new Map<string, string>();
const changed = new Emitter<void>();
const activityChanged = new Emitter<void>();
const sessionBecameUnread = new Emitter<string>();
const catalogs = new Map<string, ThreadCatalog>();
let activity: { unread: ReadonlySet<string>; attention: ReadonlySet<string>; running: ReadonlySet<string> } = {
  unread: new Set(), attention: new Set(), running: new Set(),
};

function publishUnread() {
  const unreadSessions = new Set(unread.values());
  const attention = new Set(unreadSessions);
  for (const { sessionKey } of questions.values()) attention.add(sessionKey);
  activity = { ...activity, unread: unreadSessions, attention };
  changed.fire();
  activityChanged.fire();
}

function setQuestions(key: string, sessionKey: string, count: number) {
  if (count === 0) {
    if (!questions.delete(key)) return;
  } else {
    if (questions.get(key)?.count === count) return;
    questions.set(key, { sessionKey, count });
  }
  publishUnread();
}

function setRunning(key: string, sessionKey: string | null) {
  if (sessionKey === null) {
    if (!running.delete(key)) return;
  } else {
    if (running.get(key) === sessionKey) return;
    running.set(key, sessionKey);
  }
  activity = { ...activity, running: new Set(running.values()) };
  changed.fire();
  activityChanged.fire();
}

const tabKeyPrefix = 'backyard-thread-key-';

export const threadAttention = {
  onDidChange: changed.event,
  onDidSessionBecomeUnread: sessionBecameUnread.event,
  subscribe(listener: () => void): () => void {
    const registration = activityChanged.event(listener);
    return () => registration.dispose();
  },
  activity: () => activity,
  setCatalogTargets(owners: readonly ThreadOwner[], onError: (route: string, error: unknown) => void): void {
    const targets = new Map<string, Set<string>>();
    for (const owner of owners) {
      const route = workspaceRequestKey(owner);
      const ids = targets.get(route) ?? new Set<string>();
      ids.add(owner.sessionId);
      targets.set(route, ids);
    }
    let removed = false;
    for (const [route, catalog] of catalogs) {
      if (targets.has(route)) continue;
      catalog.dispose();
      catalogs.delete(route);
      removed = true;
    }
    for (const [route, ids] of targets) {
      let catalog = catalogs.get(route);
      if (!catalog) {
        catalog = new ThreadCatalog(workspaceRequestTargetFromKey(route), () => changed.fire(), error => onError(route, error));
        catalogs.set(route, catalog);
      }
      catalog.setSessions(ids);
    }
    if (removed) changed.fire();
  },
  labelState(key: string, owner: ThreadOwner) {
    const workspace = gatewayWorkspaceKey(owner);
    const paths = catalogs.get(workspaceRequestKey(owner))?.paths;
    const hasChildren = paths?.get(owner.sessionId)?.at(-1)?.has_children ?? false;
    let descendantUnread = false;
    let descendantRunning = false;
    if (hasChildren && paths) {
      for (const [id, path] of paths) {
        if (id === owner.sessionId || !path?.some(node => node.node_id === owner.sessionId)) continue;
        const scope = sessionScopeKey(workspace, id);
        descendantUnread ||= activity.attention.has(scope);
        descendantRunning ||= activity.running.has(scope);
      }
    }
    return { hasChildren, unread: unread.has(key), questions: questions.get(key)?.count ?? 0,
      running: running.has(key), descendantUnread, descendantRunning };
  },
  acknowledge(key: string): void {
    if (unread.delete(key)) publishUnread();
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
  observe(key: string, owner: ThreadOwner, isFocused: () => boolean,
    onError: (message: string) => void, onQuestionError: (message: string) => void): () => void {
    const workspaceKey = gatewayWorkspaceKey(owner);
    const sessionKey = sessionScopeKey(workspaceKey, owner.sessionId);
    const requestKey = workspaceRequestKey(owner);
    let hasNewOutput = false;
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
          hasNewOutput = true;
        },
        settled: () => {
          const producedOutput = hasNewOutput;
          hasNewOutput = false;
          if (!producedOutput || isFocused() || unread.has(key)) return;
          const firstUnread = !activity.unread.has(sessionKey);
          unread.set(key, sessionKey);
          publishUnread();
          if (firstUnread) sessionBecameUnread.fire(key);
        },
        failure: onError,
      });
      const stopQuestions = subscribeUserQuestionSummary({
        port: 0, workspaceKey: requestKey, sessionId: owner.sessionId, threadId: owner.threadId,
      }, {
        summary: value => setQuestions(key, sessionKey, value.count),
        error: error => onQuestionError(errorMessage(error)),
      });
      const controller = new AbortController();
      stop = () => {
        stopTranscript();
        stopQuestions();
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
    return () => { unsubscribe(); stop?.(); setQuestions(key, sessionKey, 0); };
  },
};
