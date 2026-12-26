import ListFeedback from '../../feedback/ListFeedback.js';
import PanelFeedback from '../../feedback/PanelFeedback.js';
import { useActionFeedback } from '../../feedback/ActionButton.js';
import { t } from "../../../../../shared/core/i18n/index.js";
import { Component, createRef, useState, type PropsWithChildren } from "react";
import type { ChildThreadSummary, ThreadActivity } from "../../../types/backend";
import { copyTextToClipboard } from "../../../utils/clipboard";
import { formatDateTime } from "../../../utils/format";
import {
  threadActivityClass,
  threadActivityLabel,
} from "./threadActivity";
import { errorMessage } from "../../../utils/errorMessage";
import type { useInlineThreadConversation } from "../../../hooks/session/useInlineThreadConversation";
import ChildThreadConversation from "./ChildThreadConversation";
import type { SessionForkSourceSelection } from "../../../types/frontend";
import type { ChatItemMenuAction } from "../../chat/itemContextMenu";
import ThreadDirectoryRowButton from "./ThreadDirectoryRowButton";
import TooltipButton from "../../overlays/TooltipButton";
import SessionStatusIcon from "../../agentSessions/SessionStatusIcon";

/** child thread 在列表中的图标；用分支语义表达“从 owner 会话派生”。 */
const CHILD_THREAD_ICON = "codicon-git-branch";

// 各分屏只恢复自己的首个仍可见行。停在顶部时保持顶部，便于看到新任务。
class ThreadRows extends Component<PropsWithChildren<{ rows: ChildThreadSummary[] }>> {
  private readonly list = createRef<HTMLDivElement>();

  getSnapshotBeforeUpdate(previous: typeof this.props) {
    const list = this.list.current;
    if (!list?.scrollTop || previous.rows.every((row, i) => row.thread_id === this.props.rows[i]?.thread_id)) return null;
    const bounds = list.getBoundingClientRect();
    const remaining = new Set(this.props.rows.map(row => row.thread_id));
    for (const row of list.children) {
      const rect = row.getBoundingClientRect();
      if (rect.top >= bounds.bottom) break;
      if (rect.bottom > bounds.top && remaining.has(row.getAttribute("data-thread-id")!)) {
        return { row, offset: rect.top - bounds.top };
      }
    }
    return null;
  }

  componentDidUpdate(_previous: typeof this.props, _state: unknown, anchor: { row: Element; offset: number } | null) {
    const list = this.list.current;
    if (list && anchor) list.scrollTop += anchor.row.getBoundingClientRect().top - list.getBoundingClientRect().top - anchor.offset;
  }

