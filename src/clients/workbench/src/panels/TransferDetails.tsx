import PathLabel from '../../../web/src/components/feedback/PathLabel.js';
import { createContext, createElement, useContext, useLayoutEffect, useRef, useState, type ComponentPropsWithoutRef, type ReactNode } from 'react';
import { t } from '../../../shared/core/i18n/index.js';
import { formatByteSize } from '../../../web/src/utils/format.js';
import { isAttachmentTransfer, type FileTransferView } from '../../../web/src/api/workspaceFileTransfers.js';
import type { ObservedTransfer } from './useFileTransfers.js';
import { getDefaultHoverDelegate } from '../../upstream/src/vs/base/browser/ui/hover/hoverDelegateFactory.js';
import type { IManagedHover } from '../../upstream/src/vs/base/browser/ui/hover/hover.js';
import type { IHoverService } from '../../upstream/src/vs/platform/hover/browser/hover.js';

export function transferState(transfer: FileTransferView) {
  return transfer.receipt.error_code === 'transfer_expired' ? 'expired' : transfer.receipt.state;
}

export function displayPath(uri: string) {
  const path = new URL(uri).pathname.split('/').slice(1);
  const resources = path.indexOf('resources');
  const relative = path.slice(resources === -1 ? 0 : resources + 3).map(decodeURIComponent).join('/');
  return relative || t('fileTree.transfer.root');
}

const detailPageSize = 20;
export const TransferHover = createContext<IHoverService | null>(null);

export function TransferHint<Tag extends 'button' | 'div' | 'span' | 'dd'>({ as, hint, ...props }: {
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

export function TransferPath({ as = 'span', path, prefix = '', hint = prefix + path, className }: {
  as?: 'span' | 'dd';
  path: string;
  prefix?: string;
  hint?: string;
  className?: string;
}) {
  const Tag = as;
  return <Tag className={className}><PathLabel path={path} prefix={prefix} hint={hint} /></Tag>;
}

export function TransferSourceButton({ paths, disabled, retry, onSelect }: {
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
      <span className="button-label">{description}</span>
    </TransferHint>
    {paths.length > 0 && <input ref={input} type="file" hidden multiple disabled={disabled} onChange={event => {
      const files = Array.from(event.currentTarget.files ?? []);
      if (files.length) onSelect(files);
      event.currentTarget.value = '';
    }} />}
  </>;
}

export function TransferDetails({ transfer, directory, sourceName, progress, busy, chooseSource, resume, canReselect }: {
  transfer: ObservedTransfer;
  directory: string;
  sourceName: string | null | undefined;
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
