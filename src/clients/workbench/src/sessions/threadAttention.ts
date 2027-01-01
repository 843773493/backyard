import { gatewayWorkspaceKey, workspaceRequestKey, workspaceRequestTargetFromKey } from '../../../web/src/api/workspaceIdentity.js';
import { observeThreadExecution } from '../../../web/src/api/jobs.js';
import { subscribeUserQuestionSummary } from '../../../web/src/api/userQuestions.js';
import type { SessionActivity } from '../../../web/src/types/backend.js';
import { readWorkspaceObservationState, subscribeWorkspaceObservation } from '../../../web/src/hooks/workspace/workspaceObservationLifecycle.js';
import { sessionScopeKey, sessionScopeKeyPrefix } from '../../../web/src/state/session/sessionScope.js';
import { errorMessage } from '../../../web/src/utils/errorMessage.js';
import { LRUCache } from '../../upstream/src/vs/base/common/map.js';
import { Emitter } from '../../upstream/src/vs/base/common/event.js';
import type { ThreadOwner } from '../workspace/agentApi.js';
import { ThreadCatalog } from './threadCatalog.js';

// 未读保留为本工作台的阅读态；新回复事实来自工作区活动游标。
const unreadThreads = new Map<string, ReadonlySet<string>>();
export type ThreadNotification = {
  key: string;
  route: string;
  title?: string;
} & ({ kind: 'reply' } | { kind: 'question'; eventId: string });
// 同一事件可以经不同连接送达，已读后迟到的副本也不能再点亮。
const replies = new LRUCache<string, boolean>(256);
const sessionReplies = new Map<string, ThreadNotification>();
const questions = new Map<string, { sessionKey: string; count: number }>();
const running = new Map<string, string>();
const background = new Map<string, { route: string; sessionKey: string; jobId: string }>();
const changed = new Emitter<void>();
const activityChanged = new Emitter<void>();
const notification = new Emitter<ThreadNotification>();
const catalogs = new Map<string, ThreadCatalog>();
let activity: { unread: ReadonlySet<string>; attention: ReadonlySet<string>; running: ReadonlySet<string> } = {
  unread: new Set(), attention: new Set(), running: new Set(),
};

function publishActivity() {
  const runningSessions = new Set([...running.values(), ...Array.from(background.values(), value => value.sessionKey)]);
  const unreadSessions = new Set<string>();
  const notifications = [];
  for (const [scope, reply] of sessionReplies) {
    // 打开的标签可能比工作区活动游标更晚收到停止快照。
    if (runningSessions.has(scope)) continue;
    unreadSessions.add(scope);
    if (!activity.unread.has(scope)) notifications.push(reply);
  }
  const attention = new Set(unreadSessions);
  for (const { sessionKey } of questions.values()) attention.add(sessionKey);
  activity = { running: runningSessions, unread: unreadSessions, attention };
  changed.fire();
  activityChanged.fire();
  for (const reply of notifications) notification.fire(reply);
}

function setQuestions(key: string, sessionKey: string, count: number) {
  if (count === 0) {
    if (!questions.delete(key)) return;
  } else {
    if (questions.get(key)?.count === count) return;
    questions.set(key, { sessionKey, count });
  }
  publishActivity();
}

function setRunning(key: string, sessionKey: string | null) {
  if (sessionKey === null) {
    if (!running.delete(key)) return;
  } else {
    if (running.get(key) === sessionKey) return;
    running.set(key, sessionKey);
    sessionReplies.delete(sessionKey);
  }
  publishActivity();
}

const tabKeyPrefix = 'backyard-thread-key-';

function scopeFor(owner: ThreadOwner) {
  return sessionScopeKey(gatewayWorkspaceKey(owner), owner.sessionId);
}

