import { execFile, execFileSync } from 'node:child_process';
import { randomUUID } from 'node:crypto';
import { access, lstat, mkdir, readdir, realpath, rm, unlink, writeFile } from 'node:fs/promises';
import { once } from 'node:events';
import { appendFileSync, existsSync, readFileSync } from 'node:fs';
import { createConnection, createServer } from 'node:net';
import { homedir } from 'node:os';
import path from 'node:path';
import { pathToFileURL } from 'node:url';
import { promisify } from 'node:util';

// 在线更新在原互斥内完成结算与清理，直接打开已选版本。不能让桌面等待仍在等本 worker 退出的启动器。
/** @param {string} root @param {boolean} idle */
export async function launchInstalledDesktop(root, idle) {
  const launcher = path.join(root, 'Backyard.exe');
  const args = ['--desktop', '--installed-tray', ...(idle ? [] : ['--show-client'])];
  // 通过交互桌面 Shell 恢复用户环境，避免正式桌面继承更新进程的受限 PATH。
  await promisify(execFile)(launcher, ['--installer-launch', launcher, args.join(' ')],
    { cwd: root, windowsHide: true, timeout: 15_000 });
}

// Windows PowerShell 默认用系统代码页输出，两个安装入口统一按 UTF-8 交换路径。
/** @param {string} script */
export function queryWindows(script) {
  const systemRoot = process.env.SystemRoot;
  if (!systemRoot) throw new Error('无法确定 Windows 系统目录');
  return execFileSync(path.join(systemRoot, 'System32', 'WindowsPowerShell', 'v1.0', 'powershell.exe'),
    ['-NoProfile', '-NonInteractive', '-Command',
      `$ErrorActionPreference='Stop';[Console]::OutputEncoding=[Text.UTF8Encoding]::new($false);${script}`],
    { encoding: 'utf8', windowsHide: true, timeout: 15_000 }).trim();
}

/** @param {string} executable @param {number} pid */
export function matchesWindowsProcess(executable, pid) {
  const actual = queryWindows(`$p=Get-CimInstance Win32_Process -Filter 'ProcessId=${pid}';if ($p) {$p.ExecutablePath}`);
  return actual.toLowerCase() === executable.toLowerCase();
}

/** @param {string} versionRoot */
export function versionOccupants(versionRoot) {
  return queryWindows(`$r='${versionRoot.replaceAll("'", "''")}';` +
    `Get-CimInstance Win32_Process | Where-Object { $_.ExecutablePath -and $_.ExecutablePath.StartsWith($r+'\\',[StringComparison]::OrdinalIgnoreCase) } | Select-Object -ExpandProperty ProcessId`);
}

/** @typedef {'accepted' | 'no-instance' | 'close-vetoed' | 'save-failed'} DesktopQuitStatus */
const desktopQuitFailures = new Map([
  ['no-instance', { code: 20, message: '退出请求未找到当前 Home 的桌面实例' }],
  ['close-vetoed', { code: 21, message: '工作台没有同意关闭' }],
  ['save-failed', { code: 22, message: '关闭前保存工作台状态失败' }],
]);

export class DesktopQuitError extends Error {
  /** @param {number} exitCode @param {string} message */
  constructor(exitCode, message) {
    super(message);
    this.exitCode = exitCode;
  }
}

/** @param {string} id */
function desktopQuitChannel(id) {
  // 事务 ID 由受保护的安装目录提供；管道只回传关闭结果，不接受退出指令。
  return `\\\\.\\pipe\\Backyard-desktop-quit-${id}`;
}

/** @param {string} root */
function currentProgramRoot(root) {
  const file = path.join(root, 'installation.json');
  if (!existsSync(file)) return root;
  const state = JSON.parse(readFileSync(file, 'utf8'));
  const digest = state.current?.manifest_sha256;
  if (state.protocol !== 2 || !/^[a-f0-9]{64}$/.test(digest)) {
    throw new Error(`Windows 安装选择无效：${file}`);
  }
  return path.join(root, 'versions', digest);
}

