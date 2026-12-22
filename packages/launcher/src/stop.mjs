import { readFileSync } from "node:fs";
import path from "node:path";
import { gatewaySupervisorControlAddress, requestGatewaySupervisorControl } from "./gateway/control-channel.mjs";
import {
  processIsAlive,
  readLauncherLock,
  removeLauncherLock,
} from "./instance-lock.mjs";
import { GATEWAY_SHUTDOWN_TIMEOUT_MS } from "./gateway/supervisor.mjs";

export const DEFAULT_STOP_TIMEOUT_MS = GATEWAY_SHUTDOWN_TIMEOUT_MS + 10_000;
export const DEFAULT_FORCE_STOP_TIMEOUT_MS = 5_000;
const STOP_POLL_INTERVAL_MS = 100;
const WINDOWS_LOCK_DELETE_SETTLE_MS = 250;

export class LauncherStopRejected extends Error {}

function delay(milliseconds) {
  return new Promise((resolve) => setTimeout(resolve, milliseconds));
}

function isLinuxZombie(pid) {
  try {
    const stat = readFileSync(`/proc/${pid}/stat`, "utf8");
    // comm 可含空格或括号；状态位在最后一个右括号之后。
    return stat[stat.lastIndexOf(") ") + 2] === "Z";
  } catch (error) {
    // procfs 不可见或 PID 刚被回收时，仍沿原探针判断，不凭读失败确认退出。
    if (["ENOENT", "ESRCH", "EACCES", "EPERM"].includes(error?.code)) return false;
    throw error;
  }
}

function lockHasTargetToken(current, target) {
  return current?.value?.token === target.value?.token;
}

function validateLauncherPid(lock) {
  const pid = lock?.value?.pid;
  if (!Number.isInteger(pid) || pid <= 0) {
    throw new Error(`Launcher 锁中的 pid 无效: ${String(pid)}`);
  }
  return pid;
}

async function waitForLauncherStop({
  backyardHome,
  targetLock,
  pid,
  timeoutMs,
  readLockImpl,
  removeLockImpl,
  isAliveImpl,
  sleepImpl,
  nowImpl,
  pollIntervalMs = STOP_POLL_INTERVAL_MS,
  waitForWindowsLockDelete = false,
}) {
  const deadlineMonotonicMs = nowImpl() + timeoutMs;
  let lockReadDeadline;
  while (true) {
    let currentLock;
    try {
      currentLock = readLockImpl(backyardHome);
      lockReadDeadline = undefined;
    } catch (error) {
      // Windows 在锁文件等待删除时可能返回 EPERM。只在已发出停止请求后短暂复读。
      if (!waitForWindowsLockDelete || error?.cause?.code !== "EPERM") throw error;
      const now = nowImpl();
      lockReadDeadline ??= Math.min(deadlineMonotonicMs, now + WINDOWS_LOCK_DELETE_SETTLE_MS);
      if (now >= lockReadDeadline) throw error;
      await sleepImpl(Math.min(pollIntervalMs, lockReadDeadline - now));
      continue;
    }
    if (!isAliveImpl(pid)) {
      if (lockHasTargetToken(currentLock, targetLock)) {
        removeLockImpl(backyardHome, targetLock.value.token);
      }
      return true;
    }
    if (currentLock !== null && !lockHasTargetToken(currentLock, targetLock)) {
      throw new Error("停止 Launcher 期间锁被其它实例替换");
    }
    const remainingMs = deadlineMonotonicMs - nowImpl();
    if (remainingMs <= 0) return false;
    await sleepImpl(Math.min(pollIntervalMs, remainingMs));
  }
}

export async function requestLauncherStop({ backyardHome, targetLock, timeoutMs = DEFAULT_STOP_TIMEOUT_MS, requireIdle = false }) {
  const token = readFileSync(path.join(backyardHome, "state", "gateway", "credentials", "local-token"), "utf8").trim();
  const response = await requestGatewaySupervisorControl({
    address: gatewaySupervisorControlAddress(backyardHome),
    timeoutMs,
    payload: { operation: "stop", token, pid: targetLock.value.pid, launcher_token: targetLock.value.token,
      ...(requireIdle && { require_idle: true }) },
  });
  if (requireIdle && response.handled && response.data?.blocked === true && response.data.pid === targetLock.value.pid) {
    return false;
  }
  if (requireIdle && response.handled && response.data?.accepted === false &&
      response.data.pid === targetLock.value.pid && typeof response.data.error === "string") {
    throw new LauncherStopRejected(response.data.error);
  }
  if (!response.handled || response.data?.accepted !== true || response.data?.pid !== targetLock.value.pid) {
    throw new Error("Launcher 未返回 Gateway 正常退出结果；请检查控制通道");
  }
  return true;
}

