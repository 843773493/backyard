import { t } from "../../../../../shared/core/i18n/index.js";
import { useCallback, useRef, useState, type ComponentProps } from "react";
import type { ChildThreadSummary } from "../../../types/backend";
import { copyTextToClipboard } from "../../../utils/clipboard";
import { formatDateTime } from "../../../utils/format";
import {
  childThreadStatusClass,
  childThreadStatusLabel,
} from "../../../state/childThreadDisplay";
import { errorMessage } from "../../../utils/errorMessage";
import type { useChildThreadConversation } from "../../../hooks/sessionTurnHistory/useChildThreadConversation";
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
  conversation: ReturnType<typeof useChildThreadConversation>;
}) {
  const [notice, setNotice] = useState("");
  const [noticeError, setNoticeError] = useState(false);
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
    return copyTextToClipboard(threadId)
      .then(() => {
        setNoticeError(false);
        setNotice(t("child.copied", threadId));
      })
      .catch((copyError: unknown) => {
        setNoticeError(true);
        setNotice(
          t("child.copyFailed", errorMessage(copyError)),
        );
      });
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
      {archiveButton}
      {notice ? (
        <div className="child-thread-notice-slot">
          <div
            className={`child-thread-notice${noticeError ? " is-error" : ""}`}
            role="status"
          >
            <span>{notice}</span>
            <button
              type="button"
              className="child-thread-notice-close"
              aria-label={t("child.dismiss")}
              onClick={() => setNotice("")}
            >
              <span className="codicon codicon-close" aria-hidden="true" />
            </button>
          </div>
        </div>
      ) : null}
      {error ? (
        <div className="panel-feedback" role="alert">
          {t("child.loadFailed", error)}
          <TooltipButton type="button" className="resource-icon-button" onClick={onRefresh}
            disabled={loading || !sessionId} tooltip={t("child.refresh")} aria-label={t("child.refresh")}>
            <span className="codicon codicon-refresh" aria-hidden="true" />
          </TooltipButton>
        </div>
      ) : null}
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
                    className="child-thread-icon codicon codicon-home"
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
          {displayedThreads.map((thread) => {
            const isCurrent = thread.thread_id === activeThreadId;
            const archive = thread.archive_operation;
            const statusLabel = archive?.state === "running" ? t("thread.archive.stopping")
              : archive?.state === "rejected" ? t("thread.archive.failed") : childThreadStatusLabel(thread.status);
            const status = archive?.state === "running" ? "pending" : archive?.state === "rejected" ? "failed" : thread.status;
            const title = thread.title ?? thread.thread_id;
            const subtitle = [thread.subagent_type ?? thread.role, formatDateTime(thread.created_at)]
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
              thread.admission_state || thread.collaboration_state
                ? t("child.admission", thread.admission_state ?? t("child.unknown"), thread.collaboration_state ?? t("child.unknown")) : null,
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
                      className={`child-thread-icon codicon ${CHILD_THREAD_ICON}`}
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
      ) : null}
      {!loading && !error && loaded && conversation.selectionIntent && !conversation.selectedThread
        ? <p className="bt-error-notice" role="alert">{t("child.unavailable")}</p> : null}
      {conversation.selectedThread ? <ChildThreadConversation thread={conversation.selectedThread} conversation={conversation}
        onFork={onForkFromThread ? forkSelectedThread : undefined} /> : null}
    </section>
  );
}

export function ChildThreadRowButton({ actions, onMenuVisibility, ...props }: ComponentProps<typeof TooltipButton> & {
  actions?: () => ChatItemMenuAction[];
  onMenuVisibility?: (visible: boolean) => void;
}) {
  const menu = useChatItemMenu(() => actions?.() ?? [], Boolean(actions), undefined, onMenuVisibility);
  return <TooltipButton {...props} {...menu} />;
}
