import { spawn } from "node:child_process";
import { once } from "node:events";
import { setTimeout as sleep } from "node:timers/promises";
import open from "open";
import { gatewaySupervisorControlAddress, requestGatewaySupervisorControl } from "./control-channel.mjs";

export const LAUNCHER_STARTUP_TIMEOUT_MS = process.platform === "win32" ? 180_000 : 90_000;

export async function connectLauncher({ backyardHome, instance, timeoutMs = LAUNCHER_STARTUP_TIMEOUT_MS }) {
  const { readLauncherLock, processIsAlive } = await import("../instance-lock.mjs");
  const deadline = performance.now() + timeoutMs;
  while (performance.now() < deadline) {
    const current = readLauncherLock(backyardHome);
    if (current?.value.token !== instance.token || !processIsAlive(instance.pid)) {
      throw new Error(`等待连接时原 Launcher 已退出或被替换: home=${backyardHome} pid=${instance.pid}`);
    }
    const requestBudget = deadline - performance.now();
    if (requestBudget <= 0) break;
    const response = await requestGatewaySupervisorControl({
      address: gatewaySupervisorControlAddress(backyardHome),
      payload: { operation: "connect", pid: instance.pid, launcher_token: instance.token },
      timeoutMs: Math.ceil(requestBudget),
    });
    if (response.handled) {
      const { data } = response;
      if (data?.pid !== instance.pid || data.version !== instance.version || typeof data.url !== "string") {
        throw new Error("Launcher 返回的连接身份与实例登记不一致");
      }
      // 控制通道确认身份和就绪，不通过探测任意端口猜测后台归属。
      return data;
    }
    const remaining = deadline - performance.now();
    if (remaining > 0) await sleep(Math.min(100, Math.ceil(remaining)));
  }
  throw new Error(`Launcher 在 ${timeoutMs}ms 内未完成启动: home=${backyardHome} pid=${instance.pid}`);
}

export async function openGatewayClient({ runtime, environment, url, logger, spawnImpl = spawn }) {
  if (runtime.desktopExecutable) {
    const args = [`--gateway=${url}`];
    if (process.platform === "win32") args.push("--installed-tray");
    const child = spawnImpl(runtime.desktopExecutable, args, {
      // Windows 的隐藏启动标记也会隐藏 Electron 首次显示的主窗口。
      env: environment, stdio: "inherit", detached: true,
    });
    await once(child, "spawn");
    child.unref();
    return;
  }
  await openGatewayBrowser({ url, logger });
}

export async function openGatewayBrowser({ url, logger }) {
  if (typeof url !== "string" || url.length === 0) throw new TypeError("Gateway 浏览器 URL 必须是非空字符串");
  let result;
  try {
    const child = await open(url);
    // Windows 的 open 会等待启动器关闭后才交付 child。
    result = child.exitCode !== null || child.signalCode !== null
      ? [child.exitCode, child.signalCode] : await once(child, "close");
  } catch (error) {
    logger.warning(`无法自动打开浏览器（${String(error)}），请访问 ${url}`);
    return;
  }
  const [code, signal] = result;
  if (code !== 0 || signal !== null) {
    logger.warning(`无法自动打开浏览器（exit=${String(code)}, signal=${signal ?? "none"}），请访问 ${url}`);
  }
}
