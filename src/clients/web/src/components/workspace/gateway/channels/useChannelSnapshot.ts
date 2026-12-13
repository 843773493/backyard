import { useCallback, useEffect, useRef, useState } from 'react';
import { t } from '../../../../../../shared/core/i18n/index.js';
import { getChannelSnapshot, watchChannelSnapshot } from '../../../../api/gateway/channels.js';
import { onGatewayTokenInvalidated } from '../../../../api/http.js';
import type { ChannelGatewayTarget, ChannelSnapshotDTO } from '../../../../types/protocol_generated/boxteam/gateway/v2/channels.js';
import { errorMessage } from '../../../../utils/errorMessage.js';

/** 每个视图只持有快照镜像和订阅；连接及业务任务继续属于 Gateway。 */
export function useChannelSnapshot(target: ChannelGatewayTarget, refreshRevision = 0) {
  const [snapshot, setSnapshot] = useState<ChannelSnapshotDTO>();
  const [error, setError] = useState<string>();
  const scope = useRef<AbortController>();
  const revision = useRef<bigint>(-1n);
  const lastRefresh = useRef(refreshRevision);
  const accept = useCallback((next: ChannelSnapshotDTO) => {
    if (next.gateway_id !== target.gateway_id) throw new Error(t('channels.identityChanged'));
    const value = BigInt(next.revision);
    if (value > revision.current) { revision.current = value; setSnapshot(next); }
  }, [target.gateway_id]);
  useEffect(() => {
    const controller = new AbortController(); scope.current = controller;
    revision.current = -1n; setSnapshot(undefined); setError(undefined);
    const release = onGatewayTokenInvalidated(0, () => {
      controller.abort(); setSnapshot(undefined); setError(t('channels.identityChanged'));
    });
    void watchChannelSnapshot(target, controller.signal, next => {
      if (!controller.signal.aborted) accept(next);
    }).catch(cause => { if (!controller.signal.aborted) setError(errorMessage(cause)); });
    return () => { release(); controller.abort(); };
  }, [target.gateway_id, target.gateway_connection_id, accept]);
  useEffect(() => {
    if (lastRefresh.current === refreshRevision) return;
    lastRefresh.current = refreshRevision;
    const current = scope.current;
    if (!current || current.signal.aborted) return;
    void getChannelSnapshot(target, current.signal).then(next => {
      if (!current.signal.aborted) { accept(next); setError(undefined); }
    }).catch(cause => { if (!current.signal.aborted) setError(errorMessage(cause)); });
  }, [refreshRevision, target.gateway_id, target.gateway_connection_id, accept]);
  const mutate = useCallback(async <T extends ChannelSnapshotDTO | { snapshot: ChannelSnapshotDTO }>(operation: (signal: AbortSignal) => Promise<T>) => {
    const current = scope.current;
    if (!current || current.signal.aborted) throw new Error(t('channels.identityChanged'));
    setError(undefined);
    try {
      const next = await operation(current.signal);
      current.signal.throwIfAborted(); accept('snapshot' in next ? next.snapshot : next);
      return next;
    } catch (cause) {
      if (current.signal.aborted) throw cause;
      // 写入失败只补读原 owner，绝不重投操作或覆盖用户的表单输入。
      try {
        const next = await getChannelSnapshot(target, current.signal);
        if (!current.signal.aborted) accept(next);
      } catch (reloadError) {
        if (!current.signal.aborted) throw new AggregateError([cause, reloadError], errorMessage(cause) + '\n' + errorMessage(reloadError));
      }
      throw cause;
    }
  }, [target.gateway_id, target.gateway_connection_id, accept]);
  return { snapshot, error, mutate };
}
