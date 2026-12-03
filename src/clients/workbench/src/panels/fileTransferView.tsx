import { useEffect, useRef, useState, useSyncExternalStore, type ReactNode } from 'react';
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

function transferTitle(transfer: FileTransferView) {
  const first = transfer.files[0]?.path ?? transfer.empty_directories[0];
  const folder = first?.includes('/') ? first.split('/', 1)[0] : null;
  if (folder && transfer.files.every(file => file.path.startsWith(folder + '/'))
      && transfer.empty_directories.every(path => path.startsWith(folder + '/'))) return folder + '/';
  return first ?? displayPath(transfer.server_source ?? transfer.receipt.items[0]?.path ?? transfer.directory);
}

const detailPageSize = 20;

function TransferSourceButton({ paths, disabled, retry, onSelect }: {
  paths: readonly string[];
  disabled: boolean;
  retry: boolean;
  onSelect: (files: readonly File[]) => void;
}) {
  const input = useRef<HTMLInputElement>(null);
  const description = t(retry ? 'fileTree.transfer.retry' : 'fileTree.transfer.reselect');
  return <>
    <button type="button" className="transfer-button button-with-icon" data-compact-label="" disabled={disabled}
      aria-label={description} title={description} onClick={() => {
        if (!paths.length) { onSelect([]); return; }
        input.current?.toggleAttribute('webkitdirectory', paths.some(path => path.includes('/')));
        input.current?.click();
      }}>
      <span className={`codicon codicon-${retry ? 'refresh' : 'debug-continue'}`} aria-hidden="true" />
      <span className="button-label">{retry ? description : t('resources.action.resume')}</span>
    </button>
    {paths.length > 0 && <input ref={input} type="file" hidden multiple disabled={disabled} onChange={event => {
      const files = Array.from(event.currentTarget.files ?? []);
      if (files.length) onSelect(files);
      event.currentTarget.value = '';
    }} />}
  </>;
}

