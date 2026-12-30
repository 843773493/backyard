import { describe, test } from "bun:test";
import { execFileSync } from "node:child_process";
import { randomUUID } from "node:crypto";
import { mkdirSync, rmSync } from "node:fs";
import path from "node:path";
import { tmpdir } from "node:os";

async function observeHandoff(scenario, supervisorUrl, controlUrl, lifetimeUrl, loggingUrl, runtimeControlUrl, applicationRoot) {
  const { default: assert } = await import("node:assert/strict");
  const { EventEmitter, once } = await import("node:events");
  const { createServer } = await import("node:http");
  const { default: net } = await import("node:net");
  const { existsSync, readFileSync } = await import("node:fs");
  const { requestGatewayHandoff, superviseGateway, waitForGateway } = await import(supervisorUrl);
  const { ownedProcessFixture } = await import(new URL("./process-fixture.mjs", supervisorUrl).href);
  const { createGatewaySupervisorControl, gatewaySupervisorControlAddress, requestGatewaySupervisorControl } = await import(controlUrl);
  const { listenServer, closeServer } = await import(lifetimeUrl);
  const { createRuntimeLogger, loadRuntimeLogContract } = await import(loggingUrl);
  const { runtimeLoggingControl } = await import(runtimeControlUrl);
  const contract = loadRuntimeLogContract();
  const logger = createRuntimeLogger("launcher", "test", { write() {} }, contract);
  const backyardHome = process.cwd();
  const controlAddress = gatewaySupervisorControlAddress(backyardHome);
  const gatewayId = "gateway_" + "a".repeat(32);
  function incidents() {
    const file = "state/gateway/diagnostic-handoff.json";
    if (!existsSync(file)) return [];
    const receipt = JSON.parse(readFileSync(file, "utf8"));
    assert.equal(receipt.gateway_id, gatewayId);
    return receipt.events.map(event => [event.reason, event.exit_code]);
  }
  const environment = {
    BACKYARD_CONFIG_CANDIDATE_REF: "candidate-ref",
    BACKYARD_CONFIG_GENERATION: "generation-2",
    BACKYARD_CONFIG_FENCING_TOKEN: "fence-2",
  };
  async function within(promise, phase) {
    let timer;
    try {
      return await Promise.race([promise, new Promise((_resolve, reject) => {
        timer = setTimeout(() => reject(new Error("handoff fixture超时: " + phase)), 1000);
      })]);
    } finally { clearTimeout(timer); }
  }
  if (scenario === "control-result") {
    const calls = [];
    const control = createGatewaySupervisorControl({
      address: controlAddress,
      onHandoff: async (payload) => {
        calls.push(payload);
        return { accepted: true, target_generation: payload.target_generation };
      },
    });
    try {
      await control.listen();
      assert.deepEqual(await within(requestGatewayHandoff({ backyardHome, environment, timeoutMs: 500 }), "控制结果"), {
        handled: true, data: { accepted: true, target_generation: "generation-2" },
      });
      assert.deepEqual(calls, [{
        type: "gateway_pending_handoff", candidate_ref: "candidate-ref",
        target_generation: "generation-2", fencing_token: "fence-2",
      }]);
    } finally { await control.close(); }
    if (process.platform !== "win32") assert.equal(existsSync(controlAddress), false);
    return;
  }
  const probe = net.createServer();
  await listenServer(probe, { host: "127.0.0.1", port: 0 });
  const publicPort = probe.address().port;
  await closeServer(probe);
  const processObject = new EventEmitter();
  const children = [];
  const readinessControls = [];
  let releasePending;
  const pendingReady = new Promise(resolve => { releasePending = resolve; });
  let notifyPending;
  const pendingStarted = new Promise(resolve => { notifyPending = resolve; });
  const runtime = {
    distribution: "source-development", version: "test-version",
    manifestPath: "/runtime/runtime-manifest.json", pythonExecutable: "/runtime/python",
    applicationRoot: "/runtime/application", nodeExecutable: process.execPath,
    webAssets: null, chromiumExecutable: null,
  };
  if (scenario === "update-stop") {
    const child = new EventEmitter();
    child.pid = process.pid + 1;
    const ready = Promise.withResolvers();
    const result = superviseGateway({
      runtime: { ...runtime, distribution: "standalone" },
      environment: { BACKYARD_HOME: backyardHome },
      openBrowser: false, logger, processObject,
      authorizeStop(payload) { assert.equal(payload.token, "fixture-token"); },
      spawnProcess() { return ownedProcessFixture(child); },
      onReady() { ready.resolve(); },
      async fetchImpl(url) {
        if (url.endsWith("/health")) return Response.json({ data: { process_id: child.pid, gateway_id: gatewayId } });
        assert(url.endsWith("/installation-update/stop-when-idle"));
        // 升级排空成功的回执尚在途中，原进程已经退出。
        child.emit("exit", 9, null);
        child.emit("close", 9, null);
        await new Promise(resolve => setImmediate(resolve));
        return Response.json({ data: true });
      },
    });
    await within(ready.promise, "等待升级前就绪");
    await assert.rejects(requestGatewaySupervisorControl({ address: controlAddress, timeoutMs: 500,
      payload: { operation: "stop", token: "fixture-token", require_idle: true } }), /Gateway 未正常退出: exit=9/);
    assert.equal(await within(result, "升级停止退出"), 9);
    assert.deepEqual(incidents(), []);
    return;
  }
  const running = superviseGateway({
    runtime, environment: { BACKYARD_HOME: backyardHome, BACKYARD_GATEWAY_PORT: String(publicPort) },
    openBrowser: false, logger, processObject,
    authorizeStop(payload) { assert.equal(payload.token, "fixture-token"); },
    onRuntimeLogging(payload) {
      return runtimeLoggingControl(payload, { service: "launcher", token: "fixture-token", contract, logger });
    },
    spawnProcess([_command, ...args], options) {
      const child = new EventEmitter();
      child.pid = process.pid + children.length + 1;
      child.exitCode = null;
      child.signalCode = null;
      child.killedWith = [];
      const isPending = options.env.BACKYARD_CONFIG_CANDIDATE_REF !== undefined;
      if (["stop-during-initial-startup", "stop-initial-failure"].includes(scenario)) notifyPending();
      if (isPending) {
        notifyPending();
        assert.equal(children[0].child.exitCode, null);
        assert.deepEqual(children[0].child.killedWith, []);
      }
      const management = JSON.parse(options.env.BACKYARD_LAUNCHER_CONTROL);
      assert.equal(management.pid, process.pid);
      const server = createServer(async (request, response) => {
        if (request.url === "/api/gateway/health") {
          if ((["stop-during-handoff", "candidate-stop-failure", "active-exit-during-handoff", "signal-during-handoff"].includes(scenario) && isPending) || ["stop-during-initial-startup", "stop-initial-failure"].includes(scenario)) {
            await pendingReady;
            if (child.exitCode !== null) return response.destroy();
          }
          const result = await requestGatewaySupervisorControl({
            address: management.address, timeoutMs: 500,
            payload: { operation: "runtime_logging", action: "status", token: "fixture-token" },
          });
          assert.equal(result.handled, true);
          assert.equal(result.data.service, "launcher");
          assert.equal(result.data.pid, management.pid);
          readinessControls.push(isPending ? "pending" : "active");
        }
        if (scenario === "failed-handoff" && isPending && request.url === "/api/gateway/health") {
          response.writeHead(503);
          response.end("pending failed");
          setImmediate(() => exitChild(1));
          return;
        }
        response.end(request.url === "/api/gateway/health"
          ? JSON.stringify({ data: { process_id: child.pid, gateway_id: gatewayId } })
          : isPending ? "pending" : "active");
      });
      function exitChild(code) {
        if (child.exitCode !== null) return;
        child.exitCode = code;
        server.closeAllConnections();
        server.close(() => {
          child.emit("exit", code, null);
          child.emit("close", code, null);
        });
      }
      child.stdin = { writableEnded: false, end() { this.writableEnded = true; exitChild(0); } };
      child.kill = (signal) => {
        child.killedWith.push(signal);
        exitChild(signal === "SIGKILL" ? 137 : 0);
      };
      children.push({ child, args, environment: options.env, server, exitChild });
      const privatePort = Number(args[args.indexOf("--port") + 1]);
      server.once("error", (error) => child.emit("error", error));
      server.listen(privatePort, "127.0.0.1");
      return ownedProcessFixture(child);
    },
  }).then((value) => ({ value }), (error) => ({ error }));
  async function waitForControl() {
    const deadline = performance.now() + 1000;
    while (performance.now() < deadline) {
      const socket = net.createConnection(controlAddress);
      try {
        await once(socket, "connect");
        const closed = once(socket, "close");
        socket.end();
        await closed;
        return;
      } catch (error) {
        if (!["ENOENT", "ECONNREFUSED"].includes(error.code)) throw error;
      } finally { socket.destroy(); }
      await new Promise((resolve) => setTimeout(resolve, 5));
    }
    throw new Error("控制监听未在fixture期限内就绪");
  }
  async function readGeneration() {
    const response = await fetch("http://127.0.0.1:" + publicPort + "/generation", {
      signal: AbortSignal.timeout(500),
    });
    assert.equal(response.status, 200);
    return response.text();
  }
  try {
    await within(waitForControl(), "控制监听就绪");
    if (["stop-during-initial-startup", "stop-initial-failure"].includes(scenario)) {
      await within(pendingStarted, "初始Gateway已启动但未就绪");
      const child = children[0].child;
      const kill = child.kill, end = child.stdin.end;
      const failure = new Error("original-initial-stop-failure");
      if (scenario === "stop-initial-failure") {
        child.kill = () => { throw failure; };
        child.stdin.end = () => { throw failure; };
      }
      const request = requestGatewaySupervisorControl({ address: controlAddress, timeoutMs: 500,
        payload: { operation: "stop", token: "fixture-token" } });
      if (scenario === "stop-initial-failure") await assert.rejects(request, /original-initial-stop-failure/);
      else assert.equal((await request).data.accepted, true);
      const stopped = await within(running, "停止初始Gateway");
      if (scenario === "stop-initial-failure") {
        assert.equal(stopped.error, failure);
        // 跨过一轮事件循环：没有主循环消费者时也不得出现未处理的拒绝。
        await new Promise(resolve => setImmediate(resolve));
        child.kill = kill; child.stdin.end = end;
        child.kill("SIGTERM");
      } else assert.deepEqual(stopped, {value:0});
      assert.equal(children.length, 1);
      assert.equal(children[0].child.exitCode, 0);
      return;
    }
    await within(waitForGateway({
      url: "http://127.0.0.1:" + publicPort + "/api/gateway/health", timeoutMs: 800, intervalMs: 5,
      expectedPid: children[0].child.pid,
    }), "公开入口就绪");
    assert.equal(await readGeneration(), "active");
    if (scenario === "stop-failure") {
      const child = children[0].child;
      const kill = child.kill, end = child.stdin.end;
      const failure = new Error("original-owned-child-stop-failure");
      child.kill = () => { throw failure; };
      child.stdin.end = () => { throw failure; };
      await assert.rejects(requestGatewaySupervisorControl({ address: controlAddress, timeoutMs: 500,
        payload: { operation: "stop", token: "fixture-token" } }), /original-owned-child-stop-failure/);
      assert.equal((await within(running, "停止失败仍清理控制端点")).error, failure);
      assert.deepEqual(await requestGatewaySupervisorControl({ address: controlAddress, timeoutMs: 500,
        payload: { operation: "stop", token: "fixture-token" } }), { handled: false });
      await assert.rejects(fetch("http://127.0.0.1:" + publicPort, {signal:AbortSignal.timeout(500)}));
      child.kill = kill; child.stdin.end = end;
      child.kill("SIGTERM");
      return;
    }
    if (scenario === "stop-nonzero-exit") {
      const { child, exitChild } = children[0];
      child.stdin.end = () => exitChild(3);
      await assert.rejects(requestGatewaySupervisorControl({ address: controlAddress, timeoutMs: 500,
        payload: { operation: "stop", token: "fixture-token" } }), /Gateway 未正常退出: exit=3/);
      assert.deepEqual(await within(running, "保留非零退出状态"), {value:3});
      assert.deepEqual(child.killedWith, []);
      assert.deepEqual(incidents(), []);
      return;
    }
    const handoffRequest = requestGatewayHandoff({ backyardHome, environment, timeoutMs: 500 });
    if (["active-exit-during-handoff", "signal-during-handoff"].includes(scenario)) {
      await within(pendingStarted, "候选已开始");
      if (scenario === "active-exit-during-handoff") children[0].exitChild(7);
      else processObject.emit("SIGTERM");
      const handoff = await within(handoffRequest, "退出时取消未就绪候选");
      assert.equal(handoff.data.accepted, false);
      assert.deepEqual(await within(running, "两代退出"), {value:scenario === "active-exit-during-handoff" ? 7 : 0});
      assert(children.every(({child}) => child.exitCode !== null));
      assert.deepEqual(incidents(), scenario === "active-exit-during-handoff" ? [["exit", 7]] : []);
      return;
    }
    if (scenario === "candidate-stop-failure") {
      await within(pendingStarted, "候选已开始");
      children[1].child.stdin.end = () => children[1].exitChild(9);
      await assert.rejects(requestGatewaySupervisorControl({ address: controlAddress, timeoutMs: 500,
        payload: { operation: "stop", token: "fixture-token" } }), /候选 Gateway 未正常退出: exit=9/);
      assert.equal((await handoffRequest).data.accepted, false);
      assert.match((await within(running, "候选停止失败")).error.message, /exit=9/);
      assert.deepEqual(children.map(({child}) => child.exitCode), [0, 9]);
      releasePending();
      return;
    }
    if (scenario === "stop-during-handoff") {
      await within(pendingStarted, "候选已开始");
      const result = await requestGatewaySupervisorControl({ address: controlAddress, timeoutMs: 500,
        payload: { operation: "stop", token: "fixture-token" } });
      assert.equal(result.data.accepted, true);
      // 不释放候选健康响应；停止必须取消等待并关闭两代，不能等180秒就绪期限。
      const handoff = await within(handoffRequest, "候选就绪等待被停止取消");
      assert.equal(handoff.data.accepted, false);
      assert.match(handoff.data.error, /正在停止/);
      assert.deepEqual(await within(running, "active及未就绪候选退出"), {value:0});
      assert(children.every(({child}) => child.exitCode === 0));
      releasePending();
      return;
    }
    const handoff = await within(handoffRequest, "generation切换");
    assert(readinessControls.includes("active"));
    assert(readinessControls.includes("pending"));
    if (scenario === "failed-handoff") {
      assert.equal(handoff.handled, true);
      assert.equal(handoff.data.accepted, false);
      assert.equal(await readGeneration(), "active");
      assert.deepEqual(children[0].child.killedWith, []);
    } else {
      assert.deepEqual(handoff, {
        handled: true, data: { accepted: true, target_generation: "generation-2" },
      });
      assert.equal(children.length, 2);
      assert.deepEqual(children[0].child.killedWith, []);
      assert.equal(children[0].child.stdin.writableEnded, true);
      assert.equal(children[1].environment.BACKYARD_CONFIG_CANDIDATE_REF, "candidate-ref");
      const portIndex = children[1].args.indexOf("--port");
      assert(portIndex > -1);
      assert.notEqual(children[1].args[portIndex + 1], String(publicPort));
      assert.equal(await readGeneration(), "pending");
    }
    processObject.emit("SIGTERM");
    assert.deepEqual(await within(running, "supervisor退出"), { value: 0 });
    assert.deepEqual(incidents(), scenario === "failed-handoff" ? [["restart_failed", 1]] : []);
  } finally {
    releasePending();
    processObject.emit("SIGTERM");
    for (const { child } of children) if (child.exitCode === null) child.kill("SIGTERM");
    await within(running, "supervisor清理");
    for (const { server } of children) {
      server.closeAllConnections();
      await closeServer(server);
    }
  }
  assert.equal(processObject.listenerCount("SIGTERM"), 0);
  if (process.platform !== "win32") assert.equal(existsSync(controlAddress), false);
}

