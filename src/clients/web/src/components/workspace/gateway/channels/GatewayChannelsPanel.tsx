import PanelFeedback from '../../../feedback/PanelFeedback.js';
import { useState } from 'react';
import { t } from '../../../../../../shared/core/i18n/index.js';
import type { ChannelBindingTarget, ChannelGatewayTarget, ChannelProviderDTO } from '@backyard/protocol/json/gateway/v2/channels';
import type { GatewayWorkspace } from '../../../../types/backend.js';
import type { ConnectionMenuAction } from '../GatewayConnectionsPanel.js';
import { useChannelSnapshot } from './useChannelSnapshot.js';
import ChannelAccount from './ChannelAccount.js';
import { SearchDropdownField } from '../../../overlays/SearchDropdownField.js';
import ListFeedback from '../../../feedback/ListFeedback.js';
import ChannelRegistrationDialog, { type ChannelRegistration } from './ChannelRegistrationDialog.js';
import { channelChats, channelState, providerKey } from './presentation.js';

/** 全部插件的接入共用同一个原 owner 快照，分组和筛选只属于本页展示态。 */
export default function GatewayChannelsPanel({ target, revision, workspaces, onShowActions, onOpenThread, onOpenAccount, revealChannelAccount, onInstallPlugins }: {
  onInstallPlugins: () => void; onOpenAccount?: (id: string) => void; revealChannelAccount?: { id: string };
  target: ChannelGatewayTarget; revision: number; workspaces: GatewayWorkspace[];
  onShowActions: (anchor: HTMLElement, actions: ConnectionMenuAction[]) => void;
  onOpenThread: (target: ChannelBindingTarget) => Promise<void>;
}) {
  const { snapshot, error, reading, retry, mutate } = useChannelSnapshot(target, revision);
  const [sourceKey, setSourceKey] = useState('');
  const [registration, setRegistration] = useState<ChannelRegistration>();
  const [query, setQuery] = useState(''), [filter, setFilter] = useState('all');
  if (!snapshot) return <div className="gateway-channels" aria-label={t('channels.title')}>
    {error ? <ListFeedback kind="error" message={error} retry={retry} retrying={reading} /> : <ListFeedback kind="loading" message={t('channels.loading')} />}
  </div>;
  const source = snapshot.writable_source_keys.includes(sourceKey) ? sourceKey : snapshot.writable_source_keys[0] ?? '';
  const chats = channelChats(snapshot);
  const search = query.trim().toLocaleLowerCase();
  const visibleChats = chats.filter(chat => (!search || [chat.name, chat.preview, chat.identity.conversation_id].some(value => value.toLocaleLowerCase().includes(search)))
    && (filter === 'all' || (filter === 'bound') === !!chat.binding));
  // 插件卸载后的账号仍由原 provider 身份分组，保留明确的删除入口。
  const providers: ChannelProviderDTO[] = [...snapshot.providers];
  for (const account of snapshot.accounts) if (account.provider && !providers.some(provider => providerKey(provider.identity) === providerKey(account.provider))) {
    providers.push({ identity: account.provider, name: account.provider.provider_id, service_id: '', contract_version: 1,
      registration_methods: [], capabilities: [], credential_fields: [], runtime_state: 'unavailable' });
  }
  const config = () => {
    if (!source) throw new Error(t('plugins.sourceReadOnly', 'Gateway'));
    return { source_key: source, expected_configuration_revision: snapshot.configuration_revision, operation_id: crypto.randomUUID() };
  };
  return <div className="gateway-channels" aria-label={t('channels.title')} data-channel-revision={snapshot.revision}>
    <div className="gateway-channel-intro"><p>{t('channels.intro')}</p>
      <div className="gateway-channel-summary">
        <span role="status">{(search || filter !== 'all') && !visibleChats.length ? t('channels.noMatches')
          : t('channels.summary', providers.length, snapshot.accounts.length, snapshot.bindings.length)}</span>
        <button type="button" className="gateway-channel-link" onClick={onInstallPlugins}>{t(snapshot.providers.length ? 'workbench.plugins.managePluginPackages' : 'channels.installPlugins')}</button>
        {error && <PanelFeedback message={error} retry={retry} retrying={reading} />}
      </div>
    </div>
    {!providers.length ? !error && <ListFeedback kind="empty" icon="plug" heading={t('channels.emptyTitle')} message={t('channels.empty')} /> : <>
      {chats.length ? <div className="gateway-channel-toolbar">
        <label className="gateway-channel-search"><span className="codicon codicon-search" aria-hidden="true" />
          <input type="search" aria-label={t('channels.search')} placeholder={t('channels.search')} value={query} onChange={event => setQuery(event.target.value)} /></label>
        <select aria-label={t('channels.filter')} value={filter} onChange={event => setFilter(event.target.value)}>
          <option value="all">{t('channels.allChats')}</option><option value="bound">{t('channels.bound')}</option><option value="unbound">{t('channels.unbound')}</option>
        </select>
      </div> : null}
      {providers.map(provider => {
        const accounts = snapshot.accounts.filter(account => providerKey(account.provider) === providerKey(provider.identity));
        const flows = snapshot.flows.filter(flow => providerKey(flow.provider) === providerKey(provider.identity) && ['waiting', 'save_ready'].includes(flow.status));
        return <section className="gateway-channel-provider" key={providerKey(provider.identity)}>
          <div className="gateway-channel-provider-heading"><span className="gateway-channel-provider-icon codicon codicon-plug" aria-hidden="true" />
            <div className="gateway-channel-info"><h3>{provider.name}<span className="gateway-channel-count">{accounts.length}</span>{provider.failure && <PanelFeedback message={provider.failure.message} />}</h3>
              <small>{provider.capabilities.length ? provider.capabilities.map(channelState).join(' · ') : channelState(provider.runtime_state)}</small></div>
            <div className="gateway-channel-actions">{provider.registration_methods.map(method => <button type="button" key={method}
              className={method === 'qr' ? 'primary' : ''} disabled={provider.runtime_state !== 'ready' || !snapshot.writable_source_keys.length}
              onClick={() => setRegistration({ provider, method })}><span className={`codicon codicon-${method === 'qr' ? 'device-camera' : 'key'}`} aria-hidden="true" />
              {t(method === 'qr' ? 'channels.register' : 'channels.credentials')}</button>)}</div>
          </div>
          {flows.map(flow => <div className="gateway-channel-pending" key={flow.flow_id}><span>{channelState(flow.status)}</span>
            <button className="gateway-channel-link" onClick={() => setRegistration({ provider, method: flow.registration_method, flowId: flow.flow_id })}>{t('channels.resumeAuthorization')}</button></div>)}
          {!accounts.length ? <p className="gateway-channel-hint gateway-channel-provider-empty">{t('channels.addHint')}</p> : null}
          {accounts.map(account => <ChannelAccount key={account.account_id} account={account} provider={provider}
            onOpenAccount={onOpenAccount} reveal={revealChannelAccount?.id === account.account_id ? revealChannelAccount : undefined}
            chats={visibleChats.filter(chat => chat.identity.account_id === account.account_id)} filtering={!!search || filter !== 'all'} snapshot={snapshot} target={target}
            workspaces={workspaces} config={config} mutate={mutate} onRegister={setRegistration} onShowActions={onShowActions} onOpenThread={onOpenThread} />)}
          <details className="gateway-channel-details gateway-channel-provider-details"><summary>{t('channels.pluginSource')}</summary>
            <dl><dt>{t('channels.pluginSource')}</dt><dd>{provider.identity?.package_id} · {provider.identity?.package_version}</dd>
              <dt>Provider</dt><dd>{provider.identity?.plugin_id} / {provider.identity?.provider_id} · {channelState(provider.runtime_state)}</dd></dl>
          </details>
        </section>;
      })}
    </>}
    {snapshot.writable_source_keys.length ? <details className="gateway-channel-details"><summary>{t('channels.advanced')}</summary>
      <label className="gateway-channel-fields">{t('settings.editor.managementSource')}
        <SearchDropdownField label={t('settings.editor.managementSource')} selected={source}
          items={snapshot.writable_source_keys.map(id => ({ id, label: id }))} onSelect={({ id }) => setSourceKey(id)} />
      </label></details> : null}
    {registration ? <ChannelRegistrationDialog selection={registration} sourceKey={source} onSourceChange={setSourceKey} target={target} snapshot={snapshot} mutate={mutate} onClose={() => setRegistration(undefined)} /> : null}
  </div>;
}
