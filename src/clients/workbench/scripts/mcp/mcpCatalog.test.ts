import { afterEach, beforeEach, expect, spyOn, test } from 'bun:test';
import * as api from '../../../web/src/api/mcpConnections.js';
import * as authorization from '../../src/mcp/authorizationWindow.js';
import * as directory from '../../../web/src/api/gateway/connectionDirectory.js';
import { changeRegistration } from '../../src/mcp/configuration.js';
import type { IDialogService } from '../../upstream/src/vs/platform/dialogs/common/dialogs.js';
import { WorkspaceMcpCatalog, type McpWorkspaceRequestTarget } from '../../src/mcp/catalog.js';
import { WorkspaceMcpServer } from '../../src/mcp/server.js';
import { CancellationToken } from '../../upstream/src/vs/base/common/cancellation.js';
import type { GatewayWorkspaceRequestTarget } from '../../../web/src/api/workspaceIdentity.js';
import type { McpServerListResponseDTO } from '@backyard/protocol/json/workspace/v2/public';
import * as gatewayApi from '../../../web/src/gatewayApi.js';
import * as browserSettings from '../../../web/src/hooks/settings/browserUiSettings.js';
import { createDefaultWebUiSettings } from '../../../web/src/state/uiSettings/preferences.js';
import type { GatewayWorkspaceList } from '../../../web/src/types/backend.js';
import { workspaceContext } from '../../src/workspace/workspaceContext.js';
import { gatewayWorkspaceKey } from '../../../web/src/api/workspaceIdentity.js';
import { PluginRuntimeStatusDTO } from '@backyard/protocol/json/gateway/v2/service_plugin';
import { McpConnectionState } from '../../upstream/src/vs/workbench/contrib/mcp/common/mcpTypes.js';
import { CancellationError } from '../../upstream/src/vs/base/common/errors.js';
import { ObservationInvalidatedError } from '../../../web/src/api/stream/sharedObservation.js';
import { HttpRequestError } from '../../../web/src/api/http.js';
import { errorDiagnostic, isErrorReported, ReportedError } from '../../../web/src/utils/errorMessage.js';

const target = { gateway_id: 'gateway-a', workspace_id: '00000000-0000-4000-8000-000000000001' };
const other = { gateway_id: 'gateway-b', workspace_id: '00000000-0000-4000-8000-000000000002' };
const server: api.McpServerDTO = { server_id: 'secure', display_name: 'secure', registration_id: 'instance-a', persistent: true, created_by: 'config', available_actions: ['connect'], transport: 'streamable_http', enabled: true, status: 'authorization_required', tools: [] };
const operation: api.McpConnectionOperationDTO = { operation_id: 'op-a', connection_id: 'connection-a', server_id: 'secure', action: 'connect', status: 'waiting_user', stage: 'authorize', created_at: 1, updated_at: 1, deadline: 300 };
function envelope(owner = target, servers = [server], generation = 1): McpServerListResponseDTO {
  return { code: 0, message: 'ok', request_id: 'request-mcp', protocol_version: 1, target: { kind: 'workspace', ...owner }, catalog_revision: 'sha256:' + 'a'.repeat(64), catalog_generation: generation, data: servers };
}
function installMocks() {
  return {
    read: spyOn(api, 'getMcpCatalog').mockImplementation(async (_port, owner) => envelope(owner)),
    operations: spyOn(api, 'listMcpOperations').mockResolvedValue([]),
    submit: spyOn(api, 'submitMcpOperation').mockResolvedValue(operation),
    cancel: spyOn(api, 'cancelMcpOperation').mockResolvedValue({ ...operation, status: 'cancelled' }),
    authorize: spyOn(authorization, 'authorizeMcpInWindow').mockResolvedValue({ ...operation, status: 'verifying' }),
  };
}
let mocks: ReturnType<typeof installMocks>;
const catalogs: WorkspaceMcpCatalog[] = [];
function create(owner: McpWorkspaceRequestTarget = target, changed: () => void = () => {}) {
  const catalog = new WorkspaceMcpCatalog(owner, owner.gateway_id, changed);
  catalogs.push(catalog);
  return catalog;
}
const model = (catalog: WorkspaceMcpCatalog, name = server.server_id) => new WorkspaceMcpServer(catalog, name, async () => {}, () => ({ dispose() {} }));
beforeEach(() => { mocks = installMocks(); });
afterEach(() => {
  catalogs.splice(0).forEach(catalog => catalog.dispose());
  Object.values(mocks).forEach(mock => mock.mockRestore());
});