function runHandoff(scenario) {
  const fixtureRoot = path.resolve(
    "out/tests/packages/launcher/src/gateway/handoff/workspace", randomUUID(),
  );
  mkdirSync(fixtureRoot, { recursive: true });
  try {
    execFileSync("node", ["--input-type=module", "--eval", `
      ${observeHandoff.toString()}
      await observeHandoff(...JSON.parse(process.argv[1]));
    `, JSON.stringify([scenario, ...["supervisor", "control-channel", "server-lifetime"].map(
      (name) => new URL("./" + name + ".mjs", import.meta.url).href,
    ), "@backyard/plugin-sdk/logging", "@backyard/plugin-sdk/control", process.cwd()])], {
      encoding: "utf8", timeout: 5000, cwd: fixtureRoot,
      env: { ...process.env, TMPDIR: tmpdir(), TMP: tmpdir(), TEMP: tmpdir() },
    });
  } finally { rmSync(fixtureRoot, { recursive: true, force: true }); }
}

describe("Gateway真实控制通道与generation切换", () => {
  test("升级排空与退出重叠时仍保留停止结果，不计为崩溃", () => runHandoff("update-stop"));
  test("active异常退出时取消未就绪候选，保留原退出码", () => runHandoff("active-exit-during-handoff"));
  test("OS信号与交接重叠时取消未就绪候选", () => runHandoff("signal-during-handoff"));
  test("初始启动停止失败保留原错，不产生未处理拒绝", () => runHandoff("stop-initial-failure"));
  test("初始Gateway未就绪时停止不等待健康期限，也不重启fallback", () => runHandoff("stop-during-initial-startup"));
  test("停止失败仍关闭控制端点及公开监听并保留原错", () => runHandoff("stop-failure"));
  test("真实控制回执不把 Gateway 非零退出报成成功", () => runHandoff("stop-nonzero-exit"));
  test("活动进程退出成功不能覆盖候选关闭失败", () => runHandoff("candidate-stop-failure"));
  test("停止取消未就绪候选，两代正常关闭后才返回结果", () => runHandoff("stop-during-handoff"));
  test("Gateway supervisor control socket 返回 handoff 结果", () => runHandoff("control-result"));
  test("pending listener handoff 失败时保留旧 public generation", () => runHandoff("failed-handoff"));
  test("supervisor 在旧 generation 仍运行时完成 pending listener handoff", () => runHandoff("accepted-handoff"));
});
