import ListFeedback from '../../feedback/ListFeedback.js';
import PanelFeedback from '../../feedback/PanelFeedback.js';
import { failureSummary } from "../../../../../shared/core/failurePresentation";
import { t, formatNumber } from "../../../../../shared/core/i18n/index.js";
import React, { useCallback, useEffect, useMemo, useState, useLayoutEffect, useRef } from "react";
import { REQUEST_LOG_PAGE_SIZE } from "../../../api/session/sessionMessages";
import type { RequestLogNavigation } from "../../../hooks/runtime/useRequestLogNavigation";
import { formatDateTime } from "../../../utils/format";
import type { RequestLogKeyFlow } from "../../../state/requestLogDisplay/index";
import type { LLMRequestLogSummaryDTO } from "../../../types/backend";
import { useRequestLogDetail, useRequestLogChain } from "../../../hooks/runtime/useRequestLogLoader";
import RequestLogCard, { RequestLogBody } from "./RequestLogCard";

const HIDDEN_LOG_BUDGET_BYTES = 2 * 1024 * 1024;

function RequestLogKeyFlowList({
  acceptedSkillLoads,
  customInvokerNames,
  customToolNames,
  customToolResults,
  finalText,
}: RequestLogKeyFlow) {
  const flowItems = [
    {
      label: t("inspection.request.skillLoads"),
      value: acceptedSkillLoads.join("、") || t("inspection.request.notDetected"),
    },
    {
      label: t("inspection.request.invoker"),
      value: customInvokerNames.join("、") || t("inspection.request.notDetected"),
    },
    {
      label: t("inspection.request.targetTool"),
      value: customToolNames.join("、") || t("inspection.request.notDetected"),
    },
    {
      label: t("inspection.request.toolResults"),
      value:
        customToolResults.length > 0
          ? customToolResults
              .map(
                (result) =>
                  `${result.invocationToolName} -> ${result.toolName} -> ${result.resultText}`,
              )
              .join("；")
          : t("inspection.request.notDetected"),
    },
    {
      label: t("inspection.request.final"),
      value: finalText || t("inspection.request.noFinal"),
    },
  ];

  return (
    <ol className="request-log-key-flow-list">
      {flowItems.map((item, index) => (
        <li key={item.label}>
          <span className="request-log-flow-index">{formatNumber(index + 1)}</span>
          <div>
            <span>{item.label}</span>
            <strong>{item.value}</strong>
          </div>
        </li>
      ))}
    </ol>
  );
}

export default function RequestLogPanel({
  apiPort, workspaceId,
  navigation,
  onCloseNavigation,
  logs,
  loading,
  error,
  loadedAt,
  sessionId,
  scopeKey,
  active,
  onRetryRequestLogs,
  onLoadOlderRequestLogs,
}: {
  navigation?: RequestLogNavigation;
  onCloseNavigation?: () => void;
  apiPort: number;
  workspaceId: string | null;
  logs: LLMRequestLogSummaryDTO[];
  loading: boolean;
  error: string | null;
  loadedAt: string | null;
  sessionId: string;
  scopeKey: string;
  active: boolean;
  onRetryRequestLogs: () => void;
  onLoadOlderRequestLogs?: () => void;
}) {
  if (navigation) return <LocatedRequestLog key={`${navigation.match.reference?.file_name}/${navigation.match.reference?.start_codepoint}`} navigation={navigation} onClose={onCloseNavigation} />;
  // 请求视图是逐次审计模型输入、输出和请求组成来源的入口。
  // 大体积 Prompt、工具 schema 与 JSON 必须按层级懒展开；不要恢复成默认渲染全部内容，
  // 否则历史中的大量 text_delta 会创建过多 DOM，并再次拖慢会话切换和滚动。
  return (
    <section className="panel-view request-log-panel" aria-busy={loading}>
      <div className="panel-header">
        <div className="panel-title">{t("inspection.request.title")}</div>
        <div className="panel-header-meta">
          {error && logs.length > 0 && <PanelFeedback message={t("inspection.request.loadFailed") + " · " + error}
            retry={onLoadOlderRequestLogs ?? onRetryRequestLogs} retrying={loading} />}
          <span>{t("inspection.request.logs", formatNumber(logs.length))}</span>
          <span>{t("inspection.request.order")}</span>
          <span>{sessionId || t("inspection.request.noSession")}</span>
          {loadedAt ? <span>{t("inspection.request.loadedAt", formatDateTime(loadedAt))}</span> : null}
        </div>
      </div>


      {error && !logs.length ? <ListFeedback kind="error" message={t("inspection.request.loadFailed") + " · " + error} retry={onRetryRequestLogs} retrying={loading} /> : null}
      {logs.length > 0 ? (
        <RequestLogList key={scopeKey} logs={logs} apiPort={apiPort} workspaceId={workspaceId} active={active}
          loading={loading} error={error} onLoadOlder={onLoadOlderRequestLogs} onRetry={onRetryRequestLogs} />
      ) : null}

      {!loading && !error && logs.length === 0 ? (
        <div className="empty-state">

          {t("inspection.request.empty")}
        </div>
      ) : null}
    </section>
  );
}


