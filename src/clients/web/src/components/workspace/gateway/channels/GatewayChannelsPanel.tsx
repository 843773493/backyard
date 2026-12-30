import PanelFeedback from '../../../feedback/PanelFeedback.js';
import { useEffect, useState } from 'react';
import { t } from '../../../../../../shared/core/i18n/index.js';
import type { ChannelBindingTarget, ChannelGatewayTarget, ChannelProviderDTO } from '@backyard/protocol/json/gateway/v2/channels';
import { watchPluginInventory } from '../../../../api/pluginInventory.js';
import { getChannelSnapshot } from '../../../../api/gateway/channels.js';
import { errorMessage } from '../../../../utils/errorMessage.js';
import type { PluginInventoryResultDTO } from '@backyard/protocol/json/gateway/v2/service_plugin';
import type { ChannelProviderIdentity } from '@backyard/protocol/json/gateway/v2/channels';
import type { GatewayWorkspace } from '../../../../types/backend.js';
import type { ConnectionMenuAction } from '../GatewayConnectionsPanel.js';
import { useChannelSnapshot } from './useChannelSnapshot.js';
import ChannelAccount from './ChannelAccount.js';
import { SearchDropdownField } from '../../../overlays/SearchDropdownField.js';
import ListFeedback from '../../../feedback/ListFeedback.js';
import ChannelRegistrationDialog, { type ChannelRegistration } from './ChannelRegistrationDialog.js';
import { channelChats, channelState, providerKey } from './presentation.js';

type InstalledChannel = ChannelProviderDTO & { bundled?: boolean };
export interface ChannelPluginActions {
  installed: (inventory: PluginInventoryResultDTO) => InstalledChannel[];
  enable: (target: ChannelGatewayTarget, identity: ChannelProviderIdentity, bundled: boolean, signal: AbortSignal) => Promise<(() => Promise<void>) | undefined>;
}

