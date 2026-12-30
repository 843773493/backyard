import { randomUUID } from "node:crypto";
import { spawn } from "node:child_process";
import { once } from "node:events";
import { mkdir, open, readFile, rm } from "node:fs/promises";
import path from "node:path";
import { watch } from "node:fs";
import { commitPackageDefaults, verifyUpgrade } from "./config-bootstrap.mjs";
import { verifyRollback } from "./rollback.mjs";
import { writeInstallationRecord } from "./configuration/installation-selection.mjs";
import { legacyCompletedNpmUpdate } from "./configuration/migrations/v1_json_to_v2_json.mjs";
import { COMPONENT_PROTOCOL, sha256 } from "./configuration/component-manifest.mjs";
import { loadRuntimeManifest, assertRuntimeResources, resolveNodeExecutable } from "./configuration/runtime-manifest.mjs";
import {
  npmSwitchPath, processIsAlive, readLauncherLock, readNpmSwitch, withLauncherAdmission,
} from "./instance-lock.mjs";
import { connectLauncher } from "./gateway/client.mjs";
import { LauncherStopRejected, stopLauncher } from "./stop.mjs";
import { LAUNCHER_STARTUP_TIMEOUT_MS } from "./gateway/client.mjs";
import { verifyMaintenance } from "./gateway/maintenance.mjs";
import { gatewayEndpoint } from "./gateway/supervisor.mjs";
import { discoverNpmComponentRelease, discoverRuntime } from "./configuration/runtime-discovery.mjs";
import { acceptNpmUpdate, verifyNpmGeneration, cleanRuntimeInstallations, enableNpmRelease, generationLocation, npmSelection, preparedGeneration, rejectNpmRelease, prepareRuntimeGeneration } from "./configuration/component-installation.mjs";
import { npmRegistry } from "./configuration/npm-registry.mjs";
import { scheduleComponentUpdate } from "./configuration/component-update-schedule.mjs";

export const cursorFor = snapshot => sha256(JSON.stringify(snapshot));
const receiptPath = backyardHome => path.join(backyardHome, "installations", "last-workbench-update.json");

export async function readWorkbenchUpdate(backyardHome, entry) {
  const receipt = await readFile(receiptPath(backyardHome), "utf8").then(JSON.parse, error => {
    if (error.code !== "ENOENT") throw error;
    return null;
  });
  // TODO：受支持的更新来源都写入带入口的回执后，移除旧 Workbench 的结算读取。
  if (receipt && !Object.hasOwn(receipt, "protocol") && !Object.hasOwn(receipt, "entry")) {
    const legacy = legacyCompletedNpmUpdate(receipt);
    if (!legacy) return null;
    const active = readLauncherLock(backyardHome)?.value;
    if (!active || active.npm_entry !== entry || active.version !== legacy.version) return null;
    const { current } = await npmSelection(backyardHome, entry);
    return current?.version === legacy.version && path.dirname(active.manifest_path) ===
      generationLocation(backyardHome, { target: "linux-x64", ...current }) ? legacy : null;
  }
  if (!receipt || receipt.entry !== entry) return null;
  if (receipt.protocol !== COMPONENT_PROTOCOL) throw new Error("安装更新回执协议不支持");
  const { pid, entry: _entry, protocol: _protocol, ...status } = receipt;
  if (status.status !== "running" || processIsAlive(pid)) return status;
  const state = await npmSelection(backyardHome, entry);
  return state.committed_operation === status.operation
    ? { ...status, status: "updated", stage: null, version: state.current.version }
    : { ...status, status: "failed", stage: null, error: "更新进程在提交前退出" };
}

async function reportWorkbenchUpdate(backyardHome, entry, operation, action, run) {
  const file = receiptPath(backyardHome);
  let receipt = { protocol: COMPONENT_PROTOCOL, entry, operation, action, pid: process.pid, status: "running", stage: "checking" };
  async function report(status) {
    receipt = { ...receipt, ...status };
    await writeInstallationRecord(file, receipt);
  }
  await report({});
  try {
    const result = await run(report);
    await report({ status: result.status, stage: null, version: result.prepared ?? result.running });
    return result;
  } catch (error) {
    const state = await npmSelection(backyardHome, entry);
    await report({ status: state.committed_operation === operation ? "updated" : "failed",
      stage: null, error: error.message.replace(/https?:\/\/[^\s]+/gi, "[registry]").slice(-1024) });
    throw error;
  }
}

