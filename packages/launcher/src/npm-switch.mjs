import { randomUUID } from "node:crypto";
import { spawn } from "node:child_process";
import { once } from "node:events";
import { mkdir, open, readFile, rename, rm, writeFile } from "node:fs/promises";
import path from "node:path";
import { initializeUserConfiguration } from "./config-bootstrap.mjs";
import { loadRuntimeManifest, assertRuntimeResources, resolveNodeExecutable } from "./configuration/runtime-manifest.mjs";
import {
  npmSwitchPath, processIsAlive, readLauncherLock, readNpmSwitch, withLauncherAdmission,
} from "./instance-lock.mjs";
import { LauncherStopRejected, stopLauncher } from "./stop.mjs";
import { LAUNCHER_STARTUP_TIMEOUT_MS } from "./gateway/client.mjs";
import { verifyInstalledWorkspace } from "./gateway/product-readiness.mjs";
import { discoverNpmComponentRelease, discoverRuntime } from "./configuration/runtime-discovery.mjs";
import { acceptNpmUpdate, enableNpmRelease, generationLocation, prepareRuntimeGeneration } from "./configuration/component-installation.mjs";
import { npmRegistry } from "./configuration/npm-registry.mjs";
import { scheduleComponentUpdate } from "./configuration/component-update-schedule.mjs";

const receiptPath = backyardHome => path.join(backyardHome, "installations", "last-workbench-update.json");

export async function readWorkbenchUpdate(backyardHome) {
  const receipt = await readFile(receiptPath(backyardHome), "utf8").then(JSON.parse, error => {
    if (error.code !== "ENOENT") throw error;
    return null;
  });
  if (!receipt) return null;
  const { pid, ...status } = receipt;
  return status.status === "running" && !processIsAlive(pid) ? { ...status, status: "failed" } : status;
}

export async function reportWorkbenchUpdate(backyardHome, operation, run) {
  const file = receiptPath(backyardHome);
  async function report(status) {
    const temporary = `${file}.${operation}`;
    await writeFile(temporary, JSON.stringify({ operation, pid: process.pid, ...status }), { mode: 0o600 });
    await rename(temporary, file);
  }
  await report({ status: "running" });
  try {
    const result = await run();
    await report({ status: result.status, version: result.prepared ?? result.running });
    return result;
  } catch (error) {
    await report({ status: "failed" });
    throw error;
  }
}

export async function startNpmUpdate({ backyardHome, environment, runtime }, operation) {
  const launcher = path.join(runtime.runtimeRoot, "launcher/bin/bkyd.mjs");
  const logPath = path.join(backyardHome, "installations", operation ? "last-workbench-update.log" : "last-npm-update.log");
  const workerEnvironment = { ...environment };
  // 执行当前运行时代的更新代码，选择与试启动仍绑定到固定 npm 入口。
  delete workerEnvironment.BACKYARD_RUNTIME_MANIFEST;
  delete workerEnvironment.BACKYARD_NPM_SWITCH_TOKEN;
  delete workerEnvironment.BACKYARD_RUNTIME_LOG_SINK;
  delete workerEnvironment.BACKYARD_SERVICE_LOG_CAPTURED;
  delete workerEnvironment.BACKYARD_WORKBENCH_UPDATE_OPERATION;
  if (operation) workerEnvironment.BACKYARD_WORKBENCH_UPDATE_OPERATION = operation;
  const log = await open(logPath, "w", 0o600);
  try {
    const child = spawn(runtime.nodeExecutable, [launcher, "update"], {
      env: workerEnvironment, detached: true, stdio: ["ignore", log.fd, log.fd],
    });
    const done = once(child, "exit").then(([code, signal]) => {
      if (code !== 0) throw new Error(`更新进程退出: ${signal ?? code}，见 ${logPath}`);
    });
    // 先交付实际启动结果，旧 Launcher 退出时无需等待负责换代的进程。
    void done.catch(() => {});
    await once(child, "spawn");
    child.unref();
    return { done };
  } finally {
    await log.close();
  }
}

export function scheduleNpmUpdate(options) {
  return scheduleComponentUpdate(async () => {
    await (await startNpmUpdate(options)).done;
  }, { onError: error => options.logger.error(`Linux 后台检查更新失败：${String(error)}`) });
}

