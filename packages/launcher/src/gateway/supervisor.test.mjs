import { createRuntimeLogger } from "@backyard/plugin-sdk/logging";
import { describe, expect, test } from "bun:test";
import { EventEmitter } from "node:events";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { ownedProcessFixture } from "./process-fixture.mjs";

import {
  forwardGatewayOutput,
  buildGatewayPendingEnvironment,
  gatewayEndpoint,
  gatewayEnvironment,
  gatewayStartupContract,
  installSignalForwarding,
  spawnGateway,
  stopGatewayChild,
  superviseGateway,
} from "./supervisor.mjs";

function fakeChild() {
  const child = new EventEmitter();
  child.pid = process.pid + 1;
  child.exitCode = null;
  child.signalCode = null;
  child.killedWith = [];
  child.kill = (signal) => {
    child.killedWith.push(signal);
  };
  return child;
}

const runtimeRoot = join(tmpdir(), "backyard launcher supervisor fixture");
const pythonExecutable = process.platform === "win32"
  ? join(runtimeRoot, ".venv", "Scripts", "python.exe")
  : join(runtimeRoot, ".venv", "bin", "python");
const runtime = {
  distribution: "source-development",
  version: "test-version",
  manifestPath: join(runtimeRoot, "runtime-manifest.json"),
  pythonExecutable,
  applicationRoot: join(runtimeRoot, "application"),
  nodeExecutable: process.execPath,
  webAssets: null,
  chromiumExecutable: join(
    runtimeRoot,
    process.platform === "win32" ? "chrome.exe" : "chromium",
  ),
};

