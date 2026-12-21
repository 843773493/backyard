import path from "node:path";
import { existsSync, readFileSync, rmSync } from "node:fs";
import { GATEWAY_SHUTDOWN_TIMEOUT_MS } from "../../../packages/launcher/src/gateway/supervisor.mjs";
import { MANAGER_START_TIMEOUT_MS } from "./readiness.mjs";

import {
  developmentSystemdUnitName,
  resolveDevelopmentLayout,
} from "./environment.mjs";

const FORWARDED_ENVIRONMENT_NAMES = Object.freeze([
  "HOME",
  "PATH",
  "BACKYARD_DEFAULT_USER_WORKSPACE_ROOT",
  "BACKYARD_PYTHON_BIN",
  "NODE_BIN",
  "BACKYARD_INSTALL_DEVELOPMENT_ASSETS",
  "BACKYARD_DEV_LISTEN_HOST",
]);
const STATUS_GATEWAY_OBSERVATION_TIMEOUT_MS = 2_000;

function normalizeLocalOnly(environment) {
  const value = environment.BACKYARD_DEV_LOCAL_ONLY?.trim() || "1";
  if (!new Set(["0", "1"]).has(value)) {
    throw new Error(
      `BACKYARD_DEV_LOCAL_ONLY 只允许 0 或 1，实际为 ${value}`,
    );
  }
  return value;
}

export function buildTransientDevelopmentUnit({
  environment = process.env,
  cwd = process.cwd(),
  bunExecutable = process.execPath,
  args = [],
} = {}) {
  const layout = resolveDevelopmentLayout({ environment, cwd, args });
  const unitName = developmentSystemdUnitName(layout);
  const serviceName = `${unitName}.service`;
  const readyFile = path.join(
    layout.backyardHome,
    "state",
    "development-ready.json",
  );
  const serviceEnvironment = {
    BACKYARD_PROJECT_ROOT: layout.projectRoot,
    BACKYARD_FRONTEND_ROOT: layout.frontendRoot,
    BACKYARD_HOME: layout.backyardHome,
    BACKYARD_RUNTIME_ACCOUNTING_UNIT: serviceName,
    BACKYARD_DEV_PORT_OFFSET: String(layout.portOffset),
    BACKYARD_DEV_LOCAL_ONLY: normalizeLocalOnly(environment),
    BACKYARD_DEV_READY_FILE: readyFile,
  };
  for (const name of FORWARDED_ENVIRONMENT_NAMES) {
    const value = environment[name]?.trim();
    if (value) serviceEnvironment[name] = value;
  }
  const command = [
    path.resolve(bunExecutable),
    path.join(layout.frontendRoot, "scripts", "launch", "development", "services.mjs"),
  ];
  const systemdRunArguments = [
    "--user",
    "--collect",
    `--unit=${unitName}`,
    `--description=Backyard transient development stack (${layout.projectRoot})`,
    "--service-type=exec",
    "--property=Restart=no",
    // SIGTERM 只交给 manager，让各 owner 先关闭自己的进程；超时才回收整个 cgroup。
    "--property=KillMode=mixed",
    "--property=MemoryAccounting=yes",
    "--property=CPUAccounting=yes",
    `--property=TimeoutStopSec=${GATEWAY_SHUTDOWN_TIMEOUT_MS / 1000 + 30}`,
    `--working-directory=${layout.frontendRoot}`,
    ...Object.entries(serviceEnvironment).map(
      ([name, value]) => `--setenv=${name}=${value}`,
    ),
    "--",
    ...command,
  ];
  return {
    layout,
    unitName,
    serviceName,
    serviceEnvironment,
    readyFile,
    systemdRunArguments,
    frontendUrl: `http://127.0.0.1:${layout.ports.frontend}`,
    gatewayHealthUrl: `http://127.0.0.1:${layout.ports.gateway}/api/gateway/health`,
  };
}

function runCommand(command, args, { allowFailure = false } = {}) {
  const result = Bun.spawnSync([command, ...args], {
    cwd: process.cwd(),
    env: process.env,
    stdout: "pipe",
    stderr: "pipe",
  });
  const stdout = result.stdout.toString().trim();
  const stderr = result.stderr.toString().trim();
  const signalCode = result.signalCode ?? null;
  if (!allowFailure && (result.exitCode !== 0 || signalCode !== null)) {
    throw new Error(
      `${command} ${args.join(" ")} 失败: exit=${String(result.exitCode)} signal=${
        signalCode === null ? "none" : String(signalCode)
      }${stderr ? `\n${stderr}` : ""}`,
    );
  }
  return { exitCode: result.exitCode, signalCode, stdout, stderr };
}

