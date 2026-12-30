import { expect, test } from 'bun:test';
import { spawn, spawnSync } from 'node:child_process';
import { once } from 'node:events';
import { beginWindowsSwitch, readWindowsInstallation, settleWindowsSwitch } from '../../packages/launcher/src/configuration/windows-installation.mjs';
import { randomUUID } from 'node:crypto';
import { copyFileSync, mkdirSync, readFileSync, writeFileSync, existsSync, realpathSync, symlinkSync } from 'node:fs';
import path from 'node:path';
import { pathToFileURL } from 'node:url';
import { launchInstalledDesktop, stopInstalledWindowsLauncher, versionOccupants } from './windows-lifecycle.mjs';

const output = path.resolve('out/tests/packaging/installers/windows-lifecycle');
const runId = randomUUID();
const helper = path.resolve('packaging/installers/windows-lifecycle.mjs');
const lockOwner = pathToFileURL(path.resolve('packages/launcher/src/instance-lock.mjs')).href;

test.skipIf(process.platform === 'win32')('在线切换完成后通过桌面 Shell 打开已选版本，不重复等待安装锁', async () => {
  const root = path.join(output, 'workspace', runId, '更新后打开');
  mkdirSync(root, { recursive: true });
  const launcher = path.join(root, 'Backyard.exe');
  const args = launcher + '.args';
  writeFileSync(launcher, '#!/bin/sh\nprintf "%s\\n" "$@" > "$0.args"\n', { mode: 0o755 });
  for (const idle of [true, false]) {
    await launchInstalledDesktop(root, idle);
    expect(readFileSync(args, 'utf8').trim().split('\n')).toEqual([
      '--installer-launch', launcher, idle ? '--desktop --installed-tray' : '--desktop --installed-tray --show-client',
    ]);
  }
});

test('安装器从中文路径只读取已提交代的摘要，拒绝复用旧回执', () => {
  const root = path.join(output, 'workspace', runId, '中文 安装目录');
  mkdirSync(root, { recursive: true });
  const receipt = path.join(root, '当前版本.digest');
  const command = () => spawnSync(process.execPath, [helper, root, '--current-digest', receipt], { encoding: 'utf8', timeout: 10_000 });
  expect(command().status).toBe(1);
  expect(existsSync(receipt)).toBe(false);
  const digest = '0a'.repeat(32);
  writeFileSync(path.join(root, 'installation.json'), JSON.stringify({
    protocol: 2, current: { manifest_sha256: digest }, previous: { manifest_sha256: 'b'.repeat(64) },
  }));
  expect(command()).toMatchObject({ status: 0, stdout: '' });
  expect(readFileSync(receipt, 'utf16le')).toBe(digest);
  expect(command().status).toBe(1);
});

