import type { SessionThreadDirectoryDTO } from "../../../types/protocol_generated/boxteam/workspace/v2/public.js";
import ListFeedback from '../../feedback/ListFeedback.js';
import PanelFeedback from '../../feedback/PanelFeedback.js';
import { useActionFeedback } from '../../feedback/ActionButton.js';
import { t } from "../../../../../shared/core/i18n/index.js";
import { useCallback, useRef, useState, type ComponentProps } from "react";
import type { ChildThreadSummary } from "../../../types/backend";
import { copyTextToClipboard } from "../../../utils/clipboard";
import { formatDateTime } from "../../../utils/format";
import {
  childThreadStatusClass,
  childThreadStatusLabel,
} from "./childThreadStatus";
import { errorMessage } from "../../../utils/errorMessage";
import type { useInlineThreadConversation } from "../../../hooks/session/useInlineThreadConversation";
import ChildThreadConversation from "./ChildThreadConversation";
import type { ChildThreadForkPoint } from "./ChildThreadConversation";
import { useChatItemMenu, type ChatItemMenuAction } from "../../chat/itemContextMenu";
import TooltipButton from "../../overlays/TooltipButton";

/** child thread 在列表中的图标；用分支语义表达“从 owner 会话派生”。 */
const CHILD_THREAD_ICON = "codicon-git-branch";

/**
 * 会话标签页内独立的 Thread 索引。
 * Thread 属于当前 Session，不是导航子 Session 或运行连接；
 * 数据由 App 层加载后通过 props 传入，组件本身不持有业务状态权威。
 */
