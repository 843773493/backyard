import ChannelDelivery from './ChannelDelivery.js';
import TooltipButton, { TooltipText } from '../../../overlays/TooltipButton.js';
import PanelFeedback from '../../../feedback/PanelFeedback.js';
import { useEffect, useRef, useState } from 'react';
import { t } from '../../../../../../shared/core/i18n/index.js';
import { changeChannelAccount, changeChannelBinding } from '../../../../api/gateway/channels.js';
import type { ChannelAccountDTO, ChannelBindingTarget, ChannelConfigMutation, ChannelGatewayTarget, ChannelProviderDTO, ChannelSnapshotDTO } from '@backyard/protocol/json/gateway/v2/channels';
import type { GatewayWorkspace } from '../../../../types/backend.js';
import { errorMessage } from '../../../../utils/errorMessage.js';
import { useWarmConfirm } from '../../../shell/WarmConfirmProvider.js';
import type { ConnectionMenuAction } from '../GatewayConnectionsPanel.js';
import { channelState, chatKey, chatKind, shortId, type channelChats } from './presentation.js';
import type { ChannelRegistration } from './ChannelRegistrationDialog.js';
import type { useChannelSnapshot } from './useChannelSnapshot.js';

type ChatRow = ReturnType<typeof channelChats>[number];
export function ChannelChat({ chat, target, workspaces, mutate, onOpenThread }: {
  chat: ChatRow; target: ChannelGatewayTarget; workspaces: GatewayWorkspace[];
  mutate: ReturnType<typeof useChannelSnapshot>['mutate']; onOpenThread: (target: ChannelBindingTarget) => Promise<void>;
}) {
  const [busy, setBusy] = useState(false), [error, setError] = useState<string>();
  const confirm = useWarmConfirm();
  const run = async (action: () => Promise<unknown>) => {
    setBusy(true); setError(undefined);
    try { await action(); } catch (cause) { setError(errorMessage(cause)); } finally { setBusy(false); }
  };
  const [detailsOpen, setDetailsOpen] = useState(false);
  const binding = chat.binding, destination = binding?.target;
  const workspace = workspaces.find(item => item.gateway_id === destination?.gateway_id && item.workspace_id === destination?.workspace_id);
  const latest = chat.deliveries.reduce<ChatRow['deliveries'][number] | undefined>((latest, item) =>
    !latest || item.updated_at > latest.updated_at ? item : latest, undefined);
  return <div className="gateway-channel-chat" data-chat-key={chatKey(chat.identity)}>
    <div className="gateway-channel-chat-heading">
      <span className={`codicon codicon-${chat.identity.conversation_kind === 'group' ? 'organization' : 'comment-discussion'}`} aria-hidden="true" />
      {error && <PanelFeedback message={error} />}
      <strong><TooltipText tooltip={chat.name}>{chat.name}</TooltipText></strong><span className="gateway-channel-kind">{chatKind(chat.identity)}</span>
      <span className={`gateway-channel-badge ${binding ? 'is-bound' : ''}`}>{t(binding ? 'channels.bound' : 'channels.unbound')}</span>
    </div>
    {chat.preview ? <p className="gateway-channel-preview"><TooltipText tooltip={chat.preview}>{chat.sender ? `${chat.sender}: ` : ''}{chat.preview}</TooltipText></p> : null}
    {destination ? <div className="gateway-channel-destination">
      <span className="codicon codicon-link" aria-hidden="true" /><TooltipText tooltip={destination.workspace_id}>{workspace?.name || shortId(destination.workspace_id)}</TooltipText><span>/</span>
      <TooltipButton type="button" className="gateway-channel-link" disabled={busy} tooltip={`${destination.session_id} / ${destination.thread_id}`}
        onClick={() => void run(() => onOpenThread(destination))}>{t('channels.openSession')} <span aria-hidden="true">↗</span></TooltipButton>
      <button type="button" className="gateway-channel-link gateway-channel-unbind" disabled={busy} onClick={() => void run(async () => {
        if (!await confirm({ message: t('channels.unbindConfirm') })) return;
        await mutate(signal => changeChannelBinding({ target, action: 'unbind', chat: chat.identity, expected_revision: binding!.revision }, signal));
      })}>{t('channels.unbind')}</button>
    </div> : <p className="gateway-channel-hint">{t('channels.bindFromTree')}</p>}
    {latest ? <p className={`gateway-channel-delivery ${['failed', 'unknown', 'partial', 'not_received'].includes(latest.status) ? 'is-warning' : ''}`}>
      <span className={`codicon codicon-${latest.status === 'sent' ? 'check' : 'info'}`} aria-hidden="true" />
      {t('channels.latestDelivery')} · {channelState(latest.status)}
      <time dateTime={latest.updated_at}>{new Date(latest.updated_at).toLocaleTimeString()}</time>
    </p> : null}
    {latest?.status === 'unknown' ? <p className="gateway-channel-hint">{t('channels.unknownHint')}</p> : null}
    <details className="gateway-channel-details" onToggle={event => setDetailsOpen(event.currentTarget.open)}><summary>{t('channels.details')}</summary>
      <dl><dt>{t('channels.chatIdentity')}</dt><dd>{chat.identity.conversation_id}</dd>
        {destination ? <><dt>{t('channels.target')}</dt><dd>{destination.gateway_id} / {destination.workspace_id} / {destination.session_id} / {destination.thread_id}</dd></> : null}
        {chat.observedAt ? <><dt>{t('channels.lastReceived')}</dt><dd>{new Date(chat.observedAt).toLocaleString()}</dd></> : null}
      </dl>
      {detailsOpen && chat.deliveries.map(delivery => <ChannelDelivery key={delivery.operation_id}
        delivery={delivery} target={target} onOpenThread={owner => void run(() => onOpenThread(owner))} />)}
    </details>
  </div>;
}

