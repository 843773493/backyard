import { binPathFor } from '@vscode/ripgrep-universal';
import { chmodSync, copyFileSync, mkdirSync } from 'node:fs';
import { spawnSync } from 'node:child_process';
import path from 'node:path';
import { pathToFileURL } from 'node:url';

/** 开发和发行使用同一独立制品布局；运行时不访问 node_modules 或 PATH。 */
export function buildRipgrep({ projectRoot = process.cwd(), outputRoot = projectRoot,
  platform = process.platform, arch = process.arch } = {}) {
  const source = binPathFor({ os: platform, arch });
  if (platform !== process.platform || arch !== process.arch) throw new Error('ripgrep 仅支持本机组装与能力验收');
  const probe = spawnSync(source, ['--version'], { encoding: 'utf8', timeout: 5000, maxBuffer: 65536 });
  if (probe.error) throw probe.error;
  if (probe.status !== 0 || !probe.stdout.includes('+pcre2')) throw new Error(`ripgrep 缺少 PCRE2: ${probe.stderr || probe.stdout}`);
  const directory = path.join(outputRoot, 'out/native/ripgrep');
  mkdirSync(directory, { recursive: true });
  const executable = path.join(directory, platform === 'win32' ? 'rg.exe' : 'rg');
  // 依赖固定在锁文件；复制发生在构建入口，不在普通查询中核摘要。
  copyFileSync(source, executable);
  if (platform !== 'win32') chmodSync(executable, 0o755);
  copyFileSync(new URL('../LICENSE', import.meta.resolve('@vscode/ripgrep-universal')), path.join(directory, 'LICENSE'));
  return { executable, version: probe.stdout.split('\n')[0] };
}

if (process.argv[1] && import.meta.url === pathToFileURL(path.resolve(process.argv[1])).href) {
  console.log(buildRipgrep());
}
