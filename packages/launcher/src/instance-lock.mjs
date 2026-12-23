import {
  closeSync,
  mkdirSync,
  openSync,
  readFileSync,
  rmSync,
  writeFileSync,
} from "node:fs";
import path from "node:path";
import { randomUUID } from "node:crypto";
import { productEdition } from "./configuration/product-edition.mjs";

export async function withLauncherAdmission(backyardHome, action) {
  const { Lock, openLock } = await import("@lickle/lock");
  const lockPath = launcherLockPath(backyardHome);
  mkdirSync(path.dirname(lockPath), { recursive: true, mode: 0o700 });
  // 串行检查和发布实例身份，避免两个启动入口同时替换失效锁或读到半份记录。
  const guard = await openLock(`${lockPath}.admission`, Lock.Exclusive, { timeout: 5_000 });
  try { return await action(); }
  finally { await guard.drop(); }
}

export function npmSwitchPath(backyardHome) {
  return path.join(backyardHome, "state", "npm-switch.json");
}

export function readNpmSwitch(backyardHome) {
  try {
    return JSON.parse(readFileSync(npmSwitchPath(backyardHome), "utf8"));
  } catch (error) {
    if (error.code === "ENOENT") return null;
    throw error;
  }
}

export async function acquireLauncherInstance(options) {
  const { backyardHome, runtime, killImpl = process.kill, npmSwitchToken } = options;
  return withLauncherAdmission(backyardHome, () => {
    const switching = readNpmSwitch(backyardHome);
    if ((switching || npmSwitchToken) && (!switching || !npmSwitchToken ||
        switching.token !== npmSwitchToken || switching.npm_entry !== options.npmEntry ||
        !processIsAlive(switching.pid, killImpl) || ![switching.from, switching.to].includes(runtime.manifestPath))) {
      throw new Error(`本 Home 的安装切换尚未结清，请检查 ${npmSwitchPath(backyardHome)}`);
    }
    const current = readLauncherLock(backyardHome);
    if (current && processIsAlive(current.value.pid, killImpl)) {
      if ((options.npmEntry && current.value.npm_entry !== options.npmEntry) ||
          current.value.version !== runtime.version ||
          (current.value.distribution === "source-development") !== (runtime.distribution === "source-development")) {
        throw new Error(`同一 Home 已有不兼容的 Launcher，原实例保持运行。` +
          ` home=${path.resolve(backyardHome)} pid=${current.value.pid}` +
          ` 运行版本=${current.value.version} 来源=${current.value.distribution} manifest=${current.value.manifest_path}` +
          ` 请求版本=${runtime.version} 来源=${runtime.distribution}；需要切换时请显式执行 ${productEdition(runtime.edition).cliName} restart`);
      }
      return { owned: false, ...current };
    }
    return { owned: true, ...acquireLauncherLock(options) };
  });
}

export function launcherLockPath(backyardHome) {
  return path.join(path.resolve(backyardHome), "state", "launcher.lock");
}

export function readLauncherLock(backyardHome) {
  const lockPath = launcherLockPath(backyardHome);
  try {
    const value = JSON.parse(readFileSync(lockPath, "utf8"));
    if (value === null || typeof value !== "object" || Array.isArray(value) || value.schema_version !== 1 ||
        !Number.isInteger(value.pid) || value.pid <= 0 ||
        ["token", "version", "distribution", "manifest_path"].some(key => typeof value[key] !== "string" || !value[key].trim())) {
      throw new TypeError("锁文件缺少有效的实例身份，原记录已保留");
    }
    return { path: lockPath, value };
  } catch (error) {
    if (error?.code === "ENOENT") return null;
    throw new Error(
      `读取 Launcher 锁失败: ${lockPath}: ${
        error instanceof Error ? error.message : String(error)
      }`,
      { cause: error },
    );
  }
}

export function processIsAlive(pid, killImpl = process.kill) {
  if (!Number.isInteger(pid) || pid <= 0) return false;
  try {
    killImpl(pid, 0);
    return true;
  } catch (error) {
    if (error?.code === "ESRCH") return false;
    // EPERM表示目标存在但无权发信号；其它查询错误不能伪装成存活。
    if (error?.code === "EPERM") return true;
    throw error;
  }
}

export function removeLauncherLock(backyardHome, token) {
  const current = readLauncherLock(backyardHome);
  if (current?.value?.token !== token) return false;
  rmSync(current.path);
  return true;
}

export function acquireLauncherLock({
  backyardHome,
  runtime,
  npmEntry,
  processObject = process,
  killImpl = process.kill,
}) {
  const lockPath = launcherLockPath(backyardHome);
  mkdirSync(path.dirname(lockPath), { recursive: true, mode: 0o700 });
  const token = randomUUID();
  const value = {
    schema_version: 1,
    token,
    pid: processObject.pid,
    started_at: new Date().toISOString(),
    distribution: runtime.distribution,
    version: runtime.version,
    manifest_path: runtime.manifestPath,
    ...(npmEntry ? { npm_entry: npmEntry } : {}),
  };

  for (let attempt = 0; attempt < 2; attempt += 1) {
    let descriptor;
    try {
      descriptor = openSync(lockPath, "wx", 0o600);
    } catch (error) {
      if (error?.code !== "EEXIST") throw error;
      const current = readLauncherLock(backyardHome);
      if (
        current !== null &&
        processIsAlive(current.value.pid, killImpl)
      ) {
        throw new Error(
          `BACKYARD_HOME 已由另一个 Launcher 使用: ${backyardHome} ` +
            `(pid=${String(current.value.pid)}, ` +
            `distribution=${String(current.value.distribution)}, ` +
            `version=${String(current.value.version)})`,
        );
      }
      if (attempt === 0) {
        rmSync(lockPath);
        continue;
      }
      throw new Error(`无法替换已失效的 Launcher 锁: ${lockPath}`);
    }

    const failures = [];
    try {
      writeFileSync(descriptor, `${JSON.stringify(value, null, 2)}\n`, "utf8");
    } catch (error) {
      failures.push(error);
    }
    try {
      closeSync(descriptor);
    } catch (error) {
      failures.push(error);
    }
    if (failures.length > 0) {
      // 仅清理本次排他创建且尚未交付的锁；碰到其它实例的锁不进入此分支。
      try {
        rmSync(lockPath);
      } catch (error) {
        failures.push(error);
      }
      if (failures.length === 1) throw failures[0];
      throw new AggregateError(
        failures,
        `初始化 Launcher 锁失败，资源释放也失败: ${lockPath}`,
        { cause: failures[0] },
      );
    }
    return {
      path: lockPath,
      value,
      release() {
        removeLauncherLock(backyardHome, token);
      },
    };
  }
  throw new Error(`无法获取 Launcher 锁: ${lockPath}`);
}