export default function ChannelAccount({ account, provider, chats, target, snapshot, workspaces, config, mutate, onRegister, onShowActions, onOpenThread, filtering, onOpenAccount, reveal }: {
  onOpenAccount?: (id: string) => void; reveal?: { id: string };
  filtering: boolean; account: ChannelAccountDTO; provider?: ChannelProviderDTO; chats: ChatRow[]; target: ChannelGatewayTarget; snapshot: ChannelSnapshotDTO;
  workspaces: GatewayWorkspace[]; config: () => ChannelConfigMutation; mutate: ReturnType<typeof useChannelSnapshot>['mutate'];
  onRegister: (selection: ChannelRegistration) => void; onShowActions: (anchor: HTMLElement, actions: ConnectionMenuAction[]) => void;
  onOpenThread: (target: ChannelBindingTarget) => Promise<void>;
}) {
  const [busy, setBusy] = useState(false), [error, setError] = useState<string>();
  const confirm = useWarmConfirm();
  const [expanded, setExpanded] = useState(!!onOpenAccount);
  const heading = useRef<HTMLButtonElement>(null);
  useEffect(() => {
    if (!reveal) return;
    setExpanded(true);
    heading.current?.focus();
    heading.current?.scrollIntoView({ block: 'nearest' });
  }, [reveal]);
  const active = account.connect_enabled;
  const writable = snapshot.writable_source_keys.length > 0;
  const transitioning = account.connection_state === 'stopping';
  const run = async (action: 'start' | 'stop' | 'delete') => {
    setBusy(true); setError(undefined);
    try {
      if (action === 'delete' && !await confirm({ message: t('channels.deleteConfirm'), danger: true })) return;
      await mutate(signal => changeChannelAccount({ target, action, account_id: account.account_id,
        expected_account_revision: account.revision, config: config() }, signal));
    } catch (cause) { setError(errorMessage(cause)); } finally { setBusy(false); }
  };
  return <article className="gateway-channel-account" data-account-id={account.account_id} aria-busy={busy}>
    <div className="gateway-channel-account-heading">
      <button ref={heading} type="button" className="gateway-channel-account-expand" aria-expanded={expanded} onClick={() => setExpanded(value => !value)}>
        <span className={`codicon codicon-chevron-${expanded ? 'down' : 'right'}`} aria-hidden="true" />
        <span className="gateway-channel-avatar codicon codicon-account" aria-hidden="true" />
        <span className="gateway-channel-info"><strong>{account.display_name || account.platform_identity}</strong>
          {onOpenAccount && <small>{provider?.name}</small>}</span>
      </button>
      <span className={`gateway-status gateway-channel-status ${account.connection_state === 'connected' ? 'is-connected' : ''}`}>{channelState(account.connection_state)}</span>
      <div className="gateway-channel-actions">
        {(error || account.failure) && <PanelFeedback message={[error, account.failure?.message].filter(Boolean).join("\n")} />}
        <button type="button" disabled={busy || transitioning || !writable || !active && account.connection_state === 'unavailable'}
          onClick={() => void run(active ? 'stop' : 'start')}>{t(active ? 'channels.stop' : 'channels.start')}</button>
        {onOpenAccount && <button type="button" className="gateway-channel-icon-button" aria-label={t('channels.accountSettings')}
          onClick={() => onOpenAccount(account.account_id)}><span className="codicon codicon-settings-gear" aria-hidden="true" /></button>}
        <button type="button" className="gateway-channel-icon-button" aria-label={t('channels.accountActions')} disabled={busy}
          onClick={event => onShowActions(event.currentTarget, [
            { id: 'credentials', label: t('channels.replaceCredentials'), enabled: writable && provider?.runtime_state === 'ready' && provider.registration_methods.includes('credentials'),
              run: () => { if (provider) onRegister({ provider, method: 'credentials', accountId: account.account_id }); } },
            { id: 'delete', label: t('channels.delete'), enabled: writable, run: () => run('delete') },
          ])}><span className="codicon codicon-ellipsis" aria-hidden="true" /></button>
      </div>
    </div>
    {expanded && (onOpenAccount ? chats.length ? <div className="gateway-channel-chat-list">{chats.map(chat => <ChannelChat key={chatKey(chat.identity)} chat={chat}
      target={target} workspaces={workspaces} mutate={mutate} onOpenThread={onOpenThread} />)}</div>
      : !filtering && <p className="gateway-channel-hint gateway-channel-discovery-hint">{t(active ? 'channels.discoverHint' : 'channels.startHint')}</p> :
    <div className="gateway-channel-details gateway-channel-account-details" aria-label={t('channels.accountDetails')}>
      <dl><dt>{t('channels.platformIdentity')}</dt><dd>{account.platform_identity}</dd><dt>{t('channels.accountIdentity')}</dt><dd>{account.account_id}</dd>
        <dt>{t('channels.appSecret')}</dt><dd>{t(account.credentials_configured ? 'channels.secretConfigured' : 'channels.secretMissing')}</dd></dl>
    </div>)}
  </article>;
}