for (const scenario of ['idle', 'owned', 'busy', 'foreign', 'foreign-stale', 'corrupt', 'stop-failed', 'lost-receipt']) {
  test(`真实安装维护入口/${scenario}按原 Launcher 身份处理`, () => {
    const workspace = path.join(output, 'workspace', runId, scenario);
    const artifacts = path.join(output, 'artifacts', runId, scenario);
    const root = path.join(workspace, '安装目录 with spaces');
    const home = path.join(workspace, '用户 Home');
    const record = path.join(artifacts, 'stop.json');
    for (const dir of [artifacts, path.join(root, 'launcher/src'), path.join(root, 'runtime'), path.join(home, 'state')]) mkdirSync(dir, { recursive: true });
    writeFileSync(path.join(root, 'runtime/runtime-manifest.json'), '{}');
    writeFileSync(path.join(root, 'launcher/src/instance-lock.mjs'), `export { readLauncherLock, processIsAlive } from ${JSON.stringify(lockOwner)};`);
    writeFileSync(path.join(root, 'launcher/src/stop.mjs'), `import { writeFileSync } from 'node:fs';
export async function stopLauncher(input) {
  ${scenario === 'stop-failed' ? 'throw new Error("控制通道拒绝停止");' : `writeFileSync(${JSON.stringify(record)}, JSON.stringify(input));`}
  if (${scenario === 'lost-receipt'}) return { status: 'not-running' };
  return { status: input.requireIdle ? 'blocked' : 'stopped' };
}`);
    if (scenario !== 'idle') {
      const lock = { schema_version: 1, pid: scenario === 'foreign-stale' ? 2147483647 : process.pid,
        token: 'original-token', version: '1.2.3', distribution: 'standalone',
        manifest_path: path.join(root, scenario.startsWith('foreign') ? 'npm-runtime' : 'runtime', 'runtime-manifest.json') };
      writeFileSync(path.join(home, 'state/launcher.lock'), scenario === 'corrupt' ? '{broken' : JSON.stringify(lock));
    }
    writeFileSync(path.join(home, 'keep.txt'), '用户数据');
    const installLog = path.join(artifacts, 'installer.log');
    const command = [process.execPath, helper, root, scenario === 'busy' ? '--stop-when-idle' : '--stop', installLog];
    const result = spawnSync(command[0], command.slice(1), { env: { ...process.env, BACKYARD_HOME: home }, encoding: 'utf8', timeout: 10_000 });
    writeFileSync(path.join(artifacts, 'stdout.raw'), result.stdout ?? '');
    writeFileSync(path.join(artifacts, 'stderr.raw'), result.stderr ?? '');
    writeFileSync(path.join(artifacts, 'result.json'), JSON.stringify({ command, status: result.status, signal: result.signal, error: result.error?.message }));
    expect(result.error).toBeUndefined();
    expect(result.signal).toBeNull();
    const failures = { foreign: '属于其它安装', corrupt: '读取 Launcher 锁失败', 'stop-failed': '控制通道拒绝停止', 'lost-receipt': '未取得原 Launcher 正常停止回执' };
    if (failures[scenario]) {
      expect(result.status).not.toBe(0);
      expect(readFileSync(installLog, 'utf16le')).toContain(failures[scenario]);
    } else expect(result.status).toBe(scenario === 'busy' ? 25 : 0);
    expect(existsSync(record)).toBe(['owned', 'busy', 'lost-receipt'].includes(scenario));
    if (existsSync(record)) expect(JSON.parse(readFileSync(record, 'utf8'))).toEqual({ backyardHome: home,
      expectedToken: 'original-token', allowForce: false, ...(scenario === 'busy' && { requireIdle: true }) });
    expect(readFileSync(path.join(home, 'keep.txt'), 'utf8')).toBe('用户数据');
  });
}

test('Home 位于待替换目录时，在加载停止 owner 前拒绝', async () => {
  const installationRoot = path.resolve(output, 'workspace', runId, 'unsafe');
  for (const entry of ['launcher', 'runtime']) {
    await expect(stopInstalledWindowsLauncher({ installationRoot,
      environment: { BACKYARD_HOME: path.join(installationRoot, entry, 'user-home') },
      loadOwner() { throw new Error('不得加载'); },
    })).rejects.toThrow('保留用户数据');
  }
});

