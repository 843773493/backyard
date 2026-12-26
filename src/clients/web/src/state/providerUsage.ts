import type { ProviderUsageMetricsDTO } from '@backyard/protocol/json/gateway/v2/provider_usage';
import { formatNumber, t } from '../../../shared/core/i18n/index.js';

export function usageDates(range: 'today' | 'week' | 'month' | 'year', now = new Date()) {
  const end_day = now.toISOString().slice(0, 10);
  const start = new Date(now);
  if (range === 'week') start.setUTCDate(start.getUTCDate() - 6);
  if (range === 'month') start.setUTCDate(1);
  if (range === 'year') start.setUTCMonth(0, 1);
  return { start_day: start.toISOString().slice(0, 10), end_day };
}

export function usageAmounts(amounts: Record<string, string>) {
  return Object.entries(amounts).map(([currency, value]) => value + ' ' + currency).join(' · ');
}

export function usageSummary(metrics: ProviderUsageMetricsDTO) {
  const parts = [t('usage.attempts', formatNumber(metrics.attempts))];
  const add = (label: string, value: string, samples: number) => {
    if (samples) parts.push(label + ' ' + value + (samples < metrics.attempts ? ' (' + samples + '/' + metrics.attempts + ')' : ''));
  };
  for (const [unit, count] of Object.entries(metrics.quantities)) {
    add(usageUnit(unit), formatNumber(count), metrics.quantity_samples[unit]);
  }
  add(t('usage.upstream'), usageAmounts(metrics.upstream), metrics.upstream_samples);
  add(t('usage.reference'), usageAmounts(metrics.reference), metrics.reference_samples);
  return parts.join(' · ');
}

export function usageUnit(unit: string) {
  return ['input_tokens', 'output_tokens', 'cache_read_tokens', 'cache_write_tokens', 'reasoning_tokens']
    .includes(unit) ? t(`usage.${unit}`) : unit;
}

export function usageRatio(count: number, total: number) {
  return total ? formatNumber(count / total, { style: 'percent', maximumFractionDigits: 2 }) + ' (' + count + '/' + total + ')' : t('usage.unavailable');
}

// 只在 Gateway 已合并的分布上按最近秩定位，不能合并每日分位数。
export function latencyDistribution(version: number, buckets: number[]) {
  const bounds = [50, 100, 200, 500, 1000, 2000, 5000, 10000, 30000, 60000, 120000, 300000];
  if (version !== 1 || buckets.length !== bounds.length + 1) return undefined;
  const samples = buckets.reduce((sum, count) => sum + count, 0);
  const percentile = (percent: number) => {
    if (!samples) return t('usage.unavailable');
    let rank = Math.ceil(samples * percent / 100);
    const index = buckets.findIndex(count => (rank -= count) <= 0);
    if (index === bounds.length) return '> ' + bounds[index - 1] + ' ms';
    return (index ? '(' + bounds[index - 1] : '[0') + ', ' + bounds[index] + '] ms';
  };
  return { samples, p50: percentile(50), p95: percentile(95) };
}
