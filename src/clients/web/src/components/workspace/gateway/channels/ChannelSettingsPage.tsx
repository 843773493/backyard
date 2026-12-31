import PanelFeedback from '../../../feedback/PanelFeedback.js';
import { useEffect, useState } from 'react';
import { t } from '../../../../../../shared/core/i18n/index.js';
import type { ChannelGatewayTarget, ChannelProviderDTO } from '@backyard/protocol/json/gateway/v2/channels';
import { watchPluginInventory } from '../../../../api/pluginInventory.js';
import { getChannelSnapshot } from '../../../../api/gateway/channels.js';
import { errorMessage } from '../../../../utils/errorMessage.js';
import type { PluginInventoryResultDTO } from '@backyard/protocol/json/gateway/v2/service_plugin';
import type { ChannelProviderIdentity } from '@backyard/protocol/json/gateway/v2/channels';
import ChannelAccount from './ChannelAccount.js';
import { SearchDropdownField } from '../../../overlays/SearchDropdownField.js';
import ListFeedback from '../../../feedback/ListFeedback.js';
import type { ChannelRegistration } from './ChannelRegistrationDialog.js';
import { channelState, providerKey } from './presentation.js';
import { ChannelPage, useChannelPage, type ChannelPageProps } from './ChannelPage.js';

type InstalledChannel = ChannelProviderDTO & { bundled?: boolean };
export interface ChannelPluginActions {
  installed: (inventory: PluginInventoryResultDTO) => InstalledChannel[];
  enable: (target: ChannelGatewayTarget, identity: ChannelProviderIdentity, bundled: boolean, signal: AbortSignal) => Promise<(() => Promise<void>) | undefined>;
}

export interface ChannelSettingsProps extends ChannelPageProps {
  channelPlugins: ChannelPluginActions;
  onInstallPlugins: () => void;
  revealChannelAccount?: { id: string };
  onOpenAccount?: never;
}

