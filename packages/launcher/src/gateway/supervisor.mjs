import { spawn } from "node:child_process";
import { randomUUID } from "node:crypto";
import net from "node:net";
import path from "node:path";
import { setTimeout as sleep } from "node:timers/promises";
import { LAUNCHER_STARTUP_TIMEOUT_MS, openGatewayClient } from "./client.mjs";
import {
  createGatewaySupervisorControl,
  gatewaySupervisorControlAddress,
  requestGatewaySupervisorControl,
} from "./control-channel.mjs";
import { createGatewayPublicListener } from "./public-listener.mjs";
import { closeServer, listenServer } from "./server-lifetime.mjs";
import { spawnRuntimeProcess } from "../runtime-command.mjs";
import { productEdition } from "../configuration/product-edition.mjs";
import { recordGatewayIncident } from "./diagnostic-handoff.mjs";

const GATEWAY_HOST = "127.0.0.1";
const GATEWAY_CONNECTION_DRAIN_TIMEOUT_SECONDS = 2;
// 管理停机总期限120秒，另给普通HTTP连接drain及常见收尾留余量。
export const GATEWAY_SHUTDOWN_TIMEOUT_MS = 150_000;

function resolveDevelopmentGatewayPort(environment) {
  const rawValue = environment?.BACKYARD_GATEWAY_PORT?.trim() ?? "";
  if (rawValue === "") return productEdition().gatewayPort;
  const port = Number(rawValue);
  if (!Number.isSafeInteger(port) || port < 1 || port > 65535) {
    throw new Error(
      `BACKYARD_GATEWAY_PORT 必须是 1 到 65535 的整数，实际为 ${rawValue}`,
    );
  }
  return port;
}

function forwardedSignals(platform) {
  return platform === "win32"
    ? ["SIGINT", "SIGTERM", "SIGBREAK"]
    : ["SIGINT", "SIGTERM", "SIGHUP"];
}

export function gatewayEndpoint(distribution, environment = process.env, edition) {
  const port =
    distribution === "source-development"
      ? resolveDevelopmentGatewayPort(environment)
      : productEdition(edition).gatewayPort;
  return Object.freeze({
    host: GATEWAY_HOST,
    port,
    url: `http://${GATEWAY_HOST}:${port}`,
  });
}

export async function waitForGateway({
  fetchImpl = fetch,
  url,
  expectedPid,
  timeoutMs = LAUNCHER_STARTUP_TIMEOUT_MS,
  intervalMs = 250,
  signal,
}) {
  if (typeof url !== "string" || url.length === 0) {
    throw new TypeError("Gateway 健康检查 URL 必须是非空字符串");
  }
  if (!Number.isSafeInteger(expectedPid) || expectedPid <= 0) {
    throw new TypeError("Gateway 就绪检查必须绑定已启动进程的 PID");
  }
  signal?.throwIfAborted();
  const deadlineMonotonicMs = performance.now() + timeoutMs;
  let lastError = null;
  while (performance.now() < deadlineMonotonicMs) {
    signal?.throwIfAborted();
    const remainingMs = deadlineMonotonicMs - performance.now();
    if (remainingMs <= 0) break;
    let reportedHealth;
    const requestController = new AbortController();
    const requestTimer = setTimeout(() => {
      requestController.abort(new Error("Gateway 健康请求超过就绪期限"));
    }, Math.ceil(remainingMs));
    try {
      const response = await fetchImpl(url, {
        signal: signal === undefined
          ? requestController.signal
          : AbortSignal.any([signal, requestController.signal]),
      });
      if (response.ok) {
        const health = await response.json();
        reportedHealth = {
          processId: health?.data?.process_id,
          gatewayId: health?.data?.gateway_id,
          instanceId: response.headers.get("X-Gateway-Runtime-Instance-ID"),
        };
      } else {
        await response.body?.cancel();
        lastError = new Error(`HTTP ${response.status} ${response.statusText}`);
      }
    } catch (error) {
      lastError = error;
    } finally {
      clearTimeout(requestTimer);
      requestController.abort();
    }
    signal?.throwIfAborted();
    if (reportedHealth !== undefined) {
      const reportedPid = reportedHealth.processId;
      if (performance.now() >= deadlineMonotonicMs) {
        lastError = new Error("Gateway 健康响应超过就绪期限");
      } else if (reportedPid !== expectedPid) {
        const actual = Number.isSafeInteger(reportedPid) ? reportedPid : "未知";
        throw new Error(`Gateway 端口已由其它实例响应: ${url}，预期 PID ${expectedPid}，响应 PID ${actual}`);
      } else {
        return reportedHealth;
      }
    }
    const retryDelayMs = Math.min(intervalMs, Math.ceil(deadlineMonotonicMs - performance.now()));
    if (retryDelayMs > 0) {
      try {
        await sleep(retryDelayMs, undefined, { signal });
      } catch (error) {
        signal?.throwIfAborted();
        throw error;
      }
    }
  }
  throw new Error(
    `Gateway 在 ${timeoutMs}ms 内未就绪: ${url}: ${
      lastError instanceof Error ? lastError.message : String(lastError)
    }`,
    { cause: lastError },
  );
}

