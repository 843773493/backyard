import { afterEach, expect, test } from 'bun:test';
import { listAgents, setWorkspaceDefaultAgent, setWorkspaceDefaultModelPlan } from '../workspace';
import { gatewayWorkspaceKey } from '../workspaceIdentity';
import { installSessionApiFetchMock, unwrapSessionApiFetch } from '../session/sessionApiFetchMock';
import { updateThreadSelection } from '../session/sessions';
import { startToolTest } from '../toolTesting';
import { TEST_GATEWAY_WORKSPACE_KEY } from '../../tests/fixtures/session/gatewayEnvironment';

afterEach(unwrapSessionApiFetch);

test.each([true, false])('默认值操作保留原目标及完整 Agent 回执（明确连接=%s）', async explicitRoute => {
  const target = { gateway_id: 'gateway-defaults', workspace_id: 'workspace-defaults', gateway_connection_id: 'original-route' };
  const selection = explicitRoute ? target : gatewayWorkspaceKey(target);
  const calls: { path: string; method: string; body: unknown }[] = [];
  const agents = [{ agent_id: 'coder', name: 'Coder', default_model_plan_id: 'default', tools: [], capabilities: [], workspace_default: true },
    { agent_id: 'reviewer', name: 'Reviewer', default_model_plan_id: 'backup', tools: [], capabilities: [], workspace_default: false }];
  installSessionApiFetchMock(({ path, method, init }) => {
    const headers = new Headers(init?.headers);
    expect(headers.get('X-Backyard-Target-Gateway-Id')).toBe(target.gateway_id);
    expect(headers.get('X-Backyard-Workspace-Id')).toBe(target.workspace_id);
    expect(headers.get('X-Backyard-Gateway-Connection-Id')).toBe(explicitRoute ? target.gateway_connection_id : null);
    calls.push({ path, method, body: init?.body ? JSON.parse(String(init.body)) : undefined });
    return Response.json({ code: 0, message: 'ok', request_id: 'defaults-request', data: agents });
  });
  expect(await listAgents(0, selection)).toEqual(agents);
  expect(await setWorkspaceDefaultAgent(0, 'coder', selection)).toEqual(agents);
  expect(await setWorkspaceDefaultModelPlan(0, 'coder', 'default', selection)).toEqual(agents);
  expect(calls).toEqual([
    { path: '/api/v1/agents', method: 'GET', body: undefined },
    { path: '/api/v1/agents/workspace-default', method: 'PUT', body: { agent_id: 'coder' } },
    { path: '/api/v1/agents/coder/workspace-default-model-plan', method: 'PUT', body: { model_plan_id: 'default' } },
  ]);
});

test('Thread 发送方案 ID，工具测试发送完整模型引用', async () => {
  const models = [{ provider_id: 'shared', model_id: 'main' }, { provider_id: 'shared', model_id: 'backup' }];
  const requests: { path: string; body: unknown }[] = [];
  installSessionApiFetchMock(({ path, init }) => {
    requests.push({ path, body: JSON.parse(String(init?.body)) });
    const data = path.endsWith('/selection')
      ? { session_id: 'session', thread_id: 'thread', model_plan_id: 'backup', agent_id: 'coder', revision: 2 }
      : {};
    return Response.json({ code: 0, message: 'ok', request_id: 'model-request', data });
  });
  await updateThreadSelection(0, TEST_GATEWAY_WORKSPACE_KEY, 'session', 'thread',
    { expected_revision: 1, model_plan_id: 'backup' });
  await startToolTest(0, 'read_file', 'coder', undefined, models, 3);
  expect(requests).toEqual([
    { path: '/api/v1/sessions/session/threads/thread/selection', body: { expected_revision: 1, model_plan_id: 'backup' } },
    { path: '/api/v1/tools/read_file/tests', body: { agent_id: 'coder', model_refs: models, repetitions: 3 } },
  ]);
});
