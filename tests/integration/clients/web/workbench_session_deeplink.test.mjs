import { expect, test } from 'bun:test';
import { parseSessionDeepLink } from '../../../../src/clients/workbench/src/sessions/navigation/sessionDeepLink.ts';

test('会话深链接保留原 URL 并解析明确的归属', () => {
  const url = 'http://127.0.0.1:8011/session/ses_1?gateway_id=gw_1&workspace_id=ws_1&gateway_connection_id=conn_1#item';
  expect(parseSessionDeepLink(url)).toEqual({ gatewayId: 'gw_1', workspaceId: 'ws_1', sessionId: 'ses_1', gatewayConnectionId: 'conn_1' });
  expect(url).toContain('#item');
  expect(parseSessionDeepLink('http://127.0.0.1:8011/')).toBeNull();
});

test('会话深链接拒绝缺失、重复和路径逃逸的身份', () => {
  expect(() => parseSessionDeepLink('http://localhost/session/ses_1?workspace_id=ws_1')).toThrow('gateway_id');
  expect(() => parseSessionDeepLink('http://localhost/session/ses_1?gateway_id=a&gateway_id=b&workspace_id=ws_1')).toThrow('gateway_id');
  expect(() => parseSessionDeepLink('http://localhost/session/ses%2Fother?gateway_id=a&workspace_id=b')).toThrow('session_id');
});
