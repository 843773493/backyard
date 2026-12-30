import { expect, test } from 'bun:test';
import { randomUUID } from 'node:crypto';
import { execFileSync } from 'node:child_process';
import { access, mkdir, readdir, readFile, writeFile } from 'node:fs/promises';
import { join, resolve } from 'node:path';
import { buildExtensions } from './extensions.mjs';

const fixtures = resolve('out/tests/src/clients/workbench/scripts/extensions/workspace', randomUUID());

for (const ancestor of ['plain', 'tests', 'test', 'node_modules']) {
  test(`扩展构建过滤源目录并清理暂存依赖，允许祖先目录 ${ancestor}`, async () => {
    const root = join(fixtures, ancestor, 'source');
    const files = {
      'upstream/extensions/esbuild-extension-common.mts': 'options.alias = { };',
      'upstream/pnpm-lock.yaml': `importers:
  extensions/sample/client:
    dependencies:
      shared: {specifier: 1.0.0, version: 1.0.0}
packages: {shared@1.0.0: {}}
snapshots: {shared@1.0.0: {}}`,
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
    expect(extensions).toEqual([{ extensionPath: 'sample', packageJSON: { name: 'sample', browser: './browser.js' } }]);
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

test('内置扩展缓存跨发行输出目录复用，只在扩展输入变化后替换', async () => {
  const root = join(fixtures, 'cache');
  const repository = join(fixtures, 'repository');
  const upstream = join(root, 'upstream');
  const files = {
    'bun.lock': '工作台依赖',
    'upstream/pnpm-lock.yaml': 'importers: {}',
    'package.json': '{"version":"0.0.1"}',
    'upstream/extensions/esbuild-extension-common.mts': 'options.alias = { };',
    'upstream/extensions/markdown-language-features/package.json': '{"name":"markdown-language-features","browser":"./browser.js"}',
    'upstream/extensions/markdown-language-features/src/preview/preview.ts': '原版源码',
    'upstream/extensions/markdown-language-features/esbuild.browser.mts': `
      import { appendFile, readFile, writeFile } from 'node:fs/promises';
      await appendFile('extension-builds.log', 'compiled\\n');
      await writeFile(new URL('./browser.js', import.meta.url), await readFile(new URL('./src/preview/preview.ts', import.meta.url)));
    `,
    'upstream/extensions/search-result/package.json': '{"name":"search-result"}',
    'upstream/extensions/search-result/src/extension.ts': '原版搜索扩展',
    'upstream/build/lib/buildEvents.ts': 'export {};',
    'upstream/src/tsconfig.json': '{}',
    'upstream/src/tsconfig.base.json': '{}',
    'upstream/remote/web/package.json': '{"dependencies":{}}',
  };
  for (const [name, body] of Object.entries(files)) {
    const target = join(root, name);
    await mkdir(resolve(target, '..'), { recursive: true });
    await writeFile(target, body);
  }
  await mkdir(join(root, 'node_modules'));
  await mkdir(repository);
  await writeFile(join(repository, 'bun.lock'), '锁定依赖 v1');
  const git = args => execFileSync('git', args, { cwd: upstream, encoding: 'utf8', timeout: 5_000 }).trim();
  git(['init', '-q']);
  git(['add', '.']);
  git(['-c', 'user.name=Workbench Test', '-c', 'user.email=workbench@example.invalid', 'commit', '-qm', 'fixture']);
  const directory = join(root, 'cache');
  const options = { repository, directory, commit: git(['rev-parse', 'HEAD']) };
  const output = 'extensions/markdown-language-features/browser.js';
  async function build(name, patch = '旧转换') {
    const dist = join(root, name, 'dist');
    await mkdir(dist, { recursive: true });
    const metadata = await buildExtensions(root, dist, (_path, text) => `${text} ${patch}`, options);
    return { metadata, content: await readFile(join(dist, output), 'utf8') };
  }
  const first = await build('release-1');
  await writeFile(join(root, 'release-1/dist', output), '仅修改本次输出');
  const abandoned = join(directory, `${process.platform}-${process.arch}`, '0'.repeat(64));
  await mkdir(abandoned);
  await writeFile(join(repository, 'package.json'), '{"version":"1.0.1"}');
  expect(await build('release-2')).toEqual(first);
  await expect(access(abandoned)).rejects.toMatchObject({ code: 'ENOENT' });
  const builds = join(root, 'extension-builds.log');
  expect(await readFile(builds, 'utf8')).toBe('compiled\n');

  const updated = await Promise.all([build('patch-1', '新转换'), build('patch-2', '新转换')]);
  expect(updated[0].content).toBe('原版源码 新转换');
  expect(updated[1]).toEqual(updated[0]);
  expect(await readFile(builds, 'utf8')).toBe('compiled\ncompiled\n');

  await writeFile(join(repository, 'bun.lock'), '锁定依赖 v2');
  expect(await build('updated-dependency', '新转换')).toEqual(updated[0]);
  expect(await readFile(builds, 'utf8')).toBe('compiled\n'.repeat(3));
  await writeFile(join(root, 'bun.lock'), '工作台依赖 v2');
  expect(await build('updated-workbench-dependency', '新转换')).toEqual(updated[0]);
  expect(await readFile(builds, 'utf8')).toBe('compiled\n'.repeat(4));
  const cacheFiles = await readdir(join(directory, `${process.platform}-${process.arch}`));
  expect(cacheFiles.filter(name => /^[0-9a-f]{64}$/.test(name))).toHaveLength(1);

  await writeFile(join(upstream, 'extensions/markdown-language-features/src/preview/preview.ts'), '本地试验源码');
  expect((await build('dirty', '新转换')).content).toBe('本地试验源码 新转换');
  expect(await readFile(builds, 'utf8')).toBe('compiled\n'.repeat(5));
  expect(await readdir(join(directory, `${process.platform}-${process.arch}`))).toEqual(cacheFiles);
});
