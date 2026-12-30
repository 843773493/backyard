import { cp, copyFile, mkdir, readdir, readFile, writeFile, symlink, rm, lstat, rename } from 'node:fs/promises';
import { basename, join, relative, resolve, sep } from 'node:path';
import { execFileSync, spawn } from 'node:child_process';
import { createHash } from 'node:crypto';
import { availableParallelism } from 'node:os';
import { Lock, openLock } from '@lickle/lock';
import { extensionDependencies, isBuiltinExtensionFolder } from './dependencies.mjs';
import { transformedSourcePaths } from './sourceTransform.mjs';
import { projectGitManifest } from './workspace/gitTransform.mjs';
import { copyWorkbenchAssets } from './bundleCache.mjs';

const manifestName = 'builtin-extensions.json';
// 内置 Git 只发布投影清单和图标，Git 源码转换仍由类型检查使用。
const extensionTransforms = transformedSourcePaths.filter(path => path.startsWith('extensions/') && !path.startsWith('extensions/git/'));
const upstreamInputs = ['pnpm-lock.yaml', 'remote/pnpm-lock.yaml', 'extensions', 'build/lib/buildEvents.ts', 'src/tsconfig.json', 'src/tsconfig.base.json', 'remote/web/package.json'];

async function extensionCacheKey(root, repository, commit, transformSource, upstreamClean = false) {
  if (process.env.ESBUILD_BINARY_PATH) return null;
  // Git 已标识固定上游内容。发现本地输入时仍可构建，但不使用或更新共享缓存。
  const upstream = join(root, 'upstream');
  if (!upstreamClean) {
    const status = execFileSync('git', ['status', '--porcelain=v2', '--branch', '--untracked-files=normal',
      '--ignored=matching', '--', ...upstreamInputs], { cwd: upstream, encoding: 'utf8', windowsHide: true });
    const lines = status.trim().split(/\r?\n/);
    if (!lines.includes(`# branch.oid ${commit}`) || lines.some(line => !line.startsWith('# '))) return null;
  }
  const hash = createHash('sha256').update(JSON.stringify([commit, process.platform, process.arch, process.versions.bun]));
  const inputs = await Promise.all([
    readFile(join(repository, 'bun.lock')),
    readFile(join(root, 'bun.lock')),
    readFile(join(root, 'package.json')),
    ...['extensions.mjs', 'dependencies.mjs', 'browserEncoding.mjs', 'workspace/gitTransform.mjs']
      .map(name => readFile(new URL(name, import.meta.url))),
    ...extensionTransforms.map(async path => {
      const source = join(upstream, path);
      return Buffer.from(await transformSource(source, await readFile(source, 'utf8')));
    }),
  ]);
  for (const input of inputs) hash.update(JSON.stringify(input.length)).update(input);
  return hash.digest('hex');
}

export async function buildExtensions(root, dist, transformSource, cache) {
  if (!cache) return compileExtensions(root, dist, transformSource);
  const directory = join(cache.directory, `${process.platform}-${process.arch}`);
  await mkdir(directory, { recursive: true });
  const guard = await openLock(join(directory, '.lock'), Lock.Exclusive, { timeout: 120_000 });
  try {
    const key = await extensionCacheKey(root, cache.repository, cache.commit, transformSource, cache.upstreamClean);
    if (!key) {
      console.log('[package:workbench-extensions] cache=bypass');
      return await compileExtensions(root, dist, transformSource, cache.dependencies);
    }
    const started = performance.now();
    const cached = join(directory, key);
    const pending = join(directory, 'pending');
    await rm(pending, { force: true, recursive: true });
    const files = await readdir(directory);
    const hit = files.includes(key);
    let extensions;
    if (hit) {
      await copyWorkbenchAssets(cached, dist);
      extensions = JSON.parse(await readFile(join(dist, manifestName), 'utf8'));
    } else {
      extensions = await compileExtensions(root, dist, transformSource, cache.dependencies);
      if (await extensionCacheKey(root, cache.repository, cache.commit, transformSource) !== key) {
        throw new Error('内置扩展输入在编译期间发生变化');
      }
      try {
        await copyWorkbenchAssets(join(dist, 'extensions'), join(pending, 'extensions'));
        await copyFile(join(dist, manifestName), join(pending, manifestName));
        await rename(pending, cached);
      } finally {
        await rm(pending, { force: true, recursive: true });
      }
    }
    for (const entry of files) {
      if (entry !== key && /^[0-9a-f]{64}$/.test(entry)) await rm(join(directory, entry), { recursive: true });
    }
    console.log(`[package:workbench-extensions] cache=${hit ? 'hit' : 'build'} ms=${Math.round(performance.now() - started)}`);
    return extensions;
  } finally {
    await guard.drop();
  }
}

