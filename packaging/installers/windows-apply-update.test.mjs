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
