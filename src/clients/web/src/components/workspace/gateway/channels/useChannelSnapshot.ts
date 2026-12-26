import { useCallback, useEffect, useRef, useState } from 'react';
import { t } from '../../../../../../shared/core/i18n/index.js';
import { getChannelSnapshot, watchChannelSnapshot } from '../../../../api/gateway/channels.js';
import { onGatewayTokenInvalidated } from '../../../../api/http.js';
import type { ChannelGatewayTarget, ChannelSnapshotDTO } from '@backyard/protocol/json/gateway/v2/channels';
import { errorMessage } from '../../../../utils/errorMessage.js';

type ChannelObservation = { controller: AbortController; observe: () => void; failed: boolean; read: number };

/** 每个视图只持有快照镜像和订阅；连接及业务任务继续属于 Gateway。 */
export function useChannelSnapshot(target: ChannelGatewayTarget, refreshRevision = 0) {
  const [snapshot, setSnapshot] = useState<ChannelSnapshotDTO>();
  const [error, setError] = useState<string>();
  const [reading, setReading] = useState(false);
  const scope = useRef<ChannelObservation>();
  const revision = useRef<bigint>(-1n);
  const lastRefresh = useRef(refreshRevision);
  const accept = useCallback((next: ChannelSnapshotDTO) => {
    if (next.gateway_id !== target.gateway_id) throw new Error(t('channels.identityChanged'));
    const value = BigInt(next.revision);
    if (value > revision.current) { revision.current = value; setSnapshot(next); }
  }, [target.gateway_id]);
  useEffect(() => {
    const controller = new AbortController();
    const current: ChannelObservation = { controller, failed: false, read: 0, observe() {
      current.failed = false;
      void watchChannelSnapshot(target, controller.signal, next => {
        if (!controller.signal.aborted) { accept(next); setError(undefined); }
      }, cause => {
        if (!controller.signal.aborted) setError(errorMessage(cause));
      }).catch(cause => {
        if (controller.signal.aborted) return;
        current.failed = true;
        setError(errorMessage(cause));
      });
    } };
    scope.current = current;
    revision.current = -1n; setSnapshot(undefined); setError(undefined); setReading(false);
    const release = onGatewayTokenInvalidated(0, () => {
      controller.abort(); setSnapshot(undefined); setError(t('channels.identityChanged')); setReading(false);
    });
    current.observe();
    return () => { release(); controller.abort(); };
  }, [target.gateway_id, target.gateway_connection_id, accept]);
  const refresh = useCallback(async () => {
    const current = scope.current;
    if (!current || current.controller.signal.aborted) return;
    const { signal } = current.controller;
    const read = ++current.read;
    const latest = () => !signal.aborted && read === current.read;
    setReading(true);
    try {
      const next = await getChannelSnapshot(target, signal);
      if (!latest()) return;
      accept(next); setError(undefined);
      if (current.failed) current.observe();
    } catch (cause) {
      if (latest()) setError(errorMessage(cause));
    } finally {
      if (latest()) setReading(false);
    }
  }, [target.gateway_id, target.gateway_connection_id, accept]);
  useEffect(() => {
    if (lastRefresh.current === refreshRevision) return;
    lastRefresh.current = refreshRevision;
    void refresh();
  }, [refreshRevision, refresh]);
  const mutate = useCallback(async <T extends ChannelSnapshotDTO | { snapshot: ChannelSnapshotDTO }>(operation: (signal: AbortSignal) => Promise<T>) => {
    const current = scope.current?.controller;
    if (!current || current.signal.aborted) throw new Error(t('channels.identityChanged'));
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
  return { snapshot, error, reading, retry: scope.current?.controller.signal.aborted ? undefined : refresh, mutate };
}
