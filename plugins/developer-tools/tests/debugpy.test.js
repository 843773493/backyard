import assert from "node:assert/strict";
import { spawn, execFileSync } from "node:child_process";
import { randomUUID } from "node:crypto";
import { once } from "node:events";
import { mkdirSync, writeFileSync } from "node:fs";
import { createServer } from "node:net";
import path from "node:path";
import test from "node:test";
import { setTimeout as delay } from "node:timers/promises";
import { pathToFileURL } from "node:url";
import { WebSocket } from "ws";
import { testWorkspace } from "./paths.mjs";

const root = process.env.BACKYARD_PROJECT_ROOT ?? process.cwd();
const python = process.env.BACKYARD_PYTHON_BIN ?? path.join(root, ".venv", process.platform === "win32" ? "Scripts/python.exe" : "bin/python");
const entry = path.resolve(import.meta.dirname, "../src/debug/server/entry.js");

async function waitFor(read, diagnostic) {
  for (let i = 0; i < 1000; ++i) {
    const result = read();
    if (result) return result;
    await delay(10);
  }
  assert.fail(diagnostic());
}

async function plugin(t, cwd) {
  const server = createServer();
  server.listen(0, "127.0.0.1");
  await once(server, "listening");
  const { port } = server.address();
  server.close();
  const token = randomUUID(), workspace = randomUUID(), instance = randomUUID();
  const child = spawn(process.execPath, [entry], {
    cwd, env: {
      ...process.env, PATH: "", BACKYARD_PROJECT_ROOT: root, BACKYARD_PYTHON_BIN: python,
      BACKYARD_RUNTIME_CONTROL_TOKEN: token, BACKYARD_PLUGIN_PORT: String(port), PYTHONPATH: cwd,
      BACKYARD_RUNTIME_OBSERVATION: JSON.stringify({
        instance_id: instance, revision: "test", telemetry: { enabled: false, sample_ratio: 1, sample_buffer_limit: 256 },
        statistics: { enabled: false, collection_interval_ms: 5000 },
      }),
      BACKYARD_PLUGIN_INSTANCE: JSON.stringify({
        gateway_id: "test-gateway", package_id: "backyard.developer-tools", package_version: "0.1.0",
        plugin_id: "debugging", workspace_id: workspace, instance_scope: "workspace", instance_id: instance,
        management_protocol_version: 1, extension_contract_version: 1,
        services: [{ service_id: "dap", service_type: "debug", protocol: "dap" }],
      }),
    },
  });
  const exit = once(child, "exit");
  let logs = "";
  for (const stream of [child.stderr, child.stdout]) stream.on("data", data => { logs += data; });
  t.after(async () => { if (child.exitCode === null) child.kill(); await exit; });
  const headers = { "x-local-token": token, "x-backyard-workspace-id": workspace };
  for (let i = 0; i < 250; ++i) {
    assert.equal(child.exitCode, null, logs);
    const response = await fetch(`http://127.0.0.1:${port}/internal/plugin/status`, { headers }).catch(() => null);
    if (response?.ok) break;
    await delay(20);
  }
  async function connect() {
    const socket = new WebSocket(`ws://127.0.0.1:${port}/debug-runtime`, { headers });
    await once(socket, "open");
    const messages = [];
    socket.on("message", bytes => messages.push(JSON.parse(bytes)));
    const receive = predicate => waitFor(() => {
      const index = messages.findIndex(predicate);
      if (index >= 0) return messages.splice(index, 1)[0];
    }, () => JSON.stringify({ messages, logs }));
    let id = 0;
    async function request(operation, payload = {}, run_id = "run") {
      const operation_id = randomUUID();
      socket.send(JSON.stringify({ version: 1, type: "request", request_id: randomUUID(), operation_id, run_id, operation, payload }));
      const response = await receive(m => m.operation_id === operation_id);
      assert.ok(response.ok, response.error ?? logs);
      return response.result;
    }
    async function command(method, params = {}) {
      const command_id = ++id;
      await request("inspector.send", { method, params, command_id });
      const { payload } = await receive(m => m.payload?.id === command_id);
      assert.ok(!payload.error, payload.error?.message);
      return payload.result;
    }
    const paused = async () => (await receive(m => m.payload?.method === "Debugger.paused")).payload.params;
    return { socket, request, command, paused, receive };
  }
  async function shutdown() {
    const response = await fetch(`http://127.0.0.1:${port}/internal/plugin/shutdown`, { method: "POST", headers });
    assert.deepEqual(await response.json(), { process_id: child.pid, instance_id: instance, accepted: true });
    assert.deepEqual(await exit, [0, null]);
  }
  return { child, connect, exit, shutdown };
}