export function gatewayEnvironment(runtime, baseEnvironment) {
  const endpoint = gatewayEndpoint(runtime.distribution, baseEnvironment, runtime.edition);
  const startup = gatewayStartupContract(baseEnvironment);
  const defaultBackendPort =
    runtime.distribution === "source-development"
      ? baseEnvironment.BACKYARD_DEFAULT_BACKEND_PORT?.trim()
      : String(productEdition(runtime.edition).backendPort);
  const environment = { ...baseEnvironment };
  // Gateway 输出经 Launcher 的管道转存，不继承 Launcher 文件描述符的证明。
  delete environment.BACKYARD_RUNTIME_LOG_SINK;
  return {
    ...environment,
    BACKYARD_DISTRIBUTION: runtime.distribution,
    BACKYARD_RUNTIME_MANIFEST: runtime.manifestPath,
    BACKYARD_PROJECT_ROOT: runtime.applicationRoot,
    BACKYARD_GATEWAY_URL: endpoint.url,
    BACKYARD_NODE_BIN: runtime.nodeExecutable,
    BACKYARD_PYTHON_BIN: runtime.pythonExecutable,
    ...(defaultBackendPort === undefined || defaultBackendPort === ""
      ? {}
      : { BACKYARD_DEFAULT_BACKEND_PORT: defaultBackendPort }),
    ...startup.environment,
    ...(runtime.webAssets === null
      ? {}
      : { BACKYARD_WEB_ASSETS: runtime.webAssets }),
    ...(runtime.chromiumExecutable === null
      ? {}
      : {
          PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH: runtime.chromiumExecutable,
        }),
  };
}

function requiredStartupValue(value, label) {
  if (typeof value !== "string" || value.trim() === "") {
    throw new TypeError(`${label} 必须是非空字符串`);
  }
  return value.trim();
}

export function gatewayStartupContract(environment = process.env) {
  const candidateRef = environment.BACKYARD_CONFIG_CANDIDATE_REF?.trim() ?? "";
  const generation = environment.BACKYARD_CONFIG_GENERATION?.trim() ?? "";
  const fencingToken = environment.BACKYARD_CONFIG_FENCING_TOKEN?.trim() ?? "";
  if (candidateRef === "") {
    if (generation !== "" || fencingToken !== "") {
      throw new Error(
        "Gateway 普通恢复不能携带不完整的 pending candidate 启动契约",
      );
    }
    return Object.freeze({
      loadedSource: "active",
      candidateRef: null,
      generation: null,
      fencingToken: null,
      environment: Object.freeze({}),
    });
  }
  return Object.freeze({
    loadedSource: "pending",
    candidateRef: requiredStartupValue(candidateRef, "Gateway candidate_ref"),
    generation: requiredStartupValue(generation, "Gateway generation"),
    fencingToken: requiredStartupValue(fencingToken, "Gateway fencing token"),
    environment: Object.freeze({
      BACKYARD_CONFIG_CANDIDATE_REF: candidateRef,
      BACKYARD_CONFIG_GENERATION: generation,
      BACKYARD_CONFIG_FENCING_TOKEN: fencingToken,
    }),
  });
}