/** @param {string} root @param {string} backyardHome @param {string} [candidate] */
/** @param {{id: string, desktopQuitReceipt?: boolean} | null} transaction @param {DesktopQuitStatus} status */
export async function reportWindowsDesktopQuit(transaction, status) {
  if (!transaction?.desktopQuitReceipt) return;
  const socket = createConnection(desktopQuitChannel(transaction.id));
  socket.setTimeout(1000, () => socket.destroy(new Error('安装器退出回执连接超时')));
  const closed = once(socket, 'close');
  socket.end(status);
  await closed;
}

/** @param {string} root @param {string} backyardHome @param {string} [updateId] @param {boolean} [closingTrial] */
export async function closeInstalledDesktop(root, backyardHome, updateId, closingTrial = false) {
  const windowsRoot = process.env.SystemRoot;
  if (!windowsRoot) throw new Error('无法确定 Windows 系统目录');
  const systemDirectory = path.join(windowsRoot, 'System32');
  const updateRoot = path.join(root, '.backyard-updates');
  await mkdir(updateRoot, { recursive: true });
  if ((await lstat(updateRoot)).isSymbolicLink() ||
      await realpath(updateRoot) !== path.join(await realpath(root), '.backyard-updates')) {
    throw new Error('安装事务目录不能重定向');
  }
  const active = path.join(updateRoot, 'active.json');
  const trial = closingTrial ? JSON.parse(readFileSync(active, 'utf8')) : null;
  if (closingTrial && (trial.id !== updateId || trial.backyardHome !== backyardHome ||
      !/^[a-f0-9]{64}$/.test(trial.manifestSha256))) {
    throw new Error('试启动退出请求与安装事务不一致');
  }
  const id = updateId ?? randomUUID();
  const channel = desktopQuitChannel(id);
  const wait = new AbortController();
  const sockets = new Set();
  let accepted = false;
  let missingInstance = false;
  const receipts = createServer(socket => {
    sockets.add(socket);
    socket.setTimeout(1000, () => socket.destroy());
    socket.setEncoding('utf8');
    let status = '';
    socket.on('data', chunk => {
      status += chunk;
      if (status.length > 32) socket.destroy();
    });
    socket.on('error', error => wait.abort(error));
    socket.once('close', () => sockets.delete(socket));
    socket.once('end', () => {
      if (status === 'accepted') accepted = true;
      if (status === 'no-instance' && closingTrial) {
        // 试启动进程可能已释放单实例锁。继续等待 PowerShell 中此前打开的进程句柄。
        missingInstance = true;
        return;
      }
      const failure = desktopQuitFailures.get(status);
      if (failure) wait.abort(new DesktopQuitError(failure.code, failure.message));
    });
  });
  const listening = once(receipts, 'listening');
  receipts.listen(channel);
  await listening;
  receipts.on('error', error => wait.abort(error));
  try {
    // TODO: 已验收升级基线均有退出回执后，去掉无回执的诊断分支。0.0.60 及以前
    // 不发送回执，但仍通过同一个事务授权关闭，并以原进程句柄退出为成功条件。
    if (!updateId) await writeFile(active, JSON.stringify({ id, backyardHome, desktopQuitReceipt: true, closeOnly: true }), { flag: 'wx' });
    try {
      // NSIS 的工作目录包含原生 System.dll，不能交给 Add-Type 解析 .NET 引用。
      await promisify(execFile)(path.join(systemDirectory, 'WindowsPowerShell', 'v1.0', 'powershell.exe'),
      ['-NoProfile', '-NonInteractive', '-Command', String.raw`
        $ErrorActionPreference = 'Stop'
        [Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)
        $desktop = $env:BACKYARD_INSTALL_DESKTOP
        $session = [Diagnostics.Process]::GetCurrentProcess().SessionId
        $running = @(Get-Process -Name backyard -ErrorAction SilentlyContinue | Where-Object {
          $_.SessionId -eq $session -and $_.Path -ieq $desktop
        })
        if (!$running) { return }
        foreach ($process in $running) { $null = $process.Handle }
        Add-Type -TypeDefinition @'
        using System;
        using System.IO;
        using System.IO.Pipes;
        using System.Runtime.InteropServices;
        using System.Security.AccessControl;
        using System.Security.Principal;
        using Microsoft.Win32.SafeHandles;

        public static class BackyardDesktopToken {
          public sealed class Owner {
            public SecurityIdentifier User;
            public bool Elevated;
          }

          [DllImport("advapi32.dll")]
          static extern bool OpenProcessToken(IntPtr process, uint access, out SafeAccessTokenHandle token);

          [DllImport("advapi32.dll")]
          static extern bool GetTokenInformation(SafeAccessTokenHandle token, int kind,
            out int value, int size, out int returned);

          public static Owner GetOwner(IntPtr process) {
            const uint TOKEN_QUERY = 8;
            const int TokenElevation = 20;
            SafeAccessTokenHandle token;
            if (!OpenProcessToken(process, TOKEN_QUERY, out token)) return null;
            using (token) {
              int elevated, returned;
              if (!GetTokenInformation(token, TokenElevation, out elevated, sizeof(int), out returned)) return null;
              using (var identity = new WindowsIdentity(token.DangerousGetHandle())) {
                return new Owner { User = identity.User, Elevated = elevated != 0 };
              }
            }
          }

          public static void AllowReceipts(string channel, Owner[] owners) {
            var aclRights = PipeAccessRights.ReadWrite | PipeAccessRights.ChangePermissions;
            using (var pipe = new NamedPipeClientStream(".", Path.GetFileName(channel), aclRights, PipeOptions.None,
                TokenImpersonationLevel.Identification, HandleInheritability.None)) {
              pipe.Connect(1000);
              var acl = pipe.GetAccessControl();
              var rights = PipeAccessRights.ReadWrite | PipeAccessRights.CreateNewInstance;
              foreach (var owner in owners) {
                acl.AddAccessRule(new PipeAccessRule(owner.User, rights, AccessControlType.Allow));
              }
              pipe.SetAccessControl(acl);
            }
          }
        }
'@
        $owners = @($running | ForEach-Object { [BackyardDesktopToken]::GetOwner($_.Handle) } | Where-Object { $_ })
        if (!$owners) { throw '无法确定正在运行的 Backyard 桌面用户。' }
        # 提权进程创建的默认管道拒绝普通桌面写入；只向已识别的桌面用户授予连接权限。
        [BackyardDesktopToken]::AllowReceipts($env:BACKYARD_INSTALL_QUIT_PIPE, $owners)
        $user = [Security.Principal.WindowsIdentity]::GetCurrent().User
        $quit = "--update-quit=$env:BACKYARD_INSTALL_QUIT"
        if ($owners | Where-Object { $_.Elevated -and $_.User.Equals($user) } | Select-Object -First 1) {
          # Windows 会阻止普通 Explorer 向提权实例发送 Electron 的单实例通知。
          # 已提权且同属当前用户时，用同等级令牌启动仅发送退出请求的次实例。
          Start-Process -FilePath $desktop -ArgumentList '--installed-tray', $quit
        } else {
          # 普通桌面和使用另一账户提权的安装继续使用交互用户的 Shell。
          & $env:BACKYARD_INSTALL_LAUNCHER --installer-launch $desktop "--installed-tray $quit"
          if ($LASTEXITCODE -ne 0) { throw '无法通过交互桌面发送退出请求。' }
        }
        $deadline = [Diagnostics.Stopwatch]::StartNew()
        foreach ($process in $running) {
          if (!$process.WaitForExit([Math]::Max(0, 45000 - [int]$deadline.ElapsedMilliseconds))) {
            throw "BACKYARD_DESKTOP_EXIT_TIMEOUT pid=$($process.Id)"
          }
        }
      `], { cwd: systemDirectory, windowsHide: true, timeout: 60_000, signal: wait.signal,
        env: { ...process.env, BACKYARD_NO_PAUSE: '1',
        BACKYARD_INSTALL_LAUNCHER: path.join(root, 'Backyard.exe'),
        BACKYARD_INSTALL_DESKTOP: path.join(closingTrial ? root : currentProgramRoot(root),
          ...(closingTrial ? ['versions', trial.manifestSha256] : []), 'runtime', 'desktop', 'backyard.exe'), BACKYARD_INSTALL_QUIT: id,
        BACKYARD_INSTALL_QUIT_PIPE: channel,
      } }).catch(error => {
        if (wait.signal.aborted) throw wait.signal.reason;
        const detail = error.stderr?.trim();
        const timedOut = detail?.match(/BACKYARD_DESKTOP_EXIT_TIMEOUT pid=(\d+)/);
        if (timedOut && missingInstance) {
          throw new DesktopQuitError(23, `试启动桌面进程 ${timedOut[1]} 尚未释放程序文件。`);
        }
        if (timedOut) throw new DesktopQuitError(accepted ? 23 : 24, `桌面进程 ${timedOut[1]} 未退出：${accepted
          ? '桌面已确认接收请求，但尚未关闭。'
          : '未收到桌面确认。请从托盘退出后重试。'}`);
        throw new Error(detail || (error.killed ? '等待 Backyard 桌面退出超时。' : `无法执行桌面退出请求（${error.code}）。`));
      });
    } finally {
      if (!updateId) await unlink(active);
    }
  } finally {
    for (const socket of sockets) socket.destroy();
    await new Promise(resolve => receipts.close(resolve));
  }
}

