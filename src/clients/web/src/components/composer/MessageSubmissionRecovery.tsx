import { useContext, useEffect, useRef, useState, type ReactNode } from "react";
import { t } from "../../../../shared/core/i18n/index";
import { reconcileMessageSubmissions, submitFrozenMessage } from "../../api/session/sessionMessages";
import { subscribeBrowserViews } from "../../state/browserViewStore";
import {
  acceptMessageSubmission, acknowledgeMessageSubmissionFailure, loadMessageSubmissions, messageSubmissionKey,
  rejectMessageSubmission, releaseMessageSubmission, resubmitRejectedMessage,
  type FrozenMessageSubmission, type MessageSubmissionOwner,
} from "../../state/messageSubmissions/storage";
import { errorMessage } from "../../utils/errorMessage";
import { ComposerDiagnosticsContext } from "./ComposerDiagnosticsContext";
import AnchoredOverlay from "../overlays/AnchoredOverlay";
import TooltipButton, { TooltipText } from "../overlays/TooltipButton";
import PendingAttachmentBadge from "../chat/pending/PendingAttachmentBadge";
import type { ThreadSystemNotice } from "../../state/threadStatus";
import type { ObservedSubmission } from "../../state/messageSubmissions/projection";

export interface SubmissionRecoveryView {
  rows: ReactNode[];
  attention: boolean;
  feedback: ReactNode;
  rejection?: ThreadSystemNotice;
}

const IDLE_SUBMISSION_DELAY_MS = 500;

