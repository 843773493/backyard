import { useEffect, useState } from "react";
import type { GatewayDiagnosticHistoryDTO, GatewayHttpTotalsDTO } from "@backyard/protocol/json/gateway/v2/public";
import { formatNumber, t } from "../../../../../shared/core/i18n/index.js";
import { historyPageSize, watchGatewayHistory, type GatewayLogTarget, type HistoryKind } from "../../../gatewayApi";
import type { GatewayDiagnostics } from "../../../types/backend";
import { errorSummary } from "../../../utils/errorMessage";
import { formatByteSize, formatLocalTimestamp } from "../../../utils/format";

const time = (ms?: number) => ms == null ? t("gateway.history.missing") : formatLocalTimestamp(new Date(ms).toISOString());
const bytes = (value?: number) => value == null ? t("gateway.history.missing") : formatByteSize(value);
const number = (value: number) => formatNumber(value, { maximumFractionDigits: 2 });

function httpSummary(row: GatewayHttpTotalsDTO) {
  const percentile = (ms?: number) => ms == null ? ">60 000 ms" : `≤${ms} ms`;
  const scope = t(`gateway.history.${row.scope}`);
  if (!row.requests) return t("gateway.history.noRequests", scope);
  return t("gateway.history.requests", scope, row.requests, row.failures, number(100 * row.failures / row.requests),
    number(row.duration_ms), percentile(row.p50_ms), percentile(row.p95_ms));
}

interface Props {
  port: number;
  diagnostics: GatewayDiagnostics;
  onOpenLog: (target: GatewayLogTarget & { log_id: string }) => void;
}

export default function GatewayDiagnosticHistory({ port, diagnostics, onOpenLog }: Props) {
  const { gateway_id, gateway_connection_id } = diagnostics;
  const [query, setQuery] = useState<{ kind: HistoryKind; hours: number; instanceId: string; offset: number; endMs?: number }>({
    kind: "resources", hours: 1, instanceId: "", offset: 0,
  });
  const [draft, setDraft] = useState("");
  const [page, setPage] = useState<GatewayDiagnosticHistoryDTO>();
  const [error, setError] = useState<unknown>();
  const change = (next: typeof query) => { setQuery(next); setPage(undefined); setError(undefined); };
  useEffect(() => {
    const controller = new AbortController();
    void watchGatewayHistory(port, { gateway_id, gateway_connection_id: gateway_connection_id ?? undefined },
      { ...query, windowMs: query.hours * 3600000 }, controller.signal, setPage).catch(cause => {
        if (!controller.signal.aborted) { setPage(undefined); setError(cause); }
      });
    return () => controller.abort();
  }, [port, gateway_id, gateway_connection_id, query]);

  const first = { ...query, offset: 0, endMs: undefined };
  return <section className="gateway-diagnostic-history" aria-label={t("gateway.history.title")}>
    <form className="gateway-diagnostics-toolbar" onSubmit={event => {
      event.preventDefault();
      change({ ...first, instanceId: draft.trim() });
    }}>
      <nav aria-label={t("gateway.history.kind")}>
        {(["resources", "http", "events"] as const).map(kind =>
          <button type="button" key={kind} aria-pressed={query.kind === kind}
            onClick={() => change({ ...first, kind, hours: kind === "events" ? 2160 : Math.min(query.hours, 720) })}>
            {t(`gateway.history.${kind}`)}
          </button>)}
      </nav>
      <select className="gateway-panel-search" aria-label={t("gateway.history.window")} value={query.hours}
        onChange={event => change({ ...first, hours: Number(event.currentTarget.value) })}>
        {(query.kind === "events" ? [1, 24, 720, 2160] : [1, 24, 720]).map(hours =>
          <option key={hours} value={hours}>{t(`gateway.history.hours${hours}`)}</option>)}
      </select>
      <input type="search" className="gateway-panel-search" value={draft} onChange={event => setDraft(event.currentTarget.value)}
        aria-label={t("gateway.history.instance")} placeholder={t("gateway.history.instance")} />
      <button type="submit">{t("gateway.history.apply")}</button>
      <button type="button" disabled={!page || !query.offset} onClick={() => change(query.offset === historyPageSize
        ? first : { ...query, offset: query.offset - historyPageSize })}>{t("gateway.history.newer")}</button>
      <button type="button" disabled={!page?.has_more} onClick={() => change({
        ...query, offset: query.offset + historyPageSize, endMs: page?.end_ms,
      })}>{t("gateway.history.older")}</button>
    </form>
    {error ? <p role="alert">{errorSummary(error)}</p> : !page ? <p role="status">{t("gateway.history.waiting")}</p> : <>
      <p>{page.gateway_id} · {query.instanceId || t("gateway.history.allInstances")} · {time(page.start_ms)} – {time(page.end_ms)}
        {" · "}{t("gateway.history.coverage", time(page.coverage_start_ms), time(page.last_sample_ms))}</p>
      {page.error && <p role="alert">{page.error}</p>}
      {query.kind !== "events" && !page.enabled && <p>{t("gateway.history.disabled")}</p>}
      {query.kind === "http" && <><p>{t("gateway.history.estimate")}</p>
        {page.http_totals.map(row => <p key={row.scope}><strong>{httpSummary(row)}</strong></p>)}</>}
      {!page[query.kind].length && <p role="status">{t(query.kind === "events" ? "gateway.history.noEvents" : "gateway.history.empty")}</p>}
      <ol>
        {page.resources.map(row => <li key={JSON.stringify([row.instance_id, row.source, row.generation, row.at_ms])}>
          <strong>{time(row.at_ms)} · {t(`gateway.history.${row.precision}`)}</strong>
          <span>{row.instance_id} · {row.source} · {row.generation}</span>
          <span>{t("gateway.history.samples", row.samples, number(row.observed_ms / 1000))}</span>
          <span>{t("gateway.history.cpu", row.cpu_percent == null ? t("gateway.history.missing") : `${number(row.cpu_percent)}%`,
            row.process_count ?? t("gateway.history.missing"))}</span>
          <span>{t("gateway.history.memory", bytes(row.memory_bytes), bytes(row.peak_bytes))}</span>
        </li>)}
        {page.http.map(row => <li key={JSON.stringify([row.instance_id, row.at_ms, row.scope])}>
          <strong>{time(row.at_ms)}</strong><span>{row.instance_id}</span><span>{httpSummary(row)}</span>
        </li>)}
        {page.events.map((row, index) => {
          const log = row.log_name && !row.log_expired && diagnostics.logs.find(entry => entry.log_id === `gateway:file:${row.log_name}`);
          return <li key={index}>
            <strong>{time(row.at_ms)} · {row.kind} · {row.service}</strong><span>{row.instance_id}</span>
            <span>{t(`gateway.history.${row.reason}`)} {row.signal ?? row.exit_code}</span>
            <span>{row.recovered_ms == null ? t("gateway.history.unconfirmed") : t("gateway.history.recovered", time(row.recovered_ms))}</span>
            {log ? <button type="button" className="gateway-compact-button" onClick={() => onOpenLog({
              gateway_id, gateway_connection_id: gateway_connection_id ?? undefined, log_id: log.log_id,
            })}>{row.log_name}</button> : <span>{row.log_name} {row.log_expired ? t("gateway.history.expired") : !row.log_name && t("gateway.history.noLog")}</span>}
          </li>;
        })}
      </ol>
    </>}
  </section>;
}
