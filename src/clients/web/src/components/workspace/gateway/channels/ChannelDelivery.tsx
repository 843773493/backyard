import { useEffect, useRef, useState } from 'react';
import type { ChannelBindingTarget, ChannelDeliveryDTO, ChannelGatewayTarget } from '@backyard/protocol/json/gateway/v2/channels';
import { t } from '../../../../../../shared/core/i18n/index.js';
import type { ObservationFailure } from '../../../../api/stream/realtime.js';
import { observeThreadExecution } from '../../../../api/jobs.js';
import { queryMessageSubmission } from '../../../../api/session/sessionMessages.js';
import { workspaceRequestKey } from '../../../../api/workspaceIdentity.js';
import type { ComposerInputAccepted } from '../../../../types/backend.js';
import { errorMessage } from '../../../../utils/errorMessage.js';
import PanelFeedback from '../../../feedback/PanelFeedback.js';
import { taskLabel } from '../../persistentTasks/taskPresentation.js';
import { channelState } from './presentation.js';

function ThreadReceipt({ owner, operationId, connectionId }: {
  owner: ChannelBindingTarget; operationId: string; connectionId?: string;
}) {
  const [receipt, setReceipt] = useState<ComposerInputAccepted | null>();
  const [error, setError] = useState<string>();
  const retry = useRef<() => Promise<void>>();
  const [failure, setFailure] = useState<ObservationFailure>();
  const [disconnected, setDisconnected] = useState(false);
  const workspaceKey = workspaceRequestKey({ ...owner, gateway_connection_id: connectionId });
  const { session_id: sessionId, thread_id: threadId } = owner;
  useEffect(() => {
    const controller = new AbortController();
    const { signal } = controller;
    let reading = false, changed = false;
    const failed = (cause: unknown) => { if (!signal.aborted) setError(errorMessage(cause)); };
    // 控制和队列事件只触发原操作对账，不从队列消失或其他执行的终态推断结果。
    const refresh = async () => {
      if (signal.aborted) return;
      if (reading) { changed = true; return; }
      reading = true;
      do {
        changed = false;
        try {
          const result = await queryMessageSubmission(0, { workspaceKey, sessionId, threadId }, operationId, signal);
          if (signal.aborted) return;
          const next = result.accepted;
          setReceipt(previous => previous && (!next || previous.revision > next.revision) ? previous : next ?? null);
          setError(undefined);
          if ((next?.execution_outcome && next.execution_outcome !== 'unknown') || next?.disposition === 'withdrawn' || next?.disposition === 'not_applied') controller.abort();
        } catch (cause) { failed(cause); }
      } while (changed && !signal.aborted);
      reading = false;
    };
    retry.current = refresh;
    void observeThreadExecution(0, workspaceKey, sessionId, threadId, {
      control: () => { setDisconnected(false); void refresh(); }, pending: refresh,
      disconnected: () => setDisconnected(true), failure: setFailure,
    }, signal).catch(failed);
    return () => controller.abort();
  }, [workspaceKey, sessionId, threadId, operationId]);
  return <>
    {failure ? <PanelFeedback message={failure.message} retry={failure.retry} />
      : disconnected && <span>{t('channels.receiptDisconnected')}</span>}
    {error && <PanelFeedback message={error} retry={() => void retry.current?.()} />}
    {!receipt ? !error && <span>{t(receipt === null ? 'channels.unknown' : 'channels.loading')}</span> :
      <dl data-receipt-operation={operationId}>
        <dt>{t('channels.inbound')}</dt><dd>{channelState('accepted')} · {taskLabel(receipt.disposition)}</dd>
        {receipt.turn_id && <><dt>Turn</dt><dd>{receipt.turn_id}</dd></>}
        {receipt.execution_id && <><dt>Execution</dt><dd>{receipt.execution_id}</dd></>}
        {receipt.assembly_id && <><dt>{t('channels.firstAssembly')}</dt><dd>{receipt.assembly_id}</dd></>}
        {receipt.model_call_id && <><dt>{t('tasks.history.modelCall')}</dt><dd>{receipt.model_call_id}</dd></>}
        {receipt.model_dispatch_state && <><dt>Provider</dt><dd>{taskLabel(receipt.model_dispatch_state)}</dd></>}
        {receipt.execution_outcome && <><dt>{t('channels.executionOutcome')}</dt><dd>{taskLabel(receipt.execution_outcome)}</dd></>}
      </dl>}
  </>;
}

export default function ChannelDelivery({ delivery, target, onOpenThread }: {
  delivery: ChannelDeliveryDTO; target: ChannelGatewayTarget; onOpenThread: (owner: ChannelBindingTarget) => void;
}) {
  const [open, setOpen] = useState(false);
  const owner = delivery.target;
  const inbound = delivery.direction === 'inbound';
  return <details className="gateway-channel-delivery-detail" data-direction={delivery.direction}
    onToggle={event => setOpen(event.currentTarget.open)}>
    <summary>{t(inbound ? 'channels.inbound' : 'channels.outbound')} · {channelState(delivery.status)}
      {!inbound && ' · ' + delivery.sent_segments + '/' + delivery.total_segments} · {new Date(delivery.updated_at).toLocaleString()}</summary>
    {delivery.failure && <p className="gateway-channel-error">{delivery.failure.message}</p>}
    <dl>
      <dt>Operation</dt><dd>{delivery.operation_id}</dd>
      {delivery.source_message_id && <><dt>{t('channels.sourceMessage')}</dt><dd>{delivery.source_message_id}</dd></>}
      {delivery.platform_message_ids.length > 0 && <><dt>{t('channels.platformReceipt')}</dt><dd>{delivery.platform_message_ids.join(' · ')}</dd></>}
      {owner && <><dt>{t('channels.target')} #{delivery.binding_revision}</dt><dd>
        <button className="gateway-channel-link" onClick={() => onOpenThread(owner)}>{owner.workspace_id} / {owner.session_id} / {owner.thread_id}</button>
      </dd></>}
    </dl>
    {open && inbound && owner && ['accepted', 'unknown'].includes(delivery.status) &&
      <ThreadReceipt key={JSON.stringify([owner, target.gateway_connection_id, delivery.operation_id])} owner={owner} operationId={delivery.operation_id} connectionId={target.gateway_connection_id} />}
  </details>;
}