test('目录失效通知不能自行重开，撤下旧数据并在显式刷新成功后恢复一次', async () => {
  const watch = spyOn(api, 'watchMcpCatalog').mockRejectedValueOnce(new ObservationInvalidatedError())
    .mockImplementation(async (_port, _owner, signal) => {
      await new Promise<void>(resolve => signal.addEventListener('abort', () => resolve(), { once: true }));
    });
  try {
    const catalog = create(target, () => catalog.observe(true));
    await catalog.refresh();
    await Promise.resolve();
    expect(watch).toHaveBeenCalledTimes(1);
    expect(catalog.snapshot.error).toBeInstanceOf(ObservationInvalidatedError);
    expect(catalog.server('secure')).toBeUndefined();
    await catalog.refresh({ refresh: true });
    expect(watch).toHaveBeenCalledTimes(2);
    expect(catalog.server('secure')).toEqual(server);
  } finally { watch.mockRestore(); }
});

for (const replaced of [true, false]) test(`重新连接等待原断开回执与目录收敛，注册替换=${replaced}`, async () => {
  const catalog = create();
  const connected = { ...server, status: 'ready', available_actions: ['disconnect'] };
  catalog.snapshot = { catalog: envelope(target, [connected]), operations: [] };
  const item = model(catalog);
  const receipt = { ...operation, action: 'disconnect', status: 'pending', deadline: Date.now() / 1000 + 10 };
  mocks.submit.mockResolvedValueOnce(receipt);
  const completion = item.reconnect();
  await Bun.sleep(0);
  expect(mocks.submit.mock.calls.map(call => call[3])).toEqual(['disconnect']);
  catalog.snapshot = { catalog: envelope(target, [connected]), operations: [{ ...receipt, status: 'succeeded' }] };
  item.changed();
  await Bun.sleep(0);
  expect(mocks.submit).toHaveBeenCalledTimes(1);
  catalog.snapshot.catalog = envelope(target, [replaced ? { ...server, registration_id: 'instance-b' } : server]);
  item.changed();
  if (replaced) {
    await expect(completion).rejects.toThrow();
    expect(mocks.submit).toHaveBeenCalledTimes(1);
  } else {
    await completion;
    expect(mocks.submit.mock.calls.map(call => call[3])).toEqual(['disconnect', 'connect']);
  }
});

for (const workspaceId of [undefined, target.workspace_id]) test(`插件运行与工作区连接独立展示，断开不会改变 ${workspaceId ? '专属' : '共享'}实例`, async () => {
  const catalog = create();
  const service = { gateway_id: target.gateway_id, workspace_id: workspaceId, package_id: 'tools', package_version: '1.0.0', plugin_id: 'mcp', service_id: 'http' };
  mocks.read.mockResolvedValue(envelope(target, [{ ...server, available_actions: ['disconnect'], status: 'ready', service }]));
  await catalog.refresh();
  const binding = { ...service, enabled: true };
  catalog.pluginRuntime = { snapshot: PluginRuntimeStatusDTO.fromPartial({ plugins: [
    { gateway_id: target.gateway_id, binding: { ...binding, workspace_id: 'another-workspace' }, state: 'failed', error: '不属于此连接' },
    { gateway_id: target.gateway_id, binding, state: 'ready', instance: { instance_id: 'original-instance', package_version: '1.0.0' } },
  ] }) };
  const instance = model(catalog);
  expect(instance.sourceLabel).toContain(workspaceId ? '工作区插件' : '共享插件');
  expect(instance.serviceStatusLabel).not.toContain('不属于此连接');
  expect(instance.pluginSlot?.instance?.instance_id).toBe('original-instance');
  const runtimeBefore = JSON.stringify(catalog.pluginRuntime);
  mocks.submit.mockResolvedValue({ ...operation, action: 'disconnect', status: 'succeeded' });
  await instance.stop();
  expect(mocks.submit).toHaveBeenCalledWith(0, target, 'secure', 'disconnect', expect.any(AbortSignal), undefined);
  expect(JSON.stringify(catalog.pluginRuntime)).toBe(runtimeBefore);
  catalog.pluginRuntime.error = '运行状态流断开 · request-runtime';
  expect(instance.serviceStatusLabel).toContain('request-runtime');
  expect(instance.connectionState.get().state).toBe(McpConnectionState.Kind.Running);
  const details = await instance.getReadme(CancellationToken.None);
  expect(details).toContain('original-instance');
  expect(details).toContain('request-runtime');
});

