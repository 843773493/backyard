import { randomUUID } from "node:crypto";
import { spawn } from "node:child_process";
import { once } from "node:events";
import { rm, writeFile } from "node:fs/promises";
import path from "node:path";
import { initializeUserConfiguration } from "./config-bootstrap.mjs";
import { loadRuntimeManifest, assertRuntimeResources, resolveNodeExecutable } from "./configuration/runtime-manifest.mjs";
import {
  npmSwitchPath, processIsAlive, readLauncherLock, readNpmSwitch, withLauncherAdmission,
} from "./instance-lock.mjs";
import { stopLauncher } from "./stop.mjs";
import { LAUNCHER_STARTUP_TIMEOUT_MS } from "./gateway/client.mjs";
import { verifyInstalledWorkspace } from "./gateway/product-readiness.mjs";

async function assertRuntimeCanSwitch(runtime, environment, processRuntimeRoot) {
  const preview = await initializeUserConfiguration({ runtime, environment, processRuntimeRoot, args: ["--preview"] });
  const report = JSON.parse(preview.output);
  if (report.read_only !== true || report.upgrade_required !== false) {
    throw new Error(`目标 ${runtime.version} 需要先完成显式数据维护：${preview.output}`);
  }
}

function startGeneration(runtime, environment, token) {
  const launcher = path.join(runtime.runtimeRoot, "launcher/bin/boxteam.mjs");
  const child = spawn(resolveNodeExecutable(runtime), [
    launcher, "start", "--no-open",
  ], { env: { ...environment, BOXTEAM_NPM_SWITCH_TOKEN: token, BOXTEAM_RUNTIME_MANIFEST: runtime.manifestPath },
    // 常驻进程写入 Launcher 日志，通过 IPC 回传本次启动结果。
    stdio: ["ignore", "ignore", "ignore", "ipc"], detached: true });
  let timer;
  const ready = new Promise((resolve, reject) => {
    timer = setTimeout(() => reject(new Error(`Launcher ${runtime.version} 就绪超时`)), LAUNCHER_STARTUP_TIMEOUT_MS);
    child.once("error", reject);
    child.once("exit", (code, signal) => reject(new Error(`Launcher ${runtime.version} 启动中退出: ${signal ?? code}`)));
    child.once("message", (result) => result.url ? resolve(result.url) : reject(new Error(result.error)));
  }).finally(() => clearTimeout(timer));
  return { child, ready };
}

async function confirmGeneration(startup, runtime, boxteamHome) {
  const url = await startup.ready;
  const instance = readLauncherLock(boxteamHome)?.value;
  if (instance?.pid !== startup.child.pid || instance.manifest_path !== runtime.manifestPath) {
    throw new Error("Launcher 就绪回执与目标运行时代不匹配");
  }
  await verifyInstalledWorkspace(url);
  if (!processIsAlive(instance.pid) || readLauncherLock(boxteamHome)?.value.token !== instance.token) {
    throw new Error("工作台初始化期间目标 Launcher 已退出或被替换");
  }
  startup.child.unref();
  return url;
}

export async function switchNpmRuntime(runtime, boxteamHome, environment) {
  const file = npmSwitchPath(boxteamHome);
  const owner = environment.BOXTEAM_NPM_ENTRY;
  const token = randomUUID();
  const current = await withLauncherAdmission(boxteamHome, async () => {
    if (readNpmSwitch(boxteamHome)) throw new Error(`已有未结清的 npm 切换：${file}`);
    const old = readLauncherLock(boxteamHome)?.value;
    const running = old && processIsAlive(old.pid);
    if (running && old.npm_entry !== owner) {
      throw new Error(`当前实例由另一 npm 入口启动：${old.npm_entry ?? old.manifest_path}`);
    }
    if (!running) return null;
    const oldRuntime = loadRuntimeManifest(old.manifest_path);
    assertRuntimeResources(oldRuntime);
    await assertRuntimeCanSwitch(runtime, environment);
    await writeFile(file, JSON.stringify({
      token, pid: process.pid, from: old.manifest_path, to: runtime.manifestPath, from_pid: old.pid, npm_entry: owner,
    }), { flag: "wx", mode: 0o600 });
    return { old, oldRuntime };
  });
  if (!current) return null;
  try {
    await stopLauncher({ boxteamHome, expectedToken: current.old.token });
  } catch (error) {
    if (readLauncherLock(boxteamHome)?.value.token === current.old.token && processIsAlive(current.old.pid)) {
      await rm(file);
    }
    throw error;
  }
  let target;
  try {
    target = startGeneration(runtime, environment, token);
    const url = await confirmGeneration(target, runtime, boxteamHome);
    await rm(file);
    return url;
  } catch (error) {
    try {
      const active = readLauncherLock(boxteamHome)?.value;
      if (active && active.pid === target?.child.pid && active.manifest_path === runtime.manifestPath) {
        await stopLauncher({ boxteamHome, expectedToken: active.token });
      }
      if (target?.child.pid && target.child.exitCode === null && target.child.signalCode === null) {
        await once(target.child, "exit", { signal: AbortSignal.timeout(5_000) });
      }
      // 恢复预检使用当前 Launcher 的监督器，目标 Python 和配置源码仍来自原代。
      await assertRuntimeCanSwitch(current.oldRuntime, environment, runtime.applicationRoot);
      const recovery = startGeneration(current.oldRuntime, environment, token);
      await confirmGeneration(recovery, current.oldRuntime, boxteamHome);
      await rm(file);
    } catch (recoveryError) {
      throw new AggregateError([error, recoveryError], `切换和恢复未结清，保留两代与记录 ${file}`);
    }
    throw new Error(`目标 ${runtime.version} 启动失败，已恢复 ${current.oldRuntime.version}`, { cause: error });
  }
}