function RequestLogList({ logs, apiPort, workspaceId, active, loading, error, onLoadOlder, onRetry }: {
  logs: LLMRequestLogSummaryDTO[]; apiPort: number; workspaceId: string | null; active: boolean;
  loading: boolean; error: string | null; onLoadOlder?: () => void; onRetry: () => void;
}) {
  const [expanded, setExpanded] = useState<string[]>([]);
  const [pageStart, setPageStart] = useState<number | null>(null);
  const pageButton = useRef<HTMLButtonElement>(null);
  const nextEntry = useRef<HTMLButtonElement>(null);
  useLayoutEffect(() => {
    if (pageStart === null || loading) return;
    if (!error && pageButton.current?.matches(":focus")) nextEntry.current?.focus();
    setPageStart(null);
  }, [error, loading, pageStart]);
  useEffect(() => {
    setExpanded((previous) => {
      if (!previous.length) return previous;
      const names = new Set(logs.map((log) => log.file_name));
      const visible = previous.filter((name) => names.has(name));
      return visible.length === previous.length ? previous : visible;
    });
  }, [logs]);
  const setOpen = useCallback((name: string, next: boolean) => {
    setExpanded((previous) => next ? [name, ...previous.filter((entry) => entry !== name)]
      : previous.filter((entry) => entry !== name));
  }, []);
  const open = new Set(expanded);
  const retained = new Set<string>();
  if (!active && expanded.length) {
    const sizes = new Map(logs.map((log) => [log.file_name, log.size_bytes]));
    let remaining = HIDDEN_LOG_BUDGET_BYTES;
    for (const name of expanded) {
      const size = sizes.get(name);
      if (size === undefined || size > remaining) continue;
      retained.add(name);
      remaining -= size;
    }
  }
  const focusIndex = pageStart === null ? -1 : Math.min(pageStart, logs.length - 1);
  return <div className="panel-list">
    <RequestLogChain key={JSON.stringify(logs.slice(0, REQUEST_LOG_PAGE_SIZE).map((log) => log.file_name))}
      logs={logs} apiPort={apiPort} workspaceId={workspaceId} active={active} />
    {logs.map((log, index) => (
      <RequestLogEntry key={log.file_name} summary={log} apiPort={apiPort} workspaceId={workspaceId}
        active={active} retainWhileHidden={retained.has(log.file_name)} chronologicalIndex={index}
        open={open.has(log.file_name)} setOpen={setOpen} buttonRef={index === focusIndex ? nextEntry : undefined} />
    ))}
    {(onLoadOlder || error || pageStart !== null) && <div className="request-log-load-older">
      <button ref={pageButton} type="button" aria-disabled={loading}
        onClick={() => {
          if (loading || pageStart !== null) return;
          setPageStart(onLoadOlder ? logs.length : 0);
          (onLoadOlder ?? onRetry)();
        }}>
        {t(onLoadOlder || (pageStart ?? 0) > 0 ? "inspection.request.loadEarlier" : "listFeedback.retry")}
      </button>
    </div>}
  </div>;
}