export const threadAttention = {
  onDidChange: changed.event,
  onDidNotify: notification.event,
  subscribe(listener: () => void): () => void {
    const registration = activityChanged.event(listener);
    return () => registration.dispose();
  },
  activity: () => activity,
  unreadThreads: (owner: ThreadOwner) => unreadThreads.get(scopeFor(owner)),
  acceptActivity(route: string, workspace: string, key: string, event: Pick<SessionActivity, 'session_id' | 'status' | 'job_id'> & { thread_id: string; event_id?: string }, watching?: ThreadOwner, title?: string): void {
    // 留言独立于执行生命周期。数量和蓝点仍由 Thread 留言摘要维护。
    if (event.status === 'question_created') {
      if (!event.event_id) throw new Error('工作区留言活动缺少事件身份');
      notification.fire({ kind: 'question', key, route, title, eventId: event.event_id });
      return;
    }
    const sessionKey = sessionScopeKey(workspace, event.session_id);
    const current = background.get(key);
    if (event.status === 'running' && event.job_id) {
      if (current?.jobId === event.job_id) return;
      background.set(key, { route, sessionKey, jobId: event.job_id });
      sessionReplies.delete(sessionKey);
      publishActivity();
      return;
    }
    if (current && event.job_id !== current.jobId) return;
    if (event.status === 'reply_ready' && event.event_id) {
      const identity = JSON.stringify([key, event.event_id]);
      if (replies.has(identity)) return;
      replies.set(identity, true);
    }
    if (current) background.delete(key);
    if (event.status === 'reply_ready') {
      const watchingSession = watching && scopeFor(watching) === sessionKey;
      if (!watchingSession || watching.threadId !== event.thread_id) {
        unreadThreads.set(sessionKey, new Set(unreadThreads.get(sessionKey)).add(event.thread_id));
      }
      // 团队中间回复只标记对应 Thread，最后收尾的回复才负责会话提醒。
      if (watchingSession) sessionReplies.delete(sessionKey);
      else if (!Array.from(background.values()).some(job => job.sessionKey === sessionKey)) {
        sessionReplies.set(sessionKey, { kind: 'reply', key, route, title });
      }
    } else if (!current) {
      return;
    }
    publishActivity();
  },
  removeUnread(workspace?: string, sessionId?: string | readonly string[]): void {
    const prefix = workspace && sessionScopeKeyPrefix(workspace);
    const exact = sessionId && new Set((typeof sessionId === "string" ? [sessionId] : sessionId).map(id => sessionScopeKey(workspace, id)));
    if (!workspace) replies.clear();
    let removed = false;
    for (const scope of new Set([...sessionReplies.keys(), ...unreadThreads.keys()])) {
      if (exact ? !exact.has(scope) : prefix && !scope.startsWith(prefix)) continue;
      sessionReplies.delete(scope);
      unreadThreads.delete(scope);
      removed = true;
    }
    if (removed) publishActivity();
  },
  clearActivity(route: string): void {
    let removed = false;
    for (const [key, value] of background) if (value.route === route) removed = background.delete(key) || removed;
    if (removed) publishActivity();
  },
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
    return { hasChildren, unread: this.unreadThreads(owner)?.has(owner.threadId) ?? false, questions: questions.get(key)?.count ?? 0,
      running: running.has(key) || background.has(key), descendantUnread, descendantRunning };
  },
  acknowledge(owner: ThreadOwner, closingKey?: string): void {
    const scope = scopeFor(owner);
    const threads = unreadThreads.get(scope);
    const clearSession = !closingKey || sessionReplies.get(scope)?.key === closingKey;
    const removed = clearSession && sessionReplies.delete(scope);
    if (threads?.has(owner.threadId)) {
      const remaining = new Set(threads);
      remaining.delete(owner.threadId);
      if (remaining.size) unreadThreads.set(scope, remaining);
      else unreadThreads.delete(scope);
    } else if (!removed) return;
    publishActivity();
  },
  tabKeyClass: (key: string) => tabKeyPrefix + encodeURIComponent(key),
  tabKey(event: MouseEvent | KeyboardEvent): string | undefined {
    if (!event.isTrusted || event.altKey || event.ctrlKey || event.metaKey || event.shiftKey) return;
    if ('key' in event ? event.key !== 'Enter' && event.key !== ' ' : event.button !== 0) return;
    const target = event.target as Element | null;
    if (!target?.closest || target.closest('.tab-actions')) return;
    const label = target.closest('.tab')?.querySelector('.monaco-icon-label')
      ?? target.closest('.title-label');
    const token = label && Array.from(label.classList).find(name => name.startsWith(tabKeyPrefix));
    if (token) return decodeURIComponent(token.slice(tabKeyPrefix.length));
  },
  observe(key: string, owner: ThreadOwner,
    onError: (message: string) => void, onQuestionError: (message: string) => void): () => void {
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
      const controller = new AbortController();
      const stopQuestions = subscribeUserQuestionSummary({
        port: 0, workspaceKey: requestKey, sessionId: owner.sessionId, threadId: owner.threadId,
      }, {
        summary: value => setQuestions(key, sessionKey, value.count),
        error: error => onQuestionError(errorMessage(error)),
      });
      stop = () => {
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
