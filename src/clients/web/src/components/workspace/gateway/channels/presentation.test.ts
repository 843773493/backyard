import { expect, test } from 'bun:test';
import type { ChannelChatIdentity, ChannelSnapshotDTO } from '../../../../types/protocol_generated/backyard/gateway/v2/channels.js';
import { channelChats, chatKey } from './presentation.js';

const provider = { package_id: 'example.channel', package_version: '1', plugin_id: 'bot', provider_id: 'example' };
const identity: ChannelChatIdentity = { provider, account_id: 'account-a', conversation_kind: 'group', conversation_id: 'chat' };
const snapshot: ChannelSnapshotDTO = { gateway_id: 'gateway', revision: '1', configuration_revision: 'config',
  writable_source_keys: [], providers: [], accounts: [], flows: [], deliveries: [], chats: [
    { identity, display_name: '真实群名', preview: '消息', observed_at: '2026-11-26T01:00:00Z', trigger_kind: 'group_mention_text' },
  ], bindings: [{ chat: { ...identity, provider: { ...provider, package_version: '2' } }, target: {
    gateway_id: 'gateway', workspace_id: 'workspace', session_id: 'session', thread_id: 'thread' }, revision: 1, created_at: '', updated_at: '' }] };

test('插件更新不重复展示发现与绑定，跨账号的同一裸聊天标识保持独立', () => {
  const rows = channelChats(snapshot);
  expect(rows).toHaveLength(1);
  expect(rows[0].name).toBe('真实群名');
  expect(rows[0].binding?.target?.thread_id).toBe('thread');
  expect(chatKey(identity)).not.toBe(chatKey({ ...identity, account_id: 'account-b' }));
});

test('发现预览清退后仍可看到原绑定，不伪造聊天名称或读取当前文件', () => {
  const rows = channelChats({ ...snapshot, chats: [] });
  expect(rows).toHaveLength(1);
  expect(rows[0].name).toBe('群聊 · chat');
  expect(rows[0].preview).toBe('');
  expect(rows[0].binding?.revision).toBe(1);
});