test('外部 MCP 不推测进程状态，插件版本切换后不会把其它版本的运行状态显示为就绪', async () => {
  const catalog = create();
  await catalog.refresh();
  const instance = model(catalog);
  expect(instance.sourceLabel).toBe('外部 MCP');
  expect(instance.serviceStatusLabel).toContain('外部');
  const service = { gateway_id: target.gateway_id, package_id: 'tools', package_version: '1.0.0', plugin_id: 'mcp', service_id: 'http' };
  mocks.read.mockResolvedValue(envelope(target, [{ ...server, service }]));
  await catalog.refresh();
  catalog.pluginRuntime = { snapshot: PluginRuntimeStatusDTO.fromPartial({ plugins: [
    { gateway_id: target.gateway_id, binding: { ...service, package_version: '2.0.0', enabled: true }, state: 'ready' },
  ] }) };
  expect(instance.serviceStatusLabel).toContain('版本不符');
});

test('完整目录封套与精确 owner 保留，同名服务共享原对象但不同目标不串线', async () => {
  const selection = { ...target }, a = create(selection), b = create(other);
  selection.gateway_id = 'changed-selection';
  await Promise.all([a.refresh(), b.refresh()]);
  expect(mocks.read).toHaveBeenCalledWith(0, target, { refresh: false, signal: expect.any(AbortSignal) });
  const ma = model(a), mb = model(b);
  expect(a.snapshot.catalog).toEqual(envelope(target));
  expect(a.target).toEqual(target);
  expect(Object.isFrozen(a.target)).toBe(true);
  expect(ma.id).not.toBe(mb.id);
  await ma.start();
  expect(mocks.submit).toHaveBeenCalledWith(0, target, 'secure', 'connect', expect.any(AbortSignal), undefined);
  expect(b.snapshot.operations).toEqual([]);
  expect(ma.local).toBeUndefined();
  expect(ma.tools.get()).toEqual([]);
});

test('相同Gateway与工作区经不同Backend或连接读取的旧对象保留原身份', async () => {
  const original = { ...target, backend_id: 'original-backend', gateway_connection_id: 'original-connection' };
  const a = create(original), b = create({ ...original, gateway_connection_id: 'other-connection' }),
    c = create({ ...original, backend_id: 'other-backend' });
  await Promise.all([a.refresh(), b.refresh(), c.refresh()]);
  const servers = [a, b, c].map(catalog => model(catalog));
  expect(new Set(servers.map(server => server.id)).size).toBe(3);
  original.gateway_connection_id = 'current-connection'; original.backend_id = 'current-backend';
  await servers[0]!.start();
  expect(mocks.submit.mock.calls[0]![1]).toEqual({ ...target, backend_id: 'original-backend', gateway_connection_id: 'original-connection' });
});

test('同名服务重新注册后，旧对象不可打开新连接或代为授权', async () => {
  const catalog = create();
  await catalog.refresh();
  const original = model(catalog);
  catalog.snapshot = { catalog: envelope(target, [{ ...server, registration_id: 'replacement' }]), operations: [operation] };
  expect(original.data).toBeUndefined();
  expect(original.id).not.toBe(model(catalog).id);
  expect(original.canAuthorize).toBe(false);
  await expect(original.start()).rejects.toThrow('不可发起连接');
  await expect(original.authorize()).rejects.toThrow();
  expect(mocks.submit).not.toHaveBeenCalled();
});

test('筛选等待活动订阅的完整基线，后续筛选复用镜像', async () => {
  let listeners!: Parameters<typeof api.watchMcpCatalog>[3];
  const watch = spyOn(api, 'watchMcpCatalog').mockImplementation((_port, _owner, signal, handlers) => {
    listeners = handlers;
    return new Promise(resolve => signal.addEventListener('abort', () => resolve(), { once: true }));
  });
  try {
    const catalog = create();
    catalog.observe(true);
    const first = catalog.readForSearch();
    expect(catalog.readForSearch()).toBe(first);
    listeners.servers?.(envelope());
    listeners.operations({ code: 0, request_id: 'baseline', message: 'ok', data: [operation], protocol_version: 1, target: envelope().target });
    await first;
    await catalog.readForSearch();
    expect(catalog.operation(server.server_id)).toEqual(operation);
    expect(mocks.read).not.toHaveBeenCalled();
    expect(mocks.operations).not.toHaveBeenCalled();
    await catalog.refresh({ refresh: true });
    expect(mocks.read).toHaveBeenCalledTimes(1);
  } finally { watch.mockRestore(); }
});

