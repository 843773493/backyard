import { execFile } from 'node:child_process';
import { randomUUID } from 'node:crypto';
import { access, lstat, mkdir, realpath, unlink, writeFile } from 'node:fs/promises';
import { homedir } from 'node:os';
import path from 'node:path';
import { pathToFileURL } from 'node:url';
import { promisify } from 'node:util';

/** @param {string} root @param {string} boxteamHome */
async function closeInstalledDesktop(root, boxteamHome) {
  const windowsRoot = process.env.SystemRoot;
  if (!windowsRoot) throw new Error('无法确定 Windows 系统目录');
  const updateRoot = path.join(root, '.boxteam-updates');
  await mkdir(updateRoot, { recursive: true });
  if ((await lstat(updateRoot)).isSymbolicLink() ||
      await realpath(updateRoot) !== path.join(await realpath(root), '.boxteam-updates')) {
    throw new Error('安装事务目录不能重定向');
  }
  const active = path.join(updateRoot, 'active.json');
  const id = randomUUID();
  // 0.0.44 起支持事务授权的桌面退出。离线升级也使用同一入口，完成或失败即释放授权。
  await writeFile(active, JSON.stringify({ id, boxteamHome }), { flag: 'wx' });
  try {
    await promisify(execFile)(path.join(windowsRoot, 'System32', 'WindowsPowerShell', 'v1.0', 'powershell.exe'),
      ['-NoProfile', '-NonInteractive', '-Command', String.raw`
        $ErrorActionPreference = 'Stop'
        [Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)
        $desktop = $env:BOXTEAM_INSTALL_DESKTOP
        $session = [Diagnostics.Process]::GetCurrentProcess().SessionId
        $running = @(Get-Process -Name boxteam -ErrorAction SilentlyContinue | Where-Object {
          $_.SessionId -eq $session -and $_.Path -ieq $desktop
        })
        if (!$running) { return }
        foreach ($process in $running) { $null = $process.Handle }
        # 由交互桌面启动次实例，沿用正在运行的用户身份与 Electron 单实例入口。
        & $env:BOXTEAM_INSTALL_LAUNCHER --installer-launch $desktop "--installed-tray --update-quit=$env:BOXTEAM_INSTALL_QUIT"
        if ($LASTEXITCODE -ne 0) { throw '无法通过交互桌面发送退出请求。' }
        $deadline = [Diagnostics.Stopwatch]::StartNew()
        foreach ($process in $running) {
          if (!$process.WaitForExit([Math]::Max(0, 45000 - [int]$deadline.ElapsedMilliseconds))) {
            throw "BoxTeam 桌面进程 $($process.Id) 未退出。请完成工作台中的保存或关闭确认，然后重试。"
          }
        }
      `], { windowsHide: true, timeout: 60_000, env: { ...process.env, BOXTEAM_NO_PAUSE: '1',
        BOXTEAM_INSTALL_LAUNCHER: path.join(root, 'BoxTeam.exe'),
        BOXTEAM_INSTALL_DESKTOP: path.join(root, 'runtime', 'desktop', 'boxteam.exe'), BOXTEAM_INSTALL_QUIT: id,
      } }).catch(error => {
        const detail = error.stderr?.trim();
        throw new Error(detail || (error.killed ? '等待 BoxTeam 桌面退出超时。' : `无法执行桌面退出请求（${error.code}）。`));
      });
  } finally {
    await unlink(active);
  }
}

/** @typedef {{
 * readLauncherLock(home: string): {value: {manifest_path: string; pid: number; token: string}} | null;
 * processIsAlive(pid: number): boolean;
 * stopLauncher(options: {boxteamHome: string; expectedToken: string; allowForce: boolean}): Promise<unknown>;
 * }} InstalledLauncherOwner */

/**
 * 实例身份和停止沿用 Launcher owner。
 * @param {{ installationRoot: string; environment?: NodeJS.ProcessEnv; boxteamHome?: string;
 *   loadOwner?: (root: string) => Promise<InstalledLauncherOwner> }} options
 */
export async function stopInstalledWindowsLauncher({ installationRoot, environment = process.env,
  boxteamHome = path.resolve(environment.BOXTEAM_HOME?.trim() || path.join(homedir(), '.boxteams')),
  loadOwner = async root => ({
    ...await import(pathToFileURL(path.join(root, 'launcher/src/instance-lock.mjs')).href),
    ...await import(pathToFileURL(path.join(root, 'launcher/src/stop.mjs')).href),
  }),
}) {
  const root = path.resolve(installationRoot);
  for (const entry of ['runtime', 'launcher']) {
    const relative = path.relative(path.join(root, entry), boxteamHome);
    if (relative === '' || (!relative.startsWith('..' + path.sep) && relative !== '..' && !path.isAbsolute(relative))) {
      throw new Error(`BOXTEAM_HOME 位于待替换程序目录内，停止安装以保留用户数据：${boxteamHome}`);
    }
  }
  const owner = await loadOwner(root);
  const lock = owner.readLauncherLock(boxteamHome);
  if (lock === null) return;
  const manifest = path.join(root, 'runtime/runtime-manifest.json');
  if (path.relative(manifest, path.resolve(lock.value.manifest_path)) !== '') {
    if (owner.processIsAlive(lock.value.pid)) {
      throw new Error(`同一 Home 的后台属于其它安装，未停止：${lock.value.manifest_path}。请先关闭该实例再安装。`);
    }
    return;
  }
  await access(manifest);
  await owner.stopLauncher({ boxteamHome, expectedToken: lock.value.token, allowForce: false });
}

if (!process.versions.electron && process.argv[1] && import.meta.url === pathToFileURL(path.resolve(process.argv[1])).href) {
  const [, , installationRoot, mode] = process.argv;
  if (!installationRoot || (mode !== undefined && mode !== '--close-desktop') || process.argv.length > 4) {
    throw new Error('用法：windows-lifecycle.mjs <已安装程序目录> [--close-desktop]');
  }
  if (mode === '--close-desktop') {
    await closeInstalledDesktop(path.resolve(installationRoot),
      path.resolve(process.env.BOXTEAM_HOME?.trim() || path.join(homedir(), '.boxteams')));
  } else {
    await stopInstalledWindowsLauncher({ installationRoot });
  }
}
