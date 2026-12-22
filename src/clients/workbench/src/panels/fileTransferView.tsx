import { workspaceLabels } from '../../../web/src/components/workspace/workspaceOptions.js';
import { useFileTransfers, type ObservedTransfer } from './useFileTransfers.js';
import { transferState, displayPath, TransferDetails, TransferHint, TransferHover, TransferPath, TransferSourceButton } from './TransferDetails.js';
import PanelFeedback from '../../../web/src/components/feedback/PanelFeedback.js';
import { useEffect, useState, useSyncExternalStore } from 'react';
import { t } from '../../../shared/core/i18n/index.js';
import { errorMessage } from '../../../web/src/utils/errorMessage.js';
import { formatByteSize } from '../../../web/src/utils/format.js';
import { gatewayWorkspaceKey } from '../../../web/src/api/workspaceIdentity.js';
import { revealWorkspaceFileEntry } from '../../../web/src/api/workspaceFilesystem.js';
import type { RenderPanelToolbar } from '../../../web/src/components/panels/bottomPanel/PanelToolbar.js';
import { localDownloadHandoffs } from '../../../web/src/utils/fileTransferHost.js';
import {
  controlFileTransfer, fileTransferClientId, isAttachmentTransfer, sendAttachmentTransfer,
  resumeServerFileTransfer, sendWorkspaceUpload, serverFileSourceOwner, type FileTransferView,
} from '../../../web/src/api/workspaceFileTransfers.js';
import { workspaceContext } from '../workspace/workspaceContext.js';
import type { IHoverService } from '../../upstream/src/vs/platform/hover/browser/hover.js';
import css from './fileTransferView.css?text';

const groups = ['active', 'attention', 'history'] as const;
type TransferGroup = (typeof groups)[number];