export function buildGatewayPendingEnvironment(baseEnvironment, intent) {
  if (intent === null || typeof intent !== "object" || Array.isArray(intent)) {
    throw new TypeError("Gateway pending restart intent 必须是对象");
  }
  return {
    ...baseEnvironment,
    BACKYARD_CONFIG_CANDIDATE_REF: requiredStartupValue(
      intent.candidate_ref,
      "Gateway candidate_ref",
    ),
    BACKYARD_CONFIG_GENERATION: requiredStartupValue(
      intent.target_generation,
      "Gateway generation",
    ),
    BACKYARD_CONFIG_FENCING_TOKEN: requiredStartupValue(
      intent.fencing_token,
      "Gateway fencing token",
    ),
  };
}

export function spawnGateway({
  runtime,
  environment,
  port = null,
  spawnProcess = spawnRuntimeProcess,
  platform = process.platform,
}) {
  const endpoint = gatewayEndpoint(runtime.distribution, environment, runtime.edition);
  const listenPort = port ?? endpoint.port;
  const env = gatewayEnvironment(runtime, environment);
  const allowWindowsBreakaway = platform === "win32";
  delete env.BACKYARD_GATEWAY_PROCESS_JOB;
  // Windows 跨代接管的进程显式脱离当前 Gateway 的 Job。其它子进程仍随本代回收。
  if (allowWindowsBreakaway) env.BACKYARD_GATEWAY_PROCESS_JOB = "1";
  return spawnProcess(
    [
      runtime.pythonExecutable,
      "-m",
      "app.runtime.http_server",
      "app.gateway.main:app",
      "--host",
      endpoint.host,
      "--port",
      String(listenPort),
      "--shutdown-on-stdin-eof",
      "--timeout-graceful-shutdown",
      String(GATEWAY_CONNECTION_DRAIN_TIMEOUT_SECONDS),
    ],
    {
      cwd: runtime.applicationRoot,
      env, allowWindowsBreakaway,
    },
  );
}

async function allocateGatewayChildPort(host) {
  const probe = net.createServer();
  await listenServer(probe, { host, port: 0 });
  const address = probe.address();
  if (address === null || typeof address === "string") {
    await closeServer(probe);
    throw new Error("无法取得 Gateway 子进程临时端口");
  }
  const port = address.port;
  await closeServer(probe);
  return port;
}

async function waitForChildClose(childState, timeoutMs) {
  const controller = new AbortController();
  try {
    return await Promise.race([
      childState.closeResult.then(({ error }) => {
        if (error) throw error;
        return true;
      }),
      sleep(timeoutMs, false, { signal: controller.signal }),
    ]);
  } finally { controller.abort(); }
}

export function stopGatewayChild(childState, { timeoutMs = GATEWAY_SHUTDOWN_TIMEOUT_MS, forceTimeoutMs = 5_000 } = {}) {
  // POSIX 的 Uvicorn 会在完成关闭后重放信号，Windows 的 SIGTERM 会硬终止。统一走已有 EOF 关闭入口。
  childState.stopRequested = true;
  childState.stopResult ??= (async () => {
    try {
      // 创建回执与正常退出共用截止。迟到的句柄仍由本次停止接收，不给它重新计时。
      let child;
      let forced = false;
      const delivered = childState.childReady.then(value => {
        child = value;
        if (forced) child.kill();
        else if (!childState.exited) child.stdin.end();
      });
      const closing = { closeResult: delivered.then(() => childState.closeResult) };
      forced = !await waitForChildClose(closing, timeoutMs);
      if (forced) {
        childState.logger.warning(`Gateway 未在 ${timeoutMs}ms 内退出，发送 SIGKILL`);
        child?.kill();
        if (!await waitForChildClose(closing, forceTimeoutMs)) {
          throw new Error(`Gateway 强制终止后仍未核实退出: pid=${child?.pid ?? "尚未交付"}`);
        }
      }
      childState.removeOutputForwarding();
      if (forced) throw new Error(`Gateway 超时被强制终止: pid=${child.pid}`);
    } finally { childState.removeSignalHandlers(); }
  })();
  return childState.stopResult;
}