/** @typedef {{
 * readLauncherLock(home: string): {value: {manifest_path: string; pid: number; token: string}} | null;
 * processIsAlive(pid: number): boolean;
 * stopLauncher(options: {backyardHome: string; expectedToken: string; allowForce: boolean; requireIdle?: boolean}): Promise<{status: string}>;
 * }} InstalledLauncherOwner */

/**
 * 实例身份和停止沿用 Launcher owner。
 * @param {{ installationRoot: string; environment?: NodeJS.ProcessEnv; backyardHome?: string; requireIdle?: boolean;
 *   loadOwner?: (root: string) => Promise<InstalledLauncherOwner> }} options
 */
export async function stopInstalledWindowsLauncher({ installationRoot, environment = process.env,
  backyardHome = path.resolve(environment.BACKYARD_HOME?.trim() || path.join(homedir(), '.backyard')),
  requireIdle = false,
  loadOwner = async root => ({
    ...await import(pathToFileURL(path.join(root, 'launcher/src/instance-lock.mjs')).href),
    ...await import(pathToFileURL(path.join(root, 'launcher/src/stop.mjs')).href),
  }),
}) {
  const root = path.resolve(installationRoot);
  for (const entry of ['runtime', 'launcher']) {
    const relative = path.relative(path.join(root, entry), backyardHome);
    if (relative === '' || (!relative.startsWith('..' + path.sep) && relative !== '..' && !path.isAbsolute(relative))) {
      throw new Error(`BACKYARD_HOME 位于待替换程序目录内，停止安装以保留用户数据：${backyardHome}`);
    }
  }
  const owner = await loadOwner(currentProgramRoot(root));
  const lock = owner.readLauncherLock(backyardHome);
  if (lock === null) return true;
  const manifest = path.join(currentProgramRoot(root), 'runtime/runtime-manifest.json');
  if (path.relative(manifest, path.resolve(lock.value.manifest_path)) !== '') {
    if (owner.processIsAlive(lock.value.pid)) {
      throw new Error(`同一 Home 的后台属于其它安装，未停止：${lock.value.manifest_path}。请先关闭该实例再安装。`);
    }
    return true;
  }
  const wasRunning = owner.processIsAlive(lock.value.pid);
  await access(manifest);
  const outcome = await owner.stopLauncher({ backyardHome, expectedToken: lock.value.token, allowForce: false,
    ...(requireIdle && { requireIdle }) });
  if (outcome.status === 'blocked') return false;
  if (outcome.status === 'stopped' || (!wasRunning && ['not-running', 'stale-lock-removed'].includes(outcome.status))) return true;
  throw new Error(`未取得原 Launcher 正常停止回执：pid=${lock.value.pid} status=${outcome.status}`);
}

