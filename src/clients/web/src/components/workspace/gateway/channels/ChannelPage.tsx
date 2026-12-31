import { useState, type ReactNode } from 'react';
import type { ChannelGatewayTarget, ChannelSnapshotDTO } from '@backyard/protocol/json/gateway/v2/channels';
import { t } from '../../../../../../shared/core/i18n/index.js';
import PanelFeedback from '../../../feedback/PanelFeedback.js';
import ListFeedback from '../../../feedback/ListFeedback.js';
import type { ConnectionMenuAction } from '../GatewayConnectionsPanel.js';
import ChannelRegistrationDialog, { type ChannelRegistration } from './ChannelRegistrationDialog.js';
import { useChannelSnapshot } from './useChannelSnapshot.js';

export interface ChannelPageProps {
  target: ChannelGatewayTarget;
  revision: number;
  onShowActions: (anchor: HTMLElement, actions: ConnectionMenuAction[]) => void;
}

export function useChannelPage({ target, revision, onShowActions }: ChannelPageProps) {
  const { snapshot, error, reading, retry, mutate } = useChannelSnapshot(target, revision);
  const [sourceKey, setSourceKey] = useState('');
  const [registration, setRegistration] = useState<ChannelRegistration>();
  if (!snapshot) return { pending: (
    <div className="gateway-channels" aria-label={t('channels.title')}>
      {error ? <ListFeedback kind="error" message={error} retry={retry} retrying={reading} /> : <ListFeedback kind="loading" message={t('channels.loading')} />}
    </div>
  ) };
  const source = snapshot.writable_source_keys.includes(sourceKey) ? sourceKey : snapshot.writable_source_keys[0] ?? '';
  const config = () => {
    if (!source) throw new Error(t('plugins.sourceReadOnly', 'Gateway'));
    return { source_key: source, expected_configuration_revision: snapshot.configuration_revision, operation_id: crypto.randomUUID() };
  };
  const dialog = registration && <ChannelRegistrationDialog selection={registration} sourceKey={source}
    onSourceChange={setSourceKey} target={target} snapshot={snapshot} mutate={mutate} onClose={() => setRegistration(undefined)} />;
  const feedback = error && <PanelFeedback message={error} retry={retry} retrying={reading} />;
  return { snapshot, error, source, setSourceKey, setRegistration, dialog, feedback,
    accountProps: { snapshot, target, mutate, config, onRegister: setRegistration, onShowActions } };
}

export function ChannelPage({ snapshot, className, toolbar, children }: {
  snapshot: ChannelSnapshotDTO; className: string; toolbar: ReactNode; children: ReactNode;
}) {
  return <div className={`gateway-channels ${className}`} aria-label={t('channels.title')} data-channel-revision={snapshot.revision}>
    <div className="gateway-channel-toolbar">{toolbar}</div>
    {children}
  </div>;
}
