import { expect, test } from 'bun:test';
import { gatewayWorkspaceKey } from '../../../web/src/api/workspaceIdentity.ts';
import { threadAttention } from './threadAttention.ts';

const main = { gatewayId: 'gateway', workspaceId: 'workspace', sessionId: 'team', threadId: 'main' };
const child = { ...main, threadId: 'child' };
const other = { ...main, gatewayId: 'another' };

let sequence = 0;
function activity(owner, status, watching, job = 'job') {
  const workspace = gatewayWorkspaceKey(owner);
  const key = JSON.stringify([workspace, owner.sessionId, owner.threadId]);
  threadAttention.acceptActivity(workspace, workspace, key, {
    session_id: owner.sessionId, thread_id: owner.threadId, status, job_id: job, event_id: status + job + ++sequence,
  }, watching, '会话');
}

test('团队子线程先回复只亮自己的蓝点，主线程收尾时按整个会话的观看状态提醒', () => {
  const notifications = [];
  const listener = threadAttention.onDidNotify(reply => notifications.push(reply));
  try {
    activity(main, 'running');
    activity(child, 'running');
    activity(child, 'completed');
    activity(child, 'reply_ready');
    expect(threadAttention.activity().running.size).toBe(1);
    expect(threadAttention.activity().attention.size).toBe(0);
    expect(threadAttention.unreadThreads(main)).toEqual(new Set(['child']));
    activity(main, 'completed');
    expect(threadAttention.activity().unread.size).toBe(0);
    activity(main, 'reply_ready', main);
    expect(notifications).toHaveLength(0);
    expect(threadAttention.activity().unread.size).toBe(0);
    activity(child, 'running');
    activity(child, 'reply_ready', main);
    expect(threadAttention.activity().unread.size).toBe(0);
    activity(main, 'running');
    activity(main, 'reply_ready', other);
    expect(threadAttention.activity().unread.size).toBe(1);
    expect(notifications).toHaveLength(1);
    threadAttention.acknowledge(main);
    expect(threadAttention.activity().unread.size).toBe(0);
    expect(threadAttention.unreadThreads(main)).toEqual(new Set(['child']));
    threadAttention.acknowledge(child);
    expect(threadAttention.unreadThreads(main)).toBeUndefined();
  } finally {
    listener.dispose();
  }
});

test('未打开的 Thread 运行中收到留言立即通知，运行和未读回复投影不变', () => {
  const notifications = [];
  const listener = threadAttention.onDidNotify(event => notifications.push(event));
  try {
    activity(main, 'running');
    activity(main, 'question_created', undefined, null);
    expect(notifications).toMatchObject([{ kind: 'question', route: gatewayWorkspaceKey(main), title: '会话' }]);
    expect(threadAttention.activity().running.size).toBe(1);
    expect(threadAttention.activity().unread.size).toBe(0);
    activity(main, 'reply_ready');
    expect(notifications.map(event => event.kind)).toEqual(['question', 'reply']);
  } finally {
    listener.dispose();
    threadAttention.acknowledge(main);
  }
});

test('新一轮立即撤下本会话的提醒，旧任务迟到不能影响运行状态或其它 Gateway', () => {
  activity(child, 'reply_ready');
  activity(other, 'reply_ready');
  expect(threadAttention.activity().unread.size).toBe(2);
  activity(child, 'running', undefined, 'new');
  activity(child, 'reply_ready', undefined, 'old');
  expect(threadAttention.activity().unread.size).toBe(1);
  expect(threadAttention.activity().running.size).toBe(1);
  threadAttention.acknowledge(other);
  expect(threadAttention.activity().unread.size).toBe(0);
  activity(child, 'completed', undefined, 'new');
  activity(child, 'reply_ready', undefined, 'new');
  expect(threadAttention.activity().unread.size).toBe(1);
  threadAttention.acknowledge(main);
  expect(threadAttention.activity().unread.size).toBe(0);
  expect(threadAttention.unreadThreads(child)?.has('child')).toBe(true);
  threadAttention.acknowledge(child);
});

test('多路重放、断连、删除和 Profile 切换只影响各自的未读范围', () => {
  threadAttention.removeUnread();
  const workspace = gatewayWorkspaceKey(main);
  const event = { session_id: main.sessionId, thread_id: main.threadId, status: 'reply_ready', job_id: 'one', event_id: 'reply-one' };
  const messages = [];
  const listener = threadAttention.onDidNotify(value => messages.push(value));
  try {
    threadAttention.acceptActivity('route1', workspace, 'thread', event);
    threadAttention.clearActivity('route1');
    threadAttention.acceptActivity('route2', workspace, 'thread', event);
    expect(threadAttention.activity().unread.size).toBe(1);
    threadAttention.acknowledge(main);
    threadAttention.acceptActivity('route1', workspace, 'thread', event);
    expect(threadAttention.activity().unread.size).toBe(0);
    expect(messages).toHaveLength(1);
    activity(child, 'reply_ready');
    activity(main, 'reply_ready');
    activity(other, 'reply_ready');
    activity({ ...main, sessionId: 'team2' }, 'reply_ready');
    expect(threadAttention.activity().unread.size).toBe(3);
    threadAttention.removeUnread(workspace, main.sessionId);
    expect(threadAttention.unreadThreads(child)).toBeUndefined();
    expect(threadAttention.activity().unread.size).toBe(2);
    threadAttention.removeUnread(workspace);
    expect(threadAttention.activity().unread.size).toBe(1);
    expect(threadAttention.unreadThreads(other)).toEqual(new Set(['main']));
    threadAttention.removeUnread();
    expect(threadAttention.activity().unread.size).toBe(0);
    expect(messages).toHaveLength(4);
  } finally { listener.dispose(); threadAttention.removeUnread(); }
});

test('批量已读一次发布，保留其它会话、同名远端及后到的回复', () => {
  threadAttention.removeUnread();
  const second = { ...main, sessionId: 'second' };
  const third = { ...main, sessionId: 'third' };
  for (const owner of [main, child, second, third, other]) activity(owner, 'reply_ready');
  const counts = [];
  const stop = threadAttention.subscribe(() => counts.push(threadAttention.activity().unread.size));
  try {
    threadAttention.removeUnread(gatewayWorkspaceKey(main), [main.sessionId, second.sessionId]);
    expect(counts).toEqual([2]);
    for (const owner of [main, second]) expect(threadAttention.unreadThreads(owner)).toBeUndefined();
    for (const owner of [third, other]) expect(threadAttention.unreadThreads(owner)).toEqual(new Set(['main']));
    activity(child, 'reply_ready', undefined, 'after');
    expect(counts).toEqual([2, 3]);
    expect(threadAttention.unreadThreads(main)).toEqual(new Set(['child']));
  } finally {
    stop();
    threadAttention.removeUnread();
  }
});
