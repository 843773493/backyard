import { expect, test } from 'bun:test';
import { bindAttachRun, createAttachGateway } from '../../../../src/clients/shared/web-ui/attach/serviceAddress.js';

test.each(['browser', 'terminal'])('%s 只续接原运行，拒绝未核验、已换代或重装的服务', kind => {
  const confirm = bindAttachRun(kind);
  const resource = { resource_id: 'resource-A', workspace_id: 'workspace-A', status: 'running',
    reconciliation_status: 'verified', metadata: { os_pid: 456, process_session_id: 123, runtime_generation: 1 } };
  const service = { instance_id: 'service-A', package_version: '1.0.0' };
  confirm({ resource, service });
  confirm(structuredClone({ resource, service }));
  expect(() => confirm({ resource: { ...resource, reconciliation_status: 'unknown' }, service })).toThrow('核实');
  expect(() => confirm({ resource, service: { ...service, instance_id: 'service-B' } })).toThrow('身份已变化');
  const metadata = { ...resource.metadata, [kind === 'browser' ? 'runtime_generation' : 'os_pid']: 999 };
  expect(() => confirm({ resource: { ...resource, metadata }, service })).toThrow('身份已变化');
});

test('附加请求仅按入口拒绝证据合并凭据刷新，保持原连接，拒绝下游假冒', async () => {
  const original = globalThis.fetch;
  const gateway = createAttachGateway({ workspaceId: 'workspace-A', targetGatewayId: 'gateway-B', gatewayConnectionId: 'link-1' });
  let credentials = 0;
  const issued = [];
  globalThis.fetch = async (url, init) => {
    if (url === '/api/gateway/auth/local-credential') return Response.json({ data: { token: 'token-' + ++credentials } });
    const headers = new Headers(init.headers);
    expect(headers.get('X-Backyard-Workspace-Id')).toBe('workspace-A');
    expect(headers.get('X-Backyard-Target-Gateway-Id')).toBe('gateway-B');
    expect(headers.get('X-Backyard-Gateway-Connection-Id')).toBe('link-1');
    const token = headers.get('X-Local-Token');
    issued.push([url, token]);
    if (token === 'token-2' && url !== 'fake') return Response.json({});
    return new Response('拒绝', { status: 401, headers: {
      'X-Request-ID': 'request-' + url, 'X-Backyard-Local-Auth-Rejected': url === 'fake' ? 'wrong' : 'request-' + url,
    } });
  };
  try {
    await gateway.initialize();
    const responses = await Promise.all(['one', 'two'].map(url => gateway.request(url)));
    expect(responses.map(response => response.status)).toEqual([200, 200]);
    expect((await gateway.request('fake')).status).toBe(401);
    expect(credentials).toBe(2);
    expect(issued.sort()).toEqual([['fake', 'token-2'], ['one', 'token-1'], ['one', 'token-2'], ['two', 'token-1'], ['two', 'token-2']]);
  } finally { globalThis.fetch = original; }
});