// 在线更新也会把该模块打进 worker，只有独立维护脚本才执行下面的入口。
if (!process.versions.electron && process.argv[1] && path.basename(process.argv[1]) === 'windows-lifecycle.mjs' &&
    import.meta.url === pathToFileURL(path.resolve(process.argv[1])).href) {
  const [, , installationRoot, mode, installLog] = process.argv;
  if (!installationRoot || !['--close-desktop', '--close-trial', '--current-digest', '--remove-versions', '--stop', '--stop-when-idle'].includes(mode) ||
      (mode === '--close-desktop' ? installLog !== undefined : !installLog) || process.argv.length > 5) {
    throw new Error('用法：windows-lifecycle.mjs <已安装程序目录> --close-desktop | --current-digest <回执路径> | (--close-trial|--remove-versions|--stop|--stop-when-idle) <安装日志或事务 ID>');
  }
  // 默认 Home 跟随实际用户目录。Windows 的目录短名或联接不能成为另一个 Electron 实例身份。
  const backyardHome = path.resolve(process.env.BACKYARD_HOME?.trim() || path.join(await realpath(homedir()), '.backyard'));
  if (mode === '--current-digest') {
    const root = path.resolve(installationRoot);
    const selected = currentProgramRoot(root);
    if (selected === root) throw new Error('当前安装缺少已提交版本');
    await writeFile(installLog, path.basename(selected), { encoding: 'utf16le', flag: 'wx' });
  } else if (mode === '--close-desktop') {
    await closeInstalledDesktop(path.resolve(installationRoot), backyardHome).catch(error => {
      console.error(error instanceof Error ? error.message : String(error));
      process.exitCode = error instanceof DesktopQuitError ? error.exitCode : 1;
    });
  } else if (mode === '--close-trial') {
    await closeInstalledDesktop(path.resolve(installationRoot), backyardHome, installLog, true).catch(error => {
      console.error(error instanceof Error ? error.message : String(error));
      process.exitCode = error instanceof DesktopQuitError ? error.exitCode : 1;
    });
  } else if (mode === '--remove-versions') {
    try {
      const root = path.resolve(installationRoot);
      const state = JSON.parse(readFileSync(path.join(root, 'installation.json'), 'utf8'));
      if (state.protocol !== 2 || state.home !== backyardHome || state.pending) {
        throw new Error('安装记录 Home 或事务状态不一致');
      }
      const owned = [];
      for (const [name, pattern] of Object.entries({ versions: /^[a-f0-9]{64}$/, components: /^[a-f0-9]{64}-[a-f0-9-]{36}$/ })) {
        const directory = path.join(root, name);
        const info = await lstat(directory).catch(error => {
          if (name !== 'components' || error.code !== 'ENOENT') throw error;
          return null;
        });
        if (!info) continue;
        if (!info.isDirectory() || versionOccupants(directory)) throw new Error('目录被重定向或仍有进程占用：' + directory);
        for (const entry of await readdir(directory, { withFileTypes: true })) {
          if (!entry.isDirectory() || !pattern.test(entry.name)) throw new Error('存在未登记资产：' + entry.name);
          owned.push(path.join(directory, entry.name));
        }
      }
      for (const directory of owned) await rm(directory, { recursive: true });
    } catch (error) {
      console.error(error);
      process.exitCode = 1;
    }
  } else {
    try {
      const stopped = await stopInstalledWindowsLauncher({ installationRoot, backyardHome, requireIdle: mode === '--stop-when-idle' });
      if (!stopped) process.exitCode = 25;
    } catch (error) {
      // nsExec 的返回文本受代码页和 NSIS 字符串长度限制；直接写入同一份 UTF-16 安装日志。
      const stderr = /** @type {{ stderr?: string }} */ (error)?.stderr;
      appendFileSync(installLog, (stderr?.trim() || (error instanceof Error ? error.message : String(error))) + '\r\n', 'utf16le');
      process.exitCode = 1;
    }
  }
}
