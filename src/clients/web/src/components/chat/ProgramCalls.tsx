import { createContext, useContext, useEffect, useState } from "react";
import type { HistoryEvidencePage, ProgramCallEvidence, TranscriptHistoryVersionDTO } from "@backyard/protocol/json/workspace/v2/public";
import { actionLabel } from "../../state/display/toolActivity";
import { toolUiFromValue } from "../../state/messageStream/state";
import { t } from "../../../../shared/core/i18n/index.js";
import { HttpRequestError, isTransientNetworkError, onWorkspaceAccessInvalidated } from "../../api/http";
import { canReusePreview } from "../../api/gateway/connectionDirectory";
import { workspaceRequestTargetFromKey } from "../../api/workspaceIdentity";
import { readProgramCalls, type ProgramHistoryOwner, StaleTurnCursorHttpError, StaleTurnReferenceHttpError } from "../../api/session/sessionTurnHistory";
import type { MessageStreamActivity } from "../../state/messageStream/index";
import { errorMessage } from "../../utils/errorMessage";
import TooltipButton, { TooltipText } from "../overlays/TooltipButton";
import { useWorkspaceFileReferenceContext } from "../workspace/WorkspaceFileReferenceContext";
import { ChatItemOwnerContext } from "./itemContextMenu";

export const ProgramActivityContext = createContext<readonly MessageStreamActivity[] | undefined>(undefined);

export function detailFailure(cause: unknown): Issue {
  if (cause instanceof StaleTurnCursorHttpError || cause instanceof StaleTurnReferenceHttpError
    || cause instanceof HttpRequestError && [401, 403, 404, 409].includes(cause.status)) {
    return { reason: errorMessage(cause), state: "access" };
  }
  const retryable = cause instanceof HttpRequestError
    ? [408, 429, 500, 502, 503, 504].includes(cause.status)
    : isTransientNetworkError(cause) || cause instanceof Error && (cause.name === "TimeoutError" || cause.message.includes("请求超时"));
  return { reason: errorMessage(cause), retryable, state: retryable ? "loadFailed" : "access" };
}

type Issue = { state: "expired" | "notRetained" | "loadFailed" | "limited" | "access"; reason: string; retryable?: boolean };

export function detailIssue(state?: string | null, reason?: string | null): Issue | undefined {
  if (state === "expired") return { state, reason: reason ?? t("chat.tool.expiredReason") };
  if (state === "limited") return { state, reason: reason ?? t("chat.tool.limited") };
  if (state === "not_retained") return { state: "notRetained", reason: reason ?? t("chat.tool.notRetainedReason") };
  return undefined;
}

export function DetailStatus({ issue, retry }: { issue?: Issue | null; retry: () => void }) {
  if (!issue) return null;
  return <span className="chat-tool-detail-state" role="status">
    <TooltipText tooltip={issue.reason}>{t(`chat.tool.${issue.state}`)}</TooltipText>
    {issue.retryable && <TooltipButton type="button" className="chat-tool-summary" tooltip={t("chat.tool.retry")}
      aria-label={t("chat.tool.retry")} onClick={retry}><span className="codicon codicon-refresh" aria-hidden /></TooltipButton>}
  </span>;
}

function useEvidence(owner: ProgramHistoryOwner | undefined, open: boolean, sequence?: number, version?: TranscriptHistoryVersionDTO) {
  const [result, setResult] = useState<{ key: string; page?: HistoryEvidencePage; issue?: Issue }>();
  const key = JSON.stringify([owner, sequence, version]);
  const current = result?.key === key ? result : undefined;
  const invalidate = (reason: string) => setResult({ key, issue: { state: "access", reason } });
  useEffect(() => {
    if (!open && current?.issue?.state === "access") {
      setResult(undefined);
      return;
    }
    if (!owner || !current?.page) return;
    const { apiPort, workspaceId } = owner;
    if (!open && !canReusePreview(apiPort, workspaceRequestTargetFromKey(workspaceId))) {
      setResult(undefined);
      return;
    }
    return onWorkspaceAccessInvalidated(apiPort, workspaceId, () => invalidate(t("gateway.connections.accessChanged")));
  }, [key, open, current]);
  useEffect(() => {
    if (!open || !owner || current) return;
    const controller = new AbortController();
    void readProgramCalls(owner, controller.signal, sequence, version).then(page => {
      if (controller.signal.aborted) return;
      if (page.detail_state === "available") setResult({ key, page });
      else setResult({ key, issue: detailIssue(page.detail_state, page.detail_reason) });
    }).catch(cause => {
      if (!controller.signal.aborted) setResult({ key, issue: detailFailure(cause) });
    });
    return () => controller.abort();
  }, [key, open, current]);
  return { ...current, invalidate, retry: () => setResult(undefined) };
}