/** 全部插件的接入共用同一个原 owner 快照，分组和筛选只属于本页展示态。 */
export default function GatewayChannelsPanel({ target, revision, workspaces, onShowActions, onOpenThread, onOpenAccount, revealChannelAccount, onInstallPlugins, channelPlugins }: {
  channelPlugins?: ChannelPluginActions;
  onInstallPlugins: () => void; onOpenAccount?: (id?: string) => void; revealChannelAccount?: { id: string };
  target: ChannelGatewayTarget; revision: number; workspaces: GatewayWorkspace[];
  onShowActions: (anchor: HTMLElement, actions: ConnectionMenuAction[]) => void;
  onOpenThread: (target: ChannelBindingTarget) => Promise<void>;
}) {
  const { snapshot, error, reading, retry, mutate } = useChannelSnapshot(target, revision);
  const [sourceKey, setSourceKey] = useState('');
  const [registration, setRegistration] = useState<ChannelRegistration>();
  const [query, setQuery] = useState(''), [filter, setFilter] = useState('all');
  const [installed, setInstalled] = useState<InstalledChannel[]>([]);
  const [inventoryError, setInventoryError] = useState<string>();
  const [activating, setActivating] = useState(false);
  const [activationError, setActivationError] = useState<string>();
  useEffect(() => {
    if (!channelPlugins) return;
    const controller = new AbortController();
    void watchPluginInventory(target, controller.signal, result => {
      if (controller.signal.aborted) return;
      if (result.gateway_id !== target.gateway_id) throw new Error(t('channels.identityChanged'));
      setInstalled(channelPlugins.installed(result));
      setInventoryError(undefined);
    }).catch(cause => { if (!controller.signal.aborted) setInventoryError(errorMessage(cause)); });
    return () => controller.abort();
  }, [target.gateway_id, target.gateway_connection_id, channelPlugins, revision]);
  const register = async (provider: InstalledChannel, method: string) => {
    if (provider.runtime_state === 'ready') { setRegistration({ provider, method }); return; }
    if (!channelPlugins || !provider.identity) return;
    setActivating(true); setActivationError(undefined);
    let release: ChannelRegistration['release'];
    try {
      const identity = provider.identity;
      const next = await mutate(async signal => {
        release = await channelPlugins.enable(target, identity, !!provider.bundled, signal);
        return getChannelSnapshot(target, signal);
      });
      const active = next.providers.find(item => providerKey(item.identity) === providerKey(identity)
        && item.identity?.package_version === identity.package_version);
      if (active?.runtime_state !== 'ready') throw new Error(active?.failure?.message || t('channels.notReady'));
      setRegistration({ provider: active, method, release });
    } catch (cause) {
      setActivationError(errorMessage(cause));
      try { await release?.(); } catch (cleanup) { setActivationError(errorMessage(cause) + '\n' + errorMessage(cleanup)); }
    } finally { setActivating(false); }
  };
  if (!snapshot) return <div className="gateway-channels" aria-label={t('channels.title')}>
    {error ? <ListFeedback kind="error" message={error} retry={retry} retrying={reading} /> : <ListFeedback kind="loading" message={t('channels.loading')} />}
  </div>;
  const source = snapshot.writable_source_keys.includes(sourceKey) ? sourceKey : snapshot.writable_source_keys[0] ?? '';
  const chats = onOpenAccount ? channelChats(snapshot) : [];
  const search = query.trim().toLocaleLowerCase();
  const visibleChats = chats.filter(chat => (!search || [chat.name, chat.preview, chat.identity.conversation_id].some(value => value.toLocaleLowerCase().includes(search)))
    && (filter === 'all' || (filter === 'bound') === !!chat.binding));
  // 插件卸载后的账号仍由原 provider 身份分组，保留明确的删除入口。
  const providers: InstalledChannel[] = [...snapshot.providers];
  for (const item of installed) {
    // 启动中的绑定优先，不能把另一版本的新贡献拼到既有进程上。
    if (!snapshot.providers.some(provider => provider.identity?.package_id === item.identity?.package_id
      && provider.identity?.plugin_id === item.identity?.plugin_id)) providers.push(item);
  }
  for (const account of snapshot.accounts) if (account.provider && !providers.some(provider => providerKey(provider.identity) === providerKey(account.provider))) {
    providers.push({ identity: account.provider, name: account.provider.provider_id, service_id: '', contract_version: 1,
      registration_methods: [], capabilities: [], credential_fields: [], runtime_state: 'unavailable' });
  }
  const config = () => {
    if (!source) throw new Error(t('plugins.sourceReadOnly', 'Gateway'));
    return { source_key: source, expected_configuration_revision: snapshot.configuration_revision, operation_id: crypto.randomUUID() };
  };
  const filtering = !!search || filter !== 'all';
  const accounts = snapshot.accounts.filter(account => !filtering || visibleChats.some(chat => chat.identity.account_id === account.account_id));
  const row = (account: typeof accounts[number], provider?: ChannelProviderDTO) =>
    <ChannelAccount key={account.account_id} account={account} provider={provider}
      onOpenAccount={onOpenAccount} reveal={revealChannelAccount?.id === account.account_id ? revealChannelAccount : undefined}
      chats={visibleChats.filter(chat => chat.identity.account_id === account.account_id)} filtering={filtering} snapshot={snapshot} target={target}
      workspaces={workspaces} config={config} mutate={mutate} onRegister={setRegistration} onShowActions={onShowActions} onOpenThread={onOpenThread} />;
  return <div className={`gateway-channels ${onOpenAccount ? 'is-panel' : 'is-settings'}`} aria-label={t('channels.title')} data-channel-revision={snapshot.revision}>
    <div className="gateway-channel-toolbar">
      {chats.length ? <>
        <label className="gateway-channel-search"><span className="codicon codicon-search" aria-hidden="true" />
          <input type="search" aria-label={t('channels.search')} placeholder={t('channels.search')} value={query} onChange={event => setQuery(event.target.value)} /></label>
        <select aria-label={t('channels.filter')} value={filter} onChange={event => setFilter(event.target.value)}>
          <option value="all">{t('channels.allChats')}</option><option value="bound">{t('channels.bound')}</option><option value="unbound">{t('channels.unbound')}</option>
        </select>
      </> : !onOpenAccount && <span className="gateway-channel-summary">{t('channels.summary', providers.length, snapshot.accounts.length, snapshot.bindings.length)}</span>}
      {onOpenAccount && !snapshot.accounts.length && <button type="button" className="primary" onClick={() => onOpenAccount()}>{t('channels.add')}</button>}
      <button type="button" className="gateway-channel-link" onClick={onOpenAccount ? () => onOpenAccount() : onInstallPlugins}>
        <span className={`codicon codicon-${onOpenAccount ? 'settings-gear' : 'extensions'}`} aria-hidden="true" />
        {t(onOpenAccount ? 'channels.manage' : 'workbench.plugins.managePluginPackages')}</button>
    </div>
    {error && <PanelFeedback message={error} retry={retry} retrying={reading} />}
    {(inventoryError || activationError) && <PanelFeedback message={inventoryError || activationError!} />}
    {filtering && !accounts.length && <p role="status" className="gateway-channel-hint">{t('channels.noMatches')}</p>}
    {onOpenAccount ? <>
      {accounts.map(account => row(account, providers.find(provider => providerKey(provider.identity) === providerKey(account.provider))))}
    </> : !providers.length ? !error && <ListFeedback kind="empty" icon="plug" heading={t('channels.emptyTitle')} message={t('channels.empty')} /> : <>
      {providers.map(provider => {
        const matching = accounts.filter(account => providerKey(account.provider) === providerKey(provider.identity));
        const flows = snapshot.flows.filter(flow => providerKey(flow.provider) === providerKey(provider.identity) && ['waiting', 'save_ready'].includes(flow.status));
        return <section className="gateway-channel-provider" key={providerKey(provider.identity)}>
          <div className="gateway-channel-provider-heading"><span className="gateway-channel-provider-icon codicon codicon-plug" aria-hidden="true" />
            <div className="gateway-channel-info"><h3>{provider.name}<span className="gateway-channel-count">{matching.length}</span>{provider.failure && <PanelFeedback message={provider.failure.message} />}</h3>
              <small>{provider.capabilities.length ? provider.capabilities.map(channelState).join(' · ') : channelState(provider.runtime_state)}</small></div>
            <div className="gateway-channel-actions">{provider.registration_methods.map(method => <button type="button" key={method}
              className={method === 'qr' ? 'primary' : ''} disabled={activating || !snapshot.writable_source_keys.length || (provider.runtime_state !== 'ready' && (!channelPlugins || !['installed', 'stopped'].includes(provider.runtime_state)))}
              onClick={() => void register(provider, method)}><span className={`codicon codicon-${method === 'qr' ? 'device-camera' : 'key'}`} aria-hidden="true" />
              {provider.runtime_state === 'ready' ? t(method === 'qr' ? 'channels.register' : 'channels.credentials')
                : t(method === 'qr' ? 'channels.enableQr' : 'channels.enableCredentials')}</button>)}</div>
          </div>
          {flows.map(flow => <div className="gateway-channel-pending" key={flow.flow_id}><span>{channelState(flow.status)}</span>
            <button className="gateway-channel-link" onClick={() => setRegistration({ provider, method: flow.registration_method, flowId: flow.flow_id })}>{t('channels.resumeAuthorization')}</button></div>)}
          {matching.map(account => row(account, provider))}
          <details className="gateway-channel-details gateway-channel-provider-details"><summary>{t('channels.pluginSource')}</summary>
            <dl><dt>{t('channels.pluginSource')}</dt><dd>{provider.identity?.package_id} · {provider.identity?.package_version}</dd>
              <dt>Provider</dt><dd>{provider.identity?.plugin_id} / {provider.identity?.provider_id} · {channelState(provider.runtime_state)}</dd></dl>
          </details>
        </section>;
      })}
    </>}
    {!onOpenAccount && snapshot.writable_source_keys.length ? <details className="gateway-channel-details"><summary>{t('channels.advanced')}</summary>
      <label className="gateway-channel-fields">{t('settings.editor.managementSource')}
        <SearchDropdownField label={t('settings.editor.managementSource')} selected={source}
          items={snapshot.writable_source_keys.map(id => ({ id, label: id }))} onSelect={({ id }) => setSourceKey(id)} />
      </label></details> : null}
    {registration ? <ChannelRegistrationDialog selection={registration} sourceKey={source} onSourceChange={setSourceKey} target={target} snapshot={snapshot} mutate={mutate} onClose={() => setRegistration(undefined)} /> : null}
  </div>;
}