// 使用真实维护入口和回执连接；本机替身只提供 Explorer 投递和 Windows 进程句柄的结果。
for (const scenario of ['closed', 'legacy-closed', 'no-receipt', 'not-delivered', 'vetoed', 'save-failed', 'accepted-but-running',
  'trial-exited', 'trial-stuck']) {
  test.skipIf(process.platform === 'win32')(`退出回执/${scenario}不冒充桌面进程退出`, () => {
    const workspace = path.join(output, 'workspace', runId, scenario);
    const artifacts = path.join(output, 'artifacts', runId, scenario);
    const root = path.join(workspace, 'Backyard');
    const system = path.join(workspace, 'system');
    const powerShell = path.join(system, 'System32/WindowsPowerShell/v1.0');
    const active = path.join(root, '.backyard-updates/active.json');
    for (const directory of [root, powerShell, artifacts]) mkdirSync(directory, { recursive: true });
    writeFileSync(path.join(workspace, 'System.dll'), 'NSIS 原生插件');
    const environment = { ...process.env, SystemRoot: system, BACKYARD_HOME: path.join(workspace, 'home') };
    let expectedHome = environment.BACKYARD_HOME;
    if (scenario === 'closed') {
      const userProfile = path.join(workspace, 'user-profile');
      mkdirSync(userProfile);
      environment.HOME = path.join(workspace, 'profile-alias');
      delete environment.BACKYARD_HOME;
      symlinkSync(userProfile, environment.HOME, 'dir');
      expectedHome = path.join(realpathSync(userProfile), '.backyard');
    }
    const receipt = { closed: 'accepted', 'not-delivered': 'no-instance', vetoed: 'close-vetoed',
      'save-failed': 'save-failed', 'accepted-but-running': 'accepted',
      'trial-exited': 'no-instance', 'trial-stuck': 'no-instance' }[scenario];
    const closingTrial = scenario.startsWith('trial-');
    writeFileSync(path.join(powerShell, 'powershell.exe'), '#!/bin/sh\nexec node "$0.mjs" "$@"\n', { mode: 0o755 });
    writeFileSync(path.join(powerShell, 'powershell.exe.mjs'), `
import { readFileSync } from 'node:fs';
import { reportWindowsDesktopQuit } from ${JSON.stringify(pathToFileURL(helper).href)};
if (process.cwd() !== ${JSON.stringify(path.join(system, 'System32'))}) {
  throw Error('退出命令继承了安装器的临时目录');
}
// POSIX 用相对 Unix socket 模拟 Windows 全局命名管道，两端须在同一目录解析。
process.chdir(${JSON.stringify(workspace)});
const transaction = JSON.parse(readFileSync(${JSON.stringify(active)}, 'utf8'));
if (transaction.id !== process.env.BACKYARD_INSTALL_QUIT) throw Error('请求与回执不是同一安装事务');
if (transaction.backyardHome !== ${JSON.stringify(expectedHome)}) throw Error('安装事务与桌面使用的 Home 不一致');
${receipt ? `await reportWindowsDesktopQuit(transaction, ${JSON.stringify(receipt)});` : ''}
${closingTrial ? 'await new Promise(resolve => setTimeout(resolve, 100));' : ''}
${['no-receipt', 'accepted-but-running', 'trial-stuck'].includes(scenario) ? `console.error('BACKYARD_DESKTOP_EXIT_TIMEOUT pid=12345'); process.exitCode = 1;` : ''}
${['not-delivered', 'vetoed', 'save-failed'].includes(scenario) ? 'setTimeout(() => process.exit(99), 10000);' : ''}
`);
    const installLog = path.join(artifacts, 'installer.log');
    const transaction = { id: randomUUID(), backyardHome: expectedHome, desktopQuitReceipt: true,
      ...(closingTrial && { manifestSha256: 'a'.repeat(64) }) };
    const runRoot = path.join(path.dirname(active), transaction.id);
    if (closingTrial) {
      mkdirSync(runRoot, { recursive: true });
      writeFileSync(active, JSON.stringify(transaction));
      writeFileSync(path.join(runRoot, 'receipt-plan.json'), JSON.stringify(transaction));
    }
    const command = [Bun.which('node'), helper, root,
      closingTrial ? '--close-trial' : '--close-desktop', ...(closingTrial ? [transaction.id] : [])];
    const result = spawnSync(command[0], command.slice(1), { cwd: workspace,
      env: environment,
      encoding: 'utf8', timeout: 5_000 });
    writeFileSync(path.join(artifacts, 'result.json'), JSON.stringify({ command, status: result.status,
      stdout: result.stdout, stderr: result.stderr, signal: result.signal, error: result.error?.message }));
    expect(result.error).toBeUndefined();
    expect(result.signal).toBeNull();
    const failures = { 'no-receipt': '未收到桌面确认', 'not-delivered': '未找到当前 Home', vetoed: '没有同意关闭',
      'save-failed': '保存工作台状态失败', 'accepted-but-running': '12345 未退出：桌面已确认接收请求，但尚未关闭',
      'trial-stuck': '试启动桌面进程 12345 尚未释放程序文件' };
    const failure = failures[scenario];
    const exitCodes = { 'not-delivered': 20, vetoed: 21, 'save-failed': 22,
      'accepted-but-running': 23, 'no-receipt': 24, 'trial-stuck': 23 };
    expect(result.status).toBe(exitCodes[scenario] ?? 0);
    if (failure) expect(result.stderr).toContain(failure);
    if (closingTrial) expect(readFileSync(active, 'utf8')).toBe(JSON.stringify(transaction));
    else expect(existsSync(active)).toBe(false);
  });
}