// 仅按安装目录中的原子回执发布变更，多个客户端共享一次文件观察。
export function npmUpdateService(options) {
  const { backyardHome, environment, runtime, logger } = options;
  const entry = environment.BACKYARD_NPM_ENTRY;
  let running;
  let launching;
  let watcher;
  let source;
  const observers = new Set();
  const notify = () => {
    for (const resolve of observers) resolve();
    observers.clear();
  };
  let cancel;
  function schedule() {
    if (environment.BACKYARD_NPM_CHANNEL_FOLLOW !== "1" || cancel) return;
    cancel = scheduleComponentUpdate(async () => {
      await execute({ action: "start", automatic: true });
      await running;
    }, { onError: error => logger.error(`Linux 后台检查更新失败：${error}`) });
  }

  async function snapshot() {
    const [receipt, selection] = await Promise.all([readWorkbenchUpdate(backyardHome, entry), npmSelection(backyardHome, entry)]);
    source ??= npmRegistry({ node: runtime.nodeExecutable, directory: path.join(backyardHome, "installations"), environment })
      .origin().catch(error => {
        logger.error(`无法读取 npm registry，退出状态 ${error.code ?? "未知"}`);
        return null;
      });
    const previous = selection.current?.manifest_sha256 === path.basename(runtime.runtimeRoot) ? selection.previous : null;
    return {
      status: "idle", operation: null,
      ...receipt,
      source_url: await source, current_version: runtime.version, previous_version: previous?.version ?? null,
    };
  }
  async function execute(payload) {
    if (payload.action === "status") return snapshot();
    if (payload.action === "observe") {
      if (!watcher) {
        watcher = watch(path.dirname(receiptPath(backyardHome)), (_event, file) => {
          if (!file || file === path.basename(receiptPath(backyardHome))) notify();
        });
        watcher.on("error", error => { logger.error(String(error)); watcher.close(); watcher = null; notify(); });
      }
      const changed = Promise.withResolvers();
      observers.add(changed.resolve);
      const timer = setTimeout(changed.resolve, 15_000);
      timer.unref();
      try {
        const current = await snapshot();
        if (payload.cursor !== cursorFor(current)) return current;
        await changed.promise;
        return snapshot();
      } finally {
        clearTimeout(timer);
        observers.delete(changed.resolve);
      }
    }
    if (!["start", "rollback"].includes(payload.action)) throw new Error("未知 Linux 更新操作");
    if (launching) {
      if (launching.action !== payload.action || (launching.version ?? null) !== (payload.version ?? null)) throw new Error("另一项安装操作正在启动");
      if (payload.operation !== undefined && launching.operation !== undefined &&
          payload.operation !== launching.operation) throw new Error("安装状态已变化，请刷新");
      return launching.result;
    }
    const result = (async () => {
      const last = await snapshot();
      if (last.status === "running") {
        if (last.action !== payload.action ||
            (payload.action === "rollback" && payload.version !== last.previous_version)) throw new Error("另一项安装操作正在执行");
        return last;
      }
      if (payload.operation !== undefined && payload.operation !== last.operation) throw new Error("安装状态已变化，请刷新");
      if (payload.action === "rollback" && (!payload.version || payload.version !== last.previous_version)) {
        throw new Error("回退版本已变化，请刷新");
      }
      // 只向页面交付实际持有更新锁的进程写下的操作。CLI 可能在此时先一步取得锁。
      const { done } = await startNpmUpdate(options, last.operation, payload);
      running = done;
      void done.catch(error => logger.error(String(error))).finally(() => {
        if (running === done) running = undefined;
        notify();
      });
      const admitted = await Promise.race([
        execute({ action: "observe", cursor: cursorFor(last) }), done.then(snapshot),
      ]);
      if (admitted.operation === last.operation) throw new Error("更新进程尚未返回准入结果，请刷新状态");
      if (admitted.action !== payload.action) throw new Error("另一项安装操作已取得更新锁，请刷新状态");
      return admitted;
    })();
    launching = { action: payload.action, version: payload.version, operation: payload.operation, result };
    try { return await result; }
    finally { launching = null; }
  }
  return { execute, schedule, cursorFor, dispose() { cancel?.(); watcher?.close(); notify(); } };
}

