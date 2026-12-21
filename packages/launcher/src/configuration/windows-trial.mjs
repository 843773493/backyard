import { readFileSync } from "node:fs";
import { readFile } from "node:fs/promises";
import path from "node:path";
import { setTimeout as delay } from "node:timers/promises";
import { processIsAlive } from "../instance-lock.mjs";

export function readWindowsInstalledHome(root) {
  const file = path.join(root, "runtime", ".backyard-install-home");
  let home;
  try {
    home = readFileSync(file, "utf16le");
  } catch (error) {
    if (error.code !== "ENOENT") throw error;
    return null;
  }
  if (!path.isAbsolute(home) || /[\0\r\n]/.test(home)) throw new Error(`Windows 安装的 Home 路径无效：${file}`);
  return home;
}

export function windowsTrialPath(root) {
  return path.join(root, ".backyard-updates", "active.json");
}

export async function waitForWindowsUpdateExecutor(runRoot) {
  const pid = Number(await readFile(path.join(runRoot, 'engine.pid'), 'utf8'));
  if (!Number.isSafeInteger(pid) || pid <= 0) throw new Error('更新执行器未返回有效的进程身份');
  while (processIsAlive(pid)) await delay(500, undefined, { ref: false });
}

export function readWindowsTrial(root, token) {
  const file = windowsTrialPath(root);
  let record;
  try {
    record = JSON.parse(readFileSync(file, "utf8"));
  } catch (error) {
    if (error.code !== "ENOENT") throw error;
    if (token) throw new Error("Windows 更新试启动已失效");
    return null;
  }
  if (record.id !== token) throw new Error(`Windows 更新安装中或等待恢复：${file}`);
  return record;
}

/** 等待安装器提交同一事务，并返回该事务可清理的下载目录。 */
export async function waitForWindowsUpdateCommit(root, trial, signal = AbortSignal.timeout(300_000)) {
  if (!/^[a-f\d-]{36}$/.test(trial.id) || !/^[a-f\d]{64}$/.test(trial.indexDigest)) {
    throw new Error("等待 Windows 更新提交缺少已验证的事务或计划身份");
  }
  const runRoot = path.join(root, ".backyard-updates", trial.id);
  while (true) {
    signal.throwIfAborted();
    const current = await readFile(windowsTrialPath(root), "utf8").catch(error => {
      if (error.code !== "ENOENT") throw error;
      return null;
    });
    if (current === null || JSON.parse(current).id !== trial.id) break;
    await delay(250, undefined, { signal, ref: false });
  }
  // 安装器将 active 原子移动到最终标记；回滚不产生 committed。
  const record = await readFile(path.join(runRoot, "committed"), "utf8").catch(error => {
    if (error.code !== "ENOENT") throw error;
    return null;
  });
  if (record === null) return null;
  const owner = JSON.parse(record);
  if (owner.id !== trial.id || owner.to !== trial.to ||
      owner.indexDigest !== trial.indexDigest || owner.backyardHome !== trial.backyardHome) {
    throw new Error("Windows 更新提交回执的事务归属变化");
  }
  return path.join(trial.backyardHome, "installations", "windows-update", trial.indexDigest);
}