const RequestLogEntry = React.memo(function RequestLogEntry({ summary, apiPort, workspaceId, active, retainWhileHidden, chronologicalIndex, open, setOpen, buttonRef }: {
  summary: LLMRequestLogSummaryDTO; apiPort: number; workspaceId: string | null;
  active: boolean; retainWhileHidden: boolean; chronologicalIndex: number; open: boolean; setOpen: (name: string, open: boolean) => void;
  buttonRef?: React.Ref<HTMLButtonElement>;
}) {
  const { log, error } = useRequestLogDetail(apiPort, workspaceId, summary.session_id, summary.file_name, open, active, retainWhileHidden);
  return <RequestLogCard title={t("inspection.request.ordinal", formatNumber(chronologicalIndex + 1))}
    timestamp={summary.recorded_at} sizeBytes={summary.size_bytes} open={open} buttonRef={buttonRef}
    onToggle={() => setOpen(summary.file_name, !open)}>
    {log ? <RequestLogBody log={log} />
      : error ? <div className="bkyd-error-notice" role="alert"><span className="failure-summary">{failureSummary(t("inspection.request.readFailed", error))}</span>
      <button type="button" className="bkyd-error-action" onClick={() => setOpen(summary.file_name, false)}>{t("inspection.request.closeRetry")}</button></div>
      : open && <div className="request-log-load-status" role="status">{t("inspection.request.loadingOne")}</div>}
  </RequestLogCard>;
});

function RequestLogChain({ logs, apiPort, workspaceId, active }: {
  logs: LLMRequestLogSummaryDTO[]; apiPort: number; workspaceId: string | null; active: boolean;
}) {
  const { count, loading, load, flow, error } = useRequestLogChain(logs, apiPort, workspaceId, active);
  const [open, setOpen] = useState(true);
  const expanded = Boolean(flow && open);
  return <section className={`panel-card request-log-key-flow${expanded ? " is-open" : ""}`}
    aria-label={t("inspection.request.chain")}>
    <button type="button" className="request-log-collapse-summary request-log-chain-action"
      aria-expanded={expanded} aria-disabled={loading}
      onClick={() => { if (flow) setOpen(!open); else if (!loading) load(); }}>
      <span className={`codicon codicon-chevron-${expanded ? "down" : "right"}`} aria-hidden="true" />
      <span>{flow ? t("inspection.request.chain") : t("inspection.request.loadChain", formatNumber(count))}</span>
    </button>
    {loading && <div className="request-log-load-status" role="status">{t("inspection.request.loadingChain")}</div>}
    {error ? <div className="failure-summary bkyd-error-notice" role="alert">{failureSummary(t("inspection.request.chainFailed", error))}</div> : null}
    {flow && open && <RequestLogKeyFlowList {...flow} />}
  </section>;
}

function LocatedRequestLog({ navigation, onClose }: { navigation: RequestLogNavigation; onClose?: () => void }) {
  const mark = useRef<HTMLElement>(null);
  const [open, setOpen] = useState(true);
  const location = navigation.location;
  const record = location?.record;
  useLayoutEffect(() => { mark.current?.scrollIntoView({ block: "center" }); }, [location]);
  const source = useMemo(() => {
    if (!location?.reference || navigation.recordOnly) return null;
    const characters = Array.from(location.text);
    const { start_codepoint: start, end_codepoint: end } = location.reference;
    return { before: characters.slice(Math.max(0, start - 1000), start).join(""),
      match: characters.slice(start, end).join(""), after: characters.slice(end, end + 1000).join(""),
      hasBefore: start > 1000, hasAfter: end + 1000 < characters.length };
  }, [location, navigation.recordOnly]);
  return <section className="panel-view request-log-panel" aria-label={t("inspection.request.locatedAria")}>
    <div className="panel-header"><span>{t("inspection.request.sessionRecord", navigation.match.reference?.file_name)}</span>
      <button type="button" onClick={onClose}>{t("inspection.request.closeLocation")}</button></div>
    {navigation.error ? <div className="empty-state error-state failure-summary bkyd-error-notice" role="alert">{failureSummary(t("inspection.request.matchFailed", navigation.error))}</div>
      : location ? <div className="panel-list">
        {source && <section aria-label={t("inspection.request.originalAria")}><p>{t("inspection.match.original", formatNumber(location.reference!.start_codepoint), formatNumber(location.reference!.end_codepoint))}</p>
          <pre>{source.hasBefore ? "…" : ""}{source.before}<mark ref={mark}>{source.match}</mark>{source.after}{source.hasAfter ? "…" : ""}</pre></section>}
        {record && <RequestLogCard title={record.file_name} timestamp={record.timestamp}
          open={open} onToggle={() => setOpen(!open)}>
          <RequestLogBody log={record} showTimestamp={false} />
        </RequestLogCard>}
      </div> : <div className="empty-state" role="status">{t("inspection.request.locating")}</div>}
  </section>;
}
