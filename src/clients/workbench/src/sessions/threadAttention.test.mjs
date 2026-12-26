import { expect, test } from 'bun:test';
import { gatewayWorkspaceKey } from '../../../web/src/api/workspaceIdentity.ts';
import { threadAttention } from './threadAttention.ts';

const main = { gatewayId: 'gateway', workspaceId: 'workspace', sessionId: 'team', threadId: 'main' };
const child = { ...main, threadId: 'child' };
const other = { ...main, gatewayId: 'another' };

function activity(owner, status, watching, job = 'job') {
  const workspace = gatewayWorkspaceKey(owner);
  const key = JSON.stringify([workspace, owner.sessionId, owner.threadId]);
  threadAttention.acceptActivity(workspace, workspace, key, {
    session_id: owner.sessionId, thread_id: owner.threadId, status, job_id: job,
  }, watching, '会话');
}

test('团队子线程先回复只亮自己的蓝点，主线程收尾时按整个会话的观看状态提醒', () => {
  const notifications = [];
  const listener = threadAttention.onDidSessionBecomeUnread(reply => notifications.push(reply));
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
