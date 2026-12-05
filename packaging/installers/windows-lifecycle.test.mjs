import { expect, test } from 'bun:test';
import { spawnSync } from 'node:child_process';
import { randomUUID } from 'node:crypto';
import { mkdirSync, readFileSync, writeFileSync, existsSync } from 'node:fs';
import path from 'node:path';
import { pathToFileURL } from 'node:url';
import { stopInstalledWindowsLauncher } from './windows-lifecycle.mjs';

const output = path.resolve('out/tests/packaging/installers/windows-lifecycle');
const runId = randomUUID();
const helper = path.resolve('packaging/installers/windows-lifecycle.mjs');
const lockOwner = pathToFileURL(path.resolve('packages/launcher/src/instance-lock.mjs')).href;

for (const scenario of ['idle', 'owned', 'foreign', 'foreign-stale', 'corrupt', 'stop-failed']) {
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
export async function stopLauncher(input) { ${scenario === 'stop-failed' ? 'throw new Error("控制通道拒绝停止");' : `writeFileSync(${JSON.stringify(record)}, JSON.stringify(input));`} }`);
    if (scenario !== 'idle') {
      const lock = { schema_version: 1, pid: scenario === 'foreign-stale' ? 2147483647 : process.pid,
        token: 'original-token', version: '1.2.3', distribution: 'standalone',
        manifest_path: path.join(root, scenario.startsWith('foreign') ? 'npm-runtime' : 'runtime', 'runtime-manifest.json') };
      writeFileSync(path.join(home, 'state/launcher.lock'), scenario === 'corrupt' ? '{broken' : JSON.stringify(lock));
    }
    writeFileSync(path.join(home, 'keep.txt'), '用户数据');
    const command = [process.execPath, helper, root];
    const result = spawnSync(command[0], command.slice(1), { env: { ...process.env, BOXTEAM_HOME: home }, encoding: 'utf8', timeout: 10_000 });
    writeFileSync(path.join(artifacts, 'stdout.raw'), result.stdout ?? '');
    writeFileSync(path.join(artifacts, 'stderr.raw'), result.stderr ?? '');
    writeFileSync(path.join(artifacts, 'result.json'), JSON.stringify({ command, status: result.status, signal: result.signal, error: result.error?.message }));
    expect(result.error).toBeUndefined();
    expect(result.signal).toBeNull();
    const failures = { foreign: '属于其它安装', corrupt: '读取 Launcher 锁失败', 'stop-failed': '控制通道拒绝停止' };
    if (failures[scenario]) {
      expect(result.status).not.toBe(0);
      expect(result.stderr).toContain(failures[scenario]);
    } else expect(result.status).toBe(0);
    expect(existsSync(record)).toBe(scenario === 'owned');
    if (scenario === 'owned') expect(JSON.parse(readFileSync(record, 'utf8'))).toEqual({ boxteamHome: home, expectedToken: 'original-token', allowForce: false });
    expect(readFileSync(path.join(home, 'keep.txt'), 'utf8')).toBe('用户数据');
  });
}

test('Home 位于待替换目录时，在加载停止 owner 前拒绝', async () => {
  const installationRoot = path.resolve(output, 'workspace', runId, 'unsafe');
  for (const entry of ['launcher', 'runtime']) {
    await expect(stopInstalledWindowsLauncher({ installationRoot,
      environment: { BOXTEAM_HOME: path.join(installationRoot, entry, 'user-home') },
      loadOwner() { throw new Error('不得加载'); },
    })).rejects.toThrow('保留用户数据');
  }
});
