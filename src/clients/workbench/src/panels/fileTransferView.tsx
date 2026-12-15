import { createContext, createElement, useContext, useEffect, useLayoutEffect, useRef, useState, useSyncExternalStore, type ComponentPropsWithoutRef, type ReactNode } from 'react';
import { t } from '../../../shared/core/i18n/index.js';
import { errorMessage } from '../../../web/src/utils/errorMessage.js';
import { formatByteSize } from '../../../web/src/utils/format.js';
import { gatewayWorkspaceKey } from '../../../web/src/api/workspaceIdentity.js';
import { HttpRequestError } from '../../../web/src/api/http.js';
import { revealWorkspaceFileEntry } from '../../../web/src/api/workspaceFilesystem.js';
import type { RenderPanelToolbar } from '../../../web/src/components/panels/bottomPanel/PanelToolbar.js';
import { localDownloadHandoffs } from '../../../web/src/utils/fileTransferHost.js';
import {
  controlFileTransfer, fileTransferClientId, getWorkspaceFileTransferDetails, isAttachmentTransfer, observeWorkspaceFileTransfers, sendAttachmentTransfer,
  resumeServerFileTransfer, sendWorkspaceUpload, serverFileSourceOwner, type FileTransferView,
} from '../../../web/src/api/workspaceFileTransfers.js';
import { workspaceContext } from '../workspace/workspaceContext.js';
import { getDefaultHoverDelegate } from '../../upstream/src/vs/base/browser/ui/hover/hoverDelegateFactory.js';
import type { IManagedHover } from '../../upstream/src/vs/base/browser/ui/hover/hover.js';
import type { IHoverService } from '../../upstream/src/vs/platform/hover/browser/hover.js';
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
      || state === 'dependency_failed' || !isAttachmentTransfer(transfer.receipt) && transfer.receipt.effect === 'unverified') return 'attention';
  return state === 'receiving' || state === 'queued' || (state === 'running' || state === 'processing') ? 'active' : 'history';
}

function displayPath(uri: string) {
  const path = new URL(uri).pathname.split('/').slice(1);
  const resources = path.indexOf('resources');
  const relative = path.slice(resources === -1 ? 0 : resources + 3).map(decodeURIComponent).join('/');
  return relative || '/';
}

function transferTitle(transfer: FileTransferView) {
  if (transfer.summary?.title) return transfer.summary.title;
  const first = transfer.files[0]?.path ?? transfer.empty_directories[0];
  const folder = first?.includes('/') ? first.split('/', 1)[0] : null;
  if (folder && transfer.files.every(file => file.path.startsWith(folder + '/'))
      && transfer.empty_directories.every(path => path.startsWith(folder + '/'))) return folder + '/';
  const itemPath = isAttachmentTransfer(transfer.receipt) ? undefined : transfer.receipt.items[0]?.path;
  const target = transfer.server_source ?? itemPath ?? transfer.directory;
  return first ?? (target ? displayPath(target) : t('fileTree.transfer.attachment'));
}

const detailPageSize = 20;
const TransferHover = createContext<IHoverService | null>(null);

function TransferHint<Tag extends 'button' | 'div' | 'span' | 'dd'>({ as, hint, ...props }: {
  as: Tag;
  hint: string;
} & ComponentPropsWithoutRef<Tag>) {
  const hover = useContext(TransferHover);
  const target = useRef<HTMLElement>(null);
  const binding = useRef<IManagedHover>();
  useLayoutEffect(() => {
    const managed = hover!.setupManagedHover(getDefaultHoverDelegate('element'), target.current!, '');
    binding.current = managed;
    return () => managed.dispose();
  }, [hover]);
  useLayoutEffect(() => { void binding.current!.update(hint); }, [hover, hint]);
  return createElement(as, { ...props, ref: target });
}

