import { expect, test } from 'bun:test';
import { mkdirSync, mkdtempSync, readFileSync, readdirSync, rmSync } from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { ALPINE_LAKE_FILES, buildAlpineLakeDirectory } from '../assemble.mjs';

test('独立装配使用同一源主题派生背景变体，保留素材及指定发行版本', () => {
  const base = process.env.BACKYARD_TEST_SUITE === 'unit-alpine-lake-package'
    ? path.resolve('out/tests/plugins/alpine-lake/tests/assemble/workspace')
    : os.tmpdir();
  mkdirSync(base, { recursive: true });
  const root = mkdtempSync(path.join(base, 'alpine-lake-'));
  try {
    const source = path.resolve(import.meta.dirname, '..');
    const original = JSON.parse(readFileSync(path.join(source, 'plugin.jsonc'), 'utf8'));
    const output = path.join(root, 'release');
    buildAlpineLakeDirectory({ packageRoot: source, output, packageVersion: '1.0.0+test' });
    expect(readdirSync(output).sort()).toEqual([...ALPINE_LAKE_FILES].sort());
    const first = JSON.parse(readFileSync(path.join(output, 'plugin.jsonc'), 'utf8'));
    expect(first.version).toBe('1.0.0+test');
    const [lake, valley, clear] = first.plugins[0].contributes.themes;
    expect(lake).toEqual(original.plugins[0].contributes.themes[0]);
    expect(valley).toEqual({
      ...lake, id: 'snowy-valley', name: '雪峰溪谷 · Snowy Valley',
      background: { ...lake.background, image: 'snowy-valley.webp', position: 'center' },
    });
    expect(clear).toEqual(original.plugins[0].contributes.themes[1]);
    expect(readFileSync(path.join(output, clear.background.image))).toEqual(readFileSync(path.join(source, 'clear-base.webp')));
    expect(readFileSync(path.join(output, 'alpine-lake.webp'))).toEqual(readFileSync(path.join(source, 'alpine-lake.webp')));
    expect(readFileSync(path.join(output, 'snowy-valley.webp'))).toEqual(readFileSync(path.join(source, 'snowy-valley.webp')));
    expect(() => buildAlpineLakeDirectory({ packageRoot: source, output })).toThrow();
  } finally {
    rmSync(root, { recursive: true, force: true });
  }
});