test('被动读取在途时显式刷新随后真实执行，多次主动刷新仍归并到同一请求', async () => {
  const catalog = create();
  const passive = Promise.withResolvers<McpServerListResponseDTO>(), active = Promise.withResolvers<McpServerListResponseDTO>();
  const started = Promise.withResolvers<void>();
  mocks.read.mockImplementationOnce(() => passive.promise).mockImplementationOnce(() => { started.resolve(); return active.promise; });
  const read = catalog.refresh();
  expect(catalog.refresh()).toBe(read);
  const explicit = catalog.refresh({ refresh: true }), repeated = catalog.refresh({ refresh: true });
  expect(mocks.read).toHaveBeenCalledTimes(1);
  expect(mocks.read.mock.calls[0]![2]?.refresh).toBe(false);
  passive.resolve(envelope());
  await started.promise;
  expect(mocks.read).toHaveBeenCalledTimes(2);
  expect(mocks.read.mock.calls[1]![2]?.refresh).toBe(true);
  expect(catalog.refresh()).toBe(catalog.refresh({ refresh: true }));
  active.resolve(envelope(target, [server], 2));
  await Promise.all([read, explicit, repeated]);
  expect(mocks.read).toHaveBeenCalledTimes(2);
  expect(mocks.operations).toHaveBeenCalledTimes(2);
  expect(catalog.snapshot.catalog?.catalog_generation).toBe(2);
});

test('被动读取失败仍交还原调用者，排队的显式刷新可独立访问 owner 并恢复', async () => {
  const catalog = create();
  const passive = Promise.withResolvers<McpServerListResponseDTO>();
  mocks.read.mockImplementationOnce(() => passive.promise).mockResolvedValueOnce(envelope(target, [server], 2));
  const failure = new Error('published catalog unavailable');
  const readError = catalog.refresh().catch(error => error);
  const explicit = catalog.refresh({ refresh: true });
  passive.reject(failure);
  expect(await readError).toBe(failure);
  await explicit;
  expect(mocks.read.mock.calls.map(call => call[2]?.refresh)).toEqual([false, true]);
  expect(catalog.snapshot.catalog?.catalog_generation).toBe(2);
  expect(catalog.snapshot.error).toBeUndefined();
});

test('主动刷新在途时被动观察共享其完整回执，不增加第二次读取', async () => {
  const catalog = create();
  const active = Promise.withResolvers<McpServerListResponseDTO>();
  mocks.read.mockImplementationOnce(() => active.promise);
  const explicit = catalog.refresh({ refresh: true });
  expect(catalog.refresh()).toBe(explicit);
  expect(catalog.refresh({ refresh: true })).toBe(explicit);
  active.resolve(envelope(target, [server], 2));
  await explicit;
  expect(mocks.read).toHaveBeenCalledTimes(1);
  expect(mocks.read.mock.calls[0]![2]?.refresh).toBe(true);
  expect(catalog.snapshot.catalog).toEqual(envelope(target, [server], 2));
});

test('操作收尾保留已排队主动刷新的句柄，旧读取不能清除它或覆盖新代次', async () => {
  const published: McpServerListResponseDTO[] = [];
  const catalog = create(target, () => { if (catalog.snapshot.catalog) published.push(catalog.snapshot.catalog); });
  await catalog.refresh();
  const passive = Promise.withResolvers<McpServerListResponseDTO>(), active = Promise.withResolvers<McpServerListResponseDTO>();
  const activeStarted = Promise.withResolvers<void>(), submitted = Promise.withResolvers<void>();
  mocks.read.mockImplementationOnce(() => passive.promise).mockImplementationOnce(() => { activeStarted.resolve(); return active.promise; });
  mocks.submit.mockImplementationOnce(async () => { submitted.resolve(); return operation; });
  const read = catalog.refresh(), explicit = catalog.refresh({ refresh: true });
  const action = catalog.act('secure', 'connect');
  await submitted.promise;
  passive.resolve(envelope(target, [{ ...server, available_actions: ['disconnect'], status: 'ready' }], 99));
  await activeStarted.promise;
  active.resolve(envelope(target, [server], 2));
  await Promise.all([read, explicit, action]);
  expect(mocks.read.mock.calls.map(call => call[2]?.refresh)).toEqual([false, false, true]);
  expect(published.some(value => value.catalog_generation === 99)).toBe(false);
  expect(catalog.snapshot.catalog?.catalog_generation).toBe(2);
  expect(catalog.isBusy).toBe(false);
});

