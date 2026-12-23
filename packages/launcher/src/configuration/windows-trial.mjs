import { unlinkSync, readFileSync, renameSync, writeFileSync } from "node:fs";
import { execFileSync } from 'node:child_process';
import { randomUUID } from 'node:crypto';
import { readFile } from "node:fs/promises";
import path from "node:path";
import { setTimeout as delay } from "node:timers/promises";
import { productEdition } from './product-edition.mjs';
import { rejectInstallation } from './installation-selection.mjs';

export function readWindowsInstalledHome(root) {
  const selection = path.join(root, 'installation.json');
  let record;
  try {
    record = JSON.parse(readFileSync(selection, 'utf8'));
  } catch (error) {
    if (error.code !== "ENOENT") throw error;
    return null;
  }
  if (record.protocol !== 2 || typeof record.home !== 'string' ||
      !path.isAbsolute(record.home) || /[\0\r\n]/.test(record.home)) {
    throw new Error(`Windows 安装的 Home 或选择协议无效：${selection}`);
  }
  return record.home;
}

export function windowsTrialPath(root) {
  return path.join(root, ".backyard-updates", "active.json");
}

export function readWindowsTrial(root, token, closing = false) {
  const file = windowsTrialPath(root);
  let record;
  try {
    record = JSON.parse(readFileSync(file, "utf8"));
  } catch (error) {
    if (error.code !== "ENOENT") throw error;
    if (token) throw new Error("Windows 更新试启动已失效");
    return null;
  }
  const selected = JSON.parse(readFileSync(path.join(root, 'installation.json'), 'utf8'));
  if (selected.protocol !== 2 || typeof selected.home !== 'string' || !path.isAbsolute(selected.home) ||
      selected.home !== record.backyardHome || !/^[a-f0-9-]{36}$/.test(record.id)) {
    throw new Error(`Windows 安装事务与选择不一致：${file}`);
  }
  if (!token) {
    if (selected.committed_operation === record.id && selected.current?.manifest_sha256 === record.manifestSha256 &&
        !selected.pending) {
      return null;
    }
    throw new Error(`Windows 待结算安装需要原安装器恢复：${file}`);
  }
  if (record.id !== token) throw new Error(`Windows 更新安装中或等待恢复：${file}`);
  if (record.closeOnly === true) {
    if (!closing || !record.desktopQuitReceipt || selected.pending) {
      throw new Error("离线安装退出请求与当前安装不一致");
    }
    return record;
  }
  const pending = selected.pending;
  if (!/^[a-f0-9]{64}$/.test(record.manifestSha256) || pending?.id !== token ||
      pending.target.manifest_sha256 !== record.manifestSha256 || pending.target.version !== record.to ||
      pending.home !== selected.home || pending.indexDigest !== record.indexDigest ||
      pending.receipt !== record.receipt || typeof record.receipt !== 'string' ||
      path.relative(root, record.receipt) !== path.join('.backyard-updates', token, 'ready.json')) {
    throw new Error(`Windows 试启动事务身份无效：${file}`);
  }
  return record;
}

// 选择记录已提交，登记只投影当前版本。只允许刷新同一用户、同一安装目录的登记。
export function refreshWindowsRegistration(root, selected) {
  if (process.platform !== 'win32') return;
  try {
    const powershell = path.join(process.env.SystemRoot, 'System32', 'WindowsPowerShell', 'v1.0', 'powershell.exe');
    execFileSync(powershell, ['-NoProfile', '-NonInteractive', '-Command',
      `$ErrorActionPreference='Stop';$h=[Microsoft.Win32.RegistryKey]::OpenBaseKey('CurrentUser','Registry64');` +
      `$k=$h.OpenSubKey('SOFTWARE\\Microsoft\\Windows\\CurrentVersion\\Uninstall\\${productEdition(selected.edition).name}',$true);` +
      `if (!$k -or $k.GetValue('InstallLocation') -ne $env:BACKYARD_REGISTERED_ROOT){throw '安装登记不一致'};` +
      `$k.SetValue('DisplayVersion',$env:BACKYARD_REGISTERED_VERSION)`],
    { windowsHide: true, timeout: 15_000, env: { ...process.env,
      BACKYARD_REGISTERED_ROOT: root, BACKYARD_REGISTERED_VERSION: selected.current.version } });
  } catch (error) {
    console.error('Windows 卸载登记刷新失败', error);
  }
}

