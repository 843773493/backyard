import { useEffect, useState } from 'react';
import type { ModelTestHistoryItemDTO, ToolTestHistoryRunDTO } from '@backyard/protocol/json/workspace/v2/public';
import { t } from '../../../../shared/core/i18n/index.js';
import { modelTestHistory } from '../../api/configSources.js';
import { toolTestHistory } from '../../api/toolTesting.js';
import type { GatewayWorkspaceRequestTarget } from '../../api/workspaceIdentity.js';
import { errorSummary } from '../../utils/errorMessage.js';

type Source = { providerId: string; modelId: string; testing: boolean } | { port: number; toolName: string };
type Entry = ModelTestHistoryItemDTO | ToolTestHistoryRunDTO;

function statusLabel(status: string) {
  switch (status) {
    case 'passed': case 'failed': case 'cancelled': case 'running': return t(`configuration.probe.status.${status}`);
    case 'completed': return t('chat.activity.completed');
    case 'queued': return t('composer.tools.testQueued');
    default: return t('composer.tools.testUnconfirmed');
  }
}

function renderEntry(entry: Entry) {
  if ('operation_id' in entry) {
    return <li key={entry.operation_id}>
      {new Date(entry.started_at).toLocaleString()} · {statusLabel(entry.status)} · {t('configuration.history.requests', entry.attempts)}
      <div>{t('configuration.history.timing', entry.first_text_ms ?? '—', entry.duration_ms ?? '—')}</div>
      {entry.incomplete && <small>{t('configuration.history.incomplete')}</small>}
    </li>;
  }
  return <li key={entry.run_id}>
    {entry.created_at && new Date(entry.created_at).toLocaleString()} · {statusLabel(entry.status)}
    {entry.models.map(({ model_ref, status, completed, passed, success_rate }) => {
      const label = `${model_ref?.provider_id}/${model_ref?.model_id}`;
      return <div key={label}>{label} · {statusLabel(status)} · {success_rate == null
        ? t('composer.tools.noResults') : t('configuration.history.passRate', passed, completed, success_rate)}</div>;
    })}
  </li>;
}

/** 展开时只读原工作区，关闭后释放结果和请求。 */
export default function TestHistory({ target, source }: { target: GatewayWorkspaceRequestTarget; source: Source }) {
  const [open, setOpen] = useState(false);
  const [items, setItems] = useState<Entry[]>();
  const [error, setError] = useState<string>();
  const testing = 'testing' in source && source.testing;
  useEffect(() => {
    setItems(undefined);
    setError(undefined);
    if (!open || testing) return;
    const controller = new AbortController();
    const { signal } = controller;
    const history = 'toolName' in source
      ? toolTestHistory(source.port, target, source.toolName, signal)
      : modelTestHistory(target, source.providerId, source.modelId, signal);
    void history.then(result => {
      if (!signal.aborted) setItems(result.items);
    }).catch(cause => {
      if (!signal.aborted) setError(errorSummary(cause));
    });
    return () => controller.abort();
  }, [open, testing]);

  return <details className="configuration-test-history" onToggle={event => setOpen(event.currentTarget.open)}>
    <summary>{t('configuration.history.title')}</summary>
    {open && (error ? <p role="alert">{error}</p> : items?.length ? <ol>{items.map(renderEntry)}</ol>
      : <p role="status">{t(testing ? 'configuration.probe.status.running' : items ? 'configuration.history.empty' : 'configuration.history.loading')}</p>)}
  </details>;
}