function transferGroup(transfer: FileTransferView): TransferGroup {
  const state = transferState(transfer);
  if ((state === 'receiving' && transfer.pause_requested) || state === 'paused' || state === 'rejected'
      || state === 'dependency_failed' || !isAttachmentTransfer(transfer.receipt) && transfer.receipt.effect === 'unverified') return 'attention';
  return state === 'receiving' || state === 'queued' || (state === 'running' || state === 'processing') ? 'active' : 'history';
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

export function FileTransferViewPanel({ visible, renderToolbar, hover }: { visible: boolean; renderToolbar: RenderPanelToolbar; hover: IHoverService }) {
  const environment = useSyncExternalStore(workspaceContext.subscribe, workspaceContext.getSnapshot);
  const handoffs = useSyncExternalStore(localDownloadHandoffs.subscribe, localDownloadHandoffs.getSnapshot);
  const [scope, setScope] = useState('client');
  const [filter, setFilter] = useState<TransferGroup | 'all'>('all');
  const [changing, setChanging] = useState<ReadonlySet<string>>(() => new Set());
  const [actionErrors, setActionErrors] = useState<Record<string, string>>({});
  const label = workspaceLabels(environment.workspaces);
  const choices = environment.workspaces.filter(workspace => workspace.status === 'ready')
    .map(workspace => ({ value: gatewayWorkspaceKey(workspace), label: label(workspace) }));
  const selected = environment.workspaces.find(workspace => gatewayWorkspaceKey(workspace) === scope);
  const visibleOwners = choices.filter(choice => scope === 'client' || scope === 'all' || choice.value === scope);
  const { tracked, setTracked, receipts, problems, pageReady, onPage, detailError, retryDetails, retryObservation } = useFileTransfers(visible, visibleOwners);
  const client = fileTransferClientId();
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
  const loading = environment.loading || visibleOwners.some(owner => !problems[owner.value] && receipts[owner.value] === undefined);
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
    setActionErrors(previous => ({ ...previous, [key]: '' }));
    try {
      await action();
    } catch (error) {
      setActionErrors(previous => ({ ...previous, [key]: errorMessage(error) }));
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
    return <TransferSourceButton paths={paths} disabled={changing.has(key) || !!problems[transfer.workspace]} retry={Boolean(retryPath)} onSelect={files => void resume(files)} />;
  }

  const unavailableScope = scope !== 'all' && scope !== 'client' && !visibleOwners.length
    ? t('fileTree.transfer.unavailableScope', selected ? label(selected) : scope) : undefined;
  const issues = [environment.error, unavailableScope, ...unavailable.map(owner => owner.label + ' · ' + problems[owner.value])].filter(Boolean);
  const selectedScope = choices.find(choice => choice.value === scope)?.label
    ?? unavailableScope ?? t(scope === 'all' ? 'fileTree.transfer.allWorkspaces' : 'fileTree.transfer.thisClient');
  return <TransferHover.Provider value={hover}><div className="backyard-file-transfers">
    <style>{css}</style>
    {renderToolbar([{ id: 'transferScope', kind: 'select', value: scope, label: selectedScope, primary: true, onChange: setScope,
      search: { label: t('workbench.workspace.search'), fixed: [
        { value: 'client', label: t('fileTree.transfer.thisClient') }, { value: 'all', label: t('fileTree.transfer.allWorkspaces') },
      ] }, options: choices }])}
    <div className="transfer-filters" role="group" aria-label={t('fileTree.transfer.filterLabel')}>
      {issues.length > 0 && <PanelFeedback message={issues.join('\n\n')} count={issues.length}
        retry={unavailable.length ? retryObservation : undefined} summary={environment.error || unavailableScope || t('panelFeedback.unavailableWorkspaces', unavailable.length)} />}
      {(['all', ...groups] as const).map(group => {
        const count = group === 'all' ? items.length + downloads.length : byGroup[group].length + (group === 'history' ? downloads.length : 0);
        return <button key={group} type="button" aria-pressed={filter === group} onClick={() => setFilter(group)}>
          {t(`fileTree.transfer.filter.${group}`)}{count > 0 && <span>{count}</span>}
        </button>;
      })}
    </div>
    <div className="transfer-list" aria-busy={loading}>
      {!hasRows && !issues.length && <div className="transfer-empty">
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
            const busy = changing.has(key) || !!problems[transfer.workspace];
            const open = tracked?.workspace === transfer.workspace && tracked.receipt.operation_id === receipt.operation_id;
            const details = open && tracked.receipt.receipt_revision >= receipt.receipt_revision ? tracked : transfer;
            const state = transferState(transfer);
            const inReceive = state === 'receiving' || state === 'paused';
            const sourceInterrupted = inReceive && transfer.pause_requested;
            const waitingForSource = sourceInterrupted && (transfer.resume_after ?? 0) * 1000 > clock;
            const status = problems[transfer.workspace] ? t('fileTree.transfer.stale') : busy ? t('fileTree.transfer.changing') : waitingForSource ? t('fileTree.transfer.awaitingSource')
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
            const error = [actionErrors[key], receipt.error_detail || (isAttachmentTransfer(receipt) ? null : receipt.items.find(item => item.error)?.error)].filter(Boolean).join('\n');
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
                {transfer.directory ? <TransferPath className="transfer-destination" path={directory} hint={destination + "\n" + transfer.directory} prefix={`${transfer.workspaceName} · `} />
                  : <TransferHint as="span" className="transfer-destination" hint={destination}>{destination}</TransferHint>}
                <div className="transfer-state">
                  <TransferHint as="span" className="transfer-status" data-tone={tone} hint={status}>{status}</TransferHint>
                  {error && <PanelFeedback message={error} />}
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
                      ? <button type="button" className="transfer-button button-with-icon" disabled={busy || open} onClick={() => setTracked(transfer)}>{t('fileTree.transfer.prepareResume')}</button>
                      : chooseSource(key, details, details.files.map(file => file.path)))}
                  {inReceive && <TransferHint as="button" type="button" className="transfer-button button-with-icon" data-compact-label="" disabled={busy} onClick={() => void control('cancel')} aria-label={t('fileTree.transfer.cancel')} hint={t('fileTree.transfer.cancel')}>
                    <span className="codicon codicon-close" aria-hidden="true" /><span className="button-label">{t('fileTree.transfer.cancel')}</span>
                  </TransferHint>}
                  {targetDirectory && (state === 'committed' || state === 'rejected') && <TransferHint as="button" type="button" className="transfer-button button-with-icon" data-compact-label="" disabled={busy} onClick={() => void reveal(targetDirectory)} aria-label={t('fileTree.transfer.openTarget')} hint={t('fileTree.transfer.revealTarget')}>
                    <span className="codicon codicon-folder-opened" aria-hidden="true" /><span className="button-label">{t('fileTree.transfer.openTarget')}</span>
                  </TransferHint>}
                </div>
              </div>
              {open && detailError && <div className="transfer-detail"><PanelFeedback message={detailError} retry={busy ? undefined : retryDetails} /></div>}
              {open && details.summary && !detailError && !problems[transfer.workspace] && <p className="transfer-detail" role="status">{t('fileTree.transfer.loading')}</p>}
              {open && !details.summary && <TransferDetails transfer={details} directory={directory} sourceName={sourceName} progress={progressText} busy={busy}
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
