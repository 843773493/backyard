import { useEffect, useState, useSyncExternalStore } from 'react';
import { t } from '../../../shared/core/i18n/index.js';
import { errorMessage } from '../../../web/src/utils/errorMessage.js';
import { formatByteSize } from '../../../web/src/utils/format.js';
import { gatewayWorkspaceKey } from '../../../web/src/api/workspaceIdentity.js';
import { revealWorkspaceFileEntry } from '../../../web/src/api/workspaceFilesystem.js';
import type { RenderPanelToolbar } from '../../../web/src/components/panels/bottomPanel/PanelToolbar.js';
import { localDownloadHandoffs } from '../../../web/src/utils/fileTransferHost.js';
import {
  controlWorkspaceUpload, fileTransferClientId, listWorkspaceFileTransfers,
  resumeServerFileTransfer, sendWorkspaceUpload, serverFileSourceOwner, streamWorkspaceFileTransfers, type FileTransferView,
} from '../../../web/src/api/workspaceFileTransfers.js';
import { workspaceContext } from '../workspace/workspaceContext.js';
import css from './fileTransferView.css?text';

interface ObservedTransfer extends FileTransferView {
  workspace: string;
  workspaceName: string;
}

const groups = ['active', 'attention', 'history'] as const;
type TransferGroup = (typeof groups)[number];

function transferState(transfer: FileTransferView) {
  return transfer.receipt.error_code === 'transfer_expired' ? 'expired' : transfer.receipt.state;
}

function transferGroup(transfer: FileTransferView): TransferGroup {
  const state = transferState(transfer);
  if ((state === 'receiving' && transfer.pause_requested) || state === 'paused' || state === 'rejected'
      || state === 'dependency_failed' || transfer.receipt.effect === 'unverified') return 'attention';
  return state === 'receiving' || state === 'queued' || state === 'running' ? 'active' : 'history';
}

function displayPath(uri: string) {
  const path = new URL(uri).pathname.split('/').slice(1);
  const resources = path.indexOf('resources');
  const relative = path.slice(resources === -1 ? 0 : resources + 3).map(decodeURIComponent).join('/');
  return relative || '/';
}