// 仅使用隔离安装选择、控制管道和真实进程。候选退出码由 supervisor 的双代用例单独核验。
for (const scenario of ['normal', 'empty', 'candidate-failed', 'dropped']) {
  test.skipIf(process.platform !== 'win32')(`Windows 切换只接受本次正常停止/${scenario}`, async () => {
    const root = path.join(output, 'workspace', runId, scenario);
    const home = path.join(root, 'home');
    const current = { version: '1.0.0', manifest_sha256: 'a'.repeat(64) };
    const target = { version: '1.0.1', manifest_sha256: 'b'.repeat(64) };
    const old = path.join(root, 'versions', current.manifest_sha256);
    const next = path.join(root, 'versions', target.manifest_sha256);
    const state = { protocol: 2, edition: 'stable', home, current, previous: null, pending: null };
    const src = path.join(old, 'launcher', 'src');
    const endpoint = pathToFileURL(path.resolve('packages/launcher/src/gateway/control-channel.mjs')).href;
    const stop = pathToFileURL(path.resolve('packages/launcher/src/stop.mjs')).href;
    const manifest = path.join(old, 'runtime', 'runtime-manifest.json');
    const credentials = path.join(home, 'state', 'gateway', 'credentials');
    for (const dir of [src, next, credentials, path.dirname(manifest)]) mkdirSync(dir, { recursive: true });
    writeFileSync(path.join(root, 'installation.json'), JSON.stringify(state));
    writeFileSync(path.join(src, 'instance-lock.mjs'), `export * from ${JSON.stringify(lockOwner)};`);
    writeFileSync(path.join(src, 'stop.mjs'), `export * from ${JSON.stringify(stop)};`);
    writeFileSync(path.join(credentials, 'local-token'), 'fixture-token');
    writeFileSync(manifest, '{}');
    const pending = await beginWindowsSwitch(root, state, target);
    let exited;
    if (scenario !== 'empty') {
      const exe = path.join(old, 'node.exe');
      copyFileSync(Bun.which('node'), exe);
      const child = spawn(exe, ['--input-type=module', '-e', `
        import { createGatewaySupervisorControl, gatewaySupervisorControlAddress } from ${JSON.stringify(endpoint)};
        const address = gatewaySupervisorControlAddress(${JSON.stringify(home)});
        const control = createGatewaySupervisorControl({address, onHandoff() { throw new Error('未请求交接'); }, onStop(payload) {
          if (payload.pid !== process.pid || payload.launcher_token !== "test-install" || payload.token !== "fixture-token") process.exit(2);
          if (${scenario === 'dropped'}) process.exit(0);
          setTimeout(() => process.exit(0), 100);
          if (${scenario === 'candidate-failed'}) throw new Error('候选 Gateway 未正常退出: exit=9');
          return {accepted:true, pid:process.pid};
        }});
        await control.listen();
        setTimeout(() => process.exit(3), 20000);
        console.log('ready');
      `], { stdio: ['ignore', 'pipe', 'inherit'], windowsHide: true });
      exited = once(child, 'exit');
      await Promise.race([once(child.stdout, 'data'), exited.then(() => { throw new Error('控制服务未就绪即退出'); })]);
      writeFileSync(path.join(home, 'state', 'launcher.lock'), JSON.stringify({ schema_version: 1, pid: child.pid,
        token: 'test-install', manifest_path: manifest, distribution: 'standalone', version: current.version }));
      expect(versionOccupants(old)).toContain(String(child.pid));
    }
    let failure;
    try {
      await stopInstalledWindowsLauncher({ installationRoot: root, backyardHome: home });
    } catch (error) {
      failure = error;
    }
    if (exited) expect((await exited)[0]).toBe(0);
    expect(versionOccupants(old)).toBe('');
    const frozen = await readWindowsInstallation(root);
    if (scenario === 'normal' || scenario === 'empty') {
      expect(failure).toBeUndefined();
      const result = { id: pending.id, operation: pending.id, status: 'ready', installation: root, backyardHome: home,
        current_version: target.version, ...target, pid: process.pid };
      await settleWindowsSwitch(root, frozen, pending, result, { accepted: true, runtime: { applicationRoot: process.cwd() } });
      expect((await readWindowsInstallation(root)).current).toEqual(target);
    } else {
      expect(failure.message).toMatch(scenario === 'candidate-failed' ? /exit=9/ : /控制连接|ECONNRESET|EPIPE/);
      await settleWindowsSwitch(root, frozen, pending, null, { accepted: false, attempted: false, failure: failure.message });
      expect(await readWindowsInstallation(root)).toMatchObject({ current, pending: null, failure: { error: failure.message } });
      expect(existsSync(pending.receipt)).toBe(false);
    }
  }, 30_000);
}
