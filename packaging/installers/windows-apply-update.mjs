import { randomUUID } from "node:crypto";
import { execFileSync, spawn } from "node:child_process";
import { once } from "node:events";
import { createReadStream } from "node:fs";
import { copyFile, lstat, mkdir, readFile, readdir, realpath, rename, rm, statfs, writeFile } from "node:fs/promises";
import { homedir } from "node:os";
import path from "node:path";
import {
  readWindowsComponentInstallation, validateWindowsUpdate,
} from "../../packages/launcher/src/configuration/windows-component-plan.mjs";
import { extractComponent, writeVerifiedComponentArchive } from "../../packages/launcher/src/configuration/component-files.mjs";
import { readWindowsInstalledHome } from "../../packages/launcher/src/configuration/windows-trial.mjs";
import { productEdition } from "../../packages/launcher/src/configuration/product-edition.mjs";
import { setTimeout as delay } from "node:timers/promises";
import { previewWindowsStartupUpgrade } from "./windows-lifecycle.mjs";

const stateName = ".boxteam-updates";
function runWindowsPowerShell(script) {
  const windowsRoot = process.env.SystemRoot;
  if (!windowsRoot) throw new Error("无法确定 Windows 系统目录");
  const powershell = path.join(windowsRoot, 'System32', 'WindowsPowerShell', 'v1.0', 'powershell.exe');
  // 安装位置可以含非 ASCII 字符，登记与实际进程路径使用相同的编码。
  return execFileSync(powershell, ['-NoProfile', '-NonInteractive', '-Command', `
    $ErrorActionPreference = 'Stop'
    [Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)
    ${script}
  `], { encoding: 'utf8', windowsHide: true, timeout: 15_000 }).trim();
}

function readInstallationRegistration(scope, installedEdition) {
  const hive = scope === 'machine' ? 'LocalMachine' : 'CurrentUser';
  const product = productEdition(installedEdition);
  const registryPath = `SOFTWARE\\Microsoft\\Windows\\CurrentVersion\\Uninstall\\${product.name}`;
  const registration = JSON.parse(runWindowsPowerShell(`
    $hive = [Microsoft.Win32.RegistryKey]::OpenBaseKey('${hive}', 'Registry64')
    $key = $hive.OpenSubKey('${registryPath}')
    if (!$key) { throw '找不到 ${product.name} 安装登记' }
    @{ location = $key.GetValue('InstallLocation'); version = $key.GetValue('DisplayVersion') } | ConvertTo-Json -Compress
  `));
  if (typeof registration.location !== 'string' || !registration.location ||
      typeof registration.version !== 'string' || !registration.version) {
    throw new Error('Windows 安装登记缺少安装位置或版本');
  }
  return registration;
}

async function directFile(file, maxBytes) {
  const stat = await lstat(file);
  if (await realpath(file) !== file || !stat.isFile() || stat.nlink !== 1 || stat.size > maxBytes) {
    throw new Error(`拒绝重定向或无效更新文件：${file}`);
  }
  return file;
}

async function createProtectedArea(root) {
  const directory = path.join(root, stateName);
  await mkdir(directory, { recursive: true });
  const node = await lstat(directory);
  if (!node.isDirectory() || node.isSymbolicLink() || await realpath(directory) !== directory) {
    throw new Error(`更新目录必须是程序安装下的正常目录：${directory}`);
  }
  return directory;
}

function iniSection(name, pairs) {
  for (const value of Object.values(pairs)) {
    if (String(value).match(/[\r\n\0]/)) throw new Error("安装记录包含无效的换行或控制字符");
  }
  return [`[${name}]`, ...Object.entries(pairs).map(([key, value]) => `${key}=${value}`), ""].join("\r\n");
}

