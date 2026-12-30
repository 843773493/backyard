import { expect, test } from 'bun:test';
import { randomUUID } from 'node:crypto';
import { mkdirSync, readFileSync } from 'node:fs';
import path from 'node:path';

const worker = path.resolve('packaging/installers/windows-apply-update.mjs');

test('在线更新拒绝没有已安装组件基线的入口并保留可读取错误', () => {
  const root = path.resolve('out/tests/packaging/installers/windows-apply-update/workspace', randomUUID());
  mkdirSync(root, { recursive: true });
  const id = randomUUID();
  const result = Bun.spawnSync([process.execPath, worker, id, '--restart', root], {
    cwd: root, timeout: 10_000,
  });
  expect(result.exitCode).toBe(1);
  const error = readFileSync(path.join(root, '.backyard-updates', id, 'error.txt'), 'utf8');
  expect(error).toContain('当前安装不支持组件在线更新');
});

test('在线更新不接受未知动作', () => {
  const root = path.resolve('out/tests/packaging/installers/windows-apply-update/workspace', randomUUID());
  mkdirSync(root, { recursive: true });
  const result = Bun.spawnSync([process.execPath, worker, randomUUID(), '--legacy-worker', root], {
    cwd: root, timeout: 10_000,
  });
  expect(result.exitCode).toBe(1);
  expect(result.stderr.toString()).toContain('未知 Windows 更新动作');
});

// 在独立 Bun 进程注入已验证的计划和系统边界，实际执行 worker 的事务分支与安装记录读写。
async function runFailedSwitch(reason, restoreFails) {
  const { mock } = await import('bun:test');
  const { mkdir, writeFile } = await import('node:fs/promises');
  const { default: path } = await import('node:path');
  const base = path.resolve('packages/launcher/src/configuration');
  const { sha256 } = await import(path.join(base, 'component-manifest.mjs'));
  const [, , id, , root] = process.argv;
  const home = path.join(root, 'home');
  const run = path.join(root, '.backyard-updates', id);
  const current = { version: '1.0.0', manifest_sha256: 'a'.repeat(64) };
  const manifest = { version: '1.0.1', components: [] };
  const digest = sha256(JSON.stringify(manifest));
  const index = { sequence: 1, digest: 'b'.repeat(64), expires_at: new Date(Date.now() + 60000).toISOString() };
  const state = { protocol: 2, edition: 'stable', home, current, pending: null };
  const descriptor = path.join(run, 'plan.json');
  await mkdir(run, { recursive: true });
  await mkdir(path.join(root, 'versions', digest), { recursive: true });
  await writeFile(path.join(root, 'installation.json'), JSON.stringify(state));
  await writeFile(descriptor, JSON.stringify({ generation: 1, archives: [], index: '', manifest: '' }));
  await writeFile(path.join(run, 'receipt-plan.json'), JSON.stringify({ id, home, descriptor, from: 1,
    digest, indexDigest: index.digest, expiresAt: Date.parse(index.expires_at) }));
  mock.module(path.join(base, 'windows-component-plan.mjs'), () => ({
    checkWindowsUpdateSpace: () => {},
    readWindowsComponentInstallation: () => ({ state, installed: { generation: 1 } }),
    validateWindowsUpdate: () => ({ status: 'available', index, manifest, required: [] }),
  }));
  const selection = path.join(base, 'windows-installation.mjs');
  const original = { ...await import(selection) };
  mock.module(selection, () => ({ ...original, verifyWindowsVersion: () => {} }));
  mock.module(path.join(base, 'windows-trial.mjs'), () => ({ readWindowsInstalledHome: () => home }));
  const actions = [];
  mock.module(path.resolve('packaging/installers/windows-lifecycle.mjs'), () => ({
    queryWindows: () => root,
    matchesWindowsProcess: () => false,
    closeInstalledDesktop: () => actions.push('close'),
    stopInstalledWindowsLauncher: () => { actions.push('stop'); throw new Error(reason); },
    versionOccupants: () => '',
    launchInstalledDesktop: () => {
      actions.push('restore');
      if (restoreFails) throw new Error('原桌面重开失败');
    },
  }));
  mock.module('node:child_process', () => ({ spawn: () => { actions.push('trial'); throw new Error('意外试启动'); } }));
  await import(process.argv[1]);
  console.log(JSON.stringify(actions));
}

for (const [reason, restoreFails] of [['候选退出码 9', false], ['控制连接已断开', true]]) {
  test(`停止失败时更新 worker 不试启动并保留首错/${reason}`, () => {
    const id = randomUUID();
    const root = path.resolve('out/tests/packaging/installers/windows-apply-update/workspace', id);
    const script = `process.argv = ${JSON.stringify([process.execPath, worker, id, '--restart', root])};
      await (${runFailedSwitch.toString()})(${JSON.stringify(reason)}, ${restoreFails});`;
    const result = Bun.spawnSync([process.execPath, '-e', script], { timeout: 10000 });
    expect(result.exitCode).toBe(1);
    expect(result.stdout.toString().trim(), result.stderr.toString()).toBe('["close","stop","restore"]');
    const state = JSON.parse(readFileSync(path.join(root, 'installation.json'), 'utf8'));
    expect(state).toMatchObject({ current: { version: '1.0.0' }, pending: null, failure: { operation: id, error: reason } });
    expect(state.skipped_digest).toBeUndefined();
    const error = readFileSync(path.join(root, '.backyard-updates', id, 'error.txt'), 'utf8');
    expect(error).toContain(reason);
    if (restoreFails) expect(error).toContain('原桌面重开失败');
  });
}
