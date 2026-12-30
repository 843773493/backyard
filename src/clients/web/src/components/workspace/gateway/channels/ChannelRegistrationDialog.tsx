import { useEffect, useRef, useState } from 'react';
import { t } from '../../../../../../shared/core/i18n/index.js';
import { changeChannelRegistration } from '../../../../api/gateway/channels.js';
import type { ChannelGatewayTarget, ChannelProviderDTO, ChannelSnapshotDTO } from '@backyard/protocol/json/gateway/v2/channels';
import { errorMessage } from '../../../../utils/errorMessage.js';
import WarmActionDialog from '../../../overlays/WarmActionDialog.js';
import { SearchDropdownField } from '../../../overlays/SearchDropdownField.js';
import { channelState } from './presentation.js';
import type { useChannelSnapshot } from './useChannelSnapshot.js';

export interface ChannelRegistration {
  provider: ChannelProviderDTO;
  method: string;
  accountId?: string;
  flowId?: string;
  release?: () => Promise<void>;
}

export default function ChannelRegistrationDialog({ selection, target, snapshot, mutate, onClose, sourceKey, onSourceChange }: {
  sourceKey: string; onSourceChange: (key: string) => void;
  selection: ChannelRegistration; target: ChannelGatewayTarget; snapshot: ChannelSnapshotDTO;
  mutate: ReturnType<typeof useChannelSnapshot>['mutate']; onClose: () => void;
}) {
  const [flowId, setFlowId] = useState(selection.flowId);
  const [busy, setBusy] = useState(false), [error, setError] = useState<string>();
  const [inputs, setInputs] = useState<Record<string, string>>({});
  const fields = selection.provider.credential_fields;
  const flow = snapshot.flows.find(item => item.flow_id === flowId);
  const initial = useRef(false);
  const credentials = selection.method === 'credentials' && !flowId;
  const retry = !!error && !flowId || !!flow && ['expired', 'rejected', 'failed', 'cancelled'].includes(flow.status);
  const begin = async () => {
    setBusy(true); setError(undefined);
    const values = Object.fromEntries(fields.flatMap(field => {
      const value = inputs[field.key] ?? '';
      const submitted = field.secret ? value : value.trim();
      return submitted ? [[field.key, submitted]] : [];
    }));
    setInputs(Object.fromEntries(fields.filter(field => !field.secret).map(field => [field.key, inputs[field.key] ?? ''])));
    try {
      const next = await mutate(signal => changeChannelRegistration({ target, action: 'begin', provider: selection.provider.identity,
        registration_method: selection.method, account_id: selection.accountId,
        credentials: selection.method === 'credentials' ? values : {} }, signal));
      setFlowId(next.flow_id);
    } catch (cause) { setError(errorMessage(cause)); }
    finally { setBusy(false); }
  };
  useEffect(() => {
    if (initial.current) return;
    initial.current = true;
    if (selection.method === 'qr' && !selection.flowId) void begin();
  }, []);
  const close = async () => {
    setBusy(true); setError(undefined);
    try {
      if (flow && ['waiting', 'save_ready'].includes(flow.status)) {
        await mutate(signal => changeChannelRegistration({ target, action: 'cancel', flow_id: flow.flow_id, credentials: {} }, signal));
      }
      await selection.release?.();
      onClose();
    } catch (cause) { setError(errorMessage(cause)); }
    finally { setBusy(false); }
  };
  return <WarmActionDialog open title={`${selection.provider.name} · ${t(selection.accountId ? 'channels.replaceCredentials' : 'channels.add')}`}
    problem={error || flow?.failure?.message} description={t(selection.accountId ? 'channels.keepConnection' : 'channels.autoConnect')} busy={busy} closeOnConfirm={false}
    confirmText={t(credentials ? 'channels.continue' : retry ? 'channels.retryAuthorization' : 'channels.save')}
    confirmDisabled={credentials ? fields.some(field => field.required && !(field.secret ? inputs[field.key] : inputs[field.key]?.trim())) : retry ? false : flow?.status !== 'save_ready' || !sourceKey}
    onClose={() => void close()} onConfirm={async () => {
      if (credentials || retry) { if (retry && selection.method === 'credentials') { setFlowId(undefined); setError(undefined); } else await begin(); return; }
      if (!flow) return;
      await mutate(signal => changeChannelRegistration({ target, action: 'save', flow_id: flow.flow_id, credentials: {},
        config: { source_key: sourceKey, expected_configuration_revision: snapshot.configuration_revision, operation_id: crypto.randomUUID() } }, signal));
      onClose();
    }}>
    <div className="gateway-channel-registration workspace-dialog-wide">
      {credentials ? <div className="gateway-channel-fields">
        {fields.map((field, index) => <label key={field.key}>{field.label}
          <input autoFocus={index === 0} required={field.required} type={field.secret ? 'password' : 'text'}
            autoComplete={field.secret ? 'new-password' : 'off'} value={inputs[field.key] ?? ''}
            onChange={event => setInputs({ ...inputs, [field.key]: event.target.value })} />
        </label>)}
      </div> : <>
        <ol className="gateway-channel-steps" aria-label={t('channels.authorizationSteps')}>
          <li data-active={flow?.status !== 'save_ready'}>{t('channels.authorize')}</li><li data-active={flow?.status === 'save_ready'}>{t('channels.saveAccount')}</li>{!selection.accountId && <li>{t('channels.startAccount')}</li>}
        </ol>
        <div className="gateway-channel-authorization" role="status">
          {busy ? <span>{t('channels.preparing')}</span> : <>
            <strong>{flow ? channelState(flow.status) : t('channels.failed')}</strong>
            {flow?.status === 'waiting' ? <>
              {flow.qr_code_data?.startsWith('data:image/') ? <img className="gateway-channel-qr" src={flow.qr_code_data} alt={t('channels.register')} /> : null}
              <p>{t('channels.qrHint')}</p>
              {flow.authorization_uri ? <a href={flow.authorization_uri} target="_blank" rel="noreferrer">{t('channels.openAuthorization')} ↗</a> : null}
              {flow.expires_at ? <small>{t('channels.expiresAt', new Date(flow.expires_at).toLocaleTimeString())}</small> : null}
            </> : null}
            {flow?.candidate ? <p className="gateway-channel-candidate"><span className="codicon codicon-account" aria-hidden="true" /> {flow.candidate.display_name || flow.candidate.platform_identity}</p> : null}
            {retry ? <p>{t('channels.retryHint')}</p> : null}
          </>}
        </div>
      </>}
      <details className="gateway-channel-details"><summary>{t('channels.advanced')}</summary>
        <label className="gateway-channel-fields">{t('settings.editor.managementSource')}
          <SearchDropdownField label={t('settings.editor.managementSource')} selected={sourceKey}
            items={snapshot.writable_source_keys.map(id => ({ id, label: id }))} onSelect={({ id }) => onSourceChange(id)} />
        </label>
      </details>
    </div>
  </WarmActionDialog>;
}