export function requestGatewayHandoff({
  backyardHome,
  environment = process.env,
  timeoutMs = 120_000,
}) {
  const address = gatewaySupervisorControlAddress(backyardHome);
  if (address === null) return Promise.resolve({ handled: false });
  const startup = gatewayStartupContract(environment);
  if (startup.loadedSource !== "pending") {
    throw new Error("Gateway handoff 请求必须携带 pending 启动契约");
  }
  return requestGatewaySupervisorControl({
    address,
    timeoutMs,
    payload: {
      type: "gateway_pending_handoff",
      candidate_ref: startup.candidateRef,
      target_generation: startup.generation,
      fencing_token: startup.fencingToken,
    },
  });
}

function activeGatewayEnvironment(environment) {
  const activeEnvironment = { ...environment };
  for (const variable of [
    "BACKYARD_CONFIG_CANDIDATE_REF",
    "BACKYARD_CONFIG_GENERATION",
    "BACKYARD_CONFIG_FENCING_TOKEN",
  ]) {
    delete activeEnvironment[variable];
  }
  return activeEnvironment;
}

export function forwardGatewayOutput(child, stdout, stderr) {
  const forward = (source, destination) => {
    if (!source) return () => {};
    let draining = false;
    const resume = () => { draining = false; source.resume(); };
    const write = (chunk) => {
      if (destination.write(chunk) === false) {
        source.pause();
        draining = true;
        destination.once("drain", resume);
      }
    };
    source.on("data", write);
    return () => {
      source.off("data", write);
      if (draining) destination.off("drain", resume);
    };
  };
  const removeStdout = forward(child.stdout, stdout);
  const removeStderr = forward(child.stderr, stderr);
  return () => {
    removeStdout();
    removeStderr();
  };
}

export function installSignalForwarding(onStop, processObject = process, platform = process.platform) {
  const listeners = new Map();
  let forwarded = false;
  for (const signal of forwardedSignals(platform)) {
    const listener = () => {
      if (forwarded) return;
      forwarded = true;
      onStop(signal);
    };
    processObject.on(signal, listener);
    listeners.set(signal, listener);
  }
  return () => {
    for (const [signal, listener] of listeners) processObject.off(signal, listener);
  };
}