async function startNpmUpdate({ backyardHome, environment, runtime }, previous, payload) {
  const launcher = path.join(runtime.runtimeRoot, "launcher/bin/bkyd.mjs");
  const logPath = path.join(backyardHome, "installations", "last-workbench-update.log");
  const workerEnvironment = { ...environment };
  // 执行当前运行时代的更新代码，选择与试启动仍绑定到固定 npm 入口。
  delete workerEnvironment.BACKYARD_RUNTIME_MANIFEST;
  delete workerEnvironment.BACKYARD_NPM_SWITCH_TOKEN;
  delete workerEnvironment.BACKYARD_RUNTIME_LOG_SINK;
  delete workerEnvironment.BACKYARD_SERVICE_LOG_CAPTURED;
  workerEnvironment.BACKYARD_EXPECTED_UPDATE_OPERATION = previous ?? "";
  if (payload.automatic) workerEnvironment.BACKYARD_SCHEDULED_UPDATE = "1";
  if (payload.action === "rollback") workerEnvironment.BACKYARD_ROLLBACK_VERSION = payload.version;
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

export async function updateNpmRuntime({ backyardHome, entry, release, current, environment, onComponent }) {
  const observed = await readWorkbenchUpdate(backyardHome, entry);
  if (observed?.status === "running") return observed;
  const { Lock, openLock } = await import("@lickle/lock");
  const guard = await openLock(path.join(backyardHome, "installations", "npm-update.lock"), Lock.Exclusive, { timeout: 5_000 });
  const operation = randomUUID();
  const expected = environment.BACKYARD_EXPECTED_UPDATE_OPERATION;
  const automatic = environment.BACKYARD_SCHEDULED_UPDATE === "1";
  const rollback = environment.BACKYARD_ROLLBACK_VERSION;
  delete environment.BACKYARD_EXPECTED_UPDATE_OPERATION;
  delete environment.BACKYARD_SCHEDULED_UPDATE;
  delete environment.BACKYARD_ROLLBACK_VERSION;
  let directory;
  try {
    const latest = await readWorkbenchUpdate(backyardHome, entry);
    if ((latest?.operation ?? "") !== (expected ?? observed?.operation ?? "")) {
      if (latest) return latest;
      throw new Error("安装状态已变化，请刷新");
    }
    const running = readLauncherLock(backyardHome)?.value;
    if (!running || !processIsAlive(running.pid) || running.npm_entry !== entry ||
        running.manifest_path !== path.join(generationLocation(backyardHome, current), "runtime-manifest.json")) {
      throw new Error("当前实例与此 npm 入口的启用版本不一致，请先从该入口启动或显式重启");
    }
    return await reportWorkbenchUpdate(backyardHome, entry, operation, rollback ? "rollback" : "start", async report => {
      if (rollback) {
        const { previous, current: enabled } = await npmSelection(backyardHome, entry);
        if (!previous || previous.version !== rollback || enabled?.manifest_sha256 !== current.manifest_sha256) {
          throw new Error("上一版不属于当前运行安装");
        }
        await report({ version: rollback, stage: "preparing" });
        const root = generationLocation(backyardHome, { ...release, ...previous });
        const runtime = discoverRuntime({ environment: { BACKYARD_RUNTIME_MANIFEST: path.join(root, "runtime-manifest.json") } });
        await report({ version: rollback, stage: "switching" });
        const url = await switchNpmRuntime(runtime, backyardHome, { ...environment, BACKYARD_NPM_ENTRY: entry }, {
          expectedToken: running.token, rollback: true, operation, release,
        });
        return url ? { status: "updated", running: rollback, url }
          : { status: "blocked", running: running.version, prepared: rollback };
      }
      // 同一更新锁内复用暂存位置，下次检查会清理异常退出留下的包。
      directory = path.join(backyardHome, "installations", ".npm-update");
      await rm(directory, { recursive: true, force: true });
      await mkdir(directory, { mode: 0o700 });
      const node = resolveNodeExecutable(loadRuntimeManifest(running.manifest_path));
      const registry = npmRegistry({ node, directory, environment });
      const candidate = await registry.candidate(release, current);
      if (!candidate) return { status: "current", target: release.target, running: running.version };
      const update = await acceptNpmUpdate({ backyardHome, entry, release, current, candidate: candidate.release, indexBytes: candidate.indexBytes, automatic });
      if (!update) return { status: "current", target: release.target, running: running.version };
      let received = 0;
      await report({ stage: "preparing", version: candidate.release.version });
      const root = await prepareRuntimeGeneration({
        backyardHome, release: candidate.release, pin: true,
        async onComponent(event) {
          onComponent?.(event);
          received += event.transferred;
          await report({ transferred_bytes: received, total_bytes: event.total });
        },
        readArchive: (component) => registry.component(release.target, component, release.edition),
      });
      const targetEnvironment = { ...environment, BACKYARD_NPM_ENTRY: entry, BACKYARD_RUNTIME_MANIFEST: path.join(root, "runtime-manifest.json") };
      const runtime = discoverRuntime({ environment: targetEnvironment });
      if (runtime.version !== candidate.release.version || runtime.distribution !== "npm" || runtime.edition !== (release.edition ?? "stable")) {
        throw new Error("发布的运行时代与渠道目标不一致");
      }
      await report({ stage: "switching" });
      const url = await switchNpmRuntime(runtime, backyardHome, targetEnvironment, {
        operation, release,
        expectedToken: running.token,
        async assertCandidate() {
          if (discoverNpmComponentRelease(release.version, release.edition, entry).manifest_sha256 !== release.manifest_sha256) {
            throw new Error("准备渠道候选期间 npm 安装已变化，请重新检查");
          }
          await update.assertCurrent();
        },
      });
      return url ? { status: "updated", target: release.target, running: runtime.version, url }
        : { status: "blocked", target: release.target, running: running.version, prepared: runtime.version };
    });
  } finally {
    try { if (directory) await rm(directory, { recursive: true, force: true }); }
    finally { await guard.drop(); }
  }
}
// 选择记录是提交点。切换进程意外退出时，候选的 IPC 断开会使其自行退出。
export async function recoverNpmSwitch(backyardHome, entry, release) {
  return withLauncherAdmission(backyardHome, async () => {
    const pending = readNpmSwitch(backyardHome);
    if (!pending) return;
    if (pending.protocol !== COMPONENT_PROTOCOL || !pending.operation || !pending.token ||
        !Number.isSafeInteger(pending.pid) || pending.pid <= 0 || pending.npm_entry !== entry ||
        pending.npm_digest !== release.manifest_sha256) throw new Error("未结清的切换与此 npm 安装不一致");
    if (processIsAlive(pending.pid)) throw new Error("本 Home 正在切换运行时代，请等待切换完成");
    const selection = await npmSelection(backyardHome, entry);
    const committed = selection.committed_operation === pending.operation;
    const active = readLauncherLock(backyardHome)?.value;
    const expected = committed ? pending.to : pending.from;
    if (active && processIsAlive(active.pid) && (active.npm_entry !== entry || active.manifest_path !== expected)) {
      throw new Error("另一个运行实例尚未退出，保留切换记录");
    }
    const record = async file => {
      const manifest_sha256 = path.basename(path.dirname(file));
      const root = generationLocation(backyardHome, { ...release, manifest_sha256 });
      if (file !== path.join(root, "runtime-manifest.json")) throw new Error("切换代不属于本 Home");
      const runtime = loadRuntimeManifest(file);
      if (runtime.distribution !== "npm" || runtime.edition !== (release.edition ?? "stable") ||
          !await preparedGeneration(backyardHome, { ...release, version: runtime.version, manifest_sha256 })) {
        throw new Error("切换记录中的运行时代不匹配");
      }
      return { version: runtime.version, manifest_sha256 };
    };
    if (committed) {
      const target = await record(pending.to);
      if (selection.current?.manifest_sha256 !== target.manifest_sha256) throw new Error("提交的目标代与切换记录不一致");
    } else {
      const source = await record(pending.from);
      if (selection.current && selection.npm_digest === pending.npm_digest &&
          selection.current.manifest_sha256 !== source.manifest_sha256) {
        throw new Error("切换来源与已提交版本不一致，保留记录");
      }
      if (pending.trial && !pending.rollback && pending.to !== pending.from) {
        // 未提交候选可能损坏或缺失，只根据已绑定的代路径标记跳过。
        const target = { manifest_sha256: path.basename(path.dirname(pending.to)) };
        if (pending.to !== path.join(generationLocation(backyardHome, { ...release, ...target }), "runtime-manifest.json")) {
          throw new Error("切换目标不属于本 Home");
        }
        await rejectNpmRelease(backyardHome, entry, target, { source, release });
      }
    }
    await rm(npmSwitchPath(backyardHome));
    if (pending.trial) await cleanRuntimeInstallations(backyardHome);
  });
}

function startGeneration(runtime, environment, token, trial) {
  const child = spawn(resolveNodeExecutable(runtime), [
    path.join(runtime.runtimeRoot, "launcher/bin/bkyd.mjs"), "start", "--no-open",
  ], { env: { ...environment, BACKYARD_NPM_SWITCH_TOKEN: token, BACKYARD_RUNTIME_MANIFEST: runtime.manifestPath,
    ...(trial && { BACKYARD_NPM_TRIAL: token }) }, stdio: ["ignore", "ignore", "ignore", "ipc"], detached: true });
  let timer;
  const ready = new Promise((resolve, reject) => {
    timer = setTimeout(() => reject(new Error(`Launcher ${runtime.version} 就绪超时`)), LAUNCHER_STARTUP_TIMEOUT_MS);
    child.once("error", reject);
    child.once("exit", (code, signal) => reject(new Error(`Launcher ${runtime.version} 启动中退出: ${signal ?? code}`)));
    child.once("message", result => result.url ? resolve(result) : reject(new Error(result.error)));
  }).finally(() => clearTimeout(timer));
  return { child, ready };
}

async function confirmGeneration(startup, runtime, backyardHome, trial) {
  const result = await startup.ready;
  const instance = readLauncherLock(backyardHome)?.value;
  const url = gatewayEndpoint(runtime.distribution, {}, runtime.edition).url;
  if (result.url !== url || instance?.pid !== startup.child.pid || instance.manifest_path !== runtime.manifestPath ||
      (trial && (result.trial !== trial || result.pid !== instance.pid || result.manifest !== runtime.manifestPath))) {
    throw new Error("Launcher 就绪回执与目标运行时代不匹配");
  }
  if (trial) await verifyMaintenance(url, backyardHome, runtime.version);
  if (!processIsAlive(instance.pid) || readLauncherLock(backyardHome)?.value.token !== instance.token) {
    throw new Error("验证更新入口期间目标 Launcher 已退出或被替换");
  }
  startup.child.unref();
  return url;
}

export async function switchNpmRuntime(runtime, backyardHome, environment, {
  expectedToken, assertCandidate, operation = randomUUID(), rollback = false, release,
} = {}) {
  const file = npmSwitchPath(backyardHome);
  const owner = environment.BACKYARD_NPM_ENTRY;
  const token = randomUUID();
  const trial = environment.BACKYARD_LINUX_NPM_UPDATE === "1";
  const current = await withLauncherAdmission(backyardHome, async () => {
    if (readNpmSwitch(backyardHome)) throw new Error(`已有未结清的 npm 切换：${file}`);
    const old = readLauncherLock(backyardHome)?.value;
    const running = old && processIsAlive(old.pid);
    if (expectedToken !== undefined && (!running || old.token !== expectedToken)) {
      throw new Error("准备渠道候选期间运行实例已变化，请重新检查");
    }
    if (running && old.npm_entry !== owner) throw new Error(`当前实例由另一 npm 入口启动：${old.npm_entry ?? old.manifest_path}`);
    if (!running) return null;
    const oldRuntime = loadRuntimeManifest(old.manifest_path);
    assertRuntimeResources(oldRuntime);
    const verified = await verifyNpmGeneration(backyardHome, {
      ...release, version: runtime.version, manifest_sha256: path.basename(runtime.runtimeRoot),
    });
    if (verified !== runtime.runtimeRoot) throw new Error("npm 目标目录不属于当前安装");
    if (rollback) await verifyRollback(runtime, environment);
    await assertCandidate?.();
    const maintenance = trial && (await connectLauncher({ backyardHome, instance: old, timeoutMs: 5000 })).maintenance === true;
    await writeInstallationRecord(file, {
      protocol: COMPONENT_PROTOCOL, operation, token, pid: process.pid, from: oldRuntime.manifestPath, to: runtime.manifestPath,
      npm_entry: owner, npm_digest: release.manifest_sha256, trial, rollback,
    });
    return { old, oldRuntime, maintenance };
  });
  if (!current) return null;
  try {
    const stopped = await stopLauncher({
      backyardHome, expectedToken: current.old.token, requireIdle: trial || expectedToken !== undefined,
    });
    if (stopped.status === "blocked") {
      await rm(file);
      return null;
    }
  } catch (error) {
    if (error instanceof LauncherStopRejected || readLauncherLock(backyardHome)?.value.token === current.old.token) await rm(file);
    throw error;
  }
  let target;
  let url;
  const source = { version: current.oldRuntime.version, manifest_sha256: path.basename(current.oldRuntime.runtimeRoot) };
  const selected = { version: runtime.version, manifest_sha256: path.basename(runtime.runtimeRoot) };
  try {
    if (rollback) await verifyRollback(runtime, environment);
    else if (trial) await verifyUpgrade(runtime, backyardHome, environment);
    target = startGeneration(runtime, environment, token, trial);
    url = await confirmGeneration(target, runtime, backyardHome, trial ? token : null);
    if (trial) {
      await assertCandidate?.();
      const select = () => enableNpmRelease(backyardHome, owner, release, selected, { rollback, operation, source });
      if (rollback) await select();
      else await commitPackageDefaults(runtime, backyardHome, select);
    }
  } catch (error) {
    try {
      const active = readLauncherLock(backyardHome)?.value;
      if (target?.child.connected) target.child.disconnect();
      if (active && active.pid === target?.child.pid && active.manifest_path === runtime.manifestPath) {
        await stopLauncher({ backyardHome, expectedToken: active.token });
      }
      if (target?.child.pid && target.child.exitCode === null && target.child.signalCode === null) {
        await once(target.child, "exit", { signal: AbortSignal.timeout(5_000) });
      }
      if (trial && !rollback && selected.manifest_sha256 !== source.manifest_sha256) {
        await rejectNpmRelease(backyardHome, owner, selected, { source, release });
      }
      const recovery = startGeneration(current.oldRuntime, current.maintenance
        ? { ...environment, BACKYARD_NPM_RESUME_MAINTENANCE: error.message.slice(-1024) } : environment, token, false);
      await confirmGeneration(recovery, current.oldRuntime, backyardHome);
      await rm(file);
    } catch (recoveryError) {
      throw new AggregateError([error, recoveryError], `切换和恢复未结清，保留两代与记录 ${file}`);
    }
    if (trial) await cleanRuntimeInstallations(backyardHome, { releasePin: true });
    throw new Error(`目标 ${runtime.version} 启动失败，已恢复 ${current.oldRuntime.version}: ${error.message}`, { cause: error });
  }
  if (trial) {
    await new Promise((resolve, reject) => target.child.send({ commit: token }, error => error ? reject(error) : resolve()));
    if (target.child.connected) target.child.disconnect();
  }
  await rm(file);
  if (trial) await cleanRuntimeInstallations(backyardHome, { releasePin: true });
  return url;
}
