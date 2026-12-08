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

function delay(milliseconds) {
  return new Promise((resolve) => setTimeout(resolve, milliseconds));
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
  boxteamHome,
  targetLock,
  pid,
  timeoutMs,
  readLockImpl,
  removeLockImpl,
  isAliveImpl,
  sleepImpl,
  nowImpl,
}) {
  const deadlineMonotonicMs = nowImpl() + timeoutMs;
  while (true) {
    const currentLock = readLockImpl(boxteamHome);
    if (!isAliveImpl(pid)) {
      if (lockHasTargetToken(currentLock, targetLock)) {
        removeLockImpl(boxteamHome, targetLock.value.token);
      }
      return true;
    }
    if (currentLock !== null && !lockHasTargetToken(currentLock, targetLock)) {
      throw new Error("停止 Launcher 期间锁被其它实例替换");
    }
    const remainingMs = deadlineMonotonicMs - nowImpl();
    if (remainingMs <= 0) return false;
    await sleepImpl(Math.min(STOP_POLL_INTERVAL_MS, remainingMs));
  }
}

export async function requestLauncherStop({ boxteamHome, targetLock }) {
  const token = readFileSync(path.join(boxteamHome, "state", "gateway", "credentials", "local-token"), "utf8").trim();
  const response = await requestGatewaySupervisorControl({
    address: gatewaySupervisorControlAddress(boxteamHome),
    timeoutMs: 5_000,
    payload: { operation: "stop", token, pid: targetLock.value.pid, launcher_token: targetLock.value.token },
  });
  if (!response.handled || response.data?.accepted !== true || response.data?.pid !== targetLock.value.pid) {
    throw new Error("Launcher 未确认停止请求；保留原实例锁，请检查控制通道");
  }
}

export async function stopLauncher({
  boxteamHome,
  expectedToken,
  readLockImpl = readLauncherLock,
  removeLockImpl = removeLauncherLock,
  isAliveImpl = processIsAlive,
  killImpl = process.kill,
  platform = process.platform,
  requestStopImpl = requestLauncherStop,
  sleepImpl = delay,
  nowImpl = performance.now.bind(performance),
  timeoutMs = DEFAULT_STOP_TIMEOUT_MS,
  forceTimeoutMs = DEFAULT_FORCE_STOP_TIMEOUT_MS,
  allowForce = true,
} = {}) {
  const targetLock = readLockImpl(boxteamHome);
  if (targetLock === null) return Object.freeze({ status: "not-running" });
  if (expectedToken !== undefined && targetLock.value.token !== expectedToken) {
    throw new Error("升级预检后 Launcher 已被其它实例替换，保留当前实例");
  }

  const pid = validateLauncherPid(targetLock);
  if (!isAliveImpl(pid)) {
    removeLockImpl(boxteamHome, targetLock.value.token);
    return Object.freeze({ status: "stale-lock-removed", pid });
  }

  try {
    if (platform === "win32") await requestStopImpl({ boxteamHome, targetLock });
    else killImpl(pid, "SIGTERM");
  } catch (error) {
    if (platform === "win32" || error?.code !== "ESRCH") throw error;
    removeLockImpl(boxteamHome, targetLock.value.token);
    return Object.freeze({ status: "stopped", pid });
  }

  const stoppedGracefully = await waitForLauncherStop({
    boxteamHome,
    targetLock,
    pid,
    timeoutMs,
    readLockImpl,
    removeLockImpl,
    isAliveImpl,
    sleepImpl,
    nowImpl,
  });
  if (stoppedGracefully) {
    return Object.freeze({ status: "stopped", pid });
  }
  if (!allowForce) throw new Error(`Launcher 在 ${timeoutMs}ms 内未正常退出: pid=${String(pid)}`);

  try {
    killImpl(pid, "SIGKILL");
  } catch (error) {
    if (error?.code !== "ESRCH") throw error;
    removeLockImpl(boxteamHome, targetLock.value.token);
    return Object.freeze({ status: "force-stopped", pid });
  }
  const stoppedAfterKill = await waitForLauncherStop({
    boxteamHome,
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