test('提交前的迟到目录不能覆盖成功回执，收尾无需再次读取', async () => {
  const published: McpServerListResponseDTO[] = [];
  const catalog = create(target, () => { if (catalog.snapshot.catalog) published.push(catalog.snapshot.catalog); });
  await catalog.refresh();
  const late = Promise.withResolvers<McpServerListResponseDTO>();
  mocks.read.mockImplementationOnce(() => late.promise);
  const read = catalog.refresh();
  const submitted = Promise.withResolvers<void>();
  mocks.submit.mockImplementationOnce(async () => { submitted.resolve(); return operation; });
  const action = catalog.act('secure', 'connect');
  await submitted.promise;
  await Promise.resolve();
  late.resolve(envelope(target, [{ ...server, available_actions: ['disconnect'], status: 'ready' }], 99));
  await Promise.all([read, action]);
  expect(published.some(catalog => catalog.catalog_generation === 99)).toBe(false);
  expect(catalog.snapshot.catalog?.catalog_generation).toBe(1);
  expect(catalog.snapshot.operations).toEqual([operation]);
  expect(mocks.submit).toHaveBeenCalledTimes(1);
  expect(mocks.read).toHaveBeenCalledTimes(2);
});

test('成功回执结算后忽略旧读取的失败，释放 busy 并允许下次操作', async () => {
  const catalog = create();
  await catalog.refresh();
  const submitted = Promise.withResolvers<api.McpConnectionOperationDTO>();
  mocks.submit.mockImplementationOnce(() => submitted.promise);
  const action = catalog.act('secure', 'connect');
  const late = Promise.withResolvers<McpServerListResponseDTO>();
  mocks.read.mockImplementationOnce(() => late.promise);
  const read = catalog.refresh();
  const readError = read.catch(error => error);
  submitted.resolve(operation);
  await Promise.resolve();
  await Promise.resolve();
  const failure = new Error('superseded read failed');
  late.reject(failure);
  expect(await readError).toBeUndefined();
  await action;
  expect(catalog.isBusy).toBe(false);
  expect(mocks.read).toHaveBeenCalledTimes(2);
  await catalog.act('secure', 'connect');
  expect(mocks.submit).toHaveBeenCalledTimes(2);
});

test('提交失败与状态重读失败均保留，不把原错误替换成重读错误或重放请求', async () => {
  const catalog = create();
  await catalog.refresh();
  const submitFailure = new Error('original submit failed'), readFailure = new Error('reconcile failed');
  mocks.submit.mockRejectedValueOnce(submitFailure);
  mocks.read.mockRejectedValueOnce(readFailure);
  const failure = await catalog.act('secure', 'connect').catch(error => error);
  expect(failure).toBeInstanceOf(AggregateError);
  expect(failure.errors).toEqual([submitFailure, readFailure]);
  expect(catalog.snapshot.actionError).toBe(submitFailure);
  expect(catalog.snapshot.error).toBe(readFailure);
  expect(catalog.isBusy).toBe(false);
  expect(mocks.submit).toHaveBeenCalledTimes(1);
});

test('提交回执未知时只重读真实状态，OAuth 拒绝错误同样保留到下一次显式操作', async () => {
  const catalog = create();
  await catalog.refresh();
  mocks.submit.mockRejectedValueOnce(new Error('unknown response'));
  mocks.read.mockResolvedValueOnce(envelope(target, [{ ...server, available_actions: ['disconnect'], status: 'ready' }], 2));
  await expect(catalog.act('secure', 'connect')).rejects.toThrow('unknown response');
  expect(catalog.server('secure')?.status).toBe('ready');
  expect(mocks.submit).toHaveBeenCalledTimes(1);
  catalog.snapshot = { ...catalog.snapshot, operations: [operation] };
  mocks.authorize.mockRejectedValueOnce(new Error('authorization denied'));
  await expect(catalog.act('secure', 'authorize')).rejects.toThrow('authorization denied');
  expect(catalog.snapshot.actionError).toBeInstanceOf(Error);
  expect((catalog.snapshot.actionError as Error).message).toBe('authorization denied');
  expect(await model(catalog).getReadme(CancellationToken.None)).toContain('authorization&nbsp;denied');
});

test.each(['cancelled', 'expired', 'failed'] as const)('原操作 %s 不被旧 server.status 覆盖，工具摘要只展示不注册执行', async status => {
  const catalog = create();
  await catalog.refresh();
  catalog.snapshot = { catalog: envelope(target, [{ ...server, status: 'authorization_required', tools: [{ server_id: 'secure', tool_id: 'tool-a', remote_name: 'lookup', description: '真实摘要' }] }]), operations: [{ ...operation, status, error_code: status + '_code' }] };
  const item = model(catalog);
  expect(item.statusLabel).toBe({ cancelled: '已取消', expired: '已过期', failed: '原连接不可用' }[status]);
  const readme = await item.getReadme(CancellationToken.None);
  expect(readme).toContain(status + '\\_code');
  expect(readme).toContain('真实摘要');
  expect(item.description).toContain('1 个已知工具');
  expect(item.tools.get()).toEqual([]);
});

