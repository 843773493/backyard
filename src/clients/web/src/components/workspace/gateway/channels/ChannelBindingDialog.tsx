import PanelFeedback from '../../../feedback/PanelFeedback.js';
import ListFeedback from '../../../feedback/ListFeedback.js';
import { useState } from 'react';
import { t } from '../../../../../../shared/core/i18n/index.js';
import { changeChannelBinding } from '../../../../api/gateway/channels.js';
import type { GatewayWorkspaceRequestTarget } from '../../../../api/workspaceIdentity.js';
import type { ChannelChatIdentity } from '../../../../types/protocol_generated/backyard/gateway/v2/channels.js';
import WarmActionDialog from '../../../overlays/WarmActionDialog.js';
import { useChannelSnapshot } from './useChannelSnapshot.js';
import { channelChats, chatKey, chatKind, shortId } from './presentation.js';

/** 目标由右键节点冻结；选中时冻结 CAS 修订，推送不会替用户重新确认改绑。 */
export default function ChannelBindingDialog({ target, onClose }: {
  target: GatewayWorkspaceRequestTarget & { session_id: string; thread_id?: string; sessionTitle?: string; workspaceName?: string };
  onClose: () => void;
}) {
  const gateway = { gateway_id: target.gateway_id, gateway_connection_id: target.gateway_connection_id };
  const { snapshot, error, mutate, retry, reading } = useChannelSnapshot(gateway);
  const [selected, setSelected] = useState<{ chat: ChannelChatIdentity; revision: number }>();
  const [query, setQuery] = useState('');
  const search = query.trim().toLocaleLowerCase();
  const candidates = snapshot ? channelChats(snapshot).filter(chat => !search || [chat.name, chat.identity.conversation_id, chat.preview].some(value => value.toLocaleLowerCase().includes(search))) : [];
  return <WarmActionDialog open title={t('channels.bindTitle')} description={t('channels.bindHint')}
    confirmText={t('channels.confirmBind')} confirmDisabled={!selected || !snapshot} onClose={onClose} onConfirm={async () => {
      if (!selected) return;
      await mutate(signal => changeChannelBinding({ target: gateway, action: 'bind', chat: selected.chat,
        binding_target: { gateway_id: target.gateway_id, workspace_id: target.workspace_id,
          session_id: target.session_id, thread_id: target.thread_id ?? '' }, expected_revision: selected.revision }, signal));
    }}>
    <div className="gateway-channel-binding workspace-dialog-wide">
      <div className="gateway-channel-bind-target"><span className="codicon codicon-comment-discussion" aria-hidden="true" />
        <div><small>{t('channels.bindTo')}</small><strong>{target.sessionTitle || shortId(target.session_id)}</strong>
          <small>{target.workspaceName || shortId(target.workspace_id)}</small></div>
        {snapshot && error && <PanelFeedback message={error} retry={retry} retrying={reading} />}
      </div>
      {!snapshot ? error ? <ListFeedback kind="error" message={error} retry={retry} retrying={reading} />
        : <ListFeedback kind="loading" message={t('channels.loading')} /> : !snapshot.chats.length && !snapshot.bindings.length ? <p>{t('channels.noChats')}</p> : <>
        <input className="gateway-channel-binding-search" type="search" aria-label={t('channels.search')} placeholder={t('channels.search')} value={query} onChange={event => setQuery(event.target.value)} />
        {!candidates.length ? <p>{t('channels.noMatches')}</p> : null}
        <div className="gateway-channel-binding-list">{candidates.map(chat => {
          const key = chatKey(chat.identity);
          const account = snapshot.accounts.find(item => item.account_id === chat.identity.account_id);
          return <label key={key}><input type="radio" name="channel-chat" value={key} checked={!!selected && chatKey(selected.chat) === key}
            readOnly onClick={() => setSelected({ chat: chat.identity, revision: chat.binding?.revision ?? 0 })} />
            <span><strong>{chat.name}</strong><small>{chatKind(chat.identity)} · {account?.display_name || shortId(chat.identity.account_id)}</small>
              <small className={chat.binding ? 'gateway-channel-rebind-warning' : ''}>{chat.binding ? t('channels.rebindWarning') : t('channels.unbound')}</small>
              {chat.preview ? <small className="gateway-channel-preview">{chat.preview}</small> : null}
              {chat.binding?.target ? <details className="gateway-channel-details" onClick={event => event.stopPropagation()}><summary>{t('channels.currentTarget')}</summary>
                <code>{chat.binding.target.workspace_id} / {chat.binding.target.session_id} / {chat.binding.target.thread_id}</code></details> : null}
            </span>
          </label>;
        })}</div>
      </>}
    </div>
  </WarmActionDialog>;
}
