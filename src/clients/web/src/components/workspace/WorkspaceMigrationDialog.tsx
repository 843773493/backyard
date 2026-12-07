import { useEffect, useId, useState } from 'react';
import { t } from '../../../../shared/core/i18n/index.js';
import { HttpRequestError } from '../../api/http';
import {
  observeWorkspaceCopyProgress, previewWorkspaceCopy, requestWorkspaceCopy,
  type WorkspaceCopyPreview, type WorkspaceCopyProgress, type WorkspaceCopyStatus,
} from '../../api/gateway/workspaceMigration';
import { gatewayWorkspaceKey } from '../../api/workspaceIdentity';
import type { GatewayWorkspace } from '../../types/backend';
import { errorMessage } from '../../utils/errorMessage';
import ModalDialog from '../overlays/ModalDialog';

interface MigrationPointer { targetKey: string; operationId: string }

interface Props {
  apiPort: number;
  source: GatewayWorkspace;
  workspaces: readonly GatewayWorkspace[];
  onClose: () => void;
  onReveal: (target: GatewayWorkspace, nodeId: string, revision: number) => void;
}

const canCopy = (workspace: GatewayWorkspace) => workspace.connection_kind === 'local' && workspace.managed;

function hasPendingEntries(receipt: WorkspaceCopyStatus): boolean {
  return [receipt.root, ...receipt.entries].some(entry => entry.status === 'pending' || entry.status === 'retryable');
}

function pendingPointer(key: string): MigrationPointer | undefined {
  const raw = sessionStorage.getItem(key);
  if (!raw) return undefined;
  const [operationId, targetKey] = raw.split('\n', 2);
  return /^copy_[0-9a-f]{32}$/.test(operationId) && targetKey ? { operationId, targetKey } : undefined;
}

