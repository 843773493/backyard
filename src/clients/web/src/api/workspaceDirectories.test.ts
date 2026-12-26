import { afterEach, expect, test } from "bun:test";
import { useRealtimeSocket } from "../../../../../tests/harness/js/realtime-socket";
import { apiSuccessResponse, installGatewayFetch, restoreGatewayTestEnvironment,
  TEST_GATEWAY_WORKSPACE_REQUEST_TARGET as workspace } from "../tests/fixtures/session/gatewayEnvironment";
import { AgentDirectory, ModelPlanDirectory } from "./workspaceDirectories";
import { invalidateGatewayToken } from "./http";

useRealtimeSocket();
const releases: (() => void)[] = [];
afterEach(() => {
  releases.splice(0).forEach(release => release());
  invalidateGatewayToken(0);
  restoreGatewayTestEnvironment();
});
const target = { ...workspace, gateway_connection_id: "second" };

test("并发渲染只在订阅时登记，同路目录共用配置观察，释放后旧句柄不能保留数据", async () => {
  const calls: string[] = [];
  const loaded = Promise.withResolvers<void>();
  installGatewayFetch(({ path }) => {
    calls.push(path);
    if (path.endsWith("/events/stream")) return new Response(new ReadableStream());
    if (path.endsWith("/model-plans")) return apiSuccessResponse({ workspace_id: workspace.workspace_id, active_revision: 3, plans: [] });
    if (path.endsWith("/agents")) return apiSuccessResponse([{ agent_id: "A" }]);
  });
  const first = AgentDirectory.forWorkspace(0, target);
  const second = AgentDirectory.forWorkspace(0, target);
  const plans = ModelPlanDirectory.forWorkspace(0, target);
  expect(calls).toEqual([]);
  function changed() {
    if (first.getSnapshot().value && plans.getSnapshot().value) loaded.resolve();
  }
  const unsubscribe = first.subscribe(changed);
  releases.push(unsubscribe, second.subscribe(changed), plans.subscribe(changed));
  await loaded.promise;
  expect(calls.filter(path => path.endsWith("/events/stream"))).toHaveLength(1);
  expect(calls.filter(path => path.endsWith("/agents"))).toHaveLength(1);
  expect(ModelPlanDirectory.peekLoaded(0, target)?.active_revision).toBe(3);
  expect(ModelPlanDirectory.peekLoaded(0, { ...target, gateway_connection_id: "first" })).toBeUndefined();
  unsubscribe();
  expect(second.getSnapshot().value?.[0].agent_id).toBe("A");
  releases.splice(0).forEach(release => release());
  expect(second.getSnapshot().value).toBeUndefined();
  expect(ModelPlanDirectory.peekLoaded(0, target)).toBeUndefined();
});

test("撤权后同名目标重订，旧读取晚到不发布，普通凭据刷新仍能沿原观察取值", async () => {
  const pending = Promise.withResolvers<Response>();
  const started = Promise.withResolvers<void>(), loaded = Promise.withResolvers<void>(), revoked = Promise.withResolvers<void>();
  let reads = 0;
  installGatewayFetch(({ path }) => {
    if (path.endsWith("/events/stream")) return new Response(new ReadableStream());
    if (path.endsWith("/agents")) {
      if (++reads === 1) { started.resolve(); return pending.promise; }
      return apiSuccessResponse([{ agent_id: "new" }]);
    }
  });
  const old = AgentDirectory.forWorkspace(0, target);
  releases.push(old.subscribe(() => { if (old.getSnapshot().error) revoked.resolve(); }));
  await started.promise;
  invalidateGatewayToken(0);
  await revoked.promise;
  const reopened = AgentDirectory.forWorkspace(0, target);
  releases.push(reopened.subscribe(() => { if (reopened.getSnapshot().value) loaded.resolve(); }));
  await loaded.promise;
  pending.resolve(apiSuccessResponse([{ agent_id: "old" }]));
  await Bun.sleep(0);
  expect(old.getSnapshot().value).toBeUndefined();
  expect(reopened.getSnapshot().value?.[0].agent_id).toBe("new");
  invalidateGatewayToken(0, "refresh");
  expect(reopened.getSnapshot().error).toBeUndefined();
});