type Row = Pick<ProgramCallEvidence, "sequence" | "tool_name" | "target" | "status" | "elapsed_ms" | "unavailable" | "ui">;

function ChildCall({ row, owner, version, invalidate }: { row: Row; invalidate: (reason: string) => void; owner?: ProgramHistoryOwner; version?: TranscriptHistoryVersionDTO }) {
  const [open, setOpen] = useState(false);
  const detail = useEvidence(owner, open, row.sequence, version);
  const issue = detail.issue ?? detailIssue(row.unavailable ? "not_retained" : undefined);
  useEffect(() => {
    if (issue?.state === "access") invalidate(issue.reason);
  }, [issue?.state, issue?.reason]);
  const name = actionLabel(row.ui, row.tool_name, row.status === "running");
  const active = row.status === "running";
  const success = row.status === "success" || row.status === "succeeded";
  const issueLabel = row.status === "unknown" ? "chat.tool.unknown"
    : row.status === "partial" ? "chat.tool.partial"
    : row.status === "not_started" ? "chat.tool.notStarted"
    : row.status === "cancelled" ? "chat.tool.cancelled" : "chat.tool.failed";
  const label = active || success ? name : t(issueLabel, name);
  return <div className="chat-tool-row" data-program-sequence={row.sequence}>
    <div className="chat-tool-actions">
      <TooltipButton type="button" className="chat-tool-summary" aria-expanded={open} disabled={!owner}
        onClick={() => setOpen(!open)} tooltip={label}>
        <span aria-hidden className={`codicon ${active ? "codicon-loading codicon-modifier-spin" : success ? "codicon-check" : "codicon-warning"}`} />
        <span className="chat-tool-label">{row.sequence} · {label}</span>
        {row.elapsed_ms != null && <span className="chat-tool-preview">{Math.round(row.elapsed_ms)} ms</span>}
        {owner && <span className={`codicon codicon-chevron-${open ? "down" : "right"}`} aria-hidden />}
      </TooltipButton>
      <DetailStatus issue={issue} retry={detail.retry} />
    </div>
    {open && detail.page && <pre className="chat-tool-result-raw">{JSON.stringify(detail.page.program_calls[0], null, 2)}</pre>}
  </div>;
}

export function liveProgramRows(activities?: readonly MessageStreamActivity[], attempt?: string): Row[] {
  const rows: Row[] = [];
  if (attempt) for (const activity of activities ?? []) {
    const detail = activity.detail;
    if (activity.kind === "program.call" && detail?.attempt === attempt && typeof detail.sequence === "number"
      && typeof detail.tool_name === "string" && typeof detail.state === "string") {
      rows.push({sequence: detail.sequence, tool_name: detail.tool_name, status: detail.state, ui: toolUiFromValue(detail.ui)});
    }
  }
  return rows;
}

export type CallDisplay = { summary?: string; status?: React.ReactNode; content?: React.ReactNode };

export function ProgramCalls({ attempt, itemId, open, children, view }: {
  attempt?: string; itemId?: string; view?: string; open: boolean; children: (calls: CallDisplay) => React.ReactNode;
}) {
  const activities = useContext(ProgramActivityContext);
  const { apiPort, workspaceId } = useWorkspaceFileReferenceContext() ?? {};
  const { sessionId, threadId } = useContext(ChatItemOwnerContext) ?? {};
  const owner = apiPort != null && workspaceId && sessionId && threadId && itemId
    ? { apiPort, workspaceId, sessionId, threadId, itemId, view } : undefined;
  const list = useEvidence(owner, open);
  const live = !list.page && !list.issue ? liveProgramRows(activities, attempt) : [];
  const rows = list.page?.program_calls ?? live.sort((a, b) => a.sequence - b.sequence);
  const running = rows.filter(row => row.status === "running").length;
  const failed = rows.filter(row => !["success", "succeeded", "running"].includes(row.status)).length;
  return children({
    summary: rows.length ? t("chat.tool.callProgress", rows.length, rows.length - running, running, failed) : undefined,
    status: <DetailStatus issue={list.issue} retry={list.retry} />,
    content: open && rows.length > 0 && <div className="chat-program-calls">
      {rows.map(row => <ChildCall key={row.sequence} row={row} invalidate={list.invalidate} owner={list.page ? owner : undefined} version={list.page?.version} />)}
    </div>,
  });
}