async function prepareWindowsUpdate(descriptorPath, scope, whenIdle) {
  if (!['machine', 'user'].includes(scope) || (scope === 'machine' && whenIdle)) throw new Error("无效的安装更新范围");
  const root = await realpath(path.resolve(process.execPath, "../../.."));
  const installation = await readWindowsComponentInstallation(root);
  if (!installation) throw new Error("Windows 安装来源不支持在线更新，请使用完整离线包");
  const registration = readInstallationRegistration(scope, installation.trust.edition);
  const registered = await realpath(registration.location);
  if (registered.toLowerCase() !== root.toLowerCase()) throw new Error("更新引导程序与 Windows 已登记安装不同");
  if (registration.version !== installation.installed.version) {
    throw new Error("Windows 安装来源不支持在线更新，请使用完整离线包");
  }
  const protectedArea = await createProtectedArea(root);
  const descriptor = path.resolve(descriptorPath);
  const cache = path.dirname(descriptor);
  const boxteamHome = path.resolve(cache, "../../../");
  const registeredHome = scope === 'user' ? readWindowsInstalledHome(root) : null;
  const relativeHome = scope === 'machine' ? path.relative(await realpath(homedir()), boxteamHome) : null;
  if ((scope === 'user' ? !registeredHome || path.relative(registeredHome, boxteamHome) !== '' :
      relativeHome === "" || relativeHome.startsWith("..") || path.isAbsolute(relativeHome)) ||
      path.dirname(cache) !== path.join(boxteamHome, "installations", "windows-update") ||
      !/^[a-f\d]{64}$/.test(path.basename(cache)) || !/^plan-[a-f\d-]{36}\.part$/.test(path.basename(descriptor))) {
    throw new Error("更新缓存与当前安装的 Home 不一致");
  }
  const frozen = JSON.parse(await readFile(await directFile(descriptor, 1024 * 1024), "utf8"));
  if (frozen.generation !== installation.installed.generation) throw new Error("下载期间实际安装代次已改变，请再次检查更新");
  const plan = await validateWindowsUpdate(installation, Buffer.from(frozen.index, "base64"), Buffer.from(frozen.manifest, "base64"));
  if (plan.status !== "available" || plan.index.digest !== path.basename(cache)) throw new Error("待安装更新计划不再适用");
  const space = await statfs(root, { bigint: true });
  const needed = plan.transfers.reduce((sum, component) => sum + BigInt(component.archive_bytes) +
    BigInt(component.content_bytes ?? 0), 0n);
  const executorBytes = BigInt((await lstat(process.execPath)).size);
  if (space.bavail * space.bsize < needed + executorBytes) throw new Error(`安装程序所在卷空间不足，至少需要 ${needed + executorBytes} 字节`);
  const id = randomUUID();
  const runRoot = path.join(protectedArea, id);
  await mkdir(runRoot);
  let handoff = false;
  try {
    const incoming = path.join(runRoot, "payload");
    // 发布可能只更新执行器和安装登记，仍使用同一个暂存切换入口。
    await mkdir(incoming);
    for (const component of plan.transfers) {
      const cached = path.join(cache, component.archive_sha256 + ".tar.gz");
      const copy = path.join(runRoot, component.archive_sha256);
      await writeVerifiedComponentArchive(createReadStream(await directFile(cached, component.archive_bytes)), copy, component);
      if (component.id !== plan.manifest.executor.id) {
        await extractComponent(copy, incoming, component, plan.manifest.target);
        await rm(copy);
      }
    }
    const engine = path.join(runRoot, "install.exe");
    const executor = plan.manifest.executor;
    await rename(path.join(runRoot, executor.archive_sha256), engine);
    await copyFile(process.execPath, path.join(runRoot, "node.exe"));
    const current = await readWindowsComponentInstallation(root);
    if (current?.installed.generation !== installation.installed.generation) throw new Error("准备期间安装代次已改变");
    await writeFile(path.join(runRoot, "transaction.ini"), Buffer.from("\uFEFF" + iniSection("transaction", {
      id, home: boxteamHome, from: installation.installed.generation, to: plan.manifest.version,
      installer_pid: process.pid, expires_at: Date.parse(plan.index.expires_at), when_idle: whenIdle ? 1 : 0,
    }), "utf16le"));
    const retained = plan.manifest.components.filter(component => !plan.required.includes(component)).map(component => component.id);
    await writeFile(path.join(runRoot, "receipt-plan.json"), JSON.stringify({ id, boxteamHome,
      from: installation.installed.generation, sourceVersion: installation.installed.version, to: plan.manifest.version,
      sequence: plan.index.sequence, indexDigest: plan.index.digest, expiresAt: Date.parse(plan.index.expires_at),
      retained, applied: plan.required.map(component => component.id),
    }));
    const processHandle = spawn(engine, ["/S", `/BOXTEAM_UPDATE=${id}`], {
      cwd: runRoot, windowsHide: true, stdio: "ignore", detached: true,
    });
    await once(processHandle, "spawn");
    handoff = true;
    processHandle.unref();
  } finally {
    if (!handoff) await rm(runRoot, { recursive: true, force: true });
  }
}

