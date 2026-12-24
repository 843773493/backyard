import PanelFeedback from '../../feedback/PanelFeedback.js';
import { useEffect, useState } from "react";
import { formatNumber, t } from "../../../../../shared/core/i18n/index.js";
import { watchGatewayInstanceResources, type GatewayInstanceResources } from "../../../gatewayApi";
import { errorDiagnostic, errorSummary } from "../../../utils/errorMessage";
import { formatByteSize, formatLocalTimestamp } from "../../../utils/format";

export default function GatewayInstanceResourcesView({ port, gatewayId, connectionId, visible }: {
  port: number;
  visible: boolean;
  gatewayId: string;
  connectionId?: string;
}) {
  const [snapshot, setSnapshot] = useState<GatewayInstanceResources | null>(null);
  const [error, setError] = useState<unknown>(null);
  useEffect(() => {
    if (!visible) return;
    const controller = new AbortController();
    void watchGatewayInstanceResources(port, { gateway_id: gatewayId, gateway_connection_id: connectionId },
      controller.signal, next => { setSnapshot(next); setError(null); }, () => setSnapshot(null)).catch(cause => {
      if (!controller.signal.aborted) {
        setSnapshot(null);
        setError(cause);
      }
    });
    return () => controller.abort();
  }, [port, gatewayId, connectionId, visible]);

  const unknown = t("gateway.observation.unknown");
  const sample = snapshot?.status === "sample" ? snapshot : null;
  return <section aria-label={t("gateway.instanceResources.title")}>
    <h4>{t("gateway.instanceResources.title")} · {t(connectionId
      ? "gateway.instanceResources.remote" : "gateway.instanceResources.local")}</h4>

    <p className="gateway-metric">{t("gateway.instanceResources.memory", sample?.memory_bytes == null
        ? unknown : formatByteSize(sample?.memory_bytes))}</p>
    <p className="gateway-metric">{t("gateway.instanceResources.cpu", sample?.cpu_percent == null
        ? unknown : `${formatNumber(sample?.cpu_percent, { maximumFractionDigits: 1 })}%`,
      sample?.cpu_seconds == null ? unknown : formatNumber(sample?.cpu_seconds, { maximumFractionDigits: 1 }))}</p>
    <div className="gateway-metric">{sample ? <p>{t("gateway.instanceResources.sampled", sample?.instance_id, sample?.sampled_at == null
        ? unknown : formatLocalTimestamp(sample?.sampled_at))}</p>
    : error ? <PanelFeedback summary={errorSummary(error)} message={errorDiagnostic(error)} />
      : <p>{t(snapshot?.status === "disabled" ? "gateway.observation.disabled"
        : snapshot?.status === "unavailable" ? "gateway.instanceResources.unavailable"
        : snapshot?.status === "failed" ? "gateway.instanceResources.failed"
        : "gateway.instanceResources.waiting")}</p>}
    </div>
  </section>;
}
