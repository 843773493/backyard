import { useEffect, useState } from "react";
import { formatNumber, t } from "../../../../../shared/core/i18n/index.js";
import { watchGatewayInstanceResources, type GatewayInstanceResources } from "../../../gatewayApi";
import { errorSummary } from "../../../utils/errorMessage";
import { formatByteSize, formatLocalTimestamp } from "../../../utils/format";

export default function GatewayInstanceResourcesView({ port, gatewayId, connectionId }: {
  port: number;
  gatewayId: string;
  connectionId?: string;
}) {
  const [snapshot, setSnapshot] = useState<GatewayInstanceResources | null>(null);
  const [error, setError] = useState<unknown>(null);
  useEffect(() => {
    const controller = new AbortController();
    void watchGatewayInstanceResources(port, { gateway_id: gatewayId, gateway_connection_id: connectionId },
      controller.signal, setSnapshot, () => setSnapshot(null)).catch(cause => {
      if (!controller.signal.aborted) {
        setSnapshot(null);
        setError(cause);
      }
    });
    return () => controller.abort();
  }, [port, gatewayId, connectionId]);

  const unknown = t("gateway.observation.unknown");
  return <section aria-label={t("gateway.instanceResources.title")}>
    <h4>{t("gateway.instanceResources.title")} · {t(connectionId
      ? "gateway.instanceResources.remote" : "gateway.instanceResources.local")}</h4>
    {snapshot?.status === "sample" ? <>
      <p>{t("gateway.instanceResources.memory", snapshot.memory_bytes == null
        ? unknown : formatByteSize(snapshot.memory_bytes))}</p>
      <p>{t("gateway.instanceResources.cpu", snapshot.cpu_percent == null
        ? unknown : `${formatNumber(snapshot.cpu_percent, { maximumFractionDigits: 1 })}%`,
      snapshot.cpu_seconds == null ? unknown : formatNumber(snapshot.cpu_seconds, { maximumFractionDigits: 1 }))}</p>
      <p>{t("gateway.instanceResources.sampled", snapshot.instance_id, snapshot.sampled_at == null
        ? unknown : formatLocalTimestamp(snapshot.sampled_at))}</p>
    </> : error ? <p role="alert" className="failure-summary">{errorSummary(error)}</p>
      : <p>{t(snapshot?.status === "disabled" ? "gateway.observation.disabled"
        : snapshot?.status === "unavailable" ? "gateway.instanceResources.unavailable"
        : snapshot?.status === "failed" ? "gateway.instanceResources.failed"
        : "gateway.instanceResources.waiting")}</p>}
  </section>;
}