function launch(cwd, executable = "") {
  return {
    python_executable: executable, debugpy_host: "127.0.0.1", debugpy_port: 0,
    working_directory: cwd, script_path: path.join(cwd, "main.py"), args: [], process_instance_id: randomUUID(),
  };
}

test("随包 debugpy 与无调试器的项目解释器跨文件调试，重连保持原暂停", { skip: process.platform === "darwin" }, async t => {
  const cwd = testWorkspace(import.meta.url);
  mkdirSync(cwd, { recursive: true });
  const env = path.join(cwd, "project venv");
  execFileSync("uv", ["venv", "--offline", "--python", python, env], { cwd, timeout: 10000 });
  const executable = path.join(env, process.platform === "win32" ? "Scripts/python.exe" : "bin/python");
  const site = execFileSync(executable, ["-c", "import sysconfig,importlib.util; assert importlib.util.find_spec('debugpy') is None; print(sysconfig.get_path('purelib'))"], { cwd }).toString().trim();
  writeFileSync(path.join(site, "project_dep.py"), "value = 41\n");
  writeFileSync(path.join(cwd, "debugpy.py"), "raise RuntimeError('项目模块污染调试宿主')\n");
  writeFileSync(path.join(cwd, "helper.py"), "def add(n):\n    answer = n + 1\n    return answer\n");
  writeFileSync(path.join(cwd, "main.py"), [
    "import os, sys, project_dep, helper, json", "assert 'BACKYARD_RUNTIME_CONTROL_TOKEN' not in os.environ",
    "assert 'PYTHONPATH' not in os.environ", "n = project_dep.value", "result = helper.add(n)",
    "print(json.dumps([sys.executable, sys.prefix, project_dep.__file__, result]))",
  ].join("\n"));
  const service = await plugin(t, cwd);
  const first = await service.connect();
  const payload = launch(cwd, executable);
  await assert.rejects(first.request("launch", { ...payload, debugpy_port: 4321 }), /debugpy_port/);
  await assert.rejects(first.request("launch", { ...payload, debugpy_host: "0.0.0.0" }), /loopback/);
  await assert.rejects(first.request("launch", launch(cwd, path.join(cwd, "missing-python")), "failure"), error => {
    assert.match(error.message, /python.executable/);
    assert.doesNotMatch(error.message, /adapter-access-token/);
    return true;
  });
  const failed = await first.request("status", {}, "failure");
  assert.equal(failed.status, "exited");
  assert.throws(() => process.kill(failed.pid, 0), { code: "ESRCH" });
  await first.request("launch", payload);
  const set = (name, line) => first.command("Debugger.setBreakpointByUrl", {
    url: pathToFileURL(path.join(cwd, name)).href, lineNumber: line - 1, columnNumber: 0,
  });
  const point = await set("main.py", 5);
  const inner = await set("helper.py", 2);
  await first.command("Runtime.runIfWaitingForDebugger");
  const initial = await first.paused();
  assert.equal(initial.callFrames[0].location.lineNumber, 0);
  await first.command("Debugger.resume");
  const state = await first.paused();
  assert.deepEqual(state.hitBreakpoints, [point.breakpointId]);
  first.socket.close();
  const next = await service.connect();
  assert.deepEqual((await next.request("status")).inspector_state.params, state);
  await next.command("Debugger.stepInto");
  const inside = await next.paused();
  assert.deepEqual(inside.hitBreakpoints, [inner.breakpointId]);
  assert.equal(inside.callFrames[0].url, path.join(cwd, "helper.py"));
  const frame = inside.callFrames[0];
  const evaluate = (callFrameId, expression) => next.command("Debugger.evaluateOnCallFrame", { callFrameId, expression });
  await assert.rejects(evaluate(state.callFrames[0].callFrameId, "n"), /Cannot find context/);
  const evaluating = evaluate(frame.callFrameId, "__import__('time').sleep(0.3) or n + 1");
  await assert.rejects(next.command("Debugger.resume"), /上一条控制命令/);
  assert.equal((await evaluating).result.description, "42");
  const locals = await next.command("Runtime.getProperties", { objectId: frame.scopeChain[0].object.objectId });
  assert.equal(locals.result.find(item => item.name === "n").value.description, "41");
  await next.command("Debugger.stepOver");
  assert.equal((await next.paused()).callFrames[0].location.lineNumber, 2);
  await next.command("Debugger.stepOut");
  assert.equal((await next.paused()).callFrames[0].url, path.join(cwd, "main.py"));
  await next.command("Debugger.resume");
  const output = await next.receive(m => m.event === "stdout");
  console.log(output.payload.text);
  assert.deepEqual(JSON.parse(output.payload.text), [executable, env, path.join(site, "project_dep.py"), 42]);
  assert.equal((await next.receive(m => m.event === "process.exited" && m.run_id === "run")).payload.exit_code, 0);
  next.socket.close();
});