async function worker(phase, root, runRoot) {
  const plan = JSON.parse(await readFile(path.join(runRoot, "receipt-plan.json"), "utf8"));
  const active = path.join(root, stateName, "active.json");
  const receipt = path.join(plan.boxteamHome, "state", `windows-update-${plan.id}.json`);
  if (phase === "accept") {
    const installation = await readWindowsComponentInstallation(root);
    if (installation?.installed.generation !== plan.from || Date.now() >= plan.expiresAt ||
        (installation.accepted && (plan.sequence < installation.accepted.sequence ||
          (plan.sequence === installation.accepted.sequence && plan.indexDigest !== installation.accepted.digest)))) {
      throw new Error("当前安装或信任渠道在准备后已变化");
    }
    previewWindowsStartupUpgrade(root, plan.boxteamHome);
    const lockPath = path.join(plan.boxteamHome, "state", "launcher.lock");
    const oldLauncher = JSON.parse(await readFile(lockPath, "utf8"));
    if (oldLauncher.version !== plan.sourceVersion ||
        path.resolve(oldLauncher.manifest_path).toLowerCase() !== path.join(root, "runtime", "runtime-manifest.json").toLowerCase()) {
      throw new Error("更新期间 Launcher 的归属或版本已变化");
    }
    // 此时安装器已持有系统安装互斥，只回收明确结清的旧事务。
    for (const entry of await readdir(path.dirname(runRoot), { withFileTypes: true })) {
      if (!entry.isDirectory() || entry.name === plan.id || !/^[a-f\d-]{36}$/.test(entry.name)) continue;
      const previous = path.join(path.dirname(runRoot), entry.name);
      for (const state of ["committed", "finished"]) {
        const completed = await lstat(path.join(previous, state)).catch(error => {
          if (error.code !== "ENOENT") throw error;
          return null;
        });
        if (!completed?.isFile()) continue;
        await rm(previous, { recursive: true });
        break;
      }
    }
    await writeFile(path.join(root, stateName, plan.id + ".accept"), JSON.stringify({
      sequence: plan.sequence, digest: plan.indexDigest,
    }), { flag: "wx" });
    await rename(path.join(root, stateName, plan.id + ".accept"), path.join(root, stateName, "accepted.json"));
    await writeFile(active, JSON.stringify({ ...plan, receipt, oldLauncherPid: oldLauncher.pid }), { flag: "wx" });
    return;
  }
  if (phase === "before-trial" || phase === "commit" || phase === "rollback") {
    const owned = JSON.parse(await readFile(active, "utf8"));
    if (owned.id !== plan.id) throw new Error("安装事务归属变化");
    if (phase === "before-trial") {
      // 停旧期间可以结算原操作。只用停写后的结论判定是否能自动回退程序。
      // 退出码是安装器的预检合同，控制台输出只用于诊断。
      if (previewWindowsStartupUpgrade(root, plan.boxteamHome)) process.exitCode = 10;
      return;
    }
    await rename(active, path.join(runRoot, phase === "commit" ? "committed" : "finished"));
    return;
  }
  if (phase !== "ready") throw new Error(`未知安装事务阶段：${phase}`);
  const deadline = performance.now() + 240_000;
  while (performance.now() < deadline) {
    const bytes = await readFile(receipt, "utf8").catch(error => {
      if (error.code !== "ENOENT") throw error;
      return null;
    });
    if (bytes !== null) {
      const ready = JSON.parse(bytes);
      if (ready.id !== plan.id || ready.version !== plan.to || ready.boxteamHome !== plan.boxteamHome ||
          !Number.isSafeInteger(ready.pid) || ready.pid <= 0) {
        throw new Error("试启动回执缺少目标进程、版本或 Home 身份");
      }
      if (typeof ready.error === "string" && ready.error) throw new Error(`试启动桌面失败：${ready.error}`);
      if (!ready.workspaceId || !ready.requestId) throw new Error("试启动回执缺少工作区身份或请求 ID");
      const desktop = path.join(root, "runtime", "desktop", "boxteam.exe");
      const installed = runWindowsPowerShell(
        `$p=Get-CimInstance Win32_Process -Filter 'ProcessId=${ready.pid}'; if ($p) {$p.ExecutablePath}`,
      );
      if (installed.toLowerCase() !== desktop.toLowerCase()) throw new Error("试启动回执进程不属于目标桌面");
      await copyFile(receipt, path.join(runRoot, "ready.json"));
      return;
    }
    await delay(250);
  }
  throw new Error("在期限内未收到实际 Gateway、工作区及桌面工作台的就绪回执");
}

if (process.argv[2] === "--worker") {
  await worker(...process.argv.slice(3));
} else {
  try {
    await prepareWindowsUpdate(process.argv[2], process.argv[3], process.argv[4] === '--when-idle');
  } catch (error) {
    const launcher = path.resolve(process.execPath, "../../../BoxTeam.exe");
    const detail = error instanceof Error ? error.message : String(error);
    await once(spawn(launcher, ["--update-error", detail], { windowsHide: true, stdio: "ignore" }), "exit");
    throw error;
  }
}