test('兄弟服务等待授权不会改变 ready 服务的 Stop 派生；只改变 actionError 也发布更新', async () => {
  const catalog = create();
  await catalog.refresh();
  catalog.snapshot = { catalog: envelope(target, [server, { ...server, server_id: 'schema', available_actions: ['disconnect'], status: 'ready' }]), operations: [operation] };
  const secure = model(catalog), schema = model(catalog, 'schema');
  expect(secure.isPending).toBe(true);
  expect(schema.isPending).toBe(false);
  expect(schema.canStop).toBe(true);
  expect(schema.changed()).toBe(true);
  expect(schema.changed()).toBe(false);
  catalog.snapshot = { ...catalog.snapshot, actionError: 'new-error' };
  expect(schema.changed()).toBe(true);
  await schema.stop();
  expect(mocks.submit).toHaveBeenCalledWith(0, target, 'schema', 'disconnect', expect.any(AbortSignal), undefined);
  expect(mocks.cancel).not.toHaveBeenCalled();
});

test('原 start 对 ready／pending 幂等，不重复提交；禁用、移除及读取错误明确拒绝', async () => {
  const catalog = create();
  await catalog.refresh();
  catalog.snapshot = { catalog: envelope(target, [{ ...server, available_actions: ['disconnect'], status: 'ready' }]), operations: [] };
  const item = model(catalog);
  await item.start();
  catalog.snapshot = { catalog: envelope(), operations: [operation] };
  item.changed();
  await item.start();
  expect(mocks.submit).not.toHaveBeenCalled();
  for (const snapshot of [
    { catalog: envelope(target, [{ ...server, available_actions: [], enabled: false, status: 'disabled' as const }]), operations: [] },
    { catalog: envelope(target, []), operations: [] },
    { catalog: envelope(), operations: [], error: 'owner unavailable' },
  ]) {
    catalog.snapshot = snapshot;
    item.changed();
    await expect(item.start()).rejects.toThrow('不可发起连接');
  }
});

test('移除目标中止原请求，迟到结果不发布，也不改投当前工作区', async () => {
  const catalog = create();
  await catalog.refresh();
  const late = Promise.withResolvers<McpServerListResponseDTO>();
  mocks.read.mockImplementationOnce(() => late.promise);
  const read = catalog.refresh();
  const signal = mocks.read.mock.calls.at(-1)![2]!.signal!;
  catalog.dispose();
  late.resolve(envelope(target, [], 2));
  await read;
  expect(signal.aborted).toBe(true);
  expect(catalog.snapshot.catalog?.catalog_generation).toBe(1);
  await expect(catalog.act('secure', 'connect')).rejects.toThrow('目标已移除');
  expect(mocks.submit).not.toHaveBeenCalled();
});

test('原操作失败只交付一次并保留原 HTTP 异常，后续独立操作仍有自己的回执', async () => {
  const catalog = create();
  await catalog.refresh();
  const original = new HttpRequestError(503, 'Unavailable', { message: '原连接操作失败' },
    '/api/v1/mcp/connections/operations', 'request-original');
  mocks.submit.mockRejectedValue(original);
  const reports: unknown[] = [];
  const item = new WorkspaceMcpServer(catalog, server.server_id, async () => {}, () => ({ dispose() {} }), error => {
    reports.push(error); return new ReportedError('原连接操作失败', error);
  });
  for (let index = 0; index < 2; index++) {
    const failure = await item.start().catch(error => error);
    expect(isErrorReported(failure)).toBe(true);
    expect(failure.cause).toBe(original);
    expect(errorDiagnostic(failure)).toContain('request-original');
    expect(catalog.snapshot.actionError).toBe(original);
  }
  expect(reports).toEqual([original, original]);
  expect(original.message).toBe('原连接操作失败');
});

test.each(['resolve', 'reject'] as const)('目标移除后操作迟到 %s 沿原取消通道，不发布或提示到新区域', async outcome => {
  let publications = 0;
  const catalog = create(target, () => { ++publications; });
  await catalog.refresh();
  const pending = Promise.withResolvers<api.McpConnectionOperationDTO>();
  mocks.submit.mockImplementationOnce(() => pending.promise);
  const reports: unknown[] = [];
  const item = new WorkspaceMcpServer(catalog, server.server_id, async () => {}, () => ({ dispose() {} }), error => {
    reports.push(error); return new ReportedError('不应发布', error);
  });
  const failure = item.start().catch(error => error);
  catalog.dispose();
  const afterDispose = publications;
  if (outcome === 'resolve') pending.resolve(operation);
  else pending.reject(new Error('旧目标迟到失败'));
  expect(await failure).toBeInstanceOf(CancellationError);
  expect(publications).toBe(afterDispose);
  expect(reports).toEqual([]);
  expect(catalog.snapshot.actionError).toBeUndefined();
  expect(catalog.snapshot.operations).toEqual([]);
  expect(catalog.isBusy).toBe(false);
  expect(mocks.read).toHaveBeenCalledTimes(1);
});

