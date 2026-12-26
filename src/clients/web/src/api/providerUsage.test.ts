import { afterEach, expect, test } from 'bun:test';
import { apiSuccessResponse, installGatewayFetch, restoreGatewayTestEnvironment } from '../tests/fixtures/session/gatewayEnvironment';
import { readProviderUsage, readUsageDetails } from './providerUsage';

afterEach(restoreGatewayTestEnvironment);

test('年度、预览和明细保留原连接，凭据空值筛选不退回全部，翻页只向选定工作区请求', async () => {
  const target = { gateway_id: 'gateway-a', gateway_connection_id: 'route-2', workspace_id: 'workspace-a' };
  const filter = { start_day: '2026-01-01', end_day: '2026-12-31', workspace_id: target.workspace_id,
    provider_id: 'shared', provider_source: 'workspace:user_local', model: 'test/model', purpose: 'model_test',
    credential_ref: '', credential_version: '' };
  const signal = new AbortController().signal;
  const calls: string[] = [];
  installGatewayFetch(({ url, path, init }) => {
    calls.push(path);
    const query = new URL(url, 'http://localhost').searchParams;
    const headers = new Headers(init?.headers);
    expect(headers.get('X-Backyard-Target-Gateway-Id')).toBe(target.gateway_id);
    for (const [key, value] of Object.entries(filter)) if (key !== 'workspace_id') expect(query.get(key)).toBe(value);
    if (path === '/api/gateway/provider-usage') {
      expect(query.get('gateway_connection_id')).toBe('route-2');
      expect(query.get('workspace_id')).toBe('workspace-a');
      expect(query.has('preview')).toBe(calls.length === 1);
      return apiSuccessResponse({ gateway_id: target.gateway_id, providers: [] });
    }
    expect(query.has('workspace_id')).toBe(false);
    expect(headers.get('X-Backyard-Workspace-Id')).toBe('workspace-a');
    expect(headers.get('X-Backyard-Gateway-Connection-Id')).toBe('route-2');
    expect(query.get('cursor')).toBe('date+00:00|cursor-a');
    return apiSuccessResponse({ items: [], next_cursor: null });
  });
  await readProviderUsage(target, filter, true, signal);
  await readProviderUsage(target, filter, false, signal);
  await readUsageDetails(target, filter, signal, 'date+00:00|cursor-a');
  await expect(readUsageDetails(target, { ...filter, workspace_id: 'workspace-b' }, signal)).rejects.toThrow('工作区');
  expect(calls).toEqual(['/api/gateway/provider-usage', '/api/gateway/provider-usage', '/api/v1/provider-usage/details']);
});