export default function ChildThreadPanel({
  threads,
  loading,
  error,
  loaded,
  sessionId,
  mainThreadId,
  activeThreadId,
  onRefresh,
  onOpenMainThread,
  onOpenThread,
  onForkFromThread, onArchiveThread, onDeleteThread, onDeleteSession, archiveButton,
  conversation,
}: {
  threads: ChildThreadSummary[];
  loading: boolean;
  error: string | null;
  loaded: boolean;
  sessionId: string;
  /** 当前会话在权威 catalog 中解析出的 canonical main thread ID。 */
  mainThreadId: string | null;
  /** 当前编辑器所属的 thread id。 */
  activeThreadId: string | null;
  onRefresh: () => void;
  onOpenMainThread: () => void;
  onOpenThread: (thread: ChildThreadSummary) => void;
  onArchiveThread?: (threadId: string) => Promise<void>;
  onDeleteThread?: (threadId: string, title: string) => Promise<void>;
  onDeleteSession?: () => Promise<void>;
  archiveButton?: React.ReactNode;
  onForkFromThread?: (threadId: string, point: ChildThreadForkPoint) => void;
  conversation: ReturnType<typeof useInlineThreadConversation>;
}) {
  const [copied, setCopied] = useActionFeedback();
  const [copyError, setCopyError] = useState("");
  const [menuOrder, setMenuOrder] = useState<string[] | null>(null);
  const selectedThreadIdRef = useRef<string | null>(null);
  selectedThreadIdRef.current = conversation.selectedThread?.thread_id ?? null;
  const onForkFromThreadRef = useRef(onForkFromThread);
  onForkFromThreadRef.current = onForkFromThread;
  const forkSelectedThread = useCallback((point: ChildThreadForkPoint) => {
    const selectedThreadId = selectedThreadIdRef.current;
    if (selectedThreadId) onForkFromThreadRef.current?.(selectedThreadId, point);
  }, []);
  const isMainCurrent = mainThreadId !== null && mainThreadId === activeThreadId;
  let displayedThreads = threads;
  if (menuOrder) {
    const threadsById = new Map(threads.map(thread => [thread.thread_id, thread]));
    displayedThreads = menuOrder.flatMap(id => {
      const thread = threadsById.get(id);
      return thread ? [thread] : [];
    });
  }

  const handleCopyThreadId = (threadId: string) => {
    setCopyError("");
    return copyTextToClipboard(threadId)
      .then(() => setCopied({ id: threadId, message: t("child.copied", threadId) }))
      .catch((cause: unknown) => setCopyError(t("child.copyFailed", errorMessage(cause))));
  };

  function threadActions(threadId: string, canFork: boolean): ChatItemMenuAction[] {
    return [
      ...(onForkFromThread && canFork ? [{
        id: "forkThread", label: t("child.fork"), tooltip: t("child.fork"),
        run: () => onForkFromThread(threadId, {}),
      }] : []),
      { id: "copyThreadId", label: t("resources.copyId"), tooltip: t("child.copyId", threadId),
        run: () => handleCopyThreadId(threadId) },
    ];
  }

  return (
    <section className="panel-view child-thread-panel" aria-busy={loading} aria-label={t("child.panel")} data-child-owner-session={sessionId}>
      <div className="child-thread-archive">
        {archiveButton}
        {(copyError || (error && (mainThreadId || threads.length > 0))) && <PanelFeedback
          message={[copyError, error && t("child.loadFailed", error)].filter(Boolean).join("\n")}
          retry={error && sessionId ? onRefresh : undefined} retrying={loading}
          actions={copyError && <button type="button" onClick={() => setCopyError("")}>{t("child.dismiss")}</button>} />}
      </div>
      {copied && <span className="feedback-announcement" role="status">{copied.message}</span>}
      {error && !mainThreadId && !threads.length && <ListFeedback kind="error" message={t("child.loadFailed", error)}
        retry={sessionId ? onRefresh : undefined} retrying={loading} />}
      {!loading && !error && !mainThreadId && threads.length === 0 && sessionId ? (
        <div className="empty-state">

          {t("child.empty")}
        </div>
      ) : null}
      {!loading && !error && threads.length === 0 && !sessionId ? (
        <div className="empty-state">{t("child.selectSession")}</div>
      ) : null}

      {(threads.length > 0 || Boolean(sessionId)) ? (
        <div className="child-thread-list" role="list">
          {sessionId ? (
            <article
              className="child-thread-item child-thread-owner-item"
              role="listitem"
              data-thread-id={mainThreadId ?? undefined}
            >
              <div className="child-thread-row">
                <ChildThreadRowButton
                  type="button"
                  className="child-thread-main button-with-icon"
                  onClick={() => {
                    if (mainThreadId) onOpenMainThread();
                  }}
                  disabled={!mainThreadId}
                  tooltip={isMainCurrent ? `${t("child.openMain")}\n${t("child.currentThread")}` : t("child.openMain")}
                  actions={mainThreadId ? () => [...threadActions(mainThreadId, true),
                    ...(onDeleteSession ? [{ id: "deleteSession", label: t("navigation.sessions.permanentlyDelete"), tooltip: t("navigation.sessions.permanentlyDelete"), run: onDeleteSession }] : []),
                  ] : undefined}
                  aria-label={t("child.openMain")}
                  aria-current={isMainCurrent ? "page" : undefined}
                >
                  <span
                    className={`child-thread-icon codicon ${copied?.id === mainThreadId ? "codicon-check" : "codicon-home"}`}
                    aria-hidden="true"
                  />
                  <span className="child-thread-copy">
                    <strong>{t("child.main")}</strong>
                  </span>
                  {isMainCurrent ? (
                    <span className="child-thread-status child-thread-status-running">
                      <span className="child-thread-status-label">{t("child.currentThread")}</span>
                    </span>
                  ) : null}
                </ChildThreadRowButton>
              </div>
            </article>
          ) : null}
          <div className="child-thread-children" role="presentation">
            {displayedThreads.map((thread) => {
              const isCurrent = thread.thread_id === activeThreadId;
              const archive = thread.archive_operation;
              const statusLabel = archive?.state === "running" ? t("thread.archive.stopping")
                : archive?.state === "rejected" ? t("thread.archive.failed") : childThreadStatusLabel(thread.status);
              const status = archive?.state === "running" ? "pending" : archive?.state === "rejected" ? "failed" : thread.status;
              const title = thread.title ?? thread.thread_id;
              const subtitle = [thread.subagent_type, formatDateTime(thread.created_at)]
                .filter(Boolean).join(" · ");
              const hasReport = Boolean(thread.report_turn_id && thread.report_status && thread.report_status !== "unknown");
              const unreadReport = hasReport && conversation.isUnread(thread);
              const reportLabel = t(unreadReport ? "child.newReport" : "child.report");
              const runtime = thread.runtime;
              const tooltip = [
                t("child.openConversation", title),
                subtitle,
                statusLabel,
                archive?.error_detail,
                runtime && [
                  { cold: t("child.runtime.cold"), loading: t("child.runtime.loading"), resident: t("child.runtime.resident"),
                    unloading: t("child.runtime.unloading") }[runtime.residency],
                  runtime.cold_eligible ? t("child.runtime.eligible") : "",
                  runtime.last_activity_at ? t("child.lastActivity", formatDateTime(runtime.last_activity_at)) : "",
                  runtime.idle_deadline ? t("child.idleDeadline", formatDateTime(runtime.idle_deadline)) : "",
                ].filter(Boolean).join(" · "),
                ...(runtime?.blockers.map(blocker => blocker.reason) ?? []),
                thread.admission_state ? t("child.admission", thread.admission_state) : null,
              ].filter(Boolean).join("\n");
              return (
                <article
                  key={thread.thread_id}
                  className="child-thread-item"
                  role="listitem"
                  data-start-status={thread.status}
                  data-thread-id={thread.thread_id}
                >
                  <div className="child-thread-row">
                    <ChildThreadRowButton
                      type="button"
                      className="child-thread-main button-with-icon"
                      actions={() => [
                        ...threadActions(thread.thread_id, archive?.state !== "running"),
                        ...(archive?.state === "running" ? [] : [
                          ...(onArchiveThread ? [{ id: "archiveThread", label: t("thread.archive.archiveThread"), tooltip: t("thread.archive.archiveThread"),
                            run: () => onArchiveThread(thread.thread_id) }] : []),
                          ...(onDeleteThread ? [{ id: "deleteThread", label: t("thread.deletion.action"), tooltip: t("thread.deletion.action"),
                            run: () => onDeleteThread(thread.thread_id, title) }] : []),
                        ]),
                      ]}
                      onMenuVisibility={visible => setMenuOrder(visible ? threads.map(item => item.thread_id) : null)}
                      aria-current={isCurrent ? "page" : undefined}
                      onClick={() => onOpenThread(thread)}
                      tooltip={tooltip}
                    >
                      <span
                        className={`child-thread-icon codicon ${copied?.id === thread.thread_id ? "codicon-check" : CHILD_THREAD_ICON}`}
                        aria-hidden="true"
                      />
                      <span className="child-thread-copy">
                        <strong>{title}</strong>
                      </span>
                      <span
                        className={`child-thread-status ${childThreadStatusClass(status)}`}
                      >
                        <span className="child-thread-status-label">{statusLabel}</span>
                      </span>
                    </ChildThreadRowButton>
                    {hasReport ? (
                      <TooltipButton type="button" className={`resource-icon-button child-thread-report-link${unreadReport ? " is-unread" : ""}`}
                        aria-label={reportLabel} tooltip={reportLabel} onClick={() => conversation.selectThread(thread.thread_id, "report")}>
                        <span className="codicon codicon-file" aria-hidden="true" />
                      </TooltipButton>
                    ) : null}
                  </div>
                </article>
              );
            })}
          </div>
        </div>
      ) : null}
      {!loading && !error && loaded && conversation.selectionIntent && !conversation.selectedThread
        ? <p className="bt-error-notice" role="alert">{t("child.unavailable")}</p> : null}
      {conversation.selectedThread ? <ChildThreadConversation thread={conversation.selectedThread} conversation={conversation}
        onFork={onForkFromThread ? forkSelectedThread : undefined} /> : null}
    </section>
  );
}

function ChildThreadRowButton({ actions, onMenuVisibility, ...props }: ComponentProps<typeof TooltipButton> & {
  actions?: () => ChatItemMenuAction[];
  onMenuVisibility?: (visible: boolean) => void;
}) {
  const menu = useChatItemMenu(() => actions?.() ?? [], Boolean(actions), undefined, onMenuVisibility);
  return <TooltipButton {...props} {...menu} />;
}

export function ThreadDirectory({ archive, archiveButton, filter, setFilter, emptyArchive, committedThreads,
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
          <ChildThreadRowButton type="button" className="child-thread-main button-with-icon"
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
          </ChildThreadRowButton>
        </div>
      </article>)}
    </div>
    {archive.cursor ? <button type="button" disabled={archive.loading} onClick={() => void archive.read(archive.cursor)}>{t('thread.archive.more')}</button> : null}
  </section>;
}