export async function updateNpmRuntime({ backyardHome, entry, release, current, environment, onComponent }) {
  const { Lock, openLock } = await import("@lickle/lock");
  const guard = await openLock(path.join(backyardHome, "installations", "npm-update.lock"), Lock.Exclusive, { timeout: 5_000 });
  let directory;
  try {
    const running = readLauncherLock(backyardHome)?.value;
    if (!running || !processIsAlive(running.pid) || running.npm_entry !== entry ||
        running.manifest_path !== path.join(generationLocation(backyardHome, current), "runtime-manifest.json")) {
      throw new Error("当前实例与此 npm 入口的启用版本不一致，请先从该入口启动或显式重启");
    }
    // 同一更新锁内复用暂存位置，下次检查会清理异常退出留下的包。
    directory = path.join(backyardHome, "installations", ".npm-update");
    await rm(directory, { recursive: true, force: true });
    await mkdir(directory, { mode: 0o700 });
    const node = resolveNodeExecutable(loadRuntimeManifest(running.manifest_path));
    const registry = npmRegistry({ node, directory, environment });
    const candidate = await registry.candidate(release, current);
    if (!candidate) return { status: "current", target: release.target, running: running.version };
    const update = await acceptNpmUpdate({ backyardHome, entry, release, current, candidate: candidate.release, indexBytes: candidate.indexBytes });
    if (!update) return { status: "current", target: release.target, running: running.version };
    const root = await prepareRuntimeGeneration({
      backyardHome, release: candidate.release, pin: true, onComponent,
      readArchive: (component) => registry.component(release.target, component, release.edition),
    });
    const targetEnvironment = { ...environment, BACKYARD_NPM_ENTRY: entry, BACKYARD_RUNTIME_MANIFEST: path.join(root, "runtime-manifest.json") };
    const runtime = discoverRuntime({ environment: targetEnvironment });
    if (runtime.version !== candidate.release.version || runtime.distribution !== "npm" || runtime.edition !== (release.edition ?? "stable")) {
      throw new Error("发布的运行时代与渠道目标不一致");
    }
    const url = await switchNpmRuntime(runtime, backyardHome, targetEnvironment, {
      expectedToken: running.token,
      async assertCandidate() {
        if (discoverNpmComponentRelease(release.version, release.edition, entry).manifest_sha256 !== release.manifest_sha256) {
          throw new Error("准备渠道候选期间 npm 安装已变化，请重新检查");
        }
        await update.assertCurrent();
      },
      commitEnabled: () => enableNpmRelease(backyardHome, entry, release, candidate.release),
    });
    return url ? { status: "updated", target: release.target, running: runtime.version, url }
      : { status: "blocked", target: release.target, running: running.version, prepared: runtime.version };
  } finally {
    try { if (directory) await rm(directory, { recursive: true, force: true }); }
    finally { await guard.drop(); }
  }
}
async function previewRuntimeMigration(runtime, environment, processRuntimeRoot) {
  const preview = await initializeUserConfiguration({ runtime, environment, processRuntimeRoot, args: ["migrate", "--preview"] });
  const report = JSON.parse(preview.output);
  if (report.read_only !== true || typeof report.upgrade_required !== "boolean") {
    throw new Error(`目标 ${runtime.version} 返回无效的数据迁移预检：${preview.output}`);
  }
  return report.upgrade_required;
}