function workspaceList(owner = target): GatewayWorkspaceList {
  return { active_workspace: owner, items: [{ ...owner, name: owner.gateway_id, backend_url: 'http://workspace.example',
    connection_kind: 'local', status: 'ready', active: true, managed: true, removable: true, system_default: false,
    services: {}, checked_at: '2026-11-05T00:00:00Z', affected_workspace_ids: [], remote_gateways: [] }] };
}
test.each(['route', 'entry', 'receipt'])('MCP 注册确认期间身份变化与原提交对账 %s', async mode => {
  const saved = workspaceContext.getSnapshot();
  const route = { ...target, gateway_connection_id: 'route-a' };
  const initial = { gatewayId: 'entry', workspaces: workspaceList().items, activeId: gatewayWorkspaceKey(target),
    loading: false, error: null, settings: null };
  workspaceContext.publish(initial);
  let invalidate: (() => void) | undefined;
  const observer = spyOn(directory, 'onConnectionInvalidated').mockImplementation((_port, owner, cancel) => {
    expect(owner).toEqual(route);
    invalidate = cancel;
    return () => { invalidate = undefined; };
  });
  const response = { server_id: 'test', registration_id: 'original', preview_id: 'preview',
    action: 'retain', persistent: true, display_name: 'Test' };
  const transport = spyOn(api, 'requestMcpRegistration').mockImplementation(async (owner, intent, phase) => {
    expect(owner).toEqual(route);
    if (phase === 'submit') throw new Error('提交响应丢失');
    if (phase === 'receipt') expect(intent.preview_id).toBe('preview');
    return response;
  });
  const dialogs = { async confirm() {
    if (mode === 'route') invalidate!();
    if (mode === 'entry') workspaceContext.publish({ ...initial, gatewayId: 'another-entry' });
    return { confirmed: true };
  } } as IDialogService;
  try {
    const action = changeRegistration(route, 'entry', dialogs, 'retain', { server_id: 'test', registration_id: 'original' });
    if (mode === 'receipt') {
      expect(await action).toEqual(response);
      expect(transport.mock.calls.map(call => call[2])).toEqual(['preview', 'submit', 'receipt']);
      expect(new Set(transport.mock.calls.map(call => call[1].operation_id)).size).toBe(1);
    } else {
      await expect(action).rejects.toThrow();
      expect(transport).toHaveBeenCalledTimes(1);
    }
    expect(invalidate).toBeUndefined();
  } finally {
    transport.mockRestore();
    observer.mockRestore();
    workspaceContext.publish(saved);
  }
});
function setupContext() {
  const saved = workspaceContext.getSnapshot();
  workspaceContext.publish({ gatewayId: null, workspaces: [], activeId: null, settings: null, loading: true, error: null });
  const list = spyOn(gatewayApi, 'listGatewayWorkspaces').mockResolvedValue(workspaceList());
  const settings = spyOn(browserSettings, 'getBrowserUiSettings').mockResolvedValue(createDefaultWebUiSettings());
  const identity = spyOn(browserSettings, 'browserGatewayId').mockResolvedValue(target.gateway_id);
  return { list, identity, settings, restore() { list.mockRestore(); settings.mockRestore(); identity.mockRestore(); workspaceContext.publish(saved); } };
}

test('MCP 与外部视图并发刷新共用原 workspaceContext 请求，等待真实目标发布后一起结算', async () => {
  const fixture = setupContext();
  try {
    const response = Promise.withResolvers<GatewayWorkspaceList>();
    fixture.list.mockImplementationOnce(() => response.promise);
    const a = workspaceContext.refresh(), b = workspaceContext.refresh();
    expect(a).toBe(b);
    await Promise.resolve();
    expect(fixture.list).toHaveBeenCalledTimes(1);
    expect(workspaceContext.getSnapshot().loading).toBe(true);
    response.resolve(workspaceList());
    await Promise.all([a, b]);
    expect(fixture.settings).toHaveBeenCalledTimes(1);
    expect(workspaceContext.getSnapshot()).toMatchObject({ loading: false, error: null, activeId: gatewayWorkspaceKey(target) });
  } finally { fixture.restore(); }
});