export async function stopLauncher({
  backyardHome,
  expectedToken,
  requireIdle = false,
  readLockImpl = readLauncherLock,
  removeLockImpl = removeLauncherLock,
  platform = process.platform,
  // Linux 的 kill(pid, 0) 也接受尚未被父进程 wait 的已退出进程。
  isAliveImpl = (pid) => processIsAlive(pid) && (platform !== "linux" || !isLinuxZombie(pid)),
  killImpl = process.kill,
  requestStopImpl,
  sleepImpl = delay,
  nowImpl = performance.now.bind(performance),
  timeoutMs = DEFAULT_STOP_TIMEOUT_MS + (requireIdle ? 40_000 : 0),
  forceTimeoutMs = DEFAULT_FORCE_STOP_TIMEOUT_MS,
  allowForce = !requireIdle,
} = {}) {
  const targetLock = readLockImpl(backyardHome);
  if (targetLock === null) return Object.freeze({ status: "not-running" });
  if (expectedToken !== undefined && targetLock.value.token !== expectedToken) {
    throw new Error("升级预检后 Launcher 已被其它实例替换，保留当前实例");
  }

  const pid = validateLauncherPid(targetLock);
  if (!isAliveImpl(pid)) {
    removeLockImpl(backyardHome, targetLock.value.token);
    return Object.freeze({ status: "stale-lock-removed", pid });
  }

  const stopDeadline = nowImpl() + timeoutMs;
  const useControl = requestStopImpl || requireIdle || platform === "win32";
  try {
    if (useControl) {
      const accepted = await (requestStopImpl ?? requestLauncherStop)({ backyardHome, targetLock, timeoutMs,
        ...(requireIdle && { requireIdle }) });
      if (accepted === false) return Object.freeze({ status: "blocked", pid });
    } else killImpl(pid, "SIGTERM");
  } catch (error) {
    if (useControl || error?.code !== "ESRCH") throw error;
    removeLockImpl(backyardHome, targetLock.value.token);
    return Object.freeze({ status: "stopped", pid });
  }

  const stoppedGracefully = await waitForLauncherStop({
    backyardHome,
    targetLock,
    pid,
    timeoutMs: Math.max(0, stopDeadline - nowImpl()),
    readLockImpl,
    removeLockImpl,
    isAliveImpl,
    sleepImpl,
    nowImpl,
    // Windows 的控制回执已等完 Gateway；短周期只用于最后的 Launcher 退出核实。
    pollIntervalMs: platform === "win32" ? 10 : STOP_POLL_INTERVAL_MS,
    waitForWindowsLockDelete: platform === "win32",
  });
  if (stoppedGracefully) {
    return Object.freeze({ status: "stopped", pid });
  }
  if (!allowForce) throw new Error(`Launcher 在 ${timeoutMs}ms 内未正常退出: pid=${String(pid)}`);

  try {
    killImpl(pid, "SIGKILL");
  } catch (error) {
    if (error?.code !== "ESRCH") throw error;
    removeLockImpl(backyardHome, targetLock.value.token);
    return Object.freeze({ status: "force-stopped", pid });
  }
  const stoppedAfterKill = await waitForLauncherStop({
    backyardHome,
    targetLock,
    pid,
    timeoutMs: forceTimeoutMs,
    readLockImpl,
    removeLockImpl,
    isAliveImpl,
    sleepImpl,
    nowImpl,
  });
  if (!stoppedAfterKill) {
    throw new Error(`Launcher 在 ${forceTimeoutMs}ms 内未退出: pid=${String(pid)}`);
  }
  return Object.freeze({ status: "force-stopped", pid });
}
