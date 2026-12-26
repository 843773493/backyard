import { formatNumber, t } from '../../../../shared/core/i18n/index.js';
import type { ProviderUsageDTO, ProviderUsageMetricsDTO } from '@backyard/protocol/json/gateway/v2/provider_usage';
import { latencyDistribution, usageAmounts, usageRatio, usageSummary, usageUnit } from '../../state/providerUsage.js';

function coverage(count: number, total: number) {
  return t('usage.coverage', count, total, total - count);
}

export function UsagePerformance({ metrics: m }: { metrics: ProviderUsageMetricsDTO }) {
  const judged = m.succeeded + m.failed;
  const speed = m.speed_elapsed_ms ? t('usage.rate', formatNumber(1000 * m.speed_output_tokens / m.speed_elapsed_ms)) : t('usage.unavailable');
  const latency = (label: string, counts: number[]) => {
    const distribution = latencyDistribution(m.bucket_version, counts);
    return <div><dt>{label}</dt><dd>{distribution ? <>
      <strong>P50 {distribution.p50} · P95 {distribution.p95}</strong>
      <small>{coverage(distribution.samples, m.attempts)}</small>
    </> : t('usage.incompatible', m.bucket_version)}</dd></div>;
  };
  return <>
    <dl>
      <div><dt>{t('usage.cache')}</dt><dd><strong>{usageRatio(m.cache_read_tokens, m.cache_input_tokens)}</strong>
        <small>{coverage(m.cache_samples, m.attempts)}</small></dd></div>
      <div><dt>{t('usage.speed')}</dt><dd><strong>{speed}</strong>
        <small>{coverage(m.speed_samples, m.attempts)} · {m.speed_output_tokens} Token / {m.speed_elapsed_ms} ms</small></dd></div>
      {latency(t('usage.first'), m.first_output_ms)}
      {latency(t('usage.elapsed'), m.elapsed_ms)}
      <div><dt>{t('usage.success')}</dt><dd>{usageRatio(m.succeeded, judged)}</dd></div>
      <div><dt>{t('usage.failure')}</dt><dd>{usageRatio(m.failed, judged)}</dd></div>
      <div><dt>{t('usage.retry')}</dt><dd>{usageRatio(m.retries, m.attempts)}</dd></div>
      <div><dt>{t('usage.fallback')}</dt><dd>{usageRatio(m.fallbacks, m.attempts)}</dd></div>
    </dl>
    <p>{t('usage.other', m.cancelled, m.pending, m.unknown)}</p>
    <p>{t('usage.performanceNote')}</p>
  </>;
}

export function UsageCosts({ data, metrics: m }: { data: ProviderUsageDTO; metrics: ProviderUsageMetricsDTO }) {
  const max = Math.max(1, ...data.days.map(day => day.metrics?.attempts ?? 0));
  return <>
    <dl>
      {!!m.upstream_samples && <div><dt>{t('usage.upstream')}</dt><dd><strong>{usageAmounts(m.upstream)}</strong>
        <small>{coverage(m.upstream_samples, m.attempts)}</small></dd></div>}
      {!!m.reference_samples && <div><dt>{t('usage.reference')}</dt><dd><strong>{usageAmounts(m.reference)}</strong>
        <small>{coverage(m.reference_samples, m.attempts)}</small></dd></div>}
      {Object.entries(m.quantities).map(([unit, value]) => <div key={unit}><dt>{usageUnit(unit)}</dt>
        <dd><strong>{formatNumber(value)}</strong><small>{coverage(m.quantity_samples[unit], m.attempts)}</small></dd></div>)}
    </dl>
    {!m.upstream_samples && !m.reference_samples && <p>{t('usage.noPrice')}</p>}
    {!Object.keys(m.quantities).length && <p>{t('usage.noQuantity')}</p>}
    <h3>{t('usage.trend')}</h3>
    {data.days.map(({ day, metrics }) => <div className="usage-day" key={day}>
      <time>{day}</time><div>{metrics && <span aria-hidden="true" style={{ width: metrics.attempts / max * 100 + '%' }} />}
        {metrics ? usageSummary(metrics) : t('usage.noRecords')}</div>
    </div>)}
  </>;
}
