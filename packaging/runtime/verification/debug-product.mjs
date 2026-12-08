import { randomUUID } from "node:crypto";
import { setTimeout as delay } from "node:timers/promises";

import { setDeveloperPluginBinding } from "./plugin-config.mjs";

function processAlive(pid) {
  try {
    process.kill(pid, 0);
    return true;
  } catch (error) {
    if (error.code === "ESRCH") return false;
    throw error;
  }
}

async function waitForProcessExit(pid) {
  const deadline = Date.now() + 5_000;
  while (Date.now() < deadline && processAlive(pid)) await delay(50);
  if (processAlive(pid)) throw new Error(`Debug 目标进程未退出: pid=${pid}`);
}

export async function verifyDebugProduct(requestJson, { gatewayId, workspaceId, packageVersion, nodeExecutable }) {
  if (!nodeExecutable) throw new Error("发行 Debug 验收缺少目标 Node executable");
  const headers = { "X-BoxTeam-Workspace-Id": workspaceId };
  const binding = { gatewayId, workspaceId, pluginId: "debugging", packageVersion };
  await setDeveloperPluginBinding(requestJson, { ...binding, enabled: true });

  const status = async () => (await requestJson("/api/gateway/service-plugins/status", {
    method: "POST", body: JSON.stringify({ gateway_id: gatewayId }),
  })).data.plugins?.find((item) => item.binding?.package_id === "boxteam.developer-tools"
    && item.binding?.plugin_id === "debugging" && item.binding?.workspace_id === workspaceId);
  const readyDeadline = Date.now() + 30_000;
  let plugin;
  while (Date.now() < readyDeadline) {
    plugin = await status();
    if (plugin?.state === "ready") break;
    if (plugin?.state === "failed") throw new Error(`发行 Debug 插件启动失败: ${JSON.stringify(plugin)}`);
    await delay(100);
  }
  if (plugin?.state !== "ready") throw new Error("发行 Debug 插件未在期限内就绪");

  const session = (await requestJson("/api/v1/sessions", { method: "POST", headers,
    body: JSON.stringify({ title: "Windows 发行 Debug" }) })).data;
  const owner = { session_id: session.session_id, thread_id: session.initial_thread_selection.thread_id };
  const evaluate = async (expression) => {
    const { data } = await requestJson("/api/v1/debug/node/action", { method: "POST", headers,
      body: JSON.stringify({ ...owner, action: "evaluate", params: { expression } }) });
    return data.last_evaluation;
  };
  async function assertTargetNode(pid) {
    const result = await evaluate("({ pid: process.pid, executable: process.execPath })");
    const target = result?.value ? JSON.parse(result.value) : null;
    if (target?.pid !== pid || target.executable?.toLowerCase() !== nodeExecutable.toLowerCase()) {
      throw new Error(`Debug 目标不是发行 Node: ${JSON.stringify(result)}`);
    }
  }
  const workspaceFiles = (await requestJson("/api/v1/workspace/files?scope=workspace", { headers })).data;
  const directory = workspaceFiles.directory_key;
  const filePath = "distribution-debug.mjs";
  const intent = { client_operation_id: `op_${randomUUID().replaceAll("-", "")}`,
    client_sequence: 1, expected_directory_revision: workspaceFiles.directory_revision, depends_on: [],
    relative_child_path: "", directory_key: directory };
  await requestJson("/api/v1/workspace/files/entries", { method: "POST", headers,
    body: JSON.stringify({ name: filePath, kind: "file", intent }) });
  const operationDeadline = Date.now() + 15_000;
  let receipt;
  while (Date.now() < operationDeadline) {
    const queue = (await requestJson(`/api/v1/workspace/files/operations?operation_id=${encodeURIComponent(intent.client_operation_id)}&expected_workspace_id=${encodeURIComponent(workspaceId)}`,
      { headers })).data.operations;
    receipt = queue.find((item) => item.operation_id === intent.client_operation_id);
    if (receipt?.state === "committed") break;
    if (["rejected", "cancelled", "dependency_failed"].includes(receipt?.state)) {
      throw new Error(`Debug fixture 文件创建失败: ${JSON.stringify(receipt)}`);
    }
    await delay(50);
  }
  if (receipt?.state !== "committed" || !receipt.created_path) throw new Error("Debug fixture 文件未创建");
  const source = "const state = { counter: 1 };\nstate.counter += 2;\nstate.counter += 3;\nconsole.log('windows-distribution-debug', state.counter);\nsetInterval(() => {}, 1000);\n";
  const fileUrl = `/api/v1/workspace/files/content?scope=workspace&path=${encodeURIComponent(receipt.created_path)}`;
  const emptyFile = (await requestJson(fileUrl, { headers })).data;
  await requestJson(fileUrl, { method: "PUT", headers, body: JSON.stringify({ content: source,
    expected_revision: emptyFile.revision }) });

  const configured = (await requestJson("/api/v1/debug/node/configurations", { method: "POST", headers,
    body: JSON.stringify({ ...owner, name: "Windows 发行 Debug", script_path: filePath,
      working_directory: ".", breakpoints: [{ path: filePath, line: 2 }] }) })).data;
  const startPayload = (await requestJson("/api/v1/debug/node/start", { method: "POST", headers,
    body: JSON.stringify({ ...owner, path: filePath, configuration_id: configured.active_configuration_id }) })).data;
  if (startPayload.status !== "paused" || startPayload.call_stack?.[0]?.line !== 2) {
    throw new Error(`发行 Node 未在断点停住: ${JSON.stringify(startPayload)}`);
  }
  if (startPayload.debugger_binding?.instance_id !== plugin.instance?.instance_id) {
    throw new Error(`发行 Debug 启动未复用绑定实例: ${JSON.stringify(startPayload.debugger_binding)}`);
  }
  await assertTargetNode(startPayload.pid);
  if (!processAlive(startPayload.pid)) throw new Error("发行 Node 在断点暂停前已退出");
  const evaluation = await evaluate("state.counter += 10");
  if (evaluation?.value !== "11") throw new Error(`发行 Debug 求值错误: ${JSON.stringify(evaluation)}`);
  await requestJson("/api/v1/debug/node/action", { method: "POST", headers,
    body: JSON.stringify({ ...owner, action: "continue" }) });
  const outputDeadline = Date.now() + 10_000;
  let observed;
  while (Date.now() < outputDeadline) {
    observed = (await requestJson(`/api/v1/debug/node?session_id=${encodeURIComponent(owner.session_id)}&thread_id=${encodeURIComponent(owner.thread_id)}`,
      { headers })).data;
    if (observed.output?.includes("windows-distribution-debug 16")) break;
    await delay(100);
  }
  if (!observed?.output?.includes("windows-distribution-debug 16")) {
    throw new Error(`发行 Debug 未从目标 Node 收到继续执行输出: ${JSON.stringify(observed)}`);
  }
  const stopped = (await requestJson("/api/v1/debug/node/action", { method: "POST", headers,
    body: JSON.stringify({ ...owner, action: "stop" }) })).data;
  if (stopped.status !== "exited" || stopped.pid !== startPayload.pid) {
    throw new Error(`发行 Debug stop 未回报目标进程退出: ${JSON.stringify(stopped)}`);
  }
  await waitForProcessExit(startPayload.pid);
  const beforeRestart = await status();
  if (beforeRestart?.state !== "ready" || beforeRestart.instance?.instance_id !== plugin.instance?.instance_id) {
    throw new Error(`发行 Debug 插件重启前实例已变化: ${JSON.stringify(beforeRestart)}`);
  }
  const restart = (await requestJson("/api/gateway/service-plugins/restart", { method: "POST",
    body: JSON.stringify({ gateway_id: gatewayId, package_id: "boxteam.developer-tools",
      package_version: packageVersion, plugin_id: "debugging", workspace_id: workspaceId,
      revision: beforeRestart.revision }) })).data;
  if (restart.state !== "ready" || restart.instance?.instance_id === beforeRestart.instance.instance_id) {
    throw new Error(`发行 Debug 插件显式重启失败: ${JSON.stringify(restart)}`);
  }
  const secondRun = (await requestJson("/api/v1/debug/node/start", { method: "POST", headers,
    body: JSON.stringify({ ...owner, path: filePath, configuration_id: configured.active_configuration_id }) })).data;
  if (secondRun.status !== "paused" || secondRun.debugger_binding?.instance_id !== restart.instance.instance_id) {
    throw new Error(`发行 Debug 重启后运行归属错误: ${JSON.stringify(secondRun)}`);
  }
  await assertTargetNode(secondRun.pid);
  if (!processAlive(secondRun.pid)) throw new Error("发行 Node 第二次启动后已退出");
  const secondStop = (await requestJson("/api/v1/debug/node/action", { method: "POST", headers,
    body: JSON.stringify({ ...owner, action: "stop" }) })).data;
  if (secondStop.status !== "exited" || secondStop.pid !== secondRun.pid) {
    throw new Error(`发行 Debug 第二次 stop 未退出: ${JSON.stringify(secondStop)}`);
  }
  await waitForProcessExit(secondRun.pid);
  await setDeveloperPluginBinding(requestJson, { ...binding, enabled: false });
  await waitForProcessExit(restart.instance.process_id);
  const unbindDeadline = performance.now() + 5_000;
  let remaining = await status();
  while (remaining && remaining.state !== "stopped" && performance.now() < unbindDeadline) {
    await delay(100);
    remaining = await status();
  }
  if (remaining && remaining.state !== "stopped") {
    throw new Error(`Debug 插件解绑后实例没有停止: ${JSON.stringify(remaining)}`);
  }
  process.stdout.write(`Windows发行Debug验收通过: runs=${startPayload.run_id},${secondRun.run_id}; pids=${startPayload.pid},${secondRun.pid}\n`);
}