export default function ChannelSettingsPage(props: ChannelSettingsProps) {
  const { target, revision, channelPlugins, onInstallPlugins, revealChannelAccount } = props;
  const page = useChannelPage(props);
  const [installed, setInstalled] = useState<InstalledChannel[]>();
  const [inventoryError, setInventoryError] = useState<string>();
  const [activating, setActivating] = useState(false);
  const [activationError, setActivationError] = useState<string>();
  useEffect(() => {
    setInstalled(undefined); setInventoryError(undefined);
    const controller = new AbortController();
    void watchPluginInventory(target, controller.signal, result => {
      if (controller.signal.aborted) return;
      if (result.gateway_id !== target.gateway_id) throw new Error(t('channels.identityChanged'));
      setInstalled(channelPlugins.installed(result));
      setInventoryError(undefined);
    }, () => { if (!controller.signal.aborted) setInstalled(undefined); }).catch(cause => {
      if (controller.signal.aborted) return;
      setInstalled(undefined);
      setInventoryError(errorMessage(cause));
    });
    return () => controller.abort();
  }, [target.gateway_id, target.gateway_connection_id, channelPlugins, revision]);
  if (!page.snapshot) return page.pending;
  const { snapshot, source, setSourceKey, setRegistration, accountProps } = page;
  const register = async (provider: InstalledChannel, method: string) => {
    if (provider.runtime_state === 'ready') { setRegistration({ provider, method }); return; }
    if (!provider.identity) return;
    setActivating(true); setActivationError(undefined);
    let release: ChannelRegistration['release'];
    try {
      const identity = provider.identity;
      const next = await accountProps.mutate(async signal => {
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
  // 插件卸载后的账号仍由原 provider 身份分组，保留明确的删除入口。
  const providers: InstalledChannel[] = [...snapshot.providers];
  for (const item of installed ?? []) {
    // 启动中的绑定优先，不能把另一版本的新贡献拼到既有进程上。
    if (!snapshot.providers.some(provider => provider.identity?.package_id === item.identity?.package_id
      && provider.identity?.plugin_id === item.identity?.plugin_id)) providers.push(item);
  }
  for (const account of snapshot.accounts) if (account.provider && !providers.some(provider => providerKey(provider.identity) === providerKey(account.provider))) {
    providers.push({ identity: account.provider, name: account.provider.provider_id, service_id: '', contract_version: 1,
      registration_methods: [], capabilities: [], credential_fields: [], runtime_state: 'unavailable' });
  }
  return <ChannelPage snapshot={snapshot} className="is-settings" toolbar={<>
      <span className="gateway-channel-summary">{t('channels.summary', providers.length, snapshot.accounts.length, snapshot.bindings.length)}</span>
      <button type="button" className="gateway-channel-link" onClick={onInstallPlugins}>
        <span className="codicon codicon-extensions" aria-hidden="true" />{t('workbench.plugins.managePluginPackages')}</button>
    </>}>
    {page.feedback}
    {(inventoryError || activationError) && <PanelFeedback message={inventoryError || activationError!} />}
    {!providers.length && !page.error && !inventoryError && (installed
      ? <ListFeedback kind="empty" icon="plug" heading={t('channels.emptyTitle')} message={t('channels.empty')} />
      : <ListFeedback kind="loading" message={t('channels.loading')} />)}
    {providers.map(provider => {
        const matching = snapshot.accounts.filter(account => providerKey(account.provider) === providerKey(provider.identity));
        const flows = snapshot.flows.filter(flow => providerKey(flow.provider) === providerKey(provider.identity) && ['waiting', 'save_ready'].includes(flow.status));
        return <section className="gateway-channel-provider" key={providerKey(provider.identity)}>
          <div className="gateway-channel-provider-heading"><span className="gateway-channel-provider-icon codicon codicon-plug" aria-hidden="true" />
            <div className="gateway-channel-info"><h3>{provider.name}<span className="gateway-channel-count">{matching.length}</span>{provider.failure && <PanelFeedback message={provider.failure.message} />}</h3>
              <small>{provider.capabilities.length ? provider.capabilities.map(channelState).join(' · ') : channelState(provider.runtime_state)}</small></div>
            <div className="gateway-channel-actions">{provider.registration_methods.map(method => <button type="button" key={method}
              className={method === 'qr' ? 'primary' : ''} disabled={activating || !snapshot.writable_source_keys.length || (provider.runtime_state !== 'ready' && !['installed', 'stopped'].includes(provider.runtime_state))}
              onClick={() => void register(provider, method)}><span className={`codicon codicon-${method === 'qr' ? 'device-camera' : 'key'}`} aria-hidden="true" />
              {provider.runtime_state === 'ready' ? t(method === 'qr' ? 'channels.register' : 'channels.credentials')
                : t(method === 'qr' ? 'channels.enableQr' : 'channels.enableCredentials')}</button>)}</div>
          </div>
          {flows.map(flow => <div className="gateway-channel-pending" key={flow.flow_id}><span>{channelState(flow.status)}</span>
            <button className="gateway-channel-link" onClick={() => setRegistration({ provider, method: flow.registration_method, flowId: flow.flow_id })}>{t('channels.resumeAuthorization')}</button></div>)}
          {matching.map(account => <ChannelAccount {...accountProps} key={account.account_id} account={account} provider={provider}
            reveal={revealChannelAccount?.id === account.account_id ? revealChannelAccount : undefined}>
            <div className="gateway-channel-details gateway-channel-account-details" aria-label={t('channels.accountDetails')}>
              <dl><dt>{t('channels.platformIdentity')}</dt><dd>{account.platform_identity}</dd><dt>{t('channels.accountIdentity')}</dt><dd>{account.account_id}</dd>
                <dt>{t('channels.appSecret')}</dt><dd>{t(account.credentials_configured ? 'channels.secretConfigured' : 'channels.secretMissing')}</dd></dl>
            </div>
          </ChannelAccount>)}
          <details className="gateway-channel-details gateway-channel-provider-details"><summary>{t('channels.pluginSource')}</summary>
            <dl><dt>{t('channels.pluginSource')}</dt><dd>{provider.identity?.package_id} · {provider.identity?.package_version}</dd>
              <dt>Provider</dt><dd>{provider.identity?.plugin_id} / {provider.identity?.provider_id} · {channelState(provider.runtime_state)}</dd></dl>
          </details>
        </section>;
    })}
    {snapshot.writable_source_keys.length ? <details className="gateway-channel-details"><summary>{t('channels.advanced')}</summary>
      <label className="gateway-channel-fields">{t('settings.editor.managementSource')}
        <SearchDropdownField label={t('settings.editor.managementSource')} selected={source}
          items={snapshot.writable_source_keys.map(id => ({ id, label: id }))} onSelect={({ id }) => setSourceKey(id)} />
      </label></details> : null}
    {page.dialog}
  </ChannelPage>;
}
