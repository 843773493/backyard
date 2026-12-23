/** 会话深链接只定位明确的业务 owner；页面 URL 本身由浏览器保存。 */
export interface SessionDeepLink {
  gatewayId: string;
  workspaceId: string;
  sessionId: string;
  gatewayConnectionId?: string;
}

export function parseSessionDeepLink(value: string): SessionDeepLink | null {
  const url = new URL(value);
  if (!url.pathname.startsWith('/session/')) return null;
  const match = /^\/session\/([^/]+)\/?$/.exec(url.pathname);
  if (!match) throw new Error('会话链接路径无效');
  const get = (key: string, required = true): string | undefined => {
    const values = url.searchParams.getAll(key);
    if (values.length > 1 || (required && values.length !== 1) || values.some(item => !item.trim())) {
      throw new Error(`会话链接缺少唯一的 ${key}`);
    }
    return values[0];
  };
  const sessionId = decodeURIComponent(match[1]);
  if (!sessionId.trim() || sessionId.includes('/')) throw new Error('会话链接的 session_id 无效');
  return { sessionId, gatewayId: get('gateway_id')!, workspaceId: get('workspace_id')!,
    ...(get('gateway_connection_id', false) ? { gatewayConnectionId: get('gateway_connection_id', false) } : {}) };
}