export async function superviseGateway({
  runtime,
  environment,
  openBrowser = true,
  onReady,
  spawnImpl = spawn,
  spawnProcess = spawnRuntimeProcess,
  fetchImpl = fetch,
  logger,
  gatewayStdout = process.stdout,
  gatewayStderr = process.stderr,
  gatewayLogIdentity,
  onRuntimeLogging,
  onNpmUpdate,
  authorizeStop,
  launcherInstance,
  processObject = process,
}) {
  const endpoint = gatewayEndpoint(runtime.distribution, environment, runtime.edition);
  // 只有源码开发需要用稳定代理完成 generation handoff；发行版让 Gateway
  // 直接占用公开端口，避免 Launcher 退出后留下不可访问的孤儿 Gateway。
  const gatewayOwnsPublicPort = runtime.distribution !== "source-development";
  logger.info(
    `Backyard ${runtime.version} 正在启动 ` +
      `(distribution=${runtime.distribution})`,
  );
  logger.info(`Gateway: ${endpoint.url}`);
  logger.info(`Python: ${runtime.pythonExecutable}`);
  logger.info(`Node: ${runtime.nodeExecutable}`);

  const publicListener = gatewayOwnsPublicPort
    ? null
    : createGatewayPublicListener({
        host: endpoint.host,
        port: endpoint.port,
      });
  if (publicListener !== null) await publicListener.listen();

  const activeEnvironment = activeGatewayEnvironment(environment);
  const controlAddress = gatewaySupervisorControlAddress(environment.BACKYARD_HOME);
  const startupFinished = Promise.withResolvers();
  let currentChild = null;
  let startingChild = null;
  let gatewayId;
  let handoffChain = Promise.resolve();
  let control = null;
  let stopping = false;
  let incidentWrites = Promise.resolve();
  let notifyStopFailure;
  const stopFailure = new Promise(resolve => { notifyStopFailure = resolve; });
  const persistIncident = (child, outcome, reason) => {
    if (!environment.BACKYARD_HOME) return;
    const logIdentity = gatewayLogIdentity?.();
    const configuredRoot = environment.BACKYARD_GATEWAY_ROOT;
    const identityRoot = configuredRoot ? path.resolve(runtime.applicationRoot, configuredRoot) : undefined;
    const event = {
      // 就绪前失败没有日志进程身份，按本次启动尝试登记。
      instance_id: child.instanceId ?? randomUUID().replaceAll("-", ""), at_ms: child.exitedAt ?? Date.now(), reason,
      exit_code: outcome.code ?? null, signal: outcome.signal ?? null,
      device: logIdentity?.device ?? null, inode: logIdentity?.inode ?? null,
    };
    incidentWrites = incidentWrites.then(() => recordGatewayIncident(environment.BACKYARD_HOME, gatewayId, event, { identityRoot })).catch(error => {
      logger.warning(`保存 Gateway 异常摘要失败: ${error.message}`);
    });
    return incidentWrites;
  };

  const stopChildren = () => {
    if (!stopping) {
      stopping = true;
      startingChild?.readinessController.abort(new Error("Gateway 正在停止，取消候选就绪等待"));
      const owner = currentChild ?? startingChild;
      const children = [...new Set([currentChild, startingChild].filter(child => child !== null))];
      handoffChain = Promise.allSettled([handoffChain, ...children.map(async child => {
        await stopGatewayChild(child);
        // 主进程退出码由原调用方处理，同时核实仍在启动的候选。
        if (child === owner) return;
        const { code, signal, error } = await child.closeResult;
        if (error) throw error;
        if (code !== 0 || signal !== null) {
          throw new Error(`候选 Gateway 未正常退出: exit=${String(code)} signal=${String(signal)}`);
        }
      })]).then(results => {
        const failures = [...new Set(results.filter(result => result.status === "rejected").map(result => result.reason))];
        if (failures.length === 1) throw failures[0];
        if (failures.length > 1) throw new AggregateError(failures, "Gateway 交接及停止失败", { cause: failures[0] });
        return owner?.closeResult;
      });
      void handoffChain.catch(notifyStopFailure);
    }
    return handoffChain;
  };

  const startChild = async (
    childEnvironment,
    { installSignalHandlers = true, restart = false } = {},
  ) => {
    if (stopping) throw new Error("Gateway supervisor 正在停止，不再启动候选");
    const childPort = gatewayOwnsPublicPort
      ? endpoint.port
      : await allocateGatewayChildPort(endpoint.host);
    if (stopping) throw new Error("Gateway supervisor 正在停止，不再启动候选");
    const managedEnvironment = { ...childEnvironment };
    delete managedEnvironment.BACKYARD_LAUNCHER_CONTROL;
    if (controlAddress !== null) {
      managedEnvironment.BACKYARD_LAUNCHER_CONTROL = JSON.stringify({
        address: controlAddress, pid: process.pid,
      });
      if (onNpmUpdate) managedEnvironment.BACKYARD_LINUX_NPM_UPDATE = "1";
      else delete managedEnvironment.BACKYARD_LINUX_NPM_UPDATE;
    }
    const removeSignalHandlers = installSignalHandlers
      ? installSignalForwarding(stopChildren, processObject)
      : () => {};
    const readinessController = new AbortController();
    let removeOutputForwarding = () => {};
    const childReady = Promise.resolve().then(() => spawnGateway({
      runtime, environment: managedEnvironment, port: childPort, spawnProcess,
    })).then(child => {
      removeOutputForwarding = forwardGatewayOutput(child, gatewayStdout, gatewayStderr);
      return child;
    });
    const childState = {
      childReady, childPort, exited: false, stopRequested: false,
      closeResult: childReady.then(child => child.closed).catch(error => ({ error })),
      removeOutputForwarding: () => removeOutputForwarding(), removeSignalHandlers, readinessController, logger,
    };
    startingChild = childState;
    try {
      const child = await childReady;
      const exitResult = child.exited.then(outcome => {
        childState.exited = true;
        childState.exitedAt = Date.now();
        childState.unexpectedExit = !childState.stopRequested;
        return outcome;
      });
      const health = await Promise.race([
        waitForGateway({
          fetchImpl,
          url: `http://${endpoint.host}:${childPort}/api/gateway/health`,
          expectedPid: child.pid,
          signal: readinessController.signal,
        }),
        exitResult.then(({ code, signal, error }) => {
          if (error) throw error;
          throw new Error(
            `Gateway 就绪前退出: exit=${String(code)} signal=${String(signal)}`,
          );
        }),
      ]).finally(() => readinessController.abort());
      gatewayId = health.gatewayId;
      childState.instanceId = health.instanceId;
      logger.info(`Gateway 已就绪: ${endpoint.url}`);
      return childState;
    } catch (error) {
      const unexpected = childState.unexpectedExit ?? (!childState.stopRequested && !stopping);
      const failureOutcome = childState.exited ? await childState.closeResult : {};
      if (unexpected && restart) {
        await persistIncident(childState, failureOutcome, "restart_failed");
      } else if (unexpected && !failureOutcome.error && (failureOutcome.signal || failureOutcome.code)) {
        await persistIncident(childState, failureOutcome, failureOutcome.signal ? "signal" : "exit");
      }
      try { await stopGatewayChild(childState); }
      catch (cleanupError) { throw new AggregateError([error, cleanupError], "Gateway 启动及关闭均失败", { cause: error }); }
      throw error;
    } finally {
      if (startingChild === childState) startingChild = null;
    }
  };

  try {
    const handleHandoff = async (payload) => {
      if (publicListener === null) {
        throw new Error("直接监听公开端口的 Gateway 不支持 generation handoff");
      }
      if (currentChild === null) {
        throw new Error("Gateway supervisor 当前没有 active generation");
      }
      const pendingEnvironment = buildGatewayPendingEnvironment(
        activeEnvironment,
        payload,
      );
      let replacement;
      try {
        replacement = await startChild(pendingEnvironment, {
          installSignalHandlers: false,
          restart: true,
        });
      } catch (error) {
        logger.warning(
          `Gateway pending generation handoff 失败，继续使用旧 active: ${String(error)}`,
        );
        return { accepted: false, error: String(error) };
      }
      const previous = currentChild;
      previous.removeSignalHandlers();
      replacement.removeSignalHandlers = installSignalForwarding(
        stopChildren,
        processObject,
      );
      publicListener.setTarget({
        host: endpoint.host,
        port: replacement.childPort,
      });
      currentChild = replacement;
      await stopGatewayChild(previous);
      return {
        accepted: true,
        target_generation: payload.target_generation,
      };
    };

    control =
      controlAddress === null
        ? null
        : createGatewaySupervisorControl({
            address: controlAddress,
            onRuntimeLogging,
            onNpmUpdate,
            async onConnect(payload) {
              if (!launcherInstance || payload.pid !== launcherInstance.pid || payload.launcher_token !== launcherInstance.token) {
                throw new Error("连接请求的 Launcher 实例身份不匹配");
              }
              await startupFinished.promise;
              if (stopping || currentChild === null || currentChild.exited) {
                throw new Error("Launcher 未就绪或正在停止，请检查启动日志");
              }
              return { pid: launcherInstance.pid, version: runtime.version, url: endpoint.url };
            },
            async onStop(payload) {
              if (typeof authorizeStop !== "function") throw new Error("Launcher 未提供停止授权入口");
              authorizeStop(payload);
              if (payload.require_idle === true && !stopping) {
                if (!gatewayOwnsPublicPort || currentChild === null || currentChild.exited) {
                  return { accepted: false, pid: process.pid, error: "未就绪或开发中的 Gateway 无法应用组件更新" };
                }
                const child = currentChild;
                const check = (async () => {
                  const response = await fetchImpl(`http://${endpoint.host}:${child.childPort}/api/gateway/internal/installation-update/stop-when-idle`, {
                    method: "POST", headers: { "X-Local-Token": payload.token },
                    signal: AbortSignal.timeout(40_000), redirect: "error",
                  });
                  if (!response.ok) {
                    const error = `Gateway 排空检查失败 (${response.status}): ${await response.text()}`;
                    if ([401, 403, 404, 405].includes(response.status)) return { accepted: false, pid: process.pid, error };
                    throw new Error(error);
                  }
                  const ready = (await response.json()).data;
                  if (ready === false) return { accepted: false, blocked: true, pid: process.pid };
                  if (ready !== true) throw new Error("Gateway 未返回有效的排空回执");
                  child.updateStopAccepted = true;
                  child.stopRequested = true;
                  return null;
                })();
                child.updateStopCheck = check;
                try {
                  const blocked = await check;
                  if (blocked) return blocked;
                } finally {
                  if (child.updateStopCheck === check) child.updateStopCheck = null;
                }
              }
              // 同时关闭在途候选和 active，不等待候选180秒就绪期限；初始启动也可锁定停止意图。
              // 等实际退出结果，不能让 Launcher PID 消失掩盖 Gateway 非零退出或强制回收。
              const { code, signal, error } = await stopChildren() ?? { code: 0, signal: null };
              if (error) throw error;
              if (code !== 0 || signal !== null) {
                throw new Error(`Gateway 未正常退出: exit=${String(code)} signal=${String(signal)}，请检查服务日志`);
              }
              return { accepted: true, pid: process.pid };
            },
            onHandoff(payload) {
              if (stopping) throw new Error("Gateway supervisor 正在停止，不再接受交接");
              handoffChain = handoffChain.then(
                () => handleHandoff(payload),
                () => handleHandoff(payload),
              );
              return handoffChain;
            },
          });
    if (control !== null) await control.listen();

    const startup = gatewayStartupContract(environment);
    let initialChild;
    try {
      initialChild = await startChild(environment, { restart: startup.loadedSource === "pending" });
    } catch (error) {
      if (stopping) return 0;
      if (startup.loadedSource !== "pending") throw error;
      logger.warning(
        `Gateway pending generation 未就绪，回退 active snapshot: ${String(error)}`,
      );
      try {
        initialChild = await startChild(activeEnvironment, { restart: true });
      } catch (fallbackError) {
        throw new Error(
          `Gateway pending 启动失败，且 active fallback 也失败: ${String(fallbackError)}`,
          { cause: fallbackError },
        );
      }
    }
    currentChild = initialChild;
    if (publicListener !== null) {
      publicListener.setTarget({ host: endpoint.host, port: initialChild.childPort });
    }
    startupFinished.resolve();
    onReady?.(endpoint.url);
    if (openBrowser) {
      // 客户端只有连接归属；桌面关闭或无法打开，都不停止已经就绪的后台。
      void openGatewayClient({ runtime, environment, url: endpoint.url, logger, spawnImpl })
        .catch(error => logger.error(`无法打开桌面，后台仍运行于 ${endpoint.url}: ${String(error)}`));
    }

    while (true) {
      const observedChild = currentChild;
      if (observedChild === null) {
        throw new Error("Gateway supervisor active generation 丢失");
      }
      const { code, signal, error } = await Promise.race([
        observedChild.closeResult, stopFailure.then(error => { throw error; }),
      ]);
      observedChild.removeOutputForwarding();
      observedChild.removeSignalHandlers();
      await observedChild.updateStopCheck?.catch(() => {});
      if (observedChild.unexpectedExit && !observedChild.updateStopAccepted && !error && (signal !== null || code !== 0)) {
        await persistIncident(observedChild, { code, signal }, signal !== null ? "signal" : "exit");
      }
      if (currentChild !== observedChild) continue;
      if (error) throw error;
      if (!stopping && onNpmUpdate) throw new Error(`Gateway 意外退出: exit=${code} signal=${signal}`);
      return signal ? 128 : typeof code === "number" ? code : 1;
    }
  } finally {
    startupFinished.resolve();
    const failures = [];
    for (const cleanup of [
      () => stopChildren(),
      () => control?.close(),
      () => publicListener?.close(),
    ]) {
      try { await cleanup(); }
      catch (error) { if (!failures.includes(error)) failures.push(error); }
    }
    if (failures.length === 1) throw failures[0];
    if (failures.length > 1) throw new AggregateError(failures, "Gateway 停止及资源释放失败", { cause: failures[0] });
  }
}