describe("gateway supervisor", () => {
  test("源码开发默认端口与安装版共用 Gateway 端口", () => {
    expect(gatewayEndpoint("source-development")).toEqual({
      host: "127.0.0.1",
      port: 8014,
      url: "http://127.0.0.1:8014",
    });
    for (const distribution of ["source-installed", "npm", "standalone"]) {
      expect(gatewayEndpoint(distribution)).toEqual({
        host: "127.0.0.1",
        port: 8014,
        url: "http://127.0.0.1:8014",
      });
    }
  });

  test("开发版允许通过环境变量切换 Gateway 端口", () => {
    expect(
      gatewayEndpoint("source-development", {
        BACKYARD_GATEWAY_PORT: "38114",
      }),
    ).toEqual({
      host: "127.0.0.1",
      port: 38114,
      url: "http://127.0.0.1:38114",
    });
    expect(
      gatewayEnvironment(runtime, { BACKYARD_GATEWAY_PORT: "38114" })
        .BACKYARD_GATEWAY_URL,
    ).toBe("http://127.0.0.1:38114");
  });

  test("向 Gateway 传入 manifest 资源", () => {
    const environment = gatewayEnvironment(runtime, {});

    expect(environment.BACKYARD_RUNTIME_MANIFEST).toBe(runtime.manifestPath);
    expect(environment.BACKYARD_NODE_BIN).toBe(runtime.nodeExecutable);
    expect(environment.PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH).toBe(
      runtime.chromiumExecutable,
    );
    expect(environment.BACKYARD_GATEWAY_URL).toBe("http://127.0.0.1:8014");
  });

  test("普通恢复只加载 active，pending 启动只传递不透明三元组", () => {
    const active = gatewayStartupContract({});
    expect(active.loadedSource).toBe("active");
    expect(active.candidateRef).toBeNull();

    const pendingEnvironment = buildGatewayPendingEnvironment(
      {},
      {
        candidate_ref: "candidate-ref",
        target_generation: "generation-2",
        fencing_token: "fence-2",
      },
    );
    const pending = gatewayStartupContract(pendingEnvironment);
    expect(pending.loadedSource).toBe("pending");
    expect(pending.candidateRef).toBe("candidate-ref");
    expect(pending.generation).toBe("generation-2");
    expect(pending.fencingToken).toBe("fence-2");
    expect(pendingEnvironment.BACKYARD_CONFIG_CANDIDATE_REF).toBe(
      "candidate-ref",
    );
    expect(pendingEnvironment.BACKYARD_CONFIG_PAYLOAD).toBeUndefined();
  });

  test("拒绝不完整的 Gateway pending 启动契约", () => {
    expect(() =>
      gatewayStartupContract({
        BACKYARD_CONFIG_CANDIDATE_REF: "candidate-ref",
      }),
    ).toThrow("Gateway generation");
    expect(() =>
      gatewayStartupContract({
        BACKYARD_CONFIG_GENERATION: "generation-2",
      }),
    ).toThrow("不完整");
  });

  test("安装版使用 8014 启动 Gateway", () => {
    const calls = [];
    const installedRuntime = { ...runtime, distribution: "npm" };
    spawnGateway({
      runtime: installedRuntime,
      environment: {},
      spawnProcess([command, ...args], options) {
        calls.push({ command, args, options });
        return fakeChild();
      },
    });

    expect(calls).toHaveLength(1);
    expect(calls[0].args).toEqual([
      "-m",
      "app.runtime.http_server",
      "app.gateway.main:app",
      "--host",
      "127.0.0.1",
      "--port",
      "8014",
      "--shutdown-on-stdin-eof",
      "--timeout-graceful-shutdown",
      "2",
    ]);
    expect(calls[0].options.env.BACKYARD_GATEWAY_URL).toBe(
      "http://127.0.0.1:8014",
    );
    expect(calls[0].options.env.BACKYARD_DEFAULT_BACKEND_PORT).toBe("8010");
    expect(calls[0].options.allowWindowsBreakaway).toBe(process.platform === "win32");
  });

  test("Windows Gateway 的 Job 仅允许明确声明的跨代进程脱离", () => {
    const breakawayValues = [];
    for (const platform of ["linux", "darwin", "win32"]) {
      spawnGateway({
        runtime,
        environment: {},
        platform,
        spawnProcess(_command, options) {
          breakawayValues.push([options.allowWindowsBreakaway, options.env.BACKYARD_GATEWAY_PROCESS_JOB]);
          return fakeChild();
        },
      });
    }

    expect(breakawayValues).toEqual([[false, undefined], [false, undefined], [true, "1"]]);
  });

  test("信号只交同一停止入口一次并清理监听器", () => {
    const processObject = new EventEmitter();
    const signals = [];
    const remove = installSignalForwarding(signal => signals.push(signal), processObject, "linux");
    processObject.emit("SIGINT"); processObject.emit("SIGTERM");
    expect(signals).toEqual(["SIGINT"]);
    remove(); processObject.emit("SIGHUP");
    expect(signals).toEqual(["SIGINT"]);
  });

  for (const signal of ["SIGINT", "SIGTERM", "SIGBREAK"]) test(`Windows ${signal} 交同一停止入口`, () => {
    const processObject = new EventEmitter();
    const signals = [];
    const remove = installSignalForwarding(value => signals.push(value), processObject, "win32");
    processObject.emit(signal); processObject.emit("SIGTERM");
    expect(signals).toEqual([signal]);
    remove();
  });

  function childLifetime(closeOnStop) {
    const child = fakeChild();
    let closed;
    const closeResult = new Promise(resolve => { closed = resolve; });
    const finish = () => { child.exitCode = 0; closed({ code: 0, signal: null }); };
    let ends = 0, removed = 0;
    const warnings = [];
    child.stdin = { writableEnded: false, end() { this.writableEnded = true; ends++; if (closeOnStop) finish(); } };
    child.kill = signal => { child.killedWith.push(signal); if (closeOnStop || signal === "SIGKILL") finish(); };
    const state = { childReady: Promise.resolve({ ...child, kill: () => child.kill("SIGKILL") }),
      closeResult, removeOutputForwarding() { removed++; }, removeSignalHandlers() {},
      logger: createRuntimeLogger("launcher", "test", { write(value) { warnings.push(String(value)); } }) };
    return { state, child, warnings, ends: () => ends, removed: () => removed };
  }

  test("实际 child owner 正常关闭只发一次请求，不强杀", async () => {
    const c = childLifetime(true);
    const result = stopGatewayChild(c.state, {timeoutMs:10,forceTimeoutMs:10});
    expect(stopGatewayChild(c.state)).toBe(result);
    await result;
    expect(c.child.killedWith).toEqual([]);
    expect(c.ends()).toBe(1);
    expect(c.removed()).toBe(1);
  });

  test("实际 child owner 耗尽期限后才强杀并核实close", async () => {
    const c = childLifetime(false);
    const result = stopGatewayChild(c.state, {timeoutMs:10,forceTimeoutMs:10});
    expect(c.child.killedWith).not.toContain("SIGKILL");
    await expect(result).rejects.toThrow("超时被强制终止");
    expect(c.child.killedWith).toEqual(["SIGKILL"]);
    expect(c.warnings.join("")).toContain("Gateway 未在 10ms 内退出");
    expect(c.removed()).toBe(1);
  });

  test("创建迟到不重新取得正常预算，迟到句柄仍由原停止负责", async () => {
    const c = childLifetime(false);
    const original = await c.state.childReady;
    const ready = Promise.withResolvers();
    c.state.childReady = ready.promise;
    await expect(stopGatewayChild(c.state, { timeoutMs: 10, forceTimeoutMs: 10 })).rejects.toThrow("尚未交付");
    ready.resolve(original);
    await c.state.closeResult;
    expect(c.child.killedWith).toEqual(["SIGKILL"]);
    expect(c.ends()).toBe(0);
  });

  test("强杀后无close证据明确失败，不结清输出归属", async () => {
    const c = childLifetime(false);
    c.child.kill = signal => c.child.killedWith.push(signal);
    await expect(stopGatewayChild(c.state, {timeoutMs:5,forceTimeoutMs:5})).rejects.toThrow("强制终止后仍未核实退出");
    expect(c.removed()).toBe(0);
  });

  test("将 Gateway 输出转发到 Launcher 输出流", () => {
    const child = fakeChild();
    child.stdout = new EventEmitter();
    child.stderr = new EventEmitter();
    const stdout = [];
    const stderr = [];
    const remove = forwardGatewayOutput(
      child,
      { write: (value) => stdout.push(String(value)) },
      { write: (value) => stderr.push(String(value)) },
    );

    child.stdout.emit("data", "gateway stdout\n");
    child.stderr.emit("data", "gateway stderr\n");
    remove();
    child.stdout.emit("data", "ignored\n");

    expect(stdout).toEqual(["gateway stdout\n"]);
    expect(stderr).toEqual(["gateway stderr\n"]);
  });

  test("Gateway 就绪后以前台退出码结束", async () => {
    const child = fakeChild();
    const processObject = new EventEmitter();
    const output = [];
    const gatewayOutput = [];
    child.stdout = new EventEmitter();
    child.stderr = new EventEmitter();
    const resultPromise = superviseGateway({
      runtime,
      environment: { BACKYARD_GATEWAY_PORT: "38114" },
      openBrowser: false,
      spawnProcess() {
        setTimeout(() => {
          child.stdout.emit("data", "gateway original stdout\n");
          child.stderr.emit("data", "gateway original stderr\n");
          child.exitCode = 0;
          child.emit("exit", 0, null);
          child.emit("close", 0, null);
        }, 20);
        return ownedProcessFixture(child);
      },
      fetchImpl: async () => Response.json({ data: { process_id: child.pid } }),
      logger: createRuntimeLogger("launcher", "test", { write: (value) => output.push(value) }),
      gatewayStdout: { write: (value) => gatewayOutput.push(value) },
      gatewayStderr: { write: (value) => gatewayOutput.push(value) },
      processObject,
    });

    expect(await resultPromise).toBe(0);
    expect(output.join("")).toContain("Gateway 已就绪");
    expect(output.join("")).toContain("http://127.0.0.1:38114");
    expect(output.join("")).not.toContain("gateway original");
    expect(gatewayOutput).toEqual(["gateway original stdout\n", "gateway original stderr\n"]);
    expect(processObject.listenerCount("SIGTERM")).toBe(0);
  });

  test("发布版 Gateway 直接监听 8014，不创建 Launcher 反向代理", async () => {
    const child = fakeChild();
    const processObject = new EventEmitter();
    const calls = [];
    const healthUrls = [];
    const installedRuntime = { ...runtime, distribution: "npm" };
    const resultPromise = superviseGateway({
      runtime: installedRuntime,
      environment: {},
      openBrowser: false,
      spawnProcess([_command, ...args], options) {
        calls.push({ args, options });
        setTimeout(() => {
          child.exitCode = 0;
          child.emit("exit", 0, null);
          child.emit("close", 0, null);
        }, 20);
        return ownedProcessFixture(child);
      },
      fetchImpl: async (url) => {
        healthUrls.push(url);
        return Response.json({ data: { process_id: child.pid } });
      },
      logger: createRuntimeLogger("launcher", "test", { write() {} }),
      processObject,
    });

    expect(await resultPromise).toBe(0);
    expect(calls).toHaveLength(1);
    const portArgumentIndex = calls[0].args.indexOf("--port");
    expect(calls[0].args[portArgumentIndex + 1]).toBe("8014");
    expect(healthUrls).toEqual(["http://127.0.0.1:8014/api/gateway/health"]);
    expect(processObject.listenerCount("SIGTERM")).toBe(0);
  });

  test("pending Gateway 未就绪退出时回退到 active snapshot", async () => {
    const children = [];
    const output = [];
    const pendingEnvironment = {
      BACKYARD_GATEWAY_PORT: "38115",
      BACKYARD_CONFIG_CANDIDATE_REF: "candidate-ref",
      BACKYARD_CONFIG_GENERATION: "generation-2",
      BACKYARD_CONFIG_FENCING_TOKEN: "fence-2",
    };
    const resultPromise = superviseGateway({
      runtime,
      environment: pendingEnvironment,
      openBrowser: false,
      spawnProcess(_command, options) {
        const child = fakeChild();
        children.push({ child, environment: options.env });
        if (children.length === 1) {
          setTimeout(() => {
            child.exitCode = 1;
            child.emit("exit", 1, null);
            child.emit("close", 1, null);
          }, 10);
        } else {
          setTimeout(() => {
            child.exitCode = 0;
            child.emit("exit", 0, null);
            child.emit("close", 0, null);
          }, 20);
        }
        return ownedProcessFixture(child);
      },
      fetchImpl: async () =>
        children.length === 1
          ? { ok: false, status: 503, statusText: "pending failed" }
          : Response.json({ data: { process_id: children.at(-1).child.pid } }),
      logger: createRuntimeLogger("launcher", "test", { write: (value) => output.push(String(value)) }),
      processObject: new EventEmitter(),
    });

    expect(await resultPromise).toBe(0);
    expect(children).toHaveLength(2);
    expect(children[0].environment.BACKYARD_CONFIG_CANDIDATE_REF).toBe(
      "candidate-ref",
    );
    expect(
      children[1].environment.BACKYARD_CONFIG_CANDIDATE_REF,
    ).toBeUndefined();
    expect(children[1].environment.BACKYARD_CONFIG_GENERATION).toBeUndefined();
    expect(
      children[1].environment.BACKYARD_CONFIG_FENCING_TOKEN,
    ).toBeUndefined();
    expect(output.join("")).toContain("回退 active snapshot");
  });

});