export function readUnitState(serviceName, run = runCommand) {
  const args = [
    "--user",
    "show",
    serviceName,
    "--property=LoadState",
    "--property=ActiveState",
    "--property=SubState",
    "--property=MainPID",
    "--no-pager",
  ];
  const result = run("systemctl", args, { allowFailure: true });
  const values = Object.fromEntries(
    result.stdout
      .split("\n")
      .map((line) => line.split("=", 2))
      .filter(([name, value]) => name && value !== undefined),
  );
  if (result.exitCode !== 0 || result.signalCode !== null) {
    if (
      Number.isInteger(result.exitCode) &&
      result.exitCode !== 0 &&
      result.signalCode === null &&
      values.LoadState === "not-found"
    ) {
      return { loadState: "not-found", activeState: "inactive", subState: "dead" };
    }
    throw new Error(
      `systemctl ${args.join(" ")} 读取状态失败: unit=${serviceName} exit=${String(
        result.exitCode,
      )} signal=${result.signalCode === null ? "none" : String(result.signalCode)}${
        result.stderr ? `\n${result.stderr}` : ""
      }`,
    );
  }
  return {
    loadState: values.LoadState ?? "unknown",
    activeState: values.ActiveState ?? "unknown",
    subState: values.SubState ?? "unknown",
    mainPid: Number(values.MainPID ?? 0),
  };
}

function isManagerReady(unit, state) {
  if (!Number.isInteger(state.mainPid) || state.mainPid <= 0) return false;
  if (!existsSync(unit.readyFile)) return false;
  try {
    const payload = JSON.parse(readFileSync(unit.readyFile, "utf8"));
    return payload.pid === state.mainPid;
  } catch (error) {
    if (error instanceof SyntaxError) return false;
    throw error;
  }
}

export async function waitForGateway(unit, timeoutMs = MANAGER_START_TIMEOUT_MS) {
  const deadline = performance.now() + timeoutMs;
  let lastError = null;
  while (performance.now() < deadline) {
    const state = readUnitState(unit.serviceName);
    if (state.loadState === "not-found" || ["failed", "inactive", "deactivating"].includes(state.activeState)) {
      throw new Error(
        `${unit.serviceName} 就绪前已退出或被回收: load=${state.loadState} active=${state.activeState} sub=${state.subState}；查看日志: journalctl --user-unit=${unit.serviceName} -n 200 --no-pager`,
      );
    }
    if (!isManagerReady(unit, state)) {
      lastError ??= new Error(`manager 尚未就绪: load=${state.loadState} active=${state.activeState} sub=${state.subState}`);
      await Bun.sleep(Math.max(0, Math.min(250, Math.ceil(deadline - performance.now()))));
      continue;
    }
    const remainingMs = deadline - performance.now();
    if (remainingMs <= 0) break;
    const requestController = new AbortController();
    const requestTimer = setTimeout(
      () => requestController.abort(new Error("健康请求超过就绪期限")),
      Math.ceil(remainingMs),
    );
    let ready = false;
    try {
      const response = await fetch(unit.gatewayHealthUrl, {
        signal: requestController.signal,
      });
      await response.body?.cancel();
      if (performance.now() >= deadline) {
        lastError = new Error("健康响应超过就绪期限");
      } else if (response.ok) {
        const current = readUnitState(unit.serviceName);
        if (current.activeState !== "active" || current.mainPid !== state.mainPid || !isManagerReady(unit, current)) {
          throw new Error("健康请求结束时 development manager 已退出或更换");
        }
        if (performance.now() >= deadline) {
          lastError = new Error("健康响应超过就绪期限");
        } else {
          ready = true;
        }
      } else {
        lastError = new Error(`HTTP ${response.status} ${response.statusText}`);
      }
    } catch (error) {
      lastError = requestController.signal.aborted
        ? requestController.signal.reason
        : error;
    } finally {
      clearTimeout(requestTimer);
      // 即使响应正文已取消，也显式终止本次请求并释放底层传输。
      requestController.abort();
    }
    if (ready) return;
    await Bun.sleep(Math.max(0, Math.min(250, Math.ceil(deadline - performance.now()))));
  }
  throw new Error(
    `${unit.serviceName} 在 ${timeoutMs}ms 内未就绪: ${
      lastError instanceof Error ? lastError.message : String(lastError)
    }；查看日志: journalctl --user-unit=${unit.serviceName} -n 200 --no-pager`,
    { cause: lastError },
  );
}

