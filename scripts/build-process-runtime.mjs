import { spawnSync } from 'node:child_process';
import { mkdirSync, mkdtempSync, renameSync, rmSync } from 'node:fs';
import path from 'node:path';
import { pathToFileURL } from 'node:url';

export function buildProcessRuntime({ projectRoot = process.cwd(), outputRoot = projectRoot } = {}) {
  const windows = process.platform === 'win32';
  const platform = { darwin: 'macos', linux: 'linux', win32: 'windows' }[process.platform];
  if (!platform) throw new Error(`进程运行时不支持构建平台: ${process.platform}`);
  const filename = windows ? 'supervise.exe' : 'supervise';
  const source = path.join(projectRoot, 'packages/process-runtime/src', platform, 'supervise.c');
  const compiler = windows ? (process.env.BACKYARD_WINDOWS_CC ?? 'gcc') : (process.env.CC ?? 'cc');
  const flags = windows ? ['-municode', '-mconsole', '-s', '-Wl,--no-insert-timestamp'] : [];
  const directory = path.join(outputRoot, 'out/native/process-runtime');
  mkdirSync(directory, { recursive: true });
  const temporary = mkdtempSync(path.join(directory, '.build-'));
  try {
    const staged = path.join(temporary, filename);
    const result = spawnSync(compiler, ['-std=c11', '-O2', '-Wall', '-Wextra', '-Werror', ...flags,
      source, '-o', staged], { stdio: 'inherit', timeout: 30_000 });
    if (result.error) throw result.error;
    if (result.status !== 0) throw new Error(`原生进程监督器构建失败: exit=${result.status} signal=${result.signal}`);
    const executable = path.join(directory, filename);
    renameSync(staged, executable);
    return executable;
  } finally {
    rmSync(temporary, { recursive: true, force: true });
  }
}

if (process.argv[1] && import.meta.url === pathToFileURL(path.resolve(process.argv[1])).href) {
  buildProcessRuntime();
}