function startGeneration(runtime, environment, token) {
  const launcher = path.join(runtime.runtimeRoot, "launcher/bin/bkyd.mjs");
  const child = spawn(resolveNodeExecutable(runtime), [
    launcher, "start", "--no-open",
  ], { env: { ...environment, BACKYARD_NPM_SWITCH_TOKEN: token, BACKYARD_RUNTIME_MANIFEST: runtime.manifestPath },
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

async function confirmGeneration(startup, runtime, backyardHome) {
  const url = await startup.ready;
  const instance = readLauncherLock(backyardHome)?.value;
  if (instance?.pid !== startup.child.pid || instance.manifest_path !== runtime.manifestPath) {
    throw new Error("Launcher 就绪回执与目标运行时代不匹配");
  }
  await verifyInstalledWorkspace(url);
  if (!processIsAlive(instance.pid) || readLauncherLock(backyardHome)?.value.token !== instance.token) {
    throw new Error("工作台初始化期间目标 Launcher 已退出或被替换");
  }
  startup.child.unref();
  return url;
}

export async function switchNpmRuntime(runtime, backyardHome, environment, {
  expectedToken, assertCandidate, commitEnabled,
} = {}) {
  const file = npmSwitchPath(backyardHome);
  const owner = environment.BACKYARD_NPM_ENTRY;
  const token = randomUUID();
  const current = await withLauncherAdmission(backyardHome, async () => {
    if (readNpmSwitch(backyardHome)) throw new Error(`已有未结清的 npm 切换：${file}`);
    const old = readLauncherLock(backyardHome)?.value;
    const running = old && processIsAlive(old.pid);
    if (expectedToken !== undefined && (!running || old.token !== expectedToken)) {
      throw new Error("准备渠道候选期间运行实例已变化，请重新检查");
    }
    if (running && old.npm_entry !== owner) {
      throw new Error(`当前实例由另一 npm 入口启动：${old.npm_entry ?? old.manifest_path}`);
    }
    if (!running) return null;
    const oldRuntime = loadRuntimeManifest(old.manifest_path);
    assertRuntimeResources(oldRuntime);
    await previewRuntimeMigration(runtime, environment);
    await assertCandidate?.();
    const transaction = {
      token, pid: process.pid, from: oldRuntime.manifestPath, to: runtime.manifestPath,
      from_pid: old.pid, npm_entry: owner,
    };
    await writeFile(file, JSON.stringify(transaction), { flag: "wx", mode: 0o600 });
    return { old, oldRuntime, transaction };
  });
  if (!current) return null;
  try {
    const stopped = await stopLauncher({
      backyardHome, expectedToken: current.old.token, requireIdle: expectedToken !== undefined,
    });
    if (stopped.status === "blocked") {
      await rm(file);
      return null;
    }
  } catch (error) {
    if (error instanceof LauncherStopRejected ||
        (expectedToken === undefined && readLauncherLock(backyardHome)?.value.token === current.old.token &&
          processIsAlive(current.old.pid))) {
      await rm(file);
    }
    throw error;
  }
  let target;
  let url;
  let migrationStarted = false;
  try {
    if (await previewRuntimeMigration(runtime, environment)) {
      // 候选启动由配置及 SQLite owner 执行备份和迁移。进入这一阶段后，
      // 旧程序不能在迁移结算前重新取得这些数据的写入权。
      const staged = `${file}.${token}`;
      await writeFile(staged, JSON.stringify({ ...current.transaction, migration_started: true }), { flag: "wx", mode: 0o600 });
      await rename(staged, file);
      migrationStarted = true;
    }
    target = startGeneration(runtime, environment, token);
    url = await confirmGeneration(target, runtime, backyardHome);
    await commitEnabled?.();
  } catch (error) {
    try {
      const active = readLauncherLock(backyardHome)?.value;
      if (active && active.pid === target?.child.pid && active.manifest_path === runtime.manifestPath) {
        await stopLauncher({ backyardHome, expectedToken: active.token });
      }
      if (target?.child.pid && target.child.exitCode === null && target.child.signalCode === null) {
        await once(target.child, "exit", { signal: AbortSignal.timeout(5_000) });
      }
      if (migrationStarted) {
        throw new Error("数据迁移可能已开始，须由数据 owner 结算迁移事务后再启动");
      }
      // 恢复预检使用当前 Launcher 的监督器，目标 Python 和配置源码仍来自原代。
      if (await previewRuntimeMigration(current.oldRuntime, environment, runtime.applicationRoot)) {
        throw new Error("原运行时代仍需数据维护，保留两代及切换记录");
      }
      const recovery = startGeneration(current.oldRuntime, environment, token);
      await confirmGeneration(recovery, current.oldRuntime, backyardHome);
      await rm(file);
    } catch (recoveryError) {
      throw new AggregateError([error, recoveryError], `切换和恢复未结清，保留两代与记录 ${file}`);
    }
    throw new Error(`目标 ${runtime.version} 启动失败，已恢复 ${current.oldRuntime.version}`, { cause: error });
  }
  await rm(file);
  return url;
}
