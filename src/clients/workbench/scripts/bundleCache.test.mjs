import { expect, test } from 'bun:test';
import { randomUUID } from 'node:crypto';
import { access, mkdir, readFile, readdir, writeFile } from 'node:fs/promises';
import { join, resolve } from 'node:path';
import { materializeWorkbenchAssets } from './bundleCache.mjs';
import { workbenchSourceDigests } from './build-receipt.mjs';
import { checkProtobufRuntime } from './buildEnvironment.mjs';

test('分块共享同一运行库，拒绝同版本的另一份实体或不同模块格式', () => {
  const chunk = (root, format = 'esm') => ({ inputs: {
    [`${root}/node_modules/@bufbuild/protobuf/dist/${format}/index.js`]: { bytesInOutput: 10 },
  } });
  expect(checkProtobufRuntime({ a: chunk('root'), b: chunk('root') })).toBe(20);
  expect(() => checkProtobufRuntime({ a: chunk('root'), b: chunk('web') })).toThrow('唯一');
  expect(() => checkProtobufRuntime({ a: chunk('root'), b: chunk('root', 'cjs') })).toThrow('唯一');
});

test('发行版本只改变回执来源，Workbench 输入变化会使主包失效', async () => {
  const root = resolve('out/tests/src/clients/workbench/scripts/bundleCache/workspace', randomUUID());
  await Promise.all([
    'resources/branding', 'src/shared', 'src/clients/web', 'src/clients/shared/core', 'packages/protocol',
    'src/clients/shared/web-ui', 'src/clients/workbench', 'packages/ui', 'packages/launcher/src/configuration', 'sdk/node/src',
  ].map(path => mkdir(join(root, path), { recursive: true })));
  await Promise.all(['LICENSE', 'bun.lock', 'packages/launcher/src/configuration/product-edition.mjs',
    'sdk/node/package.json', 'sdk/node/build.mjs'].map(path => writeFile(join(root, path), 'fixture')));
  const manifest = join(root, 'package.json');
  await writeFile(manifest, '{"version":"0.0.1","displayName":"Workbench"}');
  const initial = workbenchSourceDigests(root, false);
  await writeFile(manifest, '{"version":"0.0.2","displayName":"Workbench"}');
  const bumped = workbenchSourceDigests(root, false);
  expect(bumped.source).not.toBe(initial.source);
  expect(bumped.bundle).toBe(initial.bundle);
  await writeFile(join(root, 'packages/protocol/sample.ts'), 'export {};');
  const protocol = workbenchSourceDigests(root, false);
  expect(protocol.bundle).not.toBe(bumped.bundle);
  await writeFile(join(root, 'src/clients/workbench/bootstrap.ts'), 'export {};');
  expect(workbenchSourceDigests(root, false).bundle).not.toBe(protocol.bundle);
});

test('主包缓存只复用静态产物并在新构建成功后替换旧代', async () => {
  const root = resolve('out/tests/src/clients/workbench/scripts/bundleCache/workspace', randomUUID());
  const cache = join(root, 'cache');
  const firstKey = '1'.repeat(64);
  const secondKey = '2'.repeat(64);
  let builds = 0;
  async function materialize(name, key, verify = () => {}) {
    const dist = join(root, name);
    await mkdir(join(dist, 'extensions'), { recursive: true });
    await writeFile(join(dist, 'extensions/owned.txt'), name);
    await writeFile(join(dist, 'builtin-extensions.json'), JSON.stringify([name]));
    await materializeWorkbenchAssets(cache, key, dist, async () => {
      builds++;
      await writeFile(join(dist, 'main.js'), `编译 ${builds}`);
    }, verify);
    expect(await readFile(join(dist, 'extensions/owned.txt'), 'utf8')).toBe(name);
    expect(JSON.parse(await readFile(join(dist, 'builtin-extensions.json'), 'utf8'))).toEqual([name]);
    return readFile(join(dist, 'main.js'), 'utf8');
  }

  expect(await Promise.all([materialize('first', firstKey), materialize('parallel', firstKey)]))
    .toEqual(['编译 1', '编译 1']);
  await writeFile(join(root, 'first/main.js'), '修改本次输出');
  expect(await materialize('later', firstKey)).toBe('编译 1');
  await expect(access(join(cache, firstKey, 'extensions'))).rejects.toMatchObject({ code: 'ENOENT' });
  await expect(materialize('failed', secondKey, () => { throw new Error('源码已变化'); }))
    .rejects.toThrow('源码已变化');
  expect(await materialize('retry', secondKey)).toBe('编译 3');
  expect((await readdir(cache)).filter(name => /^[0-9a-f]{64}$/.test(name))).toEqual([secondKey]);
});