test("多线程暂停、异常退出和显式停止按原运行结清，另一实例保持可控", { skip: process.platform === "darwin" }, async t => {
  const cwd = testWorkspace(import.meta.url);
  mkdirSync(cwd, { recursive: true });
  writeFileSync(path.join(cwd, "main.py"), [
    "import os, sys, threading, time, socket, subprocess, json",
    "def worker():",
    "    listener = socket.socket()",
    "    listener.bind(('127.0.0.1', 0))",
    "    listener.listen()",
    "    child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(90)'])",
    "    print(json.dumps([os.getppid(), os.getpid(), child.pid, listener.getsockname()[1]]))",
    "    while True:",
    "        time.sleep(0.02)",
    "threading.Thread(target=worker).start()",
  ].join("\n"));
  async function start() {
    const service = await plugin(t, cwd);
    const client = await service.connect();
    const launched = await client.request("launch", launch(cwd));
    const point = { url: pathToFileURL(path.join(cwd, "main.py")).href, lineNumber: 7 };
    await assert.rejects(client.command("Debugger.setBreakpointByUrl", { ...point, condition: "false" }), /普通行断点/);
    const breakpoint = await client.command("Debugger.setBreakpointByUrl", point);
    await client.command("Runtime.runIfWaitingForDebugger");
    await client.paused();
    await client.command("Debugger.resume");
    const state = await client.paused();
    assert.equal(state.callFrames[0].functionName, "worker");
    assert.deepEqual(state.hitBreakpoints, [breakpoint.breakpointId]);
    const [launcher, project, child, port] = JSON.parse((await client.receive(m => m.event === "stdout")).payload.text);
    const pids = [launched.pid, launcher, project, child];
    console.log(JSON.stringify({ plugin: service.child.pid, pids, port }));
    for (const pid of pids) process.kill(pid, 0);
    return { service, client, pids, port, breakpoint };
  }
  async function verifyExit({ pids, port }) {
    await waitFor(() => pids.every(pid => {
      try { process.kill(pid, 0); return false; } catch (error) {
        if (error.code !== "ESRCH") throw error;
        return true;
      }
    }), () => `未回收进程 ${pids}`);
    const probe = createServer();
    probe.listen(port, "127.0.0.1");
    await once(probe, "listening");
    probe.close();
  }
  const [one, two] = await Promise.all([start(), start()]);
  one.service.child.kill("SIGKILL");
  await one.service.exit;
  await verifyExit(one);
  const replacement = await start();
  await replacement.service.shutdown();
  await verifyExit(replacement);
  const { client } = two;
  assert.equal((await client.request("status")).inspector_state.params.callFrames[0].functionName, "worker");
  await client.command("Debugger.removeBreakpoint", { breakpointId: two.breakpoint.breakpointId });
  await client.command("Debugger.resume");
  await client.command("Debugger.pause");
  assert.ok((await client.paused()).callFrames.length);
  assert.equal((await client.request("stop")).status, "exited");
  await verifyExit(two);
  client.socket.close();
  await two.service.shutdown();
});

test("同一插件保留内置 Node Inspector 断点、恢复和退出", async t => {
  const cwd = testWorkspace(import.meta.url);
  mkdirSync(cwd, { recursive: true });
  const script = path.join(cwd, "main.mjs");
  writeFileSync(script, "const value = 42;\nconsole.log(value);\n");
  const service = await plugin(t, cwd);
  const client = await service.connect();
  await client.request("launch", {
    node_executable: "node", inspector_host: "127.0.0.1", inspector_port: 0, working_directory: cwd,
    script_path: script, process_instance_id: randomUUID(), args: [],
  });
  await client.command("Runtime.enable");
  await client.command("Debugger.enable");
  await client.command("NodeRuntime.notifyWhenWaitingForDisconnect", { enabled: true });
  const point = await client.command("Debugger.setBreakpointByUrl", { url: pathToFileURL(script).href, lineNumber: 1 });
  await client.command("Runtime.runIfWaitingForDebugger");
  await client.paused();
  await client.command("Debugger.resume");
  assert.deepEqual((await client.paused()).hitBreakpoints, [point.breakpointId]);
  await client.command("Debugger.resume");
  assert.equal((await client.receive(m => m.event === "stdout")).payload.text.trim(), "42");
  assert.equal((await client.receive(m => m.event === "process.exited")).payload.exit_code, 0);
  client.socket.close();
  await service.shutdown();
});
