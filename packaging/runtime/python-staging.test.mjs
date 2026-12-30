import { expect, test } from 'bun:test';
import { createHash, randomUUID } from 'node:crypto';
import { existsSync, mkdirSync, readFileSync, writeFileSync } from 'node:fs';
import { join } from 'node:path';
import { finalizePythonStaging } from './python-staging.mjs';

for (const [target, library, scripts, name] of [
  ['linux-x64', 'lib/python3.12', 'bin', 'monty'],
  ['windows-x64', 'Lib', '../../Scripts', 'monty.exe'],
]) {
  test(`${target} 裁剪脚本后保留可校验的 Monty Worker，复用时不重复移动`, () => {
    const root = join('out/tests/packaging/runtime/python-staging/workspace', randomUUID());
    const packages = join(root, library, 'site-packages');
    const record = kind => join(packages, `pydantic_monty_${kind}-1.7.0.dist-info`, 'RECORD');
    for (const dir of [scripts, 'pydantic_monty_runtime-1.7.0.dist-info', 'pydantic_monty_client-1.7.0.dist-info']) {
      mkdirSync(join(packages, dir), { recursive: true });
    }
    writeFileSync(record('client'), '');
    const hash = createHash('sha256').update('worker').digest('base64url');
    const binary = join(packages, scripts, name);
    writeFileSync(record('runtime'), `${scripts}/${name},sha256=${hash},6\n${scripts}/other,,\n`);
    writeFileSync(binary, 'broken');
    expect(() => finalizePythonStaging(root, target)).toThrow('安装记录不符');
    writeFileSync(binary, 'worker');
    finalizePythonStaging(root, target);
    finalizePythonStaging(root, target, { reusedDependencies: true });
    expect(existsSync(binary)).toBe(false);
    expect(readFileSync(record('runtime'), 'utf8')).toBe(`libexec/${name},sha256=${hash},6\n`);
    expect(readFileSync(join(packages, 'libexec', name), 'utf8')).toBe('worker');
  });
}