export default function WorkspaceMigrationDialog({ apiPort, source, workspaces, onClose, onReveal }: Props) {
  const sourceKey = gatewayWorkspaceKey(source);
  const storageKey = `boxteam.workspace-migration:${sourceKey}`;
  // 只保留回查指针；目录和发布状态始终从目标 Backend 读取。
  const [initial] = useState(() => pendingPointer(storageKey));
  const [batch, setBatch] = useState(initial);
  const [targetKey, setTargetKey] = useState(initial?.targetKey ?? '');
  const [preview, setPreview] = useState<WorkspaceCopyPreview>();
  const [result, setResult] = useState<WorkspaceCopyStatus>();
  const [progress, setProgress] = useState<WorkspaceCopyProgress>();
  const [progressError, setProgressError] = useState('');
  const [busy, setBusy] = useState<'reading' | 'copying' | 'cancelling' | null>(initial ? 'reading' : null);
  const [error, setError] = useState('');
  const id = useId();
  const candidates = workspaces.filter(workspace => canCopy(workspace) && workspace.gateway_id === source.gateway_id
    && gatewayWorkspaceKey(workspace) !== sourceKey && (workspace.status === 'ready' || gatewayWorkspaceKey(workspace) === targetKey));
  const target = candidates.find(workspace => gatewayWorkspaceKey(workspace) === targetKey);
  const canStart = source.status === 'ready' && target?.status === 'ready';
  const entries = result?.entries ?? [];
  const sessions = entries.filter(entry => entry.kind === 'session');
  const pending = result && hasPendingEntries(result);
  const canCancel = !!batch && !result?.cancelled && !progress?.cancelled && (pending || busy === 'copying' && !!progress);
  const published = sessions.filter(entry => entry.status === 'published' || entry.status === 'deleted').length;
  const details = entries.filter(entry => entry.captured_at || entry.message || entry.status === 'deleted');

  useEffect(() => {
    if (!initial) return;
    const controller = new AbortController();
    void requestWorkspaceCopy(apiPort, sourceKey, initial.targetKey, initial.operationId, 'GET', undefined, controller.signal)
      .then(setResult)
      .catch(cause => {
        if (!controller.signal.aborted && !(cause instanceof HttpRequestError && cause.status === 404)) setError(errorMessage(cause));
      })
      .finally(() => { if (!controller.signal.aborted) setBusy(null); });
    return () => controller.abort();
  }, [apiPort, initial, sourceKey]);

  const observing = busy === 'copying' || busy === 'cancelling';
  useEffect(() => {
    if (!batch || !observing) return;
    const controller = new AbortController();
    void observeWorkspaceCopyProgress(apiPort, batch.targetKey, batch.operationId, controller.signal, setProgress)
      .catch(cause => { if (!controller.signal.aborted) setProgressError(errorMessage(cause)); });
    return () => controller.abort();
  }, [apiPort, batch, observing]);

  const previewCopy = async () => {
    setBusy('reading');
    setError('');
    setPreview(undefined);
    try {
      setPreview(await previewWorkspaceCopy(apiPort, sourceKey, targetKey));
    } catch (cause) {
      setError(errorMessage(cause));
    } finally {
      setBusy(null);
    }
  };

  const copy = async () => {
    const pointer = batch ?? { targetKey, operationId: `copy_${crypto.randomUUID().replaceAll('-', '')}` };
    sessionStorage.setItem(storageKey, `${pointer.operationId}\n${pointer.targetKey}`);
    setBatch(pointer);
    setBusy('copying');
    setError('');
    setProgressError('');
    try {
      const receipt = await requestWorkspaceCopy(apiPort, sourceKey, pointer.targetKey, pointer.operationId, 'PUT', preview);
      setResult(current => current?.cancelled ? current : receipt);
      setPreview(undefined);
    } catch (cause) {
      setError(errorMessage(cause));
      // 提交或响应中断后只补读此批次一次，不自动重发或轮询。
      try {
        const receipt = await requestWorkspaceCopy(apiPort, sourceKey, pointer.targetKey, pointer.operationId, 'GET');
        setResult(current => current?.cancelled ? current : receipt);
        if (!hasPendingEntries(receipt)) setError('');
      } catch (statusError) {
        if (statusError instanceof HttpRequestError && statusError.status === 404) {
          setPreview(undefined);
          // 只在首次提交明确被拒且回查确认没有批次时解锁目标；传输中断须保留原键。
          if (!batch && cause instanceof HttpRequestError && (cause.status === 404 || cause.status === 409)) {
            sessionStorage.removeItem(storageKey);
            setBatch(undefined);
          }
        }
      }
    } finally {
      setBusy(current => current === 'copying' ? null : current);
    }
  };

  const cancel = async () => {
    if (!batch) return;
    setBusy('cancelling');
    setError('');
    try {
      setResult(await requestWorkspaceCopy(apiPort, sourceKey, batch.targetKey, batch.operationId, 'DELETE'));
    } catch (cause) {
      setError(errorMessage(cause));
    } finally {
      setBusy(null);
    }
  };

  const close = () => {
    if (result && !pending) sessionStorage.removeItem(storageKey);
    onClose();
  };

  return <ModalDialog className="session-name-dialog workspace-migration-dialog" labelledBy={id}
    busy={busy === 'cancelling'} onClose={close} initialFocus={batch ? 'button:not(:disabled)' : 'select'}>
    <div className="session-name-header">
      <h2 id={id}>{t('navigation.migration.title')}</h2>
    </div>
    <div className="workspace-migration-form">
      <div className="workspace-migration-source">
        <span>{t('navigation.migration.source')}</span><strong>{source.name}</strong>
      </div>
      <label className="session-name-field">
        <span>{t('navigation.migration.target')}</span>
        <select value={targetKey} disabled={!!batch || busy !== null}
          onChange={event => { setTargetKey(event.currentTarget.value); setPreview(undefined); setError(''); }}>
          <option value="" disabled>{t('navigation.migration.selectTarget')}</option>
          {candidates.map(workspace =>
            <option key={gatewayWorkspaceKey(workspace)} value={gatewayWorkspaceKey(workspace)}>{workspace.name}</option>)}
        </select>
      </label>
      {!candidates.length || !target && targetKey ? <p>{t('navigation.migration.noTarget')}</p> : null}
      <p>{t('navigation.migration.scope')}</p>
      <p>{t('navigation.migration.targetDefaults')}</p>
      {preview ? <div className="workspace-migration-summary" role="status">
        <strong>{t('navigation.migration.previewCount', preview.session_count, preview.archived_session_count, preview.folder_count)}</strong>
        {preview.unavailable_session_count > 0 ? <span>{t('navigation.migration.unavailable', preview.unavailable_session_count)}</span> : null}
      </div> : null}
      {result ? <div className="workspace-migration-summary" role="status">
        <strong>{t(result.cancelled ? 'navigation.migration.stopped' : 'navigation.migration.result',
          published, sessions.length + result.unavailable_session_ids.length)}</strong>
        {result.unavailable_session_ids.length > 0 ? <span>{t('navigation.migration.unavailable', result.unavailable_session_ids.length)}</span> : null}
        {pending ? <span>{t('navigation.migration.retryHint')}</span> : null}
        {details.length ? <details><summary>{t('navigation.migration.details', details.length)}</summary>
          <ul>{details.map(entry => <li key={entry.target_node_id}><strong>{entry.name}</strong>
            {entry.captured_at ? <> · <time dateTime={entry.captured_at}>
              {t('navigation.migration.captureTime', new Date(entry.captured_at).toLocaleString())}
            </time></> : null}
            {entry.message || entry.status === 'deleted' ? <>：{entry.message ?? t('navigation.migration.deleted')}</> : null}
          </li>)}</ul>
        </details> : null}
      </div> : null}
      {busy === 'copying' || busy === 'cancelling' ? <div className="workspace-migration-progress" role="status">
        <span className="codicon codicon-loading codicon-modifier-spin" aria-hidden="true" />
        {busy === 'copying' && progress ? t('navigation.migration.result', progress.published_sessions, progress.total_sessions)
          : t(busy === 'cancelling' ? 'navigation.migration.cancelling' : 'navigation.migration.copying')}
      </div> : null}
      {observing && progressError ? <div role="status">{t('navigation.migration.progressUnavailable', progressError)}</div> : null}
      {error ? <div className="session-name-error" role="alert">{error}</div> : null}
    </div>
    <div className="session-name-actions">
      <button type="button" disabled={busy === 'cancelling'} onClick={close}>{t('dialogs.close')}</button>
      {canCancel ? <button type="button" onClick={() => { void cancel(); }}>{t('navigation.migration.cancel')}</button> : null}
      {result?.root.status === 'published' && result.root.catalog_revision !== null && target ? <button type="button"
        disabled={busy !== null} onClick={() => {
          const revision = result.entries.reduce((latest, entry) => Math.max(latest, entry.catalog_revision ?? 0), result.root.catalog_revision ?? 0);
          close();
          onReveal(target, result.root.target_node_id, revision);
        }}>{t('navigation.migration.reveal')}</button> : null}
      {pending || preview ? <button type="button" className="session-name-confirm"
        disabled={busy !== null || !canStart || !pending && !preview?.session_count && !preview?.folder_count}
        onClick={() => { void copy(); }}>{t(pending ? 'navigation.migration.retry' : 'navigation.migration.confirm')}</button> : null}
      {!result && !preview ? <button type="button" className="session-name-confirm" disabled={busy !== null || !canStart}
        onClick={() => { void previewCopy(); }}>{t(busy === 'reading' ? 'navigation.migration.reading' : 'navigation.migration.preview')}</button> : null}
    </div>
  </ModalDialog>;
}
