import { expect, test } from 'bun:test';
import { randomUUID } from 'node:crypto';
import { access, mkdir, readFile, writeFile } from 'node:fs/promises';
import { join, resolve } from 'node:path';
import { buildExtensions } from './extensions.mjs';

const fixtures = resolve('out/tests/src/clients/workbench/scripts/extensions/workspace', randomUUID());

for (const ancestor of ['plain', 'tests', 'test', 'node_modules']) {
  test(`扩展构建过滤源目录并清理暂存依赖，允许祖先目录 ${ancestor}`, async () => {
    const root = join(fixtures, ancestor, 'source');
    const files = {
      'upstream/extensions/esbuild-extension-common.mts': 'options.alias = { };',
      'upstream/extensions/sample/package.json': JSON.stringify({ name: 'sample', browser: './browser.js' }),
      'upstream/extensions/sample/client/package.json': '{"dependencies":{"shared":"1.0.0"}}',
      'node_modules/shared/index.js': '共享浏览器依赖',
      'node_modules/oss-shared-1.0.0/index.js': '锁定的客户端依赖',
      'upstream/extensions/sample/browser.js': 'export const message = "实际扩展内容";',
      'upstream/extensions/sample/test/private.js': '不得复制',
      'upstream/extensions/sample/tests/private.js': '不得复制',
      'upstream/extensions/sample/node_modules/private/index.js': '不得发布依赖目录',
      'upstream/extensions/simple-browser/package.json': JSON.stringify({ name: 'simple-browser', browser: './browser.js' }),
      'upstream/build/lib/buildEvents.ts': 'export {};',
      'upstream/src/tsconfig.json': '{}',
      'upstream/src/tsconfig.base.json': '{}',
      'upstream/remote/web/package.json': '{"dependencies":{"shared":"1.0.0"}}',
    };
    for (const [name, body] of Object.entries(files)) {
      const target = join(root, name);
      await mkdir(resolve(target, '..'), { recursive: true });
      await writeFile(target, body);
    }
    await mkdir(join(root, 'node_modules'), { recursive: true });
    const dist = join(root, 'dist');
    await mkdir(dist);
    const extensions = await buildExtensions(root, dist, (_path, contents) => contents);
    expect(extensions).toEqual([{ extensionPath: 'sample', packageJSON: { name: 'sample', browser: './browser.js' },
      packageNLS: undefined }]);
    expect(await readFile(join(dist, 'extensions/sample/browser.js'), 'utf8'))
      .toBe(files['upstream/extensions/sample/browser.js']);
    for (const name of ['test', 'tests', 'node_modules', 'client/node_modules']) {
      await expect(access(join(dist, 'extensions/sample', name))).rejects.toMatchObject({ code: 'ENOENT' });
    }
    expect(await readFile(join(root, 'node_modules/oss-shared-1.0.0/index.js'), 'utf8'))
      .toBe(files['node_modules/oss-shared-1.0.0/index.js']);
    await expect(access(join(dist, '.build'))).rejects.toMatchObject({ code: 'ENOENT' });
    await expect(access(join(dist, 'extensions/simple-browser'))).rejects.toMatchObject({ code: 'ENOENT' });
    expect(await readFile(join(root, 'upstream/extensions/esbuild-extension-common.mts'), 'utf8'))
      .toBe(files['upstream/extensions/esbuild-extension-common.mts']);
  });
}
