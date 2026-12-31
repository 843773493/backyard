import { useState } from 'react';
import { t } from '../../../../../../shared/core/i18n/index.js';
import type { ChannelBindingTarget } from '@backyard/protocol/json/gateway/v2/channels';
import type { GatewayWorkspace } from '../../../../types/backend.js';
import ChannelAccount, { ChannelChat } from './ChannelAccount.js';
import { channelChats, providerKey, chatKey } from './presentation.js';
import { ChannelPage, type ChannelPageProps, useChannelPage } from './ChannelPage.js';

export interface ChannelMonitorProps extends ChannelPageProps {
  onOpenAccount: (id?: string) => void;
  workspaces: GatewayWorkspace[];
  onOpenThread: (target: ChannelBindingTarget) => Promise<void>;
  channelPlugins?: never;
  onInstallPlugins?: never;
}

export default function ChannelMonitorPanel(props: ChannelMonitorProps) {
  const { target, workspaces, onOpenThread, onOpenAccount } = props;
  const page = useChannelPage(props);
  const [query, setQuery] = useState(''), [filter, setFilter] = useState('all');
  if (!page.snapshot) return page.pending;
  const { snapshot, accountProps } = page;
  const chats = channelChats(snapshot);
  const search = query.trim().toLocaleLowerCase();
  const visibleChats = chats.filter(chat => (!search || [chat.name, chat.preview, chat.identity.conversation_id].some(value => value.toLocaleLowerCase().includes(search)))
    && (filter === 'all' || (filter === 'bound') === !!chat.binding));
  const filtering = !!search || filter !== 'all';
  const accounts = snapshot.accounts.filter(account => !filtering || visibleChats.some(chat => chat.identity.account_id === account.account_id));
  return <ChannelPage snapshot={snapshot} className="is-panel" toolbar={<>
      {chats.length > 0 && <>
        <label className="gateway-channel-search"><span className="codicon codicon-search" aria-hidden="true" />
          <input type="search" aria-label={t('channels.search')} placeholder={t('channels.search')} value={query} onChange={event => setQuery(event.target.value)} /></label>
        <select aria-label={t('channels.filter')} value={filter} onChange={event => setFilter(event.target.value)}>
          <option value="all">{t('channels.allChats')}</option><option value="bound">{t('channels.bound')}</option><option value="unbound">{t('channels.unbound')}</option>
        </select>
      </>}
      {!snapshot.accounts.length && <button type="button" className="primary" onClick={() => onOpenAccount()}>{t('channels.add')}</button>}
      <button type="button" className="gateway-channel-link" onClick={() => onOpenAccount()}>
        <span className="codicon codicon-settings-gear" aria-hidden="true" />{t('channels.manage')}</button>
    </>}>
    {page.feedback}
    {filtering && !accounts.length && <p role="status" className="gateway-channel-hint">{t('channels.noMatches')}</p>}
    {accounts.map(account => {
      const provider = snapshot.providers.find(item => providerKey(item.identity) === providerKey(account.provider));
      const rows = visibleChats.filter(chat => chat.identity.account_id === account.account_id);
      return <ChannelAccount key={account.account_id} {...accountProps} account={account} provider={provider}
        initiallyExpanded subtitle={provider?.name} action={<button type="button" className="gateway-channel-icon-button"
          aria-label={t('channels.accountSettings')} onClick={() => onOpenAccount(account.account_id)}>
          <span className="codicon codicon-settings-gear" aria-hidden="true" /></button>}>
        {rows.length ? <div className="gateway-channel-chat-list">{rows.map(chat => <ChannelChat key={chatKey(chat.identity)}
          chat={chat} target={target} workspaces={workspaces} mutate={accountProps.mutate} onOpenThread={onOpenThread} />)}</div>
          : !filtering && <p className="gateway-channel-hint gateway-channel-discovery-hint">
            {t(account.connect_enabled ? 'channels.discoverHint' : 'channels.startHint')}</p>}
      </ChannelAccount>;
    })}
    {page.dialog}
  </ChannelPage>;
}