for (const scenario of ["desktop-close", "desktop-error", "gateway-close"]) {
  test(`完整桌面生命周期：${scenario}`, async () => {
    const gateway = fakeChild();
    gateway.stdout = new EventEmitter();
    gateway.stderr = new EventEmitter();
    const desktop = fakeChild();
    let ready = false;
    const finish = (child, code = 0) => {
      child.exitCode = code;
      child.emit("exit", code, null);
      child.emit("close", code, null);
    };
    gateway.kill = signal => { gateway.killedWith.push(signal); finish(gateway); };
    gateway.stdin = { writableEnded: false, end() { this.writableEnded = true; finish(gateway); } };
    desktop.kill = signal => { desktop.killedWith.push(signal); finish(desktop); };
    desktop.unref = () => {};
    const calls = [];
    const result = superviseGateway({
      runtime: { ...runtime, distribution: "standalone", desktopExecutable: "/installed/runtime/desktop/backyard.exe" },
      environment: {}, processObject: new EventEmitter(),
      logger: createRuntimeLogger("launcher", "test", { write() { return true; } }),
      fetchImpl: async () => { ready = true; return Response.json({ data: { process_id: gateway.pid } }); },
      spawnProcess([command, ...args], options) {
        calls.push({ command, args, options });
        return ownedProcessFixture(gateway);
      },
      spawnImpl(command, args, options) {
        calls.push({ command, args, options });
        expect(ready).toBe(true);
        expect(command).toBe("/installed/runtime/desktop/backyard.exe");
        expect(args).toEqual(["--gateway=http://127.0.0.1:8014",
          ...(process.platform === "win32" ? ["--installed-tray"] : [])]);
        expect(options.detached).toBe(true);
        queueMicrotask(() => {
          if (scenario === "desktop-error") desktop.emit("error", new Error("desktop spawn failed"));
          else desktop.emit("spawn");
        });
        setImmediate(() => {
          if (scenario === "desktop-close") finish(desktop);
          expect(gateway.exitCode).toBeNull();
          expect(gateway.killedWith).toEqual([]);
          // 客户端关闭及启动失败均不终止后台；后台自己的退出才结束监督。
          finish(gateway);
        });
        return desktop;
      },
    });
    expect(await result).toBe(0);
    expect(calls).toHaveLength(2);
    expect(gateway.exitCode).toBe(0);
    expect(desktop.killedWith).toEqual([]);
  });
}
