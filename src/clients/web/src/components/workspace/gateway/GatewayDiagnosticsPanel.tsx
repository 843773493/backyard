import { failureSummary } from "../../../../../shared/core/failurePresentation";
import { t } from "../../../../../shared/core/i18n/index.js";
import { type ReactNode, useCallback, useEffect, useRef, useState } from "react";
import { getGatewayDiagnostics, type GatewayLogTarget } from "../../../gatewayApi";
import type { GatewayRequestTarget } from "../../../api/workspaceIdentity";
import type {
  GatewayDiagnostics,
} from "../../../types/backend";
import { formatByteSize, formatLocalTimestamp } from "../../../utils/format";
import {
  diagnosticLogStatusLabel, diagnosticLogUnavailableHint,
} from "../../panels/gatewayLogPresentation";
import { errorDiagnostic, errorSummary } from "../../../utils/errorMessage";
import { copyTextToClipboard } from "../../../utils/clipboard";
import TooltipButton, { TooltipText } from "../../overlays/TooltipButton";
import GatewayRuntimeObservation from "./GatewayRuntimeObservation";
import GatewayInstanceResourcesView from "./GatewayInstanceResourcesView";

interface GatewayDiagnosticsPanelProps {
  apiPort: number;
  target?: GatewayRequestTarget;
  scopeControl?: ReactNode;
  onOpenRetention?: (target: GatewayRequestTarget) => void | Promise<void>;
  onOpenLog: (target: GatewayLogTarget & { log_id: string }) => void;
}

function formatTime(value: string | null): string {
  if (!value) return t("gateway.diagnostics.noTime");
  const date = new Date(value);
  return Number.isNaN(date.getTime()) ? value : formatLocalTimestamp(value);
}

function logPriority(status: string): number {
  return status === "available" ? 0 : status === "empty" ? 1 : 2;
}

function diagnosticsStatusLabel(status: GatewayDiagnostics["status"]): string {
  if (status === "ready") return t("gateway.diagnostics.statusReady");
  if (status === "degraded") return t("gateway.diagnostics.statusDegraded");
  return t("gateway.diagnostics.statusOffline");
}

