import { describe, expect, test, spyOn } from 'bun:test';
import { ThreadInput, ThreadSerializer, UnavailableThreadInput } from '../../src/sessions/threadInput.js';
import { gateway, type ThreadOwner } from '../../src/workspace/agentApi.js';
import { gatewayWorkspaceKey } from '../../../web/src/api/workspaceIdentity.js';
import type { GatewayWorkspace, GatewayWorkspaceList } from '../../../web/src/types/backend.js';
import { URI } from '../../upstream/src/vs/base/common/uri.js';
import { Verbosity } from '../../upstream/src/vs/workbench/common/editor.js';
import { waitForWorkspaceStartup, workspaceContext } from '../../src/workspace/workspaceContext.js';
import { installWorkspaceStartupWait, invalidateGatewayToken } from '../../../web/src/api/http.js';
import { loadSessionHistory } from '../../../web/src/api/session/sessionTurnHistory.js';
import { installSessionApiFetchMock, unwrapSessionApiFetch } from '../../../web/src/api/session/sessionApiFetchMock.js';
import type { IInstantiationService } from '../../upstream/src/vs/platform/instantiation/common/instantiation.js';

const owner: ThreadOwner = { gatewayId: 'gateway_00000000000000000000000000000001', workspaceId: '00000000-0000-4000-8000-000000000001',
  sessionId: 'session-a', threadId: 'thread-child', workspaceKey: '', title: '原名称' };
const workspaceKey = gatewayWorkspaceKey(owner);
const workspace: GatewayWorkspace = { gateway_id: owner.gatewayId, workspace_id: owner.workspaceId,
  name: '原工作区', backend_url: 'http://workspace.invalid', connection_kind: 'local', status: 'ready', active: false,
  managed: true, removable: true, system_default: false, services: {}, checked_at: '2026-11-13T00:00:00Z',
  affected_workspace_ids: [], remote_gateways: [] };
const directory: GatewayWorkspaceList = { items: [workspace], active_workspace: undefined };
const serializer = new ThreadSerializer();
// serializer 不使用实例化服务；测试只提供该未消费的位置参数。
const instantiation = undefined as unknown as IInstantiationService;

test.each(['正常', '再次拒绝', '伪造来源', '缺少请求标识', '错误工作区', '取消'])('大纲经受管工作区启动屏障只补发原历史一次：%s', async mode => {
  const previous = workspaceContext.getSnapshot();
  const publish = (sequence: number, starting = false) => workspaceContext.publish({ ...previous,
    gatewayId: owner.gatewayId, loading: false, error: null, directoryCursor: 'epoch:' + sequence, workspaces: [{ ...workspace, starting }] });
  const rejected = Promise.withResolvers<void>();
  const release = installWorkspaceStartupWait(waitForWorkspaceStartup);
  const abort = new AbortController();
  const requests: string[] = [];
  installSessionApiFetchMock(({ path, init }) => {
    expect(path).toBe('/api/v1/sessions/session-a/threads/thread-child/history');
    requests.push(String(init?.body));
    if (requests.length > 1 && mode !== '再次拒绝') return Response.json({ request_id: 'ok', data: { items: [] } });
    const headers = new Headers({ 'X-Backyard-Error-Context': JSON.stringify({ source: {
      component: mode === '伪造来源' ? 'workspace_backend' : 'gateway', gateway_id: owner.gatewayId }, stage: 'http_request' }) });
    if (mode !== '缺少请求标识') headers.set('X-Request-ID', 'start');
    rejected.resolve();
    return Response.json({ detail: { code: 'workspace_starting', gateway_id: owner.gatewayId,
      workspace_id: mode === '错误工作区' ? 'other' : owner.workspaceId, directory_cursor: 'epoch:3' } }, { status: 503, headers });
  });
  try {
    publish(1, true);
    const read = loadSessionHistory(0, owner.sessionId, { direction: 'tail', include: ['input_preview'] },
      workspaceKey, abort.signal, owner.threadId);
    await Bun.sleep(0);
    expect(requests).toHaveLength(0);
    publish(2);
    await rejected.promise;
    const outcome = read.catch(error => error);
    publish(3);
    await Bun.sleep(0);
    expect(requests).toHaveLength(1);
    if (mode === '取消') abort.abort(new Error('cancelled'));
    publish(4);
    if (mode === '正常') expect(await outcome).toEqual({ items: [] });
    else if (mode === '取消') expect(await outcome).toBe(abort.signal.reason);
    else expect(await outcome).toMatchObject({ status: 503 });
    expect(requests).toHaveLength(['正常', '再次拒绝'].includes(mode) ? 2 : 1);
    expect(new Set(requests).size).toBe(1);
  } finally {
    release(); abort.abort(); unwrapSessionApiFetch(); invalidateGatewayToken(0); workspaceContext.publish(previous);
  }
});