/** 失败输入独立编辑，不覆盖用户后来写下的 Composer 草稿。 */
export default function MessageSubmissionRecovery({ owner, port, onAccepted, render, received, deferredSubmissionId,
  selectionRevision, backendBlocked, requireWrite }: {
  owner: MessageSubmissionOwner | null; port: number; onAccepted: () => void;
  render?: (state: SubmissionRecoveryView) => ReactNode;
  received?: ReadonlyMap<string, ObservedSubmission>;
  deferredSubmissionId?: string;
  selectionRevision?: number;
  backendBlocked?: boolean;
  requireWrite?: () => void;
}) {
  const key = owner ? messageSubmissionKey(owner) : null;
  const report = useContext(ComposerDiagnosticsContext);
  const currentKey = useRef(key);
  currentKey.current = key;
  const lifetime = useRef(0);
  const [loaded, setLoaded] = useState<{ key: string; records: FrozenMessageSubmission[] } | null>(null);
  const [edited, setEdited] = useState<Record<string, string>>({});
  const [omitSkills, setOmitSkills] = useState<Record<string, boolean>>({});
  const [failure, setFailure] = useState<{ key: string; operationId?: string; detail?: string } | null>(null);
  const [busyKey, setBusyKey] = useState<string | null>(null);
  const [menuId, setMenuId] = useState<string | null>(null);
  const menuAnchor = useRef<HTMLButtonElement | null>(null);
  const busy = busyKey === key && key !== null;
  const inQueue = Boolean(render);
  useEffect(() => {
    if (!owner || !key) return;
    lifetime.current += 1;
    let active = true;
    let revision = 0;
    const read = () => {
      const reading = ++revision;
      void loadMessageSubmissions(owner).then(records => {
        if (active && reading === revision) setLoaded({ key, records });
      }).catch(error => {
        if (active && reading === revision) {
          setFailure({ key }); report(`${t("composer.submission.label")}: ${errorMessage(error)}`);
        }
      });
    };
    read();
    const unsubscribe = subscribeBrowserViews(changed => { if (changed === key) read(); });
    return () => { active = false; lifetime.current += 1; unsubscribe(); };
  }, [key, report]);
  useEffect(() => {
    if (!loaded || loaded.key !== key || !received?.size) return;
    // 权威队列或 Turn 已证明接收成功，即使 HTTP 回执迟到或丢失也可结算。
    for (const record of loaded.records) {
      const receipt = received.get(record.request.operation_id);
      if (!receipt) continue;
      void acceptMessageSubmission(record, receipt, "observed").catch(error => report(
        `operation_id=${record.request.operation_id}: ${errorMessage(error)}`));
    }
  }, [key, loaded, received, report]);
  const outstanding = loaded?.key === key
    ? loaded.records.filter(record => !received?.has(record.request.operation_id)) : [];
  const deferred = deferredSubmissionId ? outstanding.find(record => record.request.operation_id === deferredSubmissionId
    && record.state === "unconfirmed" && !record.error) : undefined;
  const deadline = deferred ? Date.parse(deferred.createdAt) + IDLE_SUBMISSION_DELAY_MS : 0;
  const [elapsedSubmissionId, setElapsedSubmissionId] = useState<string>();
  const hidden = Boolean(deferred && elapsedSubmissionId !== deferredSubmissionId && Date.now() < deadline);
  useEffect(() => {
    if (!hidden) return;
    const timer = setTimeout(() => setElapsedSubmissionId(deferredSubmissionId), Math.max(0, deadline - Date.now()));
    return () => clearTimeout(timer);
  }, [hidden, deferredSubmissionId, deadline]);
  const records = hidden ? outstanding.filter(record => record !== deferred) : outstanding;
  const menuRecord = records.find(record => record.request.operation_id === menuId);
  useEffect(() => { if (backendBlocked) setMenuId(null); }, [backendBlocked]);
  useEffect(() => {
    if (loaded?.key === key) for (const record of loaded.records) {
      if (record.error) report(`operation_id=${record.request.operation_id}: ${record.error}`);
    }
  }, [loaded, key, report]);
  const run = (operationId: string, operation: () => Promise<boolean | void>) => {
    if (busy || !key) return;
    const generation = lifetime.current;
    setBusyKey(key); setFailure(null);
    void operation().then(accepted => { if (accepted && lifetime.current === generation && currentKey.current === key) onAccepted(); })
      .catch(error => {
        report(`operation_id=${operationId}: ${errorMessage(error)}`);
        if (lifetime.current === generation && currentKey.current === key) setFailure({ key, operationId });
      })
      .finally(() => setBusyKey(current => current === key ? null : current));
  };
  const visibleFailure = failure?.key === key && (!failure.operationId || records.some(
    record => record.request.operation_id === failure.operationId)) ? failure : null;
  const attention = Boolean(visibleFailure) || records.some(record =>
    record.state === "rejected" || Boolean(record.error));
  const feedback = visibleFailure?.detail ? <div role="alert" className="failure-summary bkyd-error-notice">{visibleFailure.detail}</div> : null;
  const rows = records.map(record => {
      const failed = visibleFailure?.operationId === record.request.operation_id;
      const rejected = record.state === "rejected";
      const actionLabel = t(rejected ? "composer.submission.resubmit" : "composer.submission.retry");
      const status = t(rejected ? "composer.submission.rejectedStatus" : "composer.submission.waitingStatus");
      const statusIcon = rejected ? "codicon-error" : "codicon-clock";
      return <div key={record.request.operation_id}
      className={inQueue ? "chat-pending-composer-item chat-pending-composer-item-row composer-submission-row" : "composer-submission-row"} role="listitem"
      data-operation-id={record.request.operation_id}>
      <PendingAttachmentBadge attachments={record.request.message.attachments} />
      <div className="composer-submission-message">
      {rejected ? <textarea aria-label={t("composer.submission.input")}
        rows={1}
        value={edited[record.request.operation_id] ?? record.request.message.content}
        onChange={event => setEdited(current => ({ ...current, [record.request.operation_id]: event.target.value }))} />
        : <TooltipText tooltip={record.request.message.content || undefined}>{record.request.message.content}</TooltipText>}
      {rejected && Boolean(record.request.message.skill_selection?.skill_refs.length) && <label>
        <input type="checkbox" disabled={busy} checked={Boolean(omitSkills[record.request.operation_id])}
          onChange={event => setOmitSkills(current => ({ ...current, [record.request.operation_id]: event.target.checked }))} />
        {t("composer.reference.omitSkills")}
      </label>}
      </div>
      <TooltipText className={`composer-submission-status${inQueue ? " chat-pending-state" : ""}${failed ? " needs-attention" : ""}`}
        role={failed ? "alert" : undefined}
        aria-label={inQueue ? status : undefined}
        tooltip={[record.error ?? (rejected ? t("composer.submission.rejected")
          : record.state === "unconfirmed" ? t("composer.submission.unknown") : status),
          ...(failed ? [t("composer.operationFailed")] : [])].filter(Boolean).join("\n")}>
        {inQueue ? <><span className={`codicon ${statusIcon}`} aria-hidden="true" />
          <span className="chat-pending-state-label">{status}</span></> : status}
      </TooltipText>
      {<TooltipButton type="button" className="composer-submission-action" disabled={busy || backendBlocked}
        aria-label={actionLabel} tooltip={actionLabel}
        onClick={() => run(record.request.operation_id, async () => {
        requireWrite?.();
        const input = rejected ? await resubmitRejectedMessage(record,
            edited[record.request.operation_id] ?? record.request.message.content, omitSkills[record.request.operation_id], selectionRevision) : record;
        if (rejected) {
          try { requireWrite?.(); }
          catch (error) {
            // 新记录尚未发送，保留编辑后的输入为明确未提交而非结果未知。
            await rejectMessageSubmission(input, errorMessage(error));
            throw error;
          }
        }
        await submitFrozenMessage(port, input); return true;
      })}><span className={`codicon ${rejected ? "codicon-arrow-up" : "codicon-refresh"}`} aria-hidden="true" /></TooltipButton>}
      {rejected ? <TooltipButton type="button" className="composer-submission-action" disabled={busy}
        aria-label={t("composer.submission.discard")} tooltip={t("composer.submission.discard")}
        onClick={() => run(record.request.operation_id, () => releaseMessageSubmission(record))}>
        <span className="codicon codicon-trash" aria-hidden="true" /></TooltipButton>
        : <TooltipButton type="button" className="composer-submission-action" disabled={busy || backendBlocked}
          aria-label={t("composer.status.more")} tooltip={t("composer.status.more")} aria-haspopup="menu"
          aria-expanded={menuId === record.request.operation_id}
          onClick={event => { menuAnchor.current = event.currentTarget; setMenuId(current => current === record.request.operation_id ? null : record.request.operation_id); }}>
          <span className="codicon codicon-ellipsis" aria-hidden="true" /></TooltipButton>}
    </div>; });
  const menu = (
    <AnchoredOverlay open={!backendBlocked && Boolean(menuRecord)} anchorRef={menuAnchor} placement="top-end" manageFocus onClose={() => setMenuId(null)}>
      {menuRecord ? <div className="composer-view-menu" role="menu" aria-label={t("composer.status.more")}
        onKeyDown={event => {
          if (event.key === "Escape") {
            event.preventDefault(); event.stopPropagation(); setMenuId(null);
          } else if (["ArrowUp", "ArrowDown", "Home", "End"].includes(event.key)) {
            event.preventDefault(); event.currentTarget.querySelector<HTMLButtonElement>("button")?.focus();
          }
        }}>
        <button type="button" role="menuitem" className="composer-view-menu-item"
          onClick={() => {
            setMenuId(null);
            run(menuRecord.request.operation_id, async () => {
              const results = await reconcileMessageSubmissions(port, menuRecord.owner);
              return results.some(result => result.accepted);
            });
          }}>{t("composer.submission.query")}</button>
      </div> : null}
    </AnchoredOverlay>
  );
  const rejected = records.findLast(record => record.state === "rejected" && !record.failureAcknowledged);
  return render ? <>{render({ rows, attention, feedback,
    rejection: rejected ? { id: rejected.request.operation_id, kind: "submission", message: rejected.error ?? "", onDismiss: () => {
      setLoaded(current => current?.key === key ? { ...current, records: current.records.map(record =>
        record.request.operation_id === rejected.request.operation_id ? { ...record, failureAcknowledged: true } : record) } : current);
      void acknowledgeMessageSubmissionFailure(rejected).catch(error => {
        report(errorMessage(error));
        setLoaded(current => current?.key === key ? { ...current, records: current.records.map(record =>
          record.request.operation_id === rejected.request.operation_id ? rejected : record) } : current);
      });
    } } : undefined })}{menu}</>
    : rows.length ? <div aria-label={t("composer.submission.label")} className="composer-submission-recovery" role="list">
      {feedback}{rows}{menu}
    </div> : null;
}