export default function GatewayDiagnosticsPanel({
  apiPort,
  target,
  scopeControl, onOpenRetention,
  onOpenLog,
}: GatewayDiagnosticsPanelProps) {
  const gatewayId = target?.gateway_id;
  const gatewayConnectionId = target?.gateway_connection_id;
  const workspaceId = target?.workspace_id;
  const [diagnostics, setDiagnostics] = useState<GatewayDiagnostics | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<unknown>(null);
  const [copyNotice, setCopyNotice] = useState<string | null>(null);
  const [page, setPage] = useState<"logs" | "process" | "monitor" | "storage">("logs");
  const [query, setQuery] = useState("");
  const [actionError, setActionError] = useState<unknown>(null);
  // 诊断范围可被连续切换；只有最后一次发起的响应才允许写入展示态，否则先发后到的
  // 旧范围响应会覆盖新范围，用户看到与当前选择不符的工作区/日志。
  const requestRef = useRef<AbortController | null>(null);
  // 切换范围时，同一提交内清除旧快照和操作反馈。
  const scopeKey = JSON.stringify([gatewayId, gatewayConnectionId, workspaceId]);
  const lastScopeRef = useRef(scopeKey);
  if (lastScopeRef.current !== scopeKey) {
    lastScopeRef.current = scopeKey;
    requestRef.current?.abort();
    setDiagnostics(null);
    setCopyNotice(null);
    setActionError(null);
    setError(null);
    setLoading(true);
  }

  const loadDiagnostics = useCallback(
    async () => {
      requestRef.current?.abort();
      const controller = new AbortController();
      requestRef.current = controller;
      setLoading(true);
      setError(null);
      setActionError(null);
      setCopyNotice(null);
      try {
        const next = await getGatewayDiagnostics(apiPort, {
          target: gatewayId ? { gateway_id: gatewayId, gateway_connection_id: gatewayConnectionId, workspace_id: workspaceId } : undefined,
          includeTail: false,
          signal: controller.signal,
        });
        if (controller.signal.aborted) return;
        setDiagnostics(next);
      } catch (loadError) {
        if (controller.signal.aborted) return;
        setError(loadError);
      } finally {
        if (!controller.signal.aborted) setLoading(false);
      }
    }, [apiPort, gatewayId, gatewayConnectionId, workspaceId],
  );

  useEffect(() => {
    void loadDiagnostics();
    return () => requestRef.current?.abort();
  }, [loadDiagnostics]);

  useEffect(() => {
    if (!copyNotice) return;
    const timeout = setTimeout(() => setCopyNotice(null), 3000);
    return () => clearTimeout(timeout);
  }, [copyNotice]);

  const availableLogCount = diagnostics?.logs.filter((log) => log.status === "available").length ?? 0;
  const offlineWorkspaceCount = diagnostics?.workspaces.filter((item) => item.status === "offline").length ?? 0;
  const copyDiagnosticSummary = async () => {
    if (!diagnostics) return;
    setActionError(null);
    // 默认复制只选身份与状态；原始日志仍由用户在单独的“复制”操作中明确取得。
    const summary = {
      gateway_id: diagnostics.gateway_id, gateway_connection_id: diagnostics.gateway_connection_id,
      selected_workspace_id: diagnostics.selected_workspace_id, checked_at: diagnostics.checked_at, status: diagnostics.status,
      processes: diagnostics.processes.map(process => ({ service: process.service, workspace_ids: process.workspace_ids,
        output_mode: process.output_mode, has_error: Boolean(process.error),
        state: process.state ? { pid: process.state.pid, runtime_instance_id: process.state.runtime_instance_id,
          applied_revision: process.state.applied_revision, level: process.state.level, pretty: process.state.pretty } : undefined })),
      logs: diagnostics.logs.map(log => ({ log_id: log.log_id, workspace_id: log.workspace_id, service: log.service,
        status: log.status, truncated: log.truncated, line_count: log.line_count, size_bytes: log.size_bytes, has_error: Boolean(log.error) })),
    };
    try {
      await copyTextToClipboard(JSON.stringify(summary, null, 2));
      setCopyNotice(t("gateway.diagnostics.summaryCopied"));
    } catch (copyError) { setActionError(copyError); }
  };

  const term = query.trim().toLowerCase();
  const logs = diagnostics?.logs.filter(log => !term ||
    [log.label, log.service, log.workspace_name, diagnosticLogStatusLabel(log)].some(value => value?.toLowerCase().includes(term)))
    .sort((a, b) => logPriority(a.status) - logPriority(b.status));
  const problem = actionError ?? error;
  return (
    <div className="gateway-diagnostics-panel" data-testid="gateway-diagnostics-panel">
      <section className="gateway-diagnostics-toolbar" aria-label={t("gateway.diagnostics.scope")}>
        <nav aria-label={t("gateway.control.diagnostics")}>
          {([
            ["logs", "gateway.diagnostics.logEntries"], ["process", "gateway.diagnostics.processLogSettings"],
            ["monitor", "gateway.observation.title"], ["storage", "gateway.storage.title"],
          ] as const).map(([id, label]) => (
            <TooltipButton key={id} type="button" aria-label={t(label)} tooltip={t(label)}
              aria-pressed={page === id} onClick={() => setPage(id)}>
              {t(`gateway.diagnostics.${id}`)}
            </TooltipButton>
          ))}
        </nav>
        {page === "logs" && <input type="search" className="gateway-panel-search" value={query}
          aria-label={t("gateway.diagnostics.filter")} placeholder={t("gateway.diagnostics.filter")}
          onChange={event => setQuery(event.currentTarget.value)} />}
        {scopeControl}
        <div className="gateway-diagnostics-toolbar-actions">
          <TooltipButton type="button" disabled={!diagnostics || loading} aria-label={t("gateway.diagnostics.copySummary")}
            tooltip={t("gateway.diagnostics.copySummaryHint")} onClick={() => void copyDiagnosticSummary()}>
            <span className="codicon codicon-copy" aria-hidden="true" />
          </TooltipButton>
          <TooltipButton type="button" disabled={loading} onClick={() => void loadDiagnostics()}
            aria-label={t("gateway.diagnostics.refreshLogs")} tooltip={t("gateway.diagnostics.refreshLogs")}>
            <span className={`codicon codicon-refresh${loading ? " codicon-modifier-spin" : ""}`} aria-hidden="true" />
          </TooltipButton>
        </div>
      </section>
      <div className="gateway-console-feedback-slot">
        {Boolean(problem) ? (
          <div
            className="gateway-console-feedback error"
            role="alert"
          >
            <span className="codicon codicon-error" aria-hidden="true" />
            {Boolean(error) && <strong>{diagnostics ? t("gateway.diagnostics.refreshFailed") : t("gateway.diagnostics.readFailedTitle")}</strong>}
            <TooltipText className="gateway-console-feedback-message failure-summary" tooltip={errorSummary(problem)}>{errorSummary(problem)}</TooltipText>
            <button type="button" className="gateway-compact-button bt-error-action" onClick={() => {
              void copyTextToClipboard(errorDiagnostic(problem)).then(() => setCopyNotice(t('gateway.diagnostics.summaryCopied')))
                .catch(cause => setActionError(cause));
            }}>{t('shell.copyDiagnostic')}</button>
          </div>
        ) : null}
        {copyNotice ? (
          <div className="gateway-console-feedback notice" role="status">
            <span className="codicon codicon-pass-filled" aria-hidden="true" />
            <span className="gateway-console-feedback-message">{copyNotice}</span>
          </div>
        ) : null}
      </div>

      {diagnostics ? (
        <>
          <div className="gateway-diagnostics-content" key={page}>
          {page === "storage" && <section className="gateway-diagnostics-runtime" aria-label={t("gateway.storage.title")}>
            <h3>{t("gateway.storage.title")}</h3>
            <p>{t("gateway.storage.controlDirectory")} <code>{diagnostics.control_directory ?? t("gateway.storage.unreported")}</code></p>
            <p>{t("gateway.storage.logDirectory")} <code>{diagnostics.log_directory ?? t("gateway.storage.unreported")}</code></p>
            <p>{t("gateway.storage.pathBoundary")}</p>
            <p>{t("gateway.storage.retentionBoundary")}</p>
            {onOpenRetention ? <button type="button" className="gateway-compact-button" onClick={async () => {
              setActionError(null);
              try { await onOpenRetention({ gateway_id: diagnostics.gateway_id, gateway_connection_id: diagnostics.gateway_connection_id ?? undefined }); }
              catch (cause) { setActionError(cause); }
            }}>{t("gateway.storage.retentionSettings")}</button> : null}
          </section>}
          {page === "process" && <section className="gateway-diagnostics-runtime" aria-label={t("gateway.diagnostics.processLogSettings")}>
            <h3>{t("gateway.diagnostics.processLogSettings")}</h3>
            {diagnostics.processes.map((process) => (
              <div key={`${process.service}:${process.state?.runtime_instance_id ?? process.workspace_ids.join(",")}`}>
                <strong>{process.service}</strong>
                {process.state ? (
                  <>
                    <p>{t("gateway.diagnostics.processInstance", process.state.pid, process.state.runtime_instance_id)}</p>
                    <p>{t("gateway.diagnostics.processRevisionDetails", process.state.applied_revision ?? "bootstrap", process.state.level.toUpperCase(), process.state.pretty ? t("gateway.diagnostics.prettyFormat") : t("gateway.diagnostics.jsonFormat"))}</p>
                    {process.state.log_sink ? (
                      <><p>{t("gateway.diagnostics.logEntry")}{process.state.log_sink.log_id ?? t("gateway.diagnostics.noLogForScope")}</p><p>{t("gateway.diagnostics.processLogOwner", process.state.log_sink.owner_id)} · {t("gateway.diagnostics.source")}{process.state.log_sink.source}</p><p>{t("gateway.diagnostics.fileIdentity")}{process.state.log_sink.device}:{process.state.log_sink.inode}</p></>
                    ) : <p>{t("gateway.diagnostics.stdoutOnly", process.output_mode)}</p>}
                  </>
                ) : <p className="failure-summary" role="alert">{errorSummary(process.error)}</p>}
                {process.workspace_ids.length ? <p>{t("gateway.diagnostics.mountedWorkspaces")}{process.workspace_ids.join(", ")}</p> : null}
              </div>
            ))}
          </section>}
          {page === "monitor" && <section className="gateway-diagnostics-runtime" aria-label={t("gateway.observation.title")}>
            <h3>{t("gateway.observation.title")}</h3>
            <p>{t("gateway.observation.scope", diagnostics.gateway_id)}</p>
            <GatewayInstanceResourcesView
              key={JSON.stringify([apiPort, diagnostics.gateway_id, diagnostics.gateway_connection_id])}
              port={apiPort} gatewayId={diagnostics.gateway_id}
              connectionId={diagnostics.gateway_connection_id ?? undefined}
            />
            {diagnostics.observation ? <GatewayRuntimeObservation observation={diagnostics.observation} />
              : <p>{t("gateway.observation.unavailable")}</p>}
            {diagnostics.plugin_observations.map((plugin, index) => <div key={plugin.instance?.instance_id ?? index}>
              {plugin.instance ? <h4>{plugin.instance.package_id}/{plugin.instance.plugin_id}@{plugin.instance.package_version}
                {` · ${plugin.instance.gateway_id} · ${plugin.instance.workspace_id ?? plugin.instance.instance_scope}`}</h4> : null}
              {plugin.observation ? <GatewayRuntimeObservation observation={plugin.observation} /> : null}
              {plugin.error ? <p className="failure-summary" role="alert">{failureSummary(plugin.error)}</p> : null}
            </div>)}
          </section>}
          {page === "logs" && <section className="gateway-diagnostics-log-list" aria-label={t("gateway.diagnostics.logEntries")}>
            {!logs?.length && <p role="status">{t(term ? "gateway.diagnostics.noMatch" : "gateway.diagnostics.noLogs")}</p>}
            {logs?.map(log => <div key={log.log_id}>
              <TooltipText className="gateway-log-label" tooltip={[log.label, log.service, log.workspace_name, formatByteSize(log.size_bytes), formatTime(log.updated_at)].filter(Boolean).join(" · ")}>{log.label}</TooltipText>
              <span className="gateway-log-size">{formatByteSize(log.size_bytes)}</span>
              <span className="gateway-log-time">{formatTime(log.updated_at)}</span>
              <TooltipText tooltip={log.status === "unavailable" ? diagnosticLogUnavailableHint(log) : undefined}>{diagnosticLogStatusLabel(log)}</TooltipText>
              <TooltipButton type="button" disabled={log.status === "unavailable"} aria-label={t("gateway.diagnostics.openOutput")}
                tooltip={t("gateway.diagnostics.openOutput")} onClick={() => {
                  onOpenLog({ gateway_id: diagnostics.gateway_id, gateway_connection_id: diagnostics.gateway_connection_id ?? undefined,
                    workspace_id: log.source === "workspace" ? log.workspace_id ?? undefined : undefined, log_id: log.log_id });
                }}><span className="codicon codicon-go-to-file" aria-hidden="true" />{t("gateway.diagnostics.openOutput")}</TooltipButton>
            </div>)}
          </section>}
          </div>
          <footer className="gateway-diagnostics-summary" aria-label={t("gateway.diagnostics.summary")}>
            <span>{diagnostics.gateway_name} · {diagnosticsStatusLabel(diagnostics.status)}</span>
            {offlineWorkspaceCount > 0 && <strong>{t("gateway.diagnostics.offlineCount", offlineWorkspaceCount)}</strong>}
            <span>{t("gateway.diagnostics.checked", t("gateway.diagnostics.readOnly"), diagnostics.workspaces.length, availableLogCount, formatTime(diagnostics.checked_at))}</span>
          </footer>
        </>
      ) : (
        Boolean(error) ? (
          <div className="gateway-diagnostics-viewer-empty" role="status">
            <span className="codicon codicon-warning" aria-hidden="true" />
            <strong>{t("gateway.diagnostics.noSnapshot")}</strong>
            <p>{t("gateway.diagnostics.refreshToRetry")}</p>
          </div>
        ) : (
          <div className="gateway-diagnostics-loading" role="status">
            <span className="codicon codicon-loading codicon-modifier-spin" aria-hidden="true" />
            {t("gateway.diagnostics.loadingDiagnostics")}
          </div>
        )
      )}
    </div>
  );
}