function TransferDetails({ transfer, directory, sourceName, error, busy, chooseSource, resume, canReselect }: {
  transfer: ObservedTransfer;
  directory: string;
  sourceName: string | null | undefined;
  error?: string | null;
  busy: boolean;
  chooseSource: (paths: readonly string[], retryPath?: string) => ReactNode;
  resume: (retryPath?: string) => Promise<void>;
  canReselect: boolean;
}) {
  const { receipt, files, empty_directories: directories } = transfer;
  const [section, setSection] = useState<'files' | 'results'>();
  const [page, setPage] = useState(0);
  const sections = (['files', 'results'] as const).filter(key =>
    key === 'results' ? receipt.items.length : files.length + directories.length);
  const view = section && sections.includes(section) ? section : sections.at(-1);
  const count = view === 'results' ? receipt.items.length : files.length + directories.length;
  const lastPage = Math.max(0, Math.ceil(count / detailPageSize) - 1);
  const current = Math.min(page, lastPage);
  const start = current * detailPageSize;
  const end = start + detailPageSize;
  return <div className="transfer-detail">
    {error && <p className="transfer-problem" role="alert">{error}</p>}
    <dl><dt>{t('fileTree.transfer.target')}</dt><dd title={transfer.directory}>{transfer.workspaceName} · {directory}</dd>
      {transfer.server_source && <><dt>{t('fileTree.transfer.source')}</dt><dd title={transfer.server_source}>{sourceName && `${sourceName} · `}{displayPath(transfer.server_source)}</dd></>}
    </dl>
    {view && <div className="transfer-detail-toolbar">
      {sections.length === 1 ? <strong>{t(`fileTree.transfer.${view}`)}</strong>
        : sections.map(key => <button key={key} type="button" className="transfer-button button-with-icon" aria-pressed={key === view}
          onClick={() => { setSection(key); setPage(0); }}>{t(`fileTree.transfer.${key}`)}</button>)}
      {count > detailPageSize && <div className="transfer-pagination">
        <span>{t('fileTree.transfer.detailRange', start + 1, Math.min(end, count), count)}</span>
        <button type="button" className="transfer-button button-with-icon" disabled={current === 0} onClick={() => setPage(current - 1)}>{t('fileTree.transfer.previousPage')}</button>
        <button type="button" className="transfer-button button-with-icon" disabled={current === lastPage} onClick={() => setPage(current + 1)}>{t('fileTree.transfer.nextPage')}</button>
      </div>}
    </div>}
    {view === 'files' && <div>
      {files.slice(start, end).map(file => <div className="transfer-detail-item" key={file.path}><span title={file.path}>{file.path}</span>
        <span>{file.confirmed !== file.size ? `${formatByteSize(file.confirmed)} / ` : ''}{formatByteSize(file.size)}</span></div>)}
      {directories.slice(Math.max(0, start - files.length), Math.max(0, end - files.length))
        .map(path => <div className="transfer-detail-item" key={path}>{path}/</div>)}
    </div>}
    {view === 'results' && <div>
      {receipt.items.slice(start, end).map(item => {
        const retry = receipt.kind === 'upload' && transferState(transfer) === 'rejected' && (item.state === 'pending' || item.state === 'conflict');
        const relative = retry ? decodeURIComponent(item.path.slice(transfer.directory.length + 1)) : '';
        return <div className="transfer-detail-item" key={item.path}>
          <span title={item.path}>{displayPath(item.path)}</span><span>{t(`fileTree.transfer.item.${item.state}`)}</span>
          {item.error && <span className="transfer-problem">{item.error}</span>}
          {retry && (transfer.server_source
            ? <button type="button" className="transfer-button button-with-icon" disabled={busy} onClick={() => void resume(item.path)}>{t('fileTree.transfer.retry')}</button>
            : chooseSource(transfer.original_paths.filter(path => path === relative || path.startsWith(`${relative}/`)), item.path))}
        </div>;
      })}
    </div>}
    {canReselect && chooseSource(files.map(file => file.path))}
  </div>;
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
    const resume = (files: readonly File[]) => runAction(key, async () => {
      const byPath = new Map(files.map(file => [file.webkitRelativePath || file.name, file]));
      const entries = paths.map(path => {
        const file = byPath.get(path);
        if (!file) throw new Error(t('fileTree.transfer.reselectSame'));
        return { file, name: file.name, relativePath: path };
      });
      await sendWorkspaceUpload(0, transfer.workspace, entries, { client_operation_id: transfer.receipt.operation_id }, undefined, retryPath);
    });
    return <TransferSourceButton paths={paths} disabled={changing.has(key)} retry={Boolean(retryPath)} onSelect={files => void resume(files)} />;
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
          <span>{t('fileTree.transfer.column.file')}</span><span className="transfer-destination">{t('fileTree.transfer.column.location')}</span><span>{t('fileTree.transfer.column.status')}</span>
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
            const title = transferTitle(transfer);
            const directory = displayPath(transfer.directory);
            const total = files.reduce((sum, file) => sum + file.size, 0);
            const confirmed = files.reduce((sum, file) => sum + file.confirmed, 0);
            const progress = inReceive && total > 0 ? {
              bytes: `${formatByteSize(confirmed)} / ${formatByteSize(total)}`,
              percent: `${Math.floor(confirmed / total * 100)}%`,
            } : null;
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
                <button type="button" className="transfer-file button-with-icon" aria-expanded={open} title={`${title}\n${direction} · ${transfer.workspaceName} · ${directory}`} onClick={() => setExpanded(open ? null : key)}>
                  <span className={`codicon codicon-${open ? 'chevron-down' : 'chevron-right'} transfer-chevron`} aria-hidden="true" />
                  <span className={`codicon codicon-${transfer.server_source ? 'arrow-swap' : 'cloud-upload'} transfer-direction`} aria-hidden="true" />
                  <span className="transfer-name">{title}</span>
                  {entryCount > 1 && <small>{t('fileTree.transfer.entryCount', entryCount)}</small>}
                </button>
                <span className="transfer-destination" title={`${direction} · ${transfer.workspaceName} · ${directory}`}>{transfer.workspaceName} · {directory}</span>
                <div className="transfer-state">
                  <span className="transfer-status" data-tone={tone} title={status}>{status}</span>
                  {error && <span className="codicon codicon-warning transfer-problem" role="img" aria-label={error} title={error} />}
                </div>
                <div className="transfer-progress">
                  {progress ? <div className="transfer-meter" title={`${progress.bytes} · ${progress.percent}`}>
                    <progress max={total} value={confirmed} aria-label={t('fileTree.transfer.confirmed')}
                      aria-valuetext={`${progress.bytes} · ${progress.percent}`} />
                    <span className="transfer-meter-label" aria-hidden="true">
                      <span className="transfer-bytes">{progress.bytes}</span><strong>{progress.percent}</strong>
                    </span>
                  </div>
                    : total > 0 ? <span>{formatByteSize(total)}</span> : null}
                </div>
                <div className="transfer-actions">
                  {state === 'receiving' && !transfer.pause_requested && <button type="button" className="transfer-button button-with-icon" data-compact-label="" disabled={busy} onClick={() => void control('pause')} aria-label={t('fileTree.transfer.pause')} title={t('fileTree.transfer.pause')}>
                    <span className="codicon codicon-debug-pause" aria-hidden="true" /><span className="button-label">{t('fileTree.transfer.pause')}</span>
                  </button>}
                  {inReceive && !waitingForSource && (state === 'paused' || transfer.pause_requested) && (transfer.server_source
                    ? <button type="button" className="transfer-button button-with-icon" data-compact-label="" disabled={busy} onClick={() => void resume()} aria-label={t('fileTree.transfer.resumeServer')} title={t('fileTree.transfer.resumeServer')}>
                      <span className="codicon codicon-debug-continue" aria-hidden="true" /><span className="button-label">{t('resources.action.resume')}</span>
                    </button>
                    : chooseSource(key, transfer, files.map(file => file.path)))}
                  {inReceive && <button type="button" className="transfer-button button-with-icon" data-compact-label="" disabled={busy} onClick={() => void control('cancel')} aria-label={t('fileTree.transfer.cancel')} title={t('fileTree.transfer.cancel')}>
                    <span className="codicon codicon-close" aria-hidden="true" /><span className="button-label">{t('fileTree.transfer.cancel')}</span>
                  </button>}
                  {(state === 'committed' || state === 'rejected') && <button type="button" className="transfer-button button-with-icon" data-compact-label="" disabled={busy} onClick={() => void reveal()} aria-label={t('fileTree.transfer.openTarget')} title={t('fileTree.transfer.revealTarget')}>
                    <span className="codicon codicon-folder-opened" aria-hidden="true" /><span className="button-label">{t('fileTree.transfer.openTarget')}</span>
                  </button>}
                </div>
              </div>
              {problems[key] && !open && <p className="transfer-problem transfer-action-error" role="alert" title={problems[key]}>{problems[key]}</p>}
              {open && <TransferDetails transfer={transfer} directory={directory} sourceName={sourceName} error={error} busy={busy}
                chooseSource={(paths, retryPath) => chooseSource(key, transfer, paths, retryPath)} resume={resume}
                canReselect={state === 'receiving' && !transfer.pause_requested && !transfer.server_source} />}
            </li>;
          })}
          {visibleDownloads.map(download => <li className="transfer-entry transfer-columns transfer-row" key={download.id}>
            <div className="transfer-file transfer-download" title={`${download.name}\n${t('fileTree.transfer.direction.download')}`}>
              <span className="codicon codicon-cloud-download transfer-direction" aria-hidden="true" />
              <span className="transfer-name">{download.name}</span>
            </div>
            <span className="transfer-destination">{download.workspace && choices.find(choice => choice.value === download.workspace)?.label}</span>
            <span className="transfer-status" data-tone="history" title={t('fileTree.transfer.downloadHandoff')}>{t('fileTree.transfer.downloadHandoff')}</span>
          </li>)}
        </ul>
      </>}
    </div>
  </div>;
}
