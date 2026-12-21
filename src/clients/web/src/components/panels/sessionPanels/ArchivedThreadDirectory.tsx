import type { SessionThreadDirectoryDTO } from "../../../types/protocol_generated/backyard/workspace/v2/public.js";
import { t } from "../../../../../shared/core/i18n/index.js";
import { copyTextToClipboard } from "../../../utils/clipboard";
import ListFeedback from "../../feedback/ListFeedback";
import PanelFeedback from "../../feedback/PanelFeedback";
import ThreadDirectoryRowButton from "./ThreadDirectoryRowButton";

export function ArchivedThreadDirectory({ archive, archiveButton, filter, setFilter, emptyArchive, committedThreads,
  sessionArchived, activeThreadId, openThread, forkThread, restoreThread, canDelete, removeSession, removeThread }: {
  archive: Pick<SessionThreadDirectoryDTO, 'items'> & { loading: boolean; error?: string; cursor?: string; read(cursor?: string): Promise<void> };
  archiveButton: React.ReactNode;
  filter: string;
  setFilter(value: string): void;
  emptyArchive: boolean;
  committedThreads: ReadonlySet<string>;
  sessionArchived: boolean;
  activeThreadId: string;
  openThread(id: string, title: string): void;
  forkThread(id: string): void;
  restoreThread?: (id: string) => Promise<void>;
  canDelete: boolean;
  removeSession(): void;
  removeThread(id: string, title: string): Promise<void>;
}) {
  return <section className="panel-view child-thread-panel" aria-busy={archive.loading} aria-label={t('child.panel')}>
    <div className="child-thread-archive">{archiveButton}
      {archive.error && archive.items.length > 0 && <PanelFeedback message={archive.error}
        retry={() => void archive.read(archive.cursor)} retrying={archive.loading} />}
    </div>
    <input type="search" className="panel-search-input" aria-label={t('thread.archive.searchThreads')}
      placeholder={t('thread.archive.searchThreads')} value={filter} maxLength={512}
      onChange={event => setFilter(event.currentTarget.value)} />
    {archive.error && !archive.items.length && <ListFeedback kind="error" message={archive.error}
      retry={() => void archive.read()} retrying={archive.loading} />}
    {archive.items.length === 0 && !archive.loading && !archive.error ? <div className="empty-state">
      {t(emptyArchive ? 'thread.archive.noThreads' : 'thread.archive.noMatches')}
    </div> : null}
    <div className="child-thread-list" role="list">
      {archive.items.filter(row => !committedThreads.has(row.thread_id)).map(row => <article className="child-thread-item" role="listitem" key={row.thread_id} data-thread-id={row.thread_id}>
        <div className="child-thread-row">
          <ThreadDirectoryRowButton type="button" className="child-thread-main button-with-icon"
            tooltip={`${row.title}\n${t(sessionArchived ? 'thread.archive.sessionArchived' : 'thread.archive.threadArchived')}\n${row.thread_id}`}
            aria-current={row.thread_id === activeThreadId ? 'page' : undefined} onClick={() => openThread(row.thread_id, row.title)}
            actions={() => [
              { id: 'forkThread', label: t('child.fork'), tooltip: t('child.fork'), run: () => forkThread(row.thread_id) },
              { id: 'copyThreadId', label: t('resources.copyId'), tooltip: t('resources.copyId'), run: () => copyTextToClipboard(row.thread_id) },
              ...(restoreThread && row.archived_at ? [{
                id: 'restoreThread', label: t('thread.archive.restoreThread'), tooltip: t('thread.archive.restoreThread'), run: () => restoreThread(row.thread_id),
              }] : []),
              ...(canDelete ? row.kind === 'main' ? [{
                id: 'deleteSession', label: t('navigation.sessions.permanentlyDelete'), tooltip: t('navigation.sessions.permanentlyDelete'), run: removeSession,
              }] : [{
                id: 'deleteThread', label: t('thread.deletion.action'), tooltip: t('thread.deletion.action'), run: () => removeThread(row.thread_id, row.title),
              }] : []),
            ]}>
            <span className={`child-thread-icon codicon ${row.archived_at ? 'codicon-archive' : 'codicon-git-branch'}`} aria-hidden="true" />
            <span className="child-thread-copy"><strong>{row.kind === 'main' ? t('child.main') : row.title}</strong></span>
            <span className="child-thread-status">
              <span className="child-thread-status-label">{t(sessionArchived ? 'thread.archive.sessionArchived' : 'thread.archive.threadArchived')}</span>
            </span>
          </ThreadDirectoryRowButton>
        </div>
      </article>)}
    </div>
    {archive.cursor ? <button type="button" disabled={archive.loading} onClick={() => void archive.read(archive.cursor)}>{t('thread.archive.more')}</button> : null}
  </section>;
}