  render() {
    return <div className="child-thread-children" role="presentation" ref={this.list}>{this.props.children}</div>;
  }
}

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
  mainActivity,
  activeThreadId,
  unreadThreads,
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
  mainActivity?: ThreadActivity | null;
  /** 当前编辑器所属的 thread id。 */
  activeThreadId: string | null;
  unreadThreads?: ReadonlySet<string>;
  onRefresh: () => void;
  onOpenMainThread: () => void;
  onOpenThread: (thread: ChildThreadSummary) => void;
  onArchiveThread?: (threadId: string) => Promise<void>;
  onDeleteThread?: (threadId: string, title: string) => Promise<void>;
  onDeleteSession?: () => Promise<void>;
  archiveButton?: React.ReactNode;
  onForkFromThread?: (threadId: string, point: SessionForkSourceSelection) => void;
  conversation: ReturnType<typeof useInlineThreadConversation>;
}) {
  const [copied, setCopied] = useActionFeedback();
  const [copyError, setCopyError] = useState("");
  const [menuOrder, setMenuOrder] = useState<string[] | null>(null);
  const isMainCurrent = mainThreadId !== null && mainThreadId === activeThreadId;
  const mainUnread = mainThreadId !== null && unreadThreads?.has(mainThreadId);
  const mainLabel = [t("child.openMain"), mainUnread && t("thread.attention.newReply")].filter(Boolean).join("，");
  const mainStatus = mainActivity && mainActivity.thread_id === mainThreadId ? threadActivityLabel(mainActivity) : undefined;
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
        {loading && <small role="status">{t("child.checking")}</small>}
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
              data-activity-status={mainActivity?.status}
              data-thread-id={mainThreadId ?? undefined}
            >
              <div className="child-thread-row">
                <ThreadDirectoryRowButton
                  type="button"
                  className="child-thread-main button-with-icon"
                  onClick={() => {
                    if (mainThreadId) onOpenMainThread();
                  }}
                  disabled={!mainThreadId}
                  tooltip={[mainLabel, isMainCurrent && t("child.currentThread"), mainStatus].filter(Boolean).join("\n")}
                  actions={mainThreadId ? () => [...threadActions(mainThreadId, true),
                    ...(onDeleteSession ? [{ id: "deleteSession", label: t("navigation.sessions.permanentlyDelete"), tooltip: t("navigation.sessions.permanentlyDelete"), run: onDeleteSession }] : []),
                  ] : undefined}
                  aria-label={mainLabel}
                  aria-current={isMainCurrent ? "page" : undefined}
                >
                  <SessionStatusIcon iconClass={`child-thread-icon ${copied?.id === mainThreadId ? "codicon-check" : "codicon-home"}`} unread={mainUnread} />
                  <span className="child-thread-copy">
                    <strong>{t("child.main")}</strong>
                  </span>
                  {isMainCurrent && <small>{t("child.currentThread")}</small>}
                  {mainActivity && mainStatus && <span className={`child-thread-status ${threadActivityClass(mainActivity.status)}`}>
                    <span className="child-thread-status-label">{mainStatus}</span>
                  </span>}
                </ThreadDirectoryRowButton>
              </div>
            </article>
          ) : null}
          <ThreadRows rows={displayedThreads}>
            {displayedThreads.map((thread) => {
              const isCurrent = thread.thread_id === activeThreadId;
              const unread = unreadThreads?.has(thread.thread_id);
              const archive = thread.archive_operation;
              const operation = archive?.state === "running" ? t("thread.archive.stopping")
                : archive?.state === "rejected" ? t("thread.archive.failed") : undefined;
              const statusLabel = threadActivityLabel(thread.activity);
              const title = thread.title ?? thread.thread_id;
              const subtitle = [thread.subagent_type, formatDateTime(thread.created_at)]
                .filter(Boolean).join(" · ");
              const hasReport = Boolean(thread.report_turn_id && thread.report_status && thread.report_status !== "unknown");
              const unreadReport = hasReport && conversation.isUnread(thread);
              const reportLabel = t(unreadReport ? "child.newReport" : "child.report");
              const runtime = thread.runtime;
              const tooltip = [
                t("child.openConversation", title),
                unread && t("thread.attention.newReply"),
                subtitle,
                statusLabel,
                operation, archive?.error_detail,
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
                  data-activity-status={thread.activity.status}
                  data-thread-id={thread.thread_id}
                >
                  <div className="child-thread-row">
                    <ThreadDirectoryRowButton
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
                      aria-label={unread ? [title, statusLabel, t("thread.attention.newReply")].join("，") : undefined}
                      onClick={() => onOpenThread(thread)}
                      tooltip={tooltip}
                    >
                      <SessionStatusIcon iconClass={`child-thread-icon ${copied?.id === thread.thread_id ? "codicon-check" : CHILD_THREAD_ICON}`} unread={unread} />
                      <span className="child-thread-copy">
                        <strong>{title}</strong>
                      </span>
                      {operation && <small>{operation}</small>}
                      <span
                        className={`child-thread-status ${threadActivityClass(thread.activity.status)}`}
                      >
                        <span className="child-thread-status-label">{statusLabel}</span>
                      </span>
                    </ThreadDirectoryRowButton>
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
          </ThreadRows>
        </div>
      ) : null}
      {!loading && !error && loaded && conversation.selectionIntent && !conversation.selectedThread
        ? <p className="bkyd-error-notice" role="alert">{t("child.unavailable")}</p> : null}
      {conversation.selectedThread ? <ChildThreadConversation thread={conversation.selectedThread} conversation={conversation}
        onFork={onForkFromThread} /> : null}
    </section>
  );
}
