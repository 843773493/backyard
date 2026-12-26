import { useEffect, useState } from 'react';
import type { ProviderUsageDTO } from '@backyard/protocol/json/gateway/v2/provider_usage';
import { t } from '../../../shared/core/i18n/index.js';
import { onConnectionInvalidated } from '../api/gateway/connectionDirectory';
import { onGatewayTokenInvalidated } from '../api/http';
import { readProviderUsage, watchProviderUsage, type UsageFilter } from '../api/providerUsage';
import type { GatewayRequestTarget } from '../api/workspaceIdentity';
import { errorMessage } from '../utils/errorMessage';

export function useProviderUsage(target: GatewayRequestTarget | undefined, filter: UsageFilter, preview = false) {
  const gateway_id = target?.gateway_id;
  const gateway_connection_id = target?.gateway_connection_id;
  const [retry, setRetry] = useState(0);
  const route = JSON.stringify([gateway_id, gateway_connection_id, retry]);
  const [observation, setObservation] = useState<{ route: string; revision?: string; error?: string }>();
  const [result, setResult] = useState<{ key: string; data?: ProviderUsageDTO; error?: string }>();
  useEffect(() => {
    if (!gateway_id) return;
    const current = { gateway_id, gateway_connection_id };
    const controller = new AbortController();
    let timer: ReturnType<typeof setTimeout> | undefined;
    let connected = false;
    const invalidate = () => {
      controller.abort();
      clearTimeout(timer);
      setObservation({ route, error: t('workbench.managementTarget.accessChanged') });
    };
    const release = onConnectionInvalidated(0, current, invalidate);
    const releaseAuth = onGatewayTokenInvalidated(0, reason => { if (reason !== 'refresh') invalidate(); });
    void watchProviderUsage(current, controller.signal, revision => {
      if (!revision) {
        clearTimeout(timer);
        setResult(undefined);
        connected = false;
        setObservation({ route, error: t('usage.disconnected') });
      } else {
        clearTimeout(timer);
        const update = () => setObservation({ route, revision });
        if (connected) timer = setTimeout(update, 120);
        else update();
        connected = true;
      }
    }).catch(error => {
      clearTimeout(timer);
      if (!controller.signal.aborted) setObservation({ route, error: errorMessage(error) });
    });
    return () => { clearTimeout(timer); controller.abort(); release(); releaseAuth(); };
  }, [route]);
  const active = observation?.route === route ? observation : undefined;
  const revision = active?.revision;
  const key = JSON.stringify([route, filter, preview]);
  const valid = Boolean(filter.start_day && filter.end_day && filter.start_day <= filter.end_day);
  useEffect(() => {
    if (!gateway_id || !revision || !valid) return;
    const controller = new AbortController();
    void readProviderUsage({ gateway_id, gateway_connection_id }, filter, preview, controller.signal)
      .then(data => { if (!controller.signal.aborted) setResult({ key, data }); },
        error => { if (!controller.signal.aborted) setResult({ key, error: errorMessage(error) }); });
    return () => controller.abort();
  }, [key, revision]);
  const current = result?.key === key && revision ? result : undefined;
  return { data: current?.data, error: !valid ? t('usage.invalidDates') : active?.error ?? current?.error,
    refresh: () => setRetry(value => value + 1) };
}