describe('Thread 编辑器稳定身份', () => {
  test('改名与工作区键解析不复制标签，不同 Gateway 和精确 child 保持隔离', () => {
    const input = new ThreadInput({ ...owner });
    const previous = workspaceContext.getSnapshot();
    try {
      workspaceContext.publish({ ...previous, workspaces: [workspace] });
      expect(input.getDescription()).toBe(workspace.name);
      expect(input.getDescription(Verbosity.LONG)).toBe(workspace.name);
      expect(input.getTitle(Verbosity.LONG)).toContain(input.resource.toString());
      expect(input.getTitle(Verbosity.SHORT)).toBe(owner.title);
    } finally { workspaceContext.publish(previous); }
    expect(input.matches(new ThreadInput({ ...owner, workspaceKey, title: '新名称' }))).toBe(true);
    expect(input.matches(input.toUntyped())).toBe(true);
    expect(input.matches(new ThreadInput({ ...owner, gatewayId: 'gateway_00000000000000000000000000000002' }))).toBe(false);
    expect(input.matches(new ThreadInput({ ...owner, threadId: 'main-thread' }))).toBe(false);
    expect(input.resource.query).toBe('');
    const restored = ThreadInput.fromResource(input.resource);
    expect(restored.owner).toMatchObject({ ...owner, workspaceKey: '', title: owner.threadId });
    expect(() => ThreadInput.fromResource(URI.from({ scheme: 'backyard-thread', authority: owner.workspaceId,
      path: `/${owner.sessionId}/${owner.threadId}`, query: 'route=old-route' }))).toThrow('稳定 Gateway');
  });

  test('序列化仅保存稳定目标并保留每组展示态，分屏复制互不覆盖', () => {
    const input = new ThreadInput({ ...owner, workspaceKey });
    input.resourcesVisible = true; input.resourceTab = 'tasks'; input.fileTreeExpandedPaths = ['src'];
    input.selectedAttachment = { file_id: 'backyard://workspace/' + owner.workspaceId + '/resources/attachments/att_' + 'a'.repeat(32) + '/original/content',
      name: '原图片.png', content_type: 'image/png', availability: 'available' };
    const stored = serializer.serialize(input)!;
    expect(JSON.parse(stored)).toEqual({ version: 2,
      target: { gatewayId: owner.gatewayId, workspaceId: owner.workspaceId, sessionId: owner.sessionId, threadId: owner.threadId },
      title: owner.title, viewState: input.getViewState() });
    expect(stored).not.toContain('workspaceKey');
    const restored = serializer.deserialize(instantiation, stored);
    expect(restored).toBeInstanceOf(ThreadInput);
    if (!(restored instanceof ThreadInput)) throw new Error('恢复类型错误');
    expect(restored.owner.workspaceKey).toBe('');
    expect(restored.getViewState()).toEqual(input.getViewState());
    const copy = restored.copy(); copy.fileTreeExpandedPaths.push('test');
    copy.selectedAttachment!.name = '另一个组';
    expect(restored.selectedAttachment).toEqual(input.selectedAttachment);
    expect(restored.fileTreeExpandedPaths).toEqual(['src']);
    expect(copy.matches(restored)).toBe(true);
    input.restorable = false;
    expect(serializer.canSerialize(input)).toBe(false);
    expect(serializer.serialize(input)).toBeUndefined();
  });

  test('显式选路随分屏和重开保留，同登记重拨可用，同 ID 重建或入口变更必须重新选择', async () => {
    const previous = workspaceContext.getSnapshot();
    const publish = (registrationId: string, generation: number, gatewayId = 'entry') => {
      const route = { gateway_connection_id: 'A', gateway_id: owner.gatewayId, name: '选定连接', host: 'remote',
        port: 22, username: 'user', remote_gateway_port: 8014, status: 'connected', generation, attempt: 0, actions: [], registration_id: registrationId };
      workspaceContext.publish({ ...previous, gatewayId, loading: false, error: null, workspaces: [{ ...workspace, remote_gateways: [
        { ...route, gateway_connection_id: 'B', registration_id: 'other' }, route] }] });
    };
    publish('original', 1);
    const input = new ThreadInput({ ...owner, workspaceKey, gatewayConnectionId: 'A' });
    const copy = input.copy();
    const serialized = serializer.serialize(copy)!;
    const restored = serializer.deserialize(instantiation, serialized);
    try {
      if (!(restored instanceof ThreadInput)) throw new Error('显式路由未恢复');
      expect(restored.resource.toString()).toBe(ThreadInput.resourceForOwner(owner).toString());
      expect(JSON.parse(serialized).target).toEqual({ gatewayId: owner.gatewayId, workspaceId: owner.workspaceId,
        sessionId: owner.sessionId, threadId: owner.threadId });
      expect(JSON.parse(serialized).connection).toEqual({ entry: 'entry', id: 'A', registrationId: 'original' });
      publish('original', 2);
      expect((await restored.resolveOwner()).owner).toMatchObject({ workspaceKey, gatewayConnectionId: 'A' });
      publish('replacement', 2);
      expect(restored.connectionCurrent).toBe(false);
      await expect(restored.resolveOwner()).rejects.toThrow();
      expect(serializer.serialize(restored)).toBe(serialized);
      restored.selectConnection('A');
      expect((await restored.resolveOwner()).owner.gatewayConnectionId).toBe('A');
      publish('replacement', 2, 'new-entry');
      await expect(restored.resolveOwner()).rejects.toThrow();
      restored.selectConnection('B');
      expect((await restored.resolveOwner()).owner.gatewayConnectionId).toBe('B');
      expect(input.owner.gatewayConnectionId).toBe('A');
      const invalid = serializer.deserialize(instantiation, JSON.stringify({ ...JSON.parse(serialized), connection: { id: 'A' } }));
      expect(invalid).toBeInstanceOf(UnavailableThreadInput);
      invalid.dispose();
    } finally {
      restored.dispose(); copy.dispose(); input.dispose();
      workspaceContext.publish(previous);
    }
  });

  test('旧记录保留为可关闭错误，重写后也不猜测 Gateway', () => {
    const legacy = { owner: { routeId: 'old-route', workspaceId: 'workspace-a', sessionId: owner.sessionId,
      threadId: owner.threadId, title: owner.title }, viewState: { resourcesVisible: true } };
    const restored = serializer.deserialize(instantiation, JSON.stringify(legacy));
    expect(restored).toBeInstanceOf(UnavailableThreadInput);
    if (!(restored instanceof UnavailableThreadInput)) throw new Error('旧记录被错误恢复');
    expect(restored.stored).toEqual(legacy);
    expect(restored.reason).toContain('尚未确认 Gateway 身份');
    expect(serializer.deserialize(instantiation, serializer.serialize(restored)!)).toBeInstanceOf(UnavailableThreadInput);
  });

  test.each([
    ['{"version":3,"title":"未来记录"}', '不支持的 Thread 编辑器恢复版本'],
    ['{"version":2,"title":"原记录","target":{}}', '缺少来源标识'],
    ['{"version":2,"target":null}', '缺少来源标识'],
    ['null', '必须是对象'],
    ['[]', '必须是对象'],
    ['false', '必须是对象'],
    ['"旧正文"', '必须是对象'],
    ['{"version":2,', 'JSON 损坏'],
  ])('损坏或未知记录保留原件并能重复恢复：%s', (serialized, reason) => {
    let restored = serializer.deserialize(instantiation, serialized);
    const original = serialized === '{"version":2,' ? serialized : JSON.parse(serialized);
    for (let round = 0; round < 3; round++) {
      expect(restored).toBeInstanceOf(UnavailableThreadInput);
      if (!(restored instanceof UnavailableThreadInput)) throw new Error('损坏记录被错误恢复为业务目标');
      expect(restored.resource).toBeUndefined();
      expect(restored.stored).toEqual(original);
      expect(restored.reason).toContain(reason);
      expect(restored.getName()).toBeTruthy();
      expect(serializer.canSerialize(restored)).toBe(true);
      restored = serializer.deserialize(instantiation, serializer.serialize(restored)!);
    }
  });

  test('并发只解析一次，重解与失败后重试保持归属并透传失效错误', async () => {
    const input = ThreadInput.fromResource(new ThreadInput({ ...owner, workspaceKey }).resource);
    expect(input.owner.workspaceKey).toBe('');
    const resolve = spyOn(gateway, 'workspaces').mockResolvedValue(directory);
    try {
      const [first, second] = await Promise.all([input.resolveOwner(), input.resolveOwner()]);
      expect(resolve).toHaveBeenCalledTimes(1);
      expect(first).toBe(second);
      expect(first.owner).toBe(input.owner);
      expect(first.owner.workspaceKey).toBe(workspaceKey);
      expect(first.workspaces).toBe(directory.items);
      expect(resolve.mock.calls[0][0]).toBe(false);
      expect(resolve.mock.calls[0][1]).toBeInstanceOf(AbortSignal);
      const updatedDirectory = { ...directory, items: [{ ...workspace, name: '当前登记' },
        { ...workspace, workspace_id: '00000000-0000-4000-8000-000000000002', name: '另一个工作区' }] };
      resolve.mockResolvedValueOnce(updatedDirectory);
      const reopened = await input.resolveOwner();
      expect(resolve).toHaveBeenCalledTimes(2);
      expect(reopened.owner).toBe(first.owner);
      expect(reopened.owner.workspaceKey).toBe(workspaceKey);
      expect(reopened.workspaces).toBe(updatedDirectory.items);
      const failure = new Error('目标 Gateway／UUID 缺少唯一已登记工作区');
      resolve.mockRejectedValueOnce(failure);
      await expect(input.resolveOwner()).rejects.toBe(failure);
      expect(resolve).toHaveBeenCalledTimes(3);
      expect(input.owner.workspaceKey).toBe(workspaceKey);
      const retried = await input.resolveOwner();
      expect(resolve).toHaveBeenCalledTimes(4);
      expect(retried.owner).toBe(first.owner);
      expect(retried.owner.workspaceKey).toBe(workspaceKey);
      expect(retried.workspaces).toBe(directory.items);
    } finally { resolve.mockRestore(); }
  });

  test.each([{ items: [] }, { items: [workspace, { ...workspace, name: '重复登记' }] }])('目录缺失或重复目标时拒绝初始化且不发布目录', async ({ items }) => {
    const input = new ThreadInput({ ...owner, workspaceKey: 'old-route' });
    const resolve = spyOn(gateway, 'workspaces').mockResolvedValue({ ...directory, items });
    try {
      await expect(input.resolveOwner()).rejects.toThrow('缺少唯一已登记工作区');
      expect(input.owner.workspaceKey).toBe('old-route');
      expect(resolve).toHaveBeenCalledTimes(1);
    } finally { resolve.mockRestore(); }
  });
});
