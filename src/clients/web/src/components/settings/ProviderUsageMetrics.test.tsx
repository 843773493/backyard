import { expect, test } from 'bun:test';
import { renderToStaticMarkup } from 'react-dom/server';
import { ProviderUsageDTO, ProviderUsageMetricsDTO } from '@backyard/protocol/json/gateway/v2/provider_usage';
import { latencyDistribution, usageDates, usageSummary } from '../../state/providerUsage.js';
import { UsageCosts, UsagePerformance } from './ProviderUsageMetrics.js';

test('日期按 UTC 请求日切换，近七天包含当天', () => {
  const now = new Date('2026-12-31T23:30:00-02:00');
  expect(usageDates('week', now)).toEqual({ start_day: '2026-12-26', end_day: '2027-01-01' });
  expect(usageDates('month', now)).toEqual(usageDates('year', now));
});

test('本月预览与统计保留币种、精确金额、确认零值和独立缺报', () => {
  const metrics = ProviderUsageMetricsDTO.fromPartial({ attempts: 3, upstream: { USD: '0', CNY: '2' }, upstream_samples: 2,
    reference: { USD: '0.000000000001' }, reference_samples: 1,
    quantities: { input_tokens: 1100, images: 2 }, quantity_samples: { input_tokens: 3, images: 1 } });
  const summary = usageSummary(metrics);
  expect(summary).toContain('0 USD · 2 CNY (2/3)');
  expect(summary).toContain('0.000000000001 USD (1/3)');
  expect(summary).toContain('images 2 (1/3)');
  const data = ProviderUsageDTO.fromPartial({ days: [{ day: '2026-01-02', metrics }] });
  expect(renderToStaticMarkup(<UsageCosts data={data} metrics={metrics} />)).toContain(summary);
  const missing = ProviderUsageMetricsDTO.fromPartial({ attempts: 1 });
  expect(usageSummary(missing)).toBe('1 次请求');
  expect(renderToStaticMarkup(<UsageCosts data={ProviderUsageDTO.fromPartial({})} metrics={missing} />)).toContain('暂无费用数据');
});

test('性能用累计可比样本，首输出不为非流式请求补零', () => {
  const metrics = ProviderUsageMetricsDTO.fromPartial({ attempts: 3, succeeded: 2, failed: 1,
    cache_read_tokens: 10, cache_input_tokens: 100, cache_samples: 2,
    speed_output_tokens: 200, speed_elapsed_ms: 4000, speed_samples: 2,
    bucket_version: 1, first_output_ms: Array(13).fill(0), elapsed_ms: [0, 1, ...Array(10).fill(0), 2] });
  const html = renderToStaticMarkup(<UsagePerformance metrics={metrics} />);
  expect(html).toContain('10% (10/100)');
  expect(html).toContain('已报告 2/3 次，缺报 1 次');
  expect(html).toContain('50 token/秒');
  expect(html).toContain('P50 不可计算');
  expect(html).toContain('P95 &gt; 300000 ms');
  expect(html).toContain('66.67% (2/3)');
  expect(latencyDistribution(1, [0, 99, 0, 0, 0, 0, 0, 10, 0, 0, 0, 0, 0]))
    .toEqual({ samples: 109, p50: '(50, 100] ms', p95: '(5000, 10000] ms' });
  expect(latencyDistribution(2, metrics.elapsed_ms)).toBeUndefined();
});