export function FileTransferViewPanel({ visible, renderToolbar }: { visible: boolean; renderToolbar: RenderPanelToolbar }) {
  const environment = useSyncExternalStore(workspaceContext.subscribe, workspaceContext.getSnapshot);
  const handoffs = useSyncExternalStore(localDownloadHandoffs.subscribe, localDownloadHandoffs.getSnapshot);
  const [scope, setScope] = useState('client');
  const [filter, setFilter] = useState<TransferGroup | 'all'>('all');
  const [expanded, setExpanded] = useState<string | null>(null);
  const [receipts, setReceipts] = useState<Record<string, ObservedTransfer[]>>({});
  const [problems, setProblems] = useState<Record<string, string>>({});
  const [changing, setChanging] = useState<ReadonlySet<string>>(() => new Set());
  const choices = environment.workspaces.filter(workspace => workspace.status === 'ready')
    .map(workspace => ({ value: gatewayWorkspaceKey(workspace), label: workspace.name }));
  const visibleOwners = choices.filter(choice => scope === 'client' || scope === 'all' || choice.value === scope);
  const targets = JSON.stringify(visibleOwners);

  useEffect(() => {
    if (!visible) return;
    setReceipts({});
    setProblems({});
    const controller = new AbortController();
    const { signal } = controller;
    for (const { value: workspace, label: workspaceName } of JSON.parse(targets) as typeof choices) {
      const observe = (event: FileTransferView) => {
        if (signal.aborted) return;
        setReceipts(previous => {
          const items = previous[workspace] ?? [];
          const index = items.findIndex(item => item.receipt.operation_id === event.receipt.operation_id);
          if (index !== -1 && items[index].receipt.receipt_revision >= event.receipt.receipt_revision) return previous;
          const next = items.filter((_, position) => position !== index);
          next.push({ ...event, workspace, workspaceName });
          next.sort((left, right) => right.receipt.queue_seq - left.receipt.queue_seq);
          return { ...previous, [workspace]: next.slice(0, 100) };
        });
      };
      void listWorkspaceFileTransfers(0, workspace, signal).then(snapshot => {
        if (signal.aborted) return;
        setReceipts(previous => ({ ...previous, [workspace]: snapshot.items.map(event => ({ ...event, workspace, workspaceName })) }));
        return streamWorkspaceFileTransfers(0, workspace, snapshot.after, observe, signal);
      }).catch(error => {
        if (!signal.aborted) {
          setReceipts(previous => ({ ...previous, [workspace]: [] }));
          setProblems(previous => ({ ...previous, [workspace]: errorMessage(error) }));
        }
      });
    }
    return () => controller.abort();
  }, [visible, targets]);

  const client = fileTransferClientId();
  const items = visibleOwners.flatMap(owner => receipts[owner.value] ?? []).filter(item =>
    scope !== 'client' || item.client_id === client);
  const downloads = handoffs.filter(item => scope === 'client' || scope === 'all' || item.workspace === scope);
  const byGroup: Record<TransferGroup, ObservedTransfer[]> = { active: [], attention: [], history: [] };
  for (const item of items) byGroup[transferGroup(item)].push(item);
  const visibleItems = filter === 'all' ? groups.flatMap(group => byGroup[group]) : byGroup[filter];
  const visibleDownloads = filter === 'all' || filter === 'history' ? downloads : [];
  const hasRows = visibleItems.length > 0 || visibleDownloads.length > 0;
  const loading = environment.loading || visibleOwners.some(owner => receipts[owner.value] === undefined);
  const unavailable = visibleOwners.filter(owner => problems[owner.value]);
  const [clock, setClock] = useState(Date.now);
  const nextResume = Math.min(Infinity, ...items.map(item => (item.resume_after ?? 0) * 1000).filter(time => time > clock));
  useEffect(() => {
    if (!visible || !Number.isFinite(nextResume)) return;
    const timer = window.setTimeout(() => setClock(Date.now()), Math.max(0, nextResume - Date.now()) + 10);
    return () => window.clearTimeout(timer);
  }, [visible, nextResume]);

  async function runAction(key: string, action: () => Promise<unknown>) {
    setChanging(previous => new Set(previous).add(key));
    setProblems(previous => ({ ...previous, [key]: '' }));
    try {
      await action();
    } catch (error) {
      setProblems(previous => ({ ...previous, [key]: errorMessage(error) }));
    } finally {
      setChanging(previous => new Set([...previous].filter(value => value !== key)));
    }
  }

  function chooseSource(key: string, transfer: ObservedTransfer, paths: readonly string[], retryPath?: string) {
    const label = t(retryPath ? 'fileTree.transfer.retry' : 'fileTree.transfer.reselect');
    const resume = (files: readonly File[]) => runAction(key, async () => {
      const byPath = new Map(files.map(file => [file.webkitRelativePath || file.name, file]));
      const entries = paths.map(path => {
        const file = byPath.get(path);
        if (!file) throw new Error(t('fileTree.transfer.reselectSame'));
        return { file, name: file.name, relativePath: path };
      });
      await sendWorkspaceUpload(0, transfer.workspace, entries, { client_operation_id: transfer.receipt.operation_id }, undefined, retryPath);
    });
    if (!paths.length) return <button type="button" className="transfer-button" disabled={changing.has(key)} onClick={() => void resume([])}>{label}</button>;
    return <label className="transfer-button transfer-choose-source" data-disabled={changing.has(key)} title={label}>
      {label}<input type="file" multiple disabled={changing.has(key)}
        ref={input => { if (paths.some(path => path.includes('/'))) input?.setAttribute('webkitdirectory', ''); }}
        onChange={event => {
          const files = Array.from(event.currentTarget.files ?? []);
          if (files.length) void resume(files);
          event.currentTarget.value = '';
        }} />
    </label>;
  }

  const selectedScope = choices.find(choice => choice.value === scope)?.label
    ?? t(scope === 'all' ? 'fileTree.transfer.allWorkspaces' : 'fileTree.transfer.thisClient');
  return <div className="boxteam-file-transfers">
    <style>{css}</style>
    {renderToolbar([{ id: 'transferScope', kind: 'select', value: scope, label: selectedScope, primary: true, onChange: setScope,
      options: [{ value: 'client', label: t('fileTree.transfer.thisClient') }, { value: 'all', label: t('fileTree.transfer.allWorkspaces') }, ...choices] }])}
    <div className="transfer-filters" role="group" aria-label={t('fileTree.transfer.filterLabel')}>
      {(['all', ...groups] as const).map(group => {
        const count = group === 'all' ? items.length + downloads.length : byGroup[group].length + (group === 'history' ? downloads.length : 0);
        return <button key={group} type="button" aria-pressed={filter === group} onClick={() => setFilter(group)}>
          {t(`fileTree.transfer.filter.${group}`)}{count > 0 && <span>{count}</span>}
        </button>;
      })}
    </div>
    <div className="transfer-list" aria-busy={loading}>
      {environment.error && <p className="transfer-problem" role="alert">{environment.error}</p>}
      {unavailable.map(owner => <p className="transfer-problem" key={owner.value} role="alert">{owner.label} · {problems[owner.value]}</p>)}
      {!hasRows && !environment.error && !unavailable.length && <div className="transfer-empty">
        <span className={`codicon codicon-${loading ? 'loading codicon-modifier-spin' : 'cloud-upload'}`} aria-hidden="true" />
        <strong>{t(loading ? 'fileTree.transfer.loading' : filter === 'all' ? 'fileTree.transfer.empty' : 'fileTree.transfer.emptyFilter')}</strong>
        {!loading && filter === 'all' && <span>{t('fileTree.transfer.emptyHint')}</span>}
      </div>}
      {hasRows && <>
        <div className="transfer-columns transfer-head" aria-hidden="true">
          <span>{t('fileTree.transfer.column.file')}</span><span>{t('fileTree.transfer.column.status')}</span>
          <span>{t('fileTree.transfer.column.progress')}</span><span>{t('fileTree.transfer.column.actions')}</span>
        </div>
        <ul aria-label={t('fileTree.transfer.title')}>
          {visibleItems.map(transfer => {
            const { receipt, files, empty_directories: directories } = transfer;
            const key = `${transfer.workspace}/${receipt.operation_id}`;
            const busy = changing.has(key);
            const open = expanded === key;
            const state = transferState(transfer);
            const inReceive = state === 'receiving' || state === 'paused';
            const sourceInterrupted = inReceive && transfer.pause_requested;
            const waitingForSource = sourceInterrupted && (transfer.resume_after ?? 0) * 1000 > clock;
            const status = busy ? t('fileTree.transfer.changing') : waitingForSource ? t('fileTree.transfer.awaitingSource')
              : sourceInterrupted ? t('fileTree.transfer.sourceDisconnected')
              : state === 'rejected' && receipt.effect === 'partial' ? t('fileTree.transfer.partiallyPublished')
              : t(`fileTree.transfer.state.${state}`);
            const entryCount = files.length + directories.length;
            const title = files[0]?.path ?? directories[0] ?? displayPath(receipt.items[0]?.path ?? transfer.directory);
            const directory = displayPath(transfer.directory);
            const total = files.reduce((sum, file) => sum + file.size, 0);
            const confirmed = files.reduce((sum, file) => sum + file.confirmed, 0);
            const percent = total ? Math.floor(confirmed / total * 100) : 0;
            const direction = t(transfer.server_source ? 'fileTree.transfer.direction.server' : 'fileTree.transfer.direction.upload');
            const sourceOwner = open && transfer.server_source ? serverFileSourceOwner(transfer.server_source) : null;
            const sourceName = sourceOwner && choices.find(choice => choice.value === sourceOwner)?.label;
            const tone = state === 'committed' ? 'success' : state === 'paused' || waitingForSource ? 'paused' : transferGroup(transfer);
            const error = problems[key] || receipt.error_detail || receipt.items.find(item => item.error)?.error;
            const control = (action: 'pause' | 'cancel') => runAction(key, () => controlWorkspaceUpload(0, transfer.workspace, receipt.operation_id, action));
            const reveal = () => runAction(key, () => revealWorkspaceFileEntry(0, transfer.directory, transfer.workspace));
            const resume = (retryPath?: string) => runAction(key, () => resumeServerFileTransfer(0, transfer.workspace, receipt.operation_id, retryPath));
            return <li className="transfer-entry" key={key}>
              <div className="transfer-columns transfer-row">
                <button type="button" className="transfer-file button-with-icon" aria-expanded={open} onClick={() => setExpanded(open ? null : key)}>
                  <span className={`codicon codicon-${open ? 'chevron-down' : 'chevron-right'} transfer-chevron`} aria-hidden="true" />
                  <span className={`codicon codicon-${transfer.server_source ? 'arrow-swap' : 'cloud-upload'} transfer-direction`} aria-hidden="true" />
                  <span className="transfer-name">
                    <strong title={title}>{title}{entryCount > 1 && <small>{t('fileTree.transfer.more', entryCount - 1)}</small>}</strong>
                    <span title={`${transfer.workspaceName} · ${directory}`}>{direction} · {transfer.workspaceName} · {directory}</span>
                  </span>
                </button>
                <span className="transfer-status" data-tone={tone} title={status}>{status}</span>
                <div className="transfer-progress">
                  {inReceive && total > 0 ? <><div><span>{formatByteSize(confirmed)} / {formatByteSize(total)}</span><strong>{percent}%</strong></div>
                    <progress max={total} value={confirmed} aria-label={t('fileTree.transfer.confirmed')} /></>
                    : total > 0 ? <span>{formatByteSize(total)}</span> : null}
                </div>
                <div className="transfer-actions">
                  {state === 'receiving' && !transfer.pause_requested && <button type="button" className="transfer-button button-with-icon" disabled={busy} onClick={() => void control('pause')} title={t('fileTree.transfer.pause')}>
                    <span className="codicon codicon-debug-pause" aria-hidden="true" /><span>{t('fileTree.transfer.pause')}</span>
                  </button>}
                  {inReceive && !waitingForSource && (state === 'paused' || transfer.pause_requested) && (transfer.server_source
                    ? <button type="button" className="transfer-button" disabled={busy} onClick={() => void resume()}>{t('fileTree.transfer.resumeServer')}</button>
                    : chooseSource(key, transfer, files.map(file => file.path)))}
                  {inReceive && <button type="button" className="transfer-button button-with-icon" disabled={busy} onClick={() => void control('cancel')} title={t('fileTree.transfer.cancel')}>
                    <span className="codicon codicon-close" aria-hidden="true" /><span>{t('fileTree.transfer.cancel')}</span>
                  </button>}
                  {(state === 'committed' || state === 'rejected') && <button type="button" className="transfer-button button-with-icon" disabled={busy} onClick={() => void reveal()} title={t('fileTree.transfer.revealTarget')}>
                    <span className="codicon codicon-folder-opened" aria-hidden="true" /><span>{t('fileTree.transfer.openTarget')}</span>
                  </button>}
                </div>
              </div>
              {error && <p className="transfer-problem transfer-entry-error" role="alert" title={error}>{error}</p>}
              {open && <div className="transfer-detail">
                <dl><dt>{t('fileTree.transfer.target')}</dt><dd title={transfer.directory}>{transfer.workspaceName} · {directory}</dd>
                  {transfer.server_source && <><dt>{t('fileTree.transfer.source')}</dt><dd title={transfer.server_source}>{sourceName && `${sourceName} · `}{displayPath(transfer.server_source)}</dd></>}
                </dl>
                {(files.length > 0 || directories.length > 0) && <section><strong>{t('fileTree.transfer.files')}</strong>
                  {files.map(file => <div className="transfer-detail-item" key={file.path}><span title={file.path}>{file.path}</span>
                    <span>{file.confirmed !== file.size ? `${formatByteSize(file.confirmed)} / ` : ''}{formatByteSize(file.size)}</span></div>)}
                  {directories.map(path => <div className="transfer-detail-item" key={path}>{path}/</div>)}
                </section>}
                {receipt.items.length > 0 && <section><strong>{t('fileTree.transfer.results')}</strong>
                  {receipt.items.map(item => {
                    const retry = receipt.kind === 'upload' && state === 'rejected' && (item.state === 'pending' || item.state === 'conflict');
                    const relative = retry ? decodeURIComponent(item.path.slice(transfer.directory.length + 1)) : '';
                    return <div className="transfer-detail-item" key={item.path}>
                      <span title={item.path}>{displayPath(item.path)}</span><span>{t(`fileTree.transfer.item.${item.state}`)}</span>
                      {item.error && <span className="transfer-problem">{item.error}</span>}
                      {retry && (transfer.server_source
                        ? <button type="button" className="transfer-button" disabled={busy} onClick={() => void resume(item.path)}>{t('fileTree.transfer.retry')}</button>
                        : chooseSource(key, transfer, transfer.original_paths.filter(path => path === relative || path.startsWith(`${relative}/`)), item.path))}
                    </div>;
                  })}
                </section>}
                {state === 'receiving' && !transfer.pause_requested && !transfer.server_source && chooseSource(key, transfer, files.map(file => file.path))}
              </div>}
            </li>;
          })}
          {visibleDownloads.map(download => <li className="transfer-entry transfer-columns transfer-row" key={download.id}>
            <div className="transfer-file transfer-download"><span className="codicon codicon-cloud-download transfer-direction" aria-hidden="true" />
              <span className="transfer-name"><strong title={download.name}>{download.name}</strong>
                <span>{t('fileTree.transfer.direction.download')}{download.workspace && ` · ${choices.find(choice => choice.value === download.workspace)?.label ?? t('fileTree.transfer.thisClient')}`}</span></span>
            </div>
            <span className="transfer-status" data-tone="history">{t('fileTree.transfer.downloadHandoff')}</span>
          </li>)}
        </ul>
      </>}
    </div>
  </div>;
}
