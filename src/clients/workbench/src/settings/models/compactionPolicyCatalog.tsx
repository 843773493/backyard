import { useEffect, useMemo, useRef, useState } from 'react';
import { formatNumber, t } from '../../../../shared/core/i18n/index.js';
import {
  adoptCompactionCatalog,
  fetchCompactionCatalog,
  getCompactionCatalogStatus,
  previewCompactionCatalog,
  restoreBuiltinCompactionCatalog,
  type CompactionCatalogFetch,
  type CompactionCatalogPreview,
  type CompactionCatalogStatus,
} from '../../../../web/src/api/compactionPolicy.js';
import { watchConfigChanges } from '../../../../web/src/api/configSources.js';
import type { GatewayWorkspaceRequestTarget } from '../../../../web/src/api/workspaceIdentity.js';
import { errorMessage } from '../../../../web/src/utils/errorMessage.js';

type Operation = 'fetch' | 'preview' | 'adopt' | 'restore';
type Props = { target: GatewayWorkspaceRequestTarget };

const percent = (value: number) => formatNumber(value, {
  style: 'percent', maximumFractionDigits: 2,
});

/** 工作区目录状态只读后端权威值；获取、预览和采用保持三个独立动作。 */
export function CompactionPolicyCatalog({ target }: Props) {
  const route = useMemo(() => ({ ...target }), [target.gateway_id, target.workspace_id, target.gateway_connection_id]);
  const lifetime = useRef<AbortController | undefined>(undefined);
  const [status, setStatus] = useState<CompactionCatalogStatus>();
  const [fetched, setFetched] = useState<CompactionCatalogFetch>();
  const [preview, setPreview] = useState<CompactionCatalogPreview>();
  const [sourceId, setSourceId] = useState('');
  const [operation, setOperation] = useState<Operation>();
  const [failure, setFailure] = useState<string>();

  useEffect(() => {
    const controller = new AbortController();
    lifetime.current = controller;
    let connected = false;
    const read = async () => {
      try {
        const current = await getCompactionCatalogStatus(0, route, controller.signal);
        if (!controller.signal.aborted) {
          setStatus(current);
          setFailure(undefined);
          setSourceId(value => current.trusted_source_ids.includes(value)
            ? value : current.trusted_source_ids[0] ?? '');
        }
      } catch (error) {
        if (!controller.signal.aborted) setFailure(errorMessage(error));
      }
    };
    setStatus(undefined); setFetched(undefined); setPreview(undefined); setOperation(undefined); setFailure(undefined);
    void read();
    void watchConfigChanges(route, controller.signal, event => {
      if (event && !event.changed_paths.includes('/context/compaction')) return;
      if (!event && !connected) { connected = true; return; }
      setFetched(undefined); setPreview(undefined);
      void read();
    }).catch(error => {
      if (!controller.signal.aborted) setFailure(errorMessage(error));
    });
    return () => {
      controller.abort();
      if (lifetime.current === controller) lifetime.current = undefined;
    };
  }, [route]);

  const refreshAfterFailure = async (signal: AbortSignal, message: string) => {
    try {
      const current = await getCompactionCatalogStatus(0, route, signal);
      if (!signal.aborted) setStatus(current);
    } catch (error) {
      if (!signal.aborted) setFailure(t('compaction.catalog.operationAndRefreshFailed', message, errorMessage(error)));
    }
  };
  const run = (kind: Operation, action: (signal: AbortSignal) => Promise<void>) => {
    const signal = lifetime.current?.signal;
    if (!signal || signal.aborted || operation) return;
    setOperation(kind); setFailure(undefined);
    void action(signal).catch(async error => {
      if (signal.aborted) return;
      const message = errorMessage(error);
      setFailure(message);
      setFetched(undefined); setPreview(undefined);
      await refreshAfterFailure(signal, message);
    }).finally(() => {
      if (!signal.aborted) setOperation(undefined);
    });
  };
  const fetchCatalog = () => run('fetch', async signal => {
    const result = await fetchCompactionCatalog(0, route, sourceId, signal);
    if (signal.aborted) return;
    setFetched(result); setPreview(undefined);
  });
  const previewCatalog = () => run('preview', async signal => {
    if (!fetched) return;
    const result = await previewCompactionCatalog(0, route, fetched.preview_id, signal);
    if (signal.aborted) return;
    setPreview(result);
  });
  const adoptCatalog = () => run('adopt', async signal => {
    if (!preview) return;
    const result = await adoptCompactionCatalog(0, route, preview, signal);
    if (signal.aborted) return;
    setStatus(result.status); setFetched(undefined); setPreview(undefined);
  });
  const restoreCatalog = () => run('restore', async signal => {
    const result = await restoreBuiltinCompactionCatalog(0, route, signal);
    if (signal.aborted) return;
    setStatus(result.status); setFetched(undefined); setPreview(undefined);
  });

  const busy = operation !== undefined;
  return <section className="compaction-policy-catalog" aria-labelledby="compaction-policy-catalog-title">
    <div className="compaction-policy-catalog-heading">
      <div>
        <h3 id="compaction-policy-catalog-title">{t('compaction.catalog.title')}</h3>
        <p>{t('compaction.catalog.description')}</p>
      </div>
      {status && <div className="compaction-policy-catalog-actions">
        <button type="button" disabled={busy || !status.remote_available || !sourceId} onClick={fetchCatalog}>
          {t(operation === 'fetch' ? 'compaction.catalog.fetching' : 'compaction.catalog.fetch')}
        </button>
        <button type="button" disabled={busy || !fetched} onClick={previewCatalog}>
          {t(operation === 'preview' ? 'compaction.catalog.previewing' : 'compaction.catalog.preview')}
        </button>
        <button className="primary" type="button" disabled={busy || !preview} onClick={adoptCatalog}>
          {t(operation === 'adopt' ? 'compaction.catalog.adopting' : 'compaction.catalog.adopt')}
        </button>
        <button type="button" disabled={busy || status.state.source === 'builtin'} onClick={restoreCatalog}>
          {t(operation === 'restore' ? 'compaction.catalog.restoring' : 'compaction.catalog.restore')}
        </button>
      </div>}
    </div>

    {!status && !failure && <p role="status">{t('compaction.catalog.loading')}</p>}
    {failure && <p className="bt-error-notice" role="alert">{failure}</p>}
    {status && <>
      <dl className="compaction-policy-catalog-status">
        <div><dt>{t('compaction.catalog.source')}</dt><dd>{t(status.state.source === 'builtin'
          ? 'compaction.catalog.sourceBuiltin' : 'compaction.catalog.sourceRemote')} <code>{status.state.source_id}</code></dd></div>
        <div><dt>{t('compaction.catalog.revision')}</dt><dd><code>{status.state.revision}</code></dd></div>
        <div><dt>{t('compaction.catalog.generation')}</dt><dd>{status.state.generation}</dd></div>
        <div><dt>{t('compaction.catalog.explicitApply')}</dt><dd>{status.explicit_apply_fraction === undefined
          ? t('compaction.catalog.notConfigured') : percent(status.explicit_apply_fraction)}</dd></div>
        <div><dt>{t('compaction.catalog.verifiableEndpoints')}</dt><dd>{status.verifiable_endpoint_count}</dd></div>
        <div><dt>{t('compaction.catalog.matchCount')}</dt><dd>{preview ? preview.matches.length : '—'}</dd></div>
      </dl>
      <p className="compaction-policy-catalog-priority">{t(status.explicit_apply_fraction === undefined
        ? 'compaction.catalog.catalogApplyHint' : 'compaction.catalog.explicitApplyPriority')}</p>
      {!status.remote_available
        ? <p className="compaction-policy-catalog-offline" role="status">{t('compaction.catalog.remoteUnavailable')}</p>
        : <label className="compaction-policy-catalog-source">{t('compaction.catalog.trustedSource')}
            <select disabled={busy} value={sourceId} onChange={event => {
              setSourceId(event.target.value); setFetched(undefined); setPreview(undefined);
            }}>
              {status.trusted_source_ids.map(id => <option key={id} value={id}>{id}</option>)}
            </select>
          </label>}
    </>}

    {fetched && !preview && <p className="compaction-policy-catalog-stage" role="status">
      {t('compaction.catalog.fetched', fetched.revision)}
    </p>}
    {preview && <div className="compaction-policy-catalog-preview">
      <div className="compaction-policy-catalog-preview-heading">
        <h4>{t('compaction.catalog.previewTitle')}</h4>
        <span>{t('compaction.catalog.previewRevision', preview.revision)}</span>
      </div>
      {!preview.matches.length ? <p role="status">{t('compaction.catalog.noMatches')}</p>
        : <div className="compaction-policy-catalog-table-wrap"><table>
            <thead><tr>
              <th>{t('compaction.catalog.endpoint')}</th>
              <th>{t('compaction.catalog.prepare')}</th>
              <th>{t('compaction.catalog.catalogApply')}</th>
              <th>{t('compaction.catalog.effectiveApply')}</th>
              <th>{t('compaction.catalog.outputReservation')}</th>
            </tr></thead>
            <tbody>{preview.matches.map((match, index) => <tr key={`${match.provider_id}:${match.model_id}:${match.protocol}:${match.deployment_id ?? ''}:${match.entry_id}:${index}`}>
              <td><strong>{match.provider_id} / {match.model_id}</strong>
                <small>{match.protocol} · {match.deployment_id ?? t('compaction.catalog.noDeployment')}</small></td>
              <td>{percent(match.prepare_fraction)}</td>
              <td>{percent(match.catalog_apply_fraction)}</td>
              <td>{percent(match.effective_apply_fraction)}</td>
              <td>{formatNumber(match.output_reservation_tokens)}</td>
            </tr>)}</tbody>
          </table></div>}
      <p>{t('compaction.catalog.adoptConfirmation')}</p>
    </div>}
  </section>;
}