test('旧目标在读取期间切换，下一次显式读取取得当前 owner', async () => {
  const fixture = setupContext();
  try {
    const first = Promise.withResolvers<GatewayWorkspaceList>(), latest = Promise.withResolvers<GatewayWorkspaceList>();
    fixture.list.mockImplementationOnce(() => first.promise).mockImplementationOnce(() => latest.promise);
    const read = workspaceContext.refresh();
    await Promise.resolve();
    workspaceContext.publish({ ...workspaceContext.getSnapshot(), gatewayId: other.gateway_id });
    first.resolve(workspaceList());
    await read;
    expect(workspaceContext.getSnapshot().loading).toBe(true);
    expect(workspaceContext.getSnapshot().workspaces).toEqual([]);
    fixture.identity.mockResolvedValueOnce(other.gateway_id);
    const retry = workspaceContext.refresh();
    latest.resolve(workspaceList(other));
    await retry;
    expect(workspaceContext.getSnapshot()).toMatchObject({ loading: false, error: null, activeId: gatewayWorkspaceKey(other) });
    expect(workspaceContext.getSnapshot().gatewayId).toBe(other.gateway_id);
    expect(fixture.list).toHaveBeenCalledTimes(2);
  } finally { fixture.restore(); }
});

test.each(['success', 'error', 'loading-error'] as const)('已发布的导航 %s 结算不会被旧请求覆盖或补造成功', async outcome => {
  const fixture = setupContext();
  try {
    const stale = Promise.withResolvers<GatewayWorkspaceList>();
    fixture.list.mockImplementationOnce(() => stale.promise);
    const read = workspaceContext.refresh();
    await Promise.resolve();
    const next = { gatewayId: other.gateway_id, workspaces: workspaceList(other).items, activeId: gatewayWorkspaceKey(other),
      settings: createDefaultWebUiSettings(), loading: outcome === 'loading-error', error: outcome === 'success' ? null : '真实导航失败' };
    workspaceContext.publish(next);
    stale.resolve(workspaceList());
    await read;
    expect(workspaceContext.getSnapshot()).toBe(next);
    expect(fixture.list).toHaveBeenCalledTimes(1);
  } finally { fixture.restore(); }
});

test('workspaceContext 真实读取失败发布原错误，下一次显式刷新会重新读取并恢复', async () => {
  const fixture = setupContext();
  try {
    fixture.list.mockRejectedValueOnce(new Error('gateway unavailable'));
    await workspaceContext.refresh();
    expect(workspaceContext.getSnapshot()).toMatchObject({ loading: false, error: 'gateway unavailable', activeId: null });
    await workspaceContext.refresh();
    expect(workspaceContext.getSnapshot()).toMatchObject({ loading: false, error: null, activeId: gatewayWorkspaceKey(target) });
    expect(fixture.list).toHaveBeenCalledTimes(2);
  } finally { fixture.restore(); }
});

test('旧入口读取在切换后报错，新入口的并发刷新不复用该失败', async () => {
  const fixture = setupContext();
  const stale = Promise.withResolvers<GatewayWorkspaceList>();
  try {
    workspaceContext.publish({ ...workspaceContext.getSnapshot(), gatewayId: target.gateway_id });
    fixture.list.mockReturnValueOnce(stale.promise).mockResolvedValueOnce(workspaceList(other));
    const original = workspaceContext.refresh();
    await Promise.resolve();
    workspaceContext.publish({ ...workspaceContext.getSnapshot(), gatewayId: other.gateway_id });
    fixture.identity.mockResolvedValueOnce(other.gateway_id);
    const next = workspaceContext.refresh();
    expect(next).not.toBe(original);
    stale.reject(new Error('旧入口失败'));
    await Promise.all([original, next]);
    expect(fixture.list).toHaveBeenCalledTimes(2);
    expect(workspaceContext.getSnapshot()).toMatchObject({ gatewayId: other.gateway_id, loading: false,
      error: null, activeId: gatewayWorkspaceKey(other) });
  } finally { fixture.restore(); }
});

test('跨端桌面重连仅交付本次选择的连接和插件实例，工作区目标保持不变', async () => {
  const route = { gateway_connection_id: 'selected', registration_id: 'b'.repeat(32), instance_id: 'instance' };
  const service = { gateway_id: other.gateway_id, package_id: 'backyard.cua-driver', package_version: '1',
    plugin_id: 'desktop', service_id: 'mcp' };
  const catalog = new WorkspaceMcpCatalog(target, 'owner', () => {}, async current => {
    expect(current).toEqual(service);
    return route;
  });
  catalogs.push(catalog);
  mocks.read.mockResolvedValue(envelope(target, [{ ...server, service }]));
  await catalog.refresh();
  await model(catalog).start();
  expect(mocks.submit).toHaveBeenCalledWith(0, target, 'secure', 'connect', expect.any(AbortSignal), route);
  expect(model(catalog).serviceStatusLabel).toBe(other.gateway_id);
});