async function removeExtensionBuildDependencies(directory) {
  for (const item of await readdir(directory, { withFileTypes: true })) {
    const entry = join(directory, item.name);
    if (item.name === 'node_modules') await rm(entry, { recursive: true });
    else if (item.isDirectory()) await removeExtensionBuildDependencies(entry);
  }
}

// 在构建目录运行官方扩展脚本，绝不向固定上游子模块写入生成文件。
async function compileExtensions(root, dist, transformSource, dependencies) {
  const stage = join(dist, '.build/upstream');
  const extensionOutput = join(dist, 'extensions');
  await mkdir(extensionOutput, { recursive: true });
  const source = join(root, 'upstream');
  const sourceExtensions = join(source, 'extensions');
  await cp(sourceExtensions, join(stage, 'extensions'), {
    recursive: true,
    filter: path => {
      const [name, ...subpath] = relative(sourceExtensions, path).split(sep);
      return isBuiltinExtensionFolder(name) && !subpath.some(part => ['node_modules', 'test', 'tests'].includes(part));
    },
  });
  const commonPath = join(stage, 'extensions/esbuild-extension-common.mts');
  const commonSource = await readFile(commonPath, 'utf8');
  if (!commonSource.includes("options.alias = {")) throw new Error('上游扩展别名入口已变化');
  await writeFile(commonPath, commonSource.replace('options.alias = {', `options.alias = { util: ${JSON.stringify(join(root, 'scripts/browserEncoding.mjs'))},`));
  await mkdir(join(stage, 'build/lib'), { recursive: true });
  await cp(join(source, 'build/lib/buildEvents.ts'), join(stage, 'build/lib/buildEvents.ts'));
  await mkdir(join(stage, 'src'), { recursive: true });
  for (const name of ['tsconfig.json', 'tsconfig.base.json']) await cp(join(source, 'src', name), join(stage, 'src', name));
  await symlink(join(root, 'node_modules'), join(stage, 'node_modules'), 'dir');
  await symlink(join(root, 'node_modules'), join(stage, 'extensions/node_modules'), 'dir');
  dependencies ??= await extensionDependencies(root);
  const webDependencies = Object.keys(JSON.parse(await readFile(join(root, 'upstream/remote/web/package.json'), 'utf8')).dependencies);
  async function buildExtension(name) {
    const folder = join(stage, 'extensions', name);
    const items = await readdir(folder, { withFileTypes: true }).catch(error => {
      if (error.code === 'ENOTDIR') return [];
      throw error;
    });
    if (!items.some(item => item.name === 'package.json')) return;
    for (const sourcePath of extensionTransforms.filter(path => path.startsWith(`extensions/${name}/`))) {
      const path = join(stage, sourcePath);
      await writeFile(path, await transformSource(join(source, sourcePath), await readFile(path, 'utf8')));
    }
    let manifest = JSON.parse(await readFile(join(folder, 'package.json'), 'utf8'));
    if (name === 'git') {
      // 该清单只接通已验证的原生贡献；不能激活上游 Node main。
      manifest = projectGitManifest(manifest);
      const packageNLS = JSON.parse(await readFile(join(folder, 'package.nls.json'), 'utf8'));
      const output = join(extensionOutput, name);
      await cp(join(folder, 'resources/icons'), join(output, 'resources/icons'), { recursive: true });
      await writeFile(join(output, 'package.json'), JSON.stringify(manifest));
      return { extensionPath: name, packageJSON: manifest, packageNLS };
    }
    if (manifest.main && !manifest.browser) return;
    for (const entry of dependencies.filter(entry => entry.name === name)) {
      const target = join(folder, entry.scope, 'node_modules', entry.dependency);
      await mkdir(resolve(target, '..'), { recursive: true });
      await symlink(join(root, 'node_modules', entry.alias), target, 'dir');
    }
    for (const dependency of webDependencies) {
      const target = join(folder, 'node_modules', dependency);
      const exists = await lstat(target).then(() => true, error => {
        if (error.code === 'ENOENT') return false;
        throw error;
      });
      if (!exists) {
        await mkdir(resolve(target, '..'), { recursive: true });
        await symlink(join(root, 'node_modules', dependency), target, 'dir');
      }
    }
    const scripts = items.filter(item => /^esbuild\.(browser|webview|notebook|markdownEditor)\.mts$/.test(item.name));
    for (const script of scripts) {
      console.log(`[extension] ${name}/${script.name}`);
      await new Promise((fulfill, reject) => {
        const child = spawn(process.execPath, [join(folder, script.name)], { cwd: root, stdio: 'inherit' });
        child.on('error', reject);
        child.on('exit', code => code === 0 ? fulfill() : reject(new Error(`扩展编译失败：${name}/${script.name} (${code})`)));
      });
    }
    manifest = JSON.parse(await readFile(join(folder, 'package.json'), 'utf8'));
    if (manifest.browser) {
      const entry = resolve(folder, manifest.browser);
      // Bun.file 不用于这里，构建工具保持标准 ESM 文件 API。
      const outputNames = await readdir(join(entry, '..'));
      if (!outputNames.includes(basename(entry)) && !outputNames.includes(basename(entry) + '.js')) {
        throw new Error(`扩展入口未产出：${name}/${manifest.browser}`);
      }
    }
    const packageNLS = items.some(item => item.name === 'package.nls.json')
      ? JSON.parse(await readFile(join(folder, 'package.nls.json'), 'utf8')) : undefined;
    // 扩展已在本次输出的暂存目录内完成编译，移除构建依赖后直接移入交付目录。
    await removeExtensionBuildDependencies(folder);
    await rename(folder, join(extensionOutput, name));
    return { extensionPath: name, packageJSON: manifest, ...(packageNLS && { packageNLS }) };
  }
  // 每个扩展独占构建目录。同一扩展的多条脚本和最终清单保留既有顺序。
  const names = (await readdir(join(stage, 'extensions'))).filter(name => name !== 'node_modules');
  const extensions = new Array(names.length);
  let next = 0;
  let failed = false;
  // Windows 原生构建同时运行四组扩展编译时超过了进程组内存限制。
  const concurrency = Math.min(process.platform === 'win32' ? 2 : 4, availableParallelism(), names.length);
  const workers = await Promise.allSettled(Array.from({ length: concurrency }, async () => {
    try {
      while (!failed && next < names.length) {
        const index = next++;
        extensions[index] = await buildExtension(names[index]);
      }
    } catch (error) {
      failed = true;
      throw error;
    }
  }));
  const failure = workers.find(worker => worker.status === 'rejected');
  if (failure) throw failure.reason;
  await rm(join(dist, '.build'), { recursive: true });
  const built = extensions.filter(Boolean);
  await writeFile(join(dist, manifestName), JSON.stringify(built));
  return built;
}
