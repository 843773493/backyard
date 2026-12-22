import { t } from '../../../../../../shared/core/i18n/index.js';
import type { ChannelChatIdentity, ChannelProviderIdentity, ChannelSnapshotDTO } from '../../../../types/protocol_generated/backyard/gateway/v2/channels.js';

export function channelState(status: string): string {
  const keys: Record<string, string> = { waiting: 'waiting', save_ready: 'ready', saved: 'saved', cancelled: 'cancelled',
    expired: 'expired', rejected: 'denied', failed: 'failed', connecting: 'connecting', connected: 'connected', stopped: 'stopped',
    unavailable: 'unavailable', installed: 'installed', ready: 'available', starting: 'starting', stopping: 'stopping',
    preparing: 'preparing', forwarding: 'forwarding', accepted: 'accepted', not_received: 'notReceived',
    sending: 'sending', sent: 'sent', partial: 'partial', empty: 'emptyReply', unknown: 'unknown',
    direct_text: 'direct_text', group_mention_text: 'group_mention_text' };
  return keys[status] ? t(`channels.${keys[status]}`) : status;
}

/** 包版本不改变 provider 或聊天的稳定身份。 */
export function providerKey(provider: ChannelProviderIdentity | undefined): string {
  return JSON.stringify([provider?.package_id, provider?.plugin_id, provider?.provider_id]);
}
export function chatKey(chat: ChannelChatIdentity): string {
  return JSON.stringify([providerKey(chat.provider), chat.account_id, chat.tenant_id, chat.conversation_kind, chat.conversation_id, chat.topic_id]);
}
export const shortId = (value: string) => value.length > 16 ? `${value.slice(0, 8)}…${value.slice(-4)}` : value;
export const chatKind = (identity: ChannelChatIdentity) => t(identity.conversation_kind === 'group' ? 'channels.group' : 'channels.direct');

/** 发现是有界内存；仍保留绑定的聊天即使不在近期发现中，也只展示一行。 */
export function channelChats(snapshot: ChannelSnapshotDTO) {
  const chats = new Map(snapshot.chats.flatMap(chat => chat.identity ? [[chatKey(chat.identity), { identity: chat.identity,
    name: chat.display_name || `${chatKind(chat.identity)} · ${shortId(chat.identity.conversation_id)}`,
    preview: chat.preview, sender: chat.last_sender_name, observedAt: chat.observed_at }]] as const : []));
  for (const binding of snapshot.bindings) {
    if (binding.chat && !chats.has(chatKey(binding.chat))) chats.set(chatKey(binding.chat), { identity: binding.chat,
      name: `${chatKind(binding.chat)} · ${shortId(binding.chat.conversation_id)}`, preview: '', sender: undefined, observedAt: '' });
  }
  return [...chats.values()].map(chat => ({ ...chat,
    binding: snapshot.bindings.find(binding => binding.chat && chatKey(binding.chat) === chatKey(chat.identity)),
    deliveries: snapshot.deliveries.filter(delivery => delivery.chat && chatKey(delivery.chat) === chatKey(chat.identity)),
  }));
}