/** 正常桌面启动时依据 installation.json 恢复已结束的安装事务。 */
export function recoverWindowsTrial(root) {
  const active = windowsTrialPath(root);
  const selectionFile = path.join(root, 'installation.json');
  let selected;
  try { selected = JSON.parse(readFileSync(selectionFile, 'utf8')); }
  catch (error) { if (error.code === 'ENOENT') return; throw error; }
  let transaction;
  try { transaction = JSON.parse(readFileSync(active, 'utf8')); }
  catch (error) { if (error.code !== 'ENOENT') throw error; }
  // pending 已写入但尚未发布启动凭据时断电，仍须从唯一选择记录解除待定状态。
  const pending = selected.pending;
  if (!transaction && !pending) return;
  const id = transaction?.id ?? pending.id;
  const digest = transaction?.manifestSha256 ?? pending?.target.manifest_sha256;
  const closing = transaction?.closeOnly === true;
  if (selected.protocol !== 2 || !selected.current || !/^[a-f0-9-]{36}$/.test(id) ||
      (transaction && selected.home !== transaction.backyardHome) ||
      (pending && (pending.id !== id || pending.home !== selected.home || pending.target.manifest_sha256 !== digest)) ||
      (closing ? pending || !transaction.desktopQuitReceipt : !/^[a-f0-9]{64}$/.test(digest))) {
    throw new Error('Windows 安装选择与待恢复事务不一致');
  }
  const runRoot = path.join(root, '.backyard-updates', id);
  if (process.platform === 'win32') {
    const systemRoot = process.env.SystemRoot;
    if (!systemRoot) throw new Error('无法确认 Windows 系统目录');
    const powershell = path.join(systemRoot, 'System32', 'WindowsPowerShell', 'v1.0', 'powershell.exe');
    const running = execFileSync(powershell, ['-NoProfile', '-NonInteractive', '-Command',
      `$ErrorActionPreference='Stop';try {$null=[Threading.Mutex]::OpenExisting($env:BACKYARD_RECOVERY_MUTEX);'busy';exit} catch [Threading.WaitHandleCannotBeOpenedException] {};$r=$env:BACKYARD_RECOVERY_VERSION;if ($r) {Get-CimInstance Win32_Process | Where-Object { $_.ExecutablePath -and $_.ExecutablePath.StartsWith($r+'\\',[StringComparison]::OrdinalIgnoreCase) } | Select-Object -ExpandProperty ProcessId}`],
    { encoding: 'utf8', windowsHide: true, timeout: 15_000,
      env: { ...process.env, BACKYARD_RECOVERY_VERSION: pending && selected.current.manifest_sha256 !== digest
        ? path.join(root, 'versions', digest) : '',
        BACKYARD_RECOVERY_MUTEX: `Global\\${productEdition(selected.edition).name}-Installation` } }).trim();
    if (running) throw new Error(`Windows 安装或目标进程仍在运行：${running}`);
  }
  if (closing) { unlinkSync(active); return; }
  if (!pending) {
    const committed = selected.committed_operation === id && selected.current.manifest_sha256 === digest;
    if (!committed && selected.failure?.operation !== id && selected.skipped_digest !== digest) throw new Error('Windows 更新回执与已结算选择不符');
    refreshWindowsRegistration(root, selected);
    renameSync(active, path.join(runRoot, committed ? 'committed' : 'finished'));
    return;
  }
  const stage = selectionFile + '.' + randomUUID();
  const recovered = transaction ? rejectInstallation(selected, pending.target) : { ...selected, pending: null };
  recovered.failure = { operation: id, version: pending.target.version, error: '安装在提交前中断，已保留原版本' };
  writeFileSync(stage, JSON.stringify(recovered),
    { flag: 'wx', mode: 0o600, flush: true });
  renameSync(stage, selectionFile);
  refreshWindowsRegistration(root, recovered);
  if (transaction) renameSync(active, path.join(runRoot, 'finished'));
}

/** 等待安装器提交同一事务，并返回该事务可清理的下载目录。 */
export async function waitForWindowsUpdateCommit(root, trial, signal = AbortSignal.timeout(300_000)) {
  if (!/^[a-f\d-]{36}$/.test(trial.id) ||
      (trial.indexDigest !== null && !/^[a-f\d]{64}$/.test(trial.indexDigest))) {
    throw new Error("等待 Windows 更新提交缺少已验证的事务或计划身份");
  }
  while (true) {
    signal.throwIfAborted();
    const current = await readFile(windowsTrialPath(root), "utf8").catch(error => {
      if (error.code !== "ENOENT") throw error;
      return null;
    });
    if (current === null || JSON.parse(current).id !== trial.id) break;
    const selected = JSON.parse(await readFile(path.join(root, 'installation.json'), 'utf8'));
    if (selected.committed_operation === trial.id && selected.current?.manifest_sha256 === trial.manifestSha256 &&
        !selected.pending) break;
    await delay(250, undefined, { signal, ref: false });
  }
  const selected = JSON.parse(await readFile(path.join(root, 'installation.json'), 'utf8'));
  if (selected.protocol !== 2 || selected.home !== trial.backyardHome || selected.pending) {
    throw new Error('Windows 更新结算时安装选择无效');
  }
  if (selected.committed_operation !== trial.id) return null;
  if (selected.current?.manifest_sha256 !== trial.manifestSha256 || selected.current.version !== trial.to) {
    throw new Error('Windows 更新提交的安装代与试启动事务不一致');
  }
  return trial.indexDigest ? path.join(trial.backyardHome, 'installations', 'windows-update', trial.indexDigest) : '';
}