function TransferPath({ as = 'span', path, prefix = '', hint = prefix + path, className }: {
  as?: 'span' | 'dd';
  path: string;
  prefix?: string;
  hint?: string;
  className?: string;
}) {
  const tailStart = path.slice(0, path.endsWith('/') ? -1 : undefined).lastIndexOf('/') + 1;
  return <TransferHint as={as} className={className ? `transfer-path ${className}` : 'transfer-path'} hint={hint}>
    {(prefix || tailStart > 0) && <span>{prefix}{path.slice(0, tailStart)}</span>}
    <span>{path.slice(tailStart)}</span>
  </TransferHint>;
}

function TransferSourceButton({ paths, disabled, retry, onSelect }: {
  paths: readonly string[];
  disabled: boolean;
  retry: boolean;
  onSelect: (files: readonly File[]) => void;
}) {
  const input = useRef<HTMLInputElement>(null);
  const description = t(retry ? 'fileTree.transfer.retry' : 'fileTree.transfer.reselect');
  return <>
    <TransferHint as="button" type="button" className="transfer-button button-with-icon" data-compact-label="" disabled={disabled}
      aria-label={description} hint={description} onClick={() => {
        if (!paths.length) { onSelect([]); return; }
        input.current?.toggleAttribute('webkitdirectory', paths.some(path => path.includes('/')));
        input.current?.click();
      }}>
      <span className={`codicon codicon-${retry ? 'refresh' : 'debug-continue'}`} aria-hidden="true" />
      <span className="button-label">{retry ? description : t('resources.action.resume')}</span>
    </TransferHint>
    {paths.length > 0 && <input ref={input} type="file" hidden multiple disabled={disabled} onChange={event => {
      const files = Array.from(event.currentTarget.files ?? []);
      if (files.length) onSelect(files);
      event.currentTarget.value = '';
    }} />}
  </>;
}

function TransferDetails({ transfer, directory, sourceName, error, progress, busy, chooseSource, resume, canReselect }: {
  transfer: ObservedTransfer;
  directory: string;
  sourceName: string | null | undefined;
  error?: string | null;
  progress: string | null;
  busy: boolean;
  chooseSource: (paths: readonly string[], retryPath?: string) => ReactNode;
  resume: (retryPath?: string) => Promise<void>;
  canReselect: boolean;
}) {
  const { receipt, files, empty_directories: directories } = transfer;
  const results = isAttachmentTransfer(receipt) ? [] : receipt.items;
  const [section, setSection] = useState<'files' | 'results'>();
  const [page, setPage] = useState(0);
  const sections = (['files', 'results'] as const).filter(key =>
    key === 'results' ? results.length : files.length + directories.length);
  const view = section && sections.includes(section) ? section : sections.at(-1);
  const count = view === 'results' ? results.length : files.length + directories.length;
  const lastPage = Math.max(0, Math.ceil(count / detailPageSize) - 1);
  const current = Math.min(page, lastPage);
  const start = current * detailPageSize;
  const end = start + detailPageSize;
  const prefix = `${transfer.workspaceName} · `;
  return <div className="transfer-detail">
    {error && <p className="transfer-problem" role="alert">{error}</p>}
    <dl><dt>{t(transfer.directory ? 'fileTree.transfer.target' : 'fileTree.transfer.attachment')}</dt>
      {transfer.directory ? <TransferPath as="dd" path={directory} prefix={prefix} hint={transfer.directory} />
        : <TransferHint as="dd" hint={directory}>{prefix}{directory}</TransferHint>}
      {transfer.server_source && <><dt>{t('fileTree.transfer.source')}</dt>
        <TransferPath as="dd" path={displayPath(transfer.server_source)} prefix={sourceName ? `${sourceName} · ` : undefined} hint={transfer.server_source} /></>}
      {progress && <><dt>{t('fileTree.transfer.column.progress')}</dt><dd>{progress}</dd></>}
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
    {view === 'files' && <div className="transfer-detail-items">
      {files.slice(start, end).map(file => <div className="transfer-detail-item" key={file.path}><TransferPath className="transfer-detail-path" path={file.path} />
        <span>{file.confirmed !== file.size ? `${formatByteSize(file.confirmed)} / ` : ''}{formatByteSize(file.size)}</span></div>)}
      {directories.slice(Math.max(0, start - files.length), Math.max(0, end - files.length))
        .map(path => <div className="transfer-detail-item" key={path}><TransferPath className="transfer-detail-path" path={`${path}/`} hint={path} /></div>)}
    </div>}
    {view === 'results' && <div className="transfer-detail-items">
      {results.slice(start, end).map(item => {
        const retry = receipt.kind === 'upload' && transferState(transfer) === 'rejected' && (item.state === 'pending' || item.state === 'conflict');
        const relative = retry ? decodeURIComponent(item.path.slice((transfer.directory?.length ?? 0) + 1)) : '';
        return <div className="transfer-detail-item" key={item.path}>
          <TransferPath className="transfer-detail-path" path={displayPath(item.path)} hint={item.path} /><span>{t(`fileTree.transfer.item.${item.state}`)}</span>
          {item.error && <TransferHint as="span" className="transfer-problem transfer-detail-path" hint={item.error}>{item.error}</TransferHint>}
          {retry && (transfer.server_source
            ? <button type="button" className="transfer-button button-with-icon" disabled={busy} onClick={() => void resume(item.path)}>{t('fileTree.transfer.retry')}</button>
            : chooseSource(transfer.original_paths.filter(path => path === relative || path.startsWith(`${relative}/`)), item.path))}
        </div>;
      })}
    </div>}
    {canReselect && chooseSource(files.map(file => file.path))}
  </div>;
}