async function start(unit) {
  const current = readUnitState(unit.serviceName);
  if (current.activeState === "active" || current.activeState === "activating") {
    await waitForGateway(unit);
    process.stdout.write(
      `[dev-systemd] transient unit 已在运行: unit=${unit.serviceName} ` +
        `frontend_root=${unit.layout.frontendRoot} backend_root=${unit.layout.projectRoot} ` +
        `frontend=${unit.frontendUrl} backyard_home=${unit.layout.backyardHome}\n`,
    );
    return;
  }
  if (current.activeState === "failed") {
    runCommand("systemctl", ["--user", "reset-failed", unit.serviceName]);
  }
  rmSync(unit.readyFile, { force: true });
  const launched = runCommand("systemd-run", unit.systemdRunArguments);
  if (launched.stdout) process.stdout.write(`${launched.stdout}\n`);
  try {
    await waitForGateway(unit);
  } catch (error) {
    try { stop(unit); }
    catch (cleanup) { throw new AggregateError([error, cleanup], "开发实例启动与清理均失败", { cause: error }); }
    throw error;
  }
  process.stdout.write(
    `[dev-systemd] transient unit ready: unit=${unit.serviceName} ` +
      `frontend_root=${unit.layout.frontendRoot} backend_root=${unit.layout.projectRoot} ` +
      `frontend=${unit.frontendUrl} backyard_home=${unit.layout.backyardHome}\n`,
  );
}

function stop(unit) {
  const current = readUnitState(unit.serviceName);
  if (current.loadState === "not-found" || current.activeState === "inactive") {
    process.stdout.write(
      `[dev-systemd] transient unit 未运行: unit=${unit.serviceName}\n`,
    );
    return;
  }
  runCommand("systemctl", ["--user", "stop", unit.serviceName]);
  rmSync(unit.readyFile, { force: true });
  process.stdout.write(
    `[dev-systemd] transient unit 已停止: unit=${unit.serviceName}\n`,
  );
}

async function status(unit) {
  const state = readUnitState(unit.serviceName);
  const managerReady = isManagerReady(unit, state);
  let gatewayReady = false;
  if (managerReady && state.activeState === "active") {
    const deadline = performance.now() + STATUS_GATEWAY_OBSERVATION_TIMEOUT_MS;
    const requestController = new AbortController();
    const requestTimer = setTimeout(
      () => requestController.abort(),
      STATUS_GATEWAY_OBSERVATION_TIMEOUT_MS,
    );
    try {
      const response = await fetch(unit.gatewayHealthUrl, {
        signal: requestController.signal,
      });
      await response.body?.cancel();
      gatewayReady = response.ok && performance.now() < deadline;
    } catch {
      gatewayReady = false;
    } finally {
      clearTimeout(requestTimer);
      requestController.abort();
    }
  }
  process.stdout.write(
    `${JSON.stringify({
      unit: unit.serviceName,
      ...state,
      manager_ready: managerReady,
      gateway_ready: gatewayReady,
      frontend: unit.frontendUrl,
      frontend_root: unit.layout.frontendRoot,
      backend_root: unit.layout.projectRoot,
      backyard_home: unit.layout.backyardHome,
    })}\n`,
  );
  if (!gatewayReady) process.exitCode = 1;
}

export async function main(args = process.argv.slice(2)) {
  if (process.platform !== "linux") {
    throw new Error(
      "transient systemd 开发启动仅支持 Linux；跨平台请使用统一入口 bun run dev",
    );
  }
  const action = args[0] ?? "start";
  if (!new Set(["start", "stop", "status"]).has(action)) {
    throw new Error(`未知 dev systemd 操作: ${action}`);
  }
  const unit = buildTransientDevelopmentUnit({ args: args.slice(1) });
  if (action === "start") await start(unit);
  if (action === "stop") stop(unit);
  if (action === "status") await status(unit);
}

if (import.meta.main) {
  await main();
}
