import { afterEach, expect, spyOn, test } from 'bun:test';
import { CommandsRegistry } from '../../../../src/clients/workbench/upstream/src/vs/platform/commands/common/commands.js';
import { IDialogService } from '../../../../src/clients/workbench/upstream/src/vs/platform/dialogs/common/dialogs.js';
import { ILogService } from '../../../../src/clients/workbench/upstream/src/vs/platform/log/common/log.js';
import { registerManagedBackendCommands } from '../../../../src/clients/workbench/src/workspace/managedBackendCommands.js';
import { workspaceContext } from '../../../../src/clients/workbench/src/workspace/workspaceContext.js';
import { invalidateGatewayToken } from '../../../../src/clients/web/src/api/http.js';
import { gatewayWorkspaceKey } from '../../../../src/clients/web/src/api/workspaceIdentity.js';
import * as api from '../../../../src/clients/web/src/gatewayApi.js';
import { readWorkspaceObservationState, registerWorkspaceObservation } from
  '../../../../src/clients/web/src/hooks/workspace/workspaceObservationLifecycle.js';

registerManagedBackendCommands();
const original = workspaceContext.getSnapshot();
const members = ['work-a', 'work-b'];
const gateway_id = 'gateway-test';
const workspaces = members.map(workspace_id => ({
  gateway_id, workspace_id, name: workspace_id, status: 'ready', managed: true,
  backend_generation: 'original-generation', affected_workspace_ids: members,
}));
const keys = workspaces.map(workspace => gatewayWorkspaceKey(workspace));
const directory = { items: workspaces, active_workspace: workspaces[0] };
const disposals = [];
function spy(name) {
  const handle = spyOn(api, name);
  disposals.push(() => handle.mockRestore());
  return handle;
}
function startCommand(confirm, target = { gateway_id, workspace_id: members[0] }) {
  workspaceContext.publish({ ...original, gatewayId: gateway_id, workspaces, activeId: keys[0], loading: false });
  const accessor = { get(service) {
    if (service === IDialogService) return { confirm };
    if (service === ILogService) return { error(details) { throw new Error(details); } };
    throw new Error('运行时命令不应取得视图服务');
  } };
  return CommandsRegistry.getCommand('backyard.workspace.safeRestart').handler(accessor, target);
}
function observeGroup() {
  return keys.map(key => {
    const controller = new AbortController();
    disposals.push(registerWorkspaceObservation(key, controller));
    return controller.signal;
  });
}
afterEach(() => {
  for (const dispose of disposals.splice(0).reverse()) dispose();
  workspaceContext.publish(original);
});

test('独立运行时命令暂停完整组、发布完整回执，不覆盖执行期间的新选择', async () => {
  const list = spy('listGatewayWorkspaces').mockResolvedValue(directory);
  const observations = observeGroup();
  const receipt = { ...directory, items: workspaces.map(workspace => ({ ...workspace, backend_generation: 'next-generation' })) };
  const restart = spy('safeRestartManagedBackend').mockImplementation(async () => {
    expect(observations.map(signal => signal.aborted)).toEqual([true, true]);
    workspaceContext.publish({ ...workspaceContext.getSnapshot(), activeId: keys[1] });
    return { status: 'restarted', workspaces: receipt };
  });
  const published = [];
  const subscription = workspaceContext.onDidApplyDirectory(event => published.push(event));
  disposals.push(() => subscription.dispose());
  const pendingDirectoryWrite = Promise.withResolvers();
  const confirmed = Promise.withResolvers();
  const earlier = workspaceContext.runDirectoryTask(() => pendingDirectoryWrite.promise);
  const target = { gateway_id, workspace_id: members[1], gateway_connection_id: 'chosen-route' };
  const operation = startCommand(async confirmation => {
    expect(confirmation.detail).toContain(members[0]);
    expect(confirmation.detail).toContain(members[1]);
    confirmed.resolve();
    return { confirmed: true };
  }, target);
  try {
    await Promise.race([confirmed.promise, operation]);
    expect(restart).not.toHaveBeenCalled();
  } finally { pendingDirectoryWrite.resolve(); }
  await earlier;
  await operation;
  expect(restart.mock.calls).toEqual([[0, target, { expected_backend_generation: 'original-generation', expected_workspace_ids: members }]]);
  expect(published).toEqual([{ directory: receipt, applySelection: false }]);
  expect(workspaceContext.getSnapshot().workspaces).toBe(receipt.items);
  expect(workspaceContext.getSnapshot().activeId).toBe(keys[1]);
  expect(keys.every(key => !readWorkspaceObservationState(key).paused)).toBe(true);
  expect(list.mock.calls).toHaveLength(1);
});

test('左栏切换时发布运行结果，但不把其它面板改成加载中或丢掉原活动选择', async () => {
  spy('listGatewayWorkspaces').mockResolvedValue(directory);
  const receipt = { items: workspaces.map(workspace => ({ ...workspace, backend_generation: 'next-generation' })),
    active_workspace: workspaces[1] };
  spy('safeRestartManagedBackend').mockResolvedValue({ status: 'restarted', workspaces: receipt });
  workspaceContext.setNavigationSwitching(true);
  disposals.push(() => workspaceContext.setNavigationSwitching(false));
  await startCommand(async () => ({ confirmed: true }));
  expect(workspaceContext.getSnapshot()).toMatchObject({ loading: false, activeId: keys[0] });
  expect(workspaceContext.getSnapshot().workspaces).toBe(receipt.items);
});

test('操作拒绝保留原错误，权威补读后释放观察', async () => {
  const readback = { ...directory, items: workspaces.map(workspace => ({ ...workspace, status: 'offline' })) };
  const list = spy('listGatewayWorkspaces').mockResolvedValueOnce(directory).mockResolvedValueOnce(readback);
  const failure = new Error('原 Gateway 拒绝原因');
  const observations = observeGroup();
  spy('safeRestartManagedBackend').mockRejectedValue(failure);
  await expect(startCommand(async () => ({ confirmed: true }))).rejects.toBe(failure);
  expect(list.mock.calls).toHaveLength(2);
  expect(observations.map(signal => signal.aborted)).toEqual([true, true]);
  expect(keys.every(key => !readWorkspaceObservationState(key).paused)).toBe(true);
  expect(workspaceContext.getSnapshot().workspaces).toBe(readback.items);
});

test('确认期间凭据失效不提交，也不使用新身份补读', async () => {
  const list = spy('listGatewayWorkspaces').mockResolvedValue(directory);
  const restart = spy('safeRestartManagedBackend');
  await expect(startCommand(async () => {
    invalidateGatewayToken(0);
    return { confirmed: true };
  })).rejects.toThrow();
  expect(restart).not.toHaveBeenCalled();
  expect(list.mock.calls).toHaveLength(1);
});