export function FileTransferViewPanel({ visible, renderToolbar, hover }: { visible: boolean; renderToolbar: RenderPanelToolbar; hover: IHoverService }) {
  const environment = useSyncExternalStore(workspaceContext.subscribe, workspaceContext.getSnapshot);
  const handoffs = useSyncExternalStore(localDownloadHandoffs.subscribe, localDownloadHandoffs.getSnapshot);
  const [scope, setScope] = useState('client');
  const [filter, setFilter] = useState<TransferGroup | 'all'>('all');
  const [tracked, setTracked] = useState<ObservedTransfer | null>(null);
  const [receipts, setReceipts] = useState<Record<string, ObservedTransfer[]>>({});
  const [snapshots, setSnapshots] = useState<Record<string, number>>({});
  const detailsRead = useRef<{ key: string; snapshot: number | undefined }>();
  const [problems, setProblems] = useState<Record<string, string>>({});
  const [changing, setChanging] = useState<ReadonlySet<string>>(() => new Set());
  const choices = environment.workspaces.filter(workspace => workspace.status === 'ready')
    .map(workspace => ({ value: gatewayWorkspaceKey(workspace), label: workspace.name }));
  const visibleOwners = choices.filter(choice => scope === 'client' || scope === 'all' || choice.value === scope);
  const targets = JSON.stringify(visibleOwners);

  useEffect(() => {
    if (!visible) { setTracked(null); return; }
    setReceipts({});
    setProblems({});
    const owners = JSON.parse(targets) as typeof choices;
    setTracked(previous => owners.some(owner => owner.value === previous?.workspace) ? previous : null);
    const releases = owners.map(({ value: workspace, label: workspaceName }) => {
      const advanceTracked = (items: readonly FileTransferView[]) => setTracked(previous => {
        if (previous?.workspace !== workspace) return previous;
        const current = items.find(item => item.receipt.operation_id === previous.receipt.operation_id);
        return current && current.receipt.receipt_revision > previous.receipt.receipt_revision
          ? { ...current, workspace, workspaceName } : previous;
      });
      return observeWorkspaceFileTransfers(0, workspace, {
        update: (items, snapshot) => {
          setReceipts(previous => ({ ...previous, [workspace]: items.map(item => ({ ...item, workspace, workspaceName })) }));
          advanceTracked(items);
          if (snapshot) setSnapshots(previous => ({ ...previous, [workspace]: (previous[workspace] ?? 0) + 1 }));
          setProblems(previous => previous[workspace] ? { ...previous, [workspace]: '' } : previous);
        },
        outsidePage: item => advanceTracked([item]),
        error: error => {
          setTracked(previous => previous?.workspace === workspace ? null : previous);
          setReceipts(previous => ({ ...previous, [workspace]: [] }));
          setProblems(previous => ({ ...previous, [workspace]: errorMessage(error) }));
        },
      });
    });
    return () => releases.forEach(release => release());
  }, [visible, targets]);

  const client = fileTransferClientId();
  const trackedWorkspace = tracked?.workspace;
  const trackedId = tracked?.receipt.operation_id;
  const page = trackedWorkspace ? receipts[trackedWorkspace] : undefined;
  const onPage = page?.find(item => item.receipt.operation_id === trackedId);
  const readDetails = tracked?.summary != null;
  const trackedVersion = tracked?.receipt.receipt_revision;
  const trackedSnapshot = trackedWorkspace ? snapshots[trackedWorkspace] : undefined;
  const trackedOnPage = onPage != null;
  const pageReady = page !== undefined;
  useEffect(() => {
    if (!visible || !trackedWorkspace || !trackedId || !pageReady || !readDetails && trackedOnPage) return;
    const key = `${trackedWorkspace}/${trackedId}`;
    if (!readDetails && detailsRead.current?.key === key && detailsRead.current.snapshot === trackedSnapshot) return;
    const controller = new AbortController();
    void getWorkspaceFileTransferDetails(0, trackedWorkspace, trackedId, controller.signal).then(result => {
      if (controller.signal.aborted) return;
      detailsRead.current = { key, snapshot: trackedSnapshot };
      setTracked(previous => previous?.workspace === trackedWorkspace && previous.receipt.operation_id === trackedId
        && result.receipt.receipt_revision >= previous.receipt.receipt_revision
        ? { ...result, workspace: trackedWorkspace, workspaceName: previous.workspaceName } : previous);
    }).catch(error => {
      if (controller.signal.aborted) return;
      if (error instanceof HttpRequestError && [401, 403, 404].includes(error.status)) {
        setTracked(previous => previous?.workspace === trackedWorkspace && previous.receipt.operation_id === trackedId ? null : previous);
        setProblems(previous => ({ ...previous, [trackedWorkspace]: errorMessage(error) }));
      } else setProblems(previous => ({ ...previous, [key]: errorMessage(error) }));
    });
    return () => controller.abort();
  }, [visible, trackedWorkspace, trackedId, trackedSnapshot, readDetails, readDetails ? trackedVersion : null, trackedOnPage, pageReady]);
  const items = visibleOwners.flatMap(owner => receipts[owner.value] ?? []).filter(item =>
    scope !== 'client' || item.client_id === client);
  const trackedVisible = tracked && pageReady && visibleOwners.some(owner => owner.value === tracked.workspace)
    && (scope !== 'client' || tracked.client_id === client);
  if (trackedVisible && !onPage) items.push(tracked);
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
      if (isAttachmentTransfer(transfer.receipt)) {
        await sendAttachmentTransfer(0, transfer.workspace, transfer.receipt.operation_id, entries[0].file, undefined);
        return;
      }
      await sendWorkspaceUpload(0, transfer.workspace, entries, { client_operation_id: transfer.receipt.operation_id }, undefined, retryPath);
    });
    return <TransferSourceButton paths={paths} disabled={changing.has(key)} retry={Boolean(retryPath)} onSelect={files => void resume(files)} />;
  }

  const selectedScope = choices.find(choice => choice.value === scope)?.label
    ?? t(scope === 'all' ? 'fileTree.transfer.allWorkspaces' : 'fileTree.transfer.thisClient');
  return <TransferHover.Provider value={hover}><div className="boxteam-file-transfers">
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
            const open = tracked?.workspace === transfer.workspace && tracked.receipt.operation_id === receipt.operation_id;
            const details = open && tracked.receipt.receipt_revision >= receipt.receipt_revision ? tracked : transfer;
            const state = transferState(transfer);
            const inReceive = state === 'receiving' || state === 'paused';
            const sourceInterrupted = inReceive && transfer.pause_requested;
            const waitingForSource = sourceInterrupted && (transfer.resume_after ?? 0) * 1000 > clock;
            const status = busy ? t('fileTree.transfer.changing') : waitingForSource ? t('fileTree.transfer.awaitingSource')
              : sourceInterrupted ? t('fileTree.transfer.sourceDisconnected')
              : state === 'rejected' && !isAttachmentTransfer(receipt) && receipt.effect === 'partial' ? t('fileTree.transfer.partiallyPublished')
              : isAttachmentTransfer(receipt) && state === "committed" ? t("fileTree.transfer.attachmentComplete")
              : t(`fileTree.transfer.state.${state}`);
            const entryCount = transfer.summary?.entry_count ?? files.length + directories.length;
            const title = transferTitle(transfer);
            const directory = transfer.directory ? displayPath(transfer.directory)
              : `${t('fileTree.transfer.attachment')} · ${transfer.session_id}`;
            const total = transfer.summary?.total ?? files.reduce((sum, file) => sum + file.size, 0);
            const confirmedBytes = transfer.summary?.confirmed ?? files.reduce((sum, file) => sum + file.confirmed, 0);
            const bytes = inReceive && total > 0 ? `${formatByteSize(confirmedBytes)} / ${formatByteSize(total)}` : null;
            const progressText = bytes ? `${bytes} · ${Math.floor(confirmedBytes / total * 100)}%` : null;
            const direction = t(transfer.server_source ? 'fileTree.transfer.direction.server' : 'fileTree.transfer.direction.upload');
            const destination = `${transfer.workspaceName} · ${directory}`;
            const sourceOwner = open && transfer.server_source ? serverFileSourceOwner(transfer.server_source) : null;
            const sourceName = sourceOwner && choices.find(choice => choice.value === sourceOwner)?.label;
            const tone = state === 'committed' ? 'success' : state === 'paused' || waitingForSource ? 'paused' : transferGroup(transfer);
            const error = problems[key] || receipt.error_detail || (isAttachmentTransfer(receipt) ? null : receipt.items.find(item => item.error)?.error);
            const control = (action: 'pause' | 'cancel') => runAction(key, () => controlFileTransfer(0, transfer.workspace, receipt.operation_id, action));
            const targetDirectory = transfer.directory;
            const reveal = (directory: string) => runAction(key, () => revealWorkspaceFileEntry(0, directory, transfer.workspace));
            const resume = (retryPath?: string) => runAction(key, () => resumeServerFileTransfer(0, transfer.workspace, receipt.operation_id, retryPath));
            return <li className="transfer-entry" key={key}>
              <div className="transfer-columns transfer-row">
                <TransferHint as="button" type="button" className="transfer-file button-with-icon" aria-expanded={open}
                  hint={`${title}\n${direction} · ${destination}`} onClick={() => setTracked(open ? null : transfer)}>
                  <span className={`codicon codicon-${open ? 'chevron-down' : 'chevron-right'} transfer-chevron`} aria-hidden="true" />
                  <span className={`codicon codicon-${transfer.server_source ? 'arrow-swap' : 'cloud-upload'} transfer-direction`} aria-hidden="true" />
                  <span className="transfer-name">{title}</span>
                  {entryCount > 1 && <small>{t('fileTree.transfer.entryCount', entryCount)}</small>}
                </TransferHint>
                {transfer.directory ? <TransferPath className="transfer-destination" path={directory} prefix={`${transfer.workspaceName} · `} />
                  : <TransferHint as="span" className="transfer-destination" hint={destination}>{destination}</TransferHint>}
                <div className="transfer-state">
                  <TransferHint as="span" className="transfer-status" data-tone={tone} hint={status}>{status}</TransferHint>
                  {error && <TransferHint as="span" className="codicon codicon-warning transfer-problem" role="img" aria-label={error} hint={error} />}
                </div>
                <div className="transfer-progress">
                  {progressText ? <TransferHint as="div" className="transfer-meter" hint={progressText}>
                    <progress max={total} value={confirmedBytes} aria-label={t('fileTree.transfer.confirmed')}
                      aria-valuetext={progressText} tabIndex={0} />
                    <span className="transfer-meter-label" aria-hidden="true">{bytes}</span>
                  </TransferHint>
                    : total > 0 ? <span>{formatByteSize(total)}</span> : null}
                </div>
                <div className="transfer-actions">
                  {state === 'receiving' && !transfer.pause_requested && <TransferHint as="button" type="button" className="transfer-button button-with-icon" data-compact-label="" disabled={busy} onClick={() => void control('pause')} aria-label={t('fileTree.transfer.pause')} hint={t('fileTree.transfer.pause')}>
                    <span className="codicon codicon-debug-pause" aria-hidden="true" /><span className="button-label">{t('fileTree.transfer.pause')}</span>
                  </TransferHint>}
                  {inReceive && !waitingForSource && (state === 'paused' || transfer.pause_requested) && (transfer.server_source
                    ? <TransferHint as="button" type="button" className="transfer-button button-with-icon" data-compact-label="" disabled={busy} onClick={() => void resume()} aria-label={t('fileTree.transfer.resumeServer')} hint={t('fileTree.transfer.resumeServer')}>
                      <span className="codicon codicon-debug-continue" aria-hidden="true" /><span className="button-label">{t('resources.action.resume')}</span>
                    </TransferHint>
                    : details.summary
                      ? <button type="button" className="transfer-button button-with-icon" onClick={() => setTracked(transfer)}>{t('fileTree.transfer.reselect')}</button>
                      : chooseSource(key, details, details.files.map(file => file.path)))}
                  {inReceive && <TransferHint as="button" type="button" className="transfer-button button-with-icon" data-compact-label="" disabled={busy} onClick={() => void control('cancel')} aria-label={t('fileTree.transfer.cancel')} hint={t('fileTree.transfer.cancel')}>
                    <span className="codicon codicon-close" aria-hidden="true" /><span className="button-label">{t('fileTree.transfer.cancel')}</span>
                  </TransferHint>}
                  {targetDirectory && (state === 'committed' || state === 'rejected') && <TransferHint as="button" type="button" className="transfer-button button-with-icon" data-compact-label="" disabled={busy} onClick={() => void reveal(targetDirectory)} aria-label={t('fileTree.transfer.openTarget')} hint={t('fileTree.transfer.revealTarget')}>
                    <span className="codicon codicon-folder-opened" aria-hidden="true" /><span className="button-label">{t('fileTree.transfer.openTarget')}</span>
                  </TransferHint>}
                </div>
              </div>
              {problems[key] && !open && <span className="visually-hidden" role="alert">{problems[key]}</span>}
              {open && details.summary && <p className="transfer-detail" role={error ? 'alert' : 'status'}>{error || t('fileTree.transfer.loading')}</p>}
              {open && !details.summary && <TransferDetails transfer={details} directory={directory} sourceName={sourceName} error={error} progress={progressText} busy={busy}
                chooseSource={(paths, retryPath) => chooseSource(key, details, paths, retryPath)} resume={resume}
                canReselect={state === 'receiving' && !transfer.pause_requested && !transfer.server_source} />}
            </li>;
          })}
          {visibleDownloads.map(download => <li className="transfer-entry transfer-columns transfer-row" key={download.id}>
            <TransferHint as="div" className="transfer-file transfer-download" hint={`${download.name}\n${t('fileTree.transfer.direction.download')}`}>
              <span className="codicon codicon-cloud-download transfer-direction" aria-hidden="true" />
              <span className="transfer-name">{download.name}</span>
            </TransferHint>
            <span className="transfer-destination">{download.workspace && choices.find(choice => choice.value === download.workspace)?.label}</span>
            <TransferHint as="span" className="transfer-status" data-tone="history" hint={t('fileTree.transfer.downloadHandoff')}>{t('fileTree.transfer.downloadHandoff')}</TransferHint>
          </li>)}
        </ul>
      </>}
    </div>
  </div></TransferHover.Provider>;
}
