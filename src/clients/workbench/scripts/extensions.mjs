import { cp, mkdir, readdir, readFile, writeFile, symlink, rm, lstat, rename } from 'node:fs/promises';
import { basename, join, relative, resolve, sep } from 'node:path';
import { spawn } from 'node:child_process';
import { availableParallelism } from 'node:os';
import { extensionDependencies, isBuiltinExtensionFolder } from './dependencies.mjs';
import { transformedSourcePaths } from './sourceTransform.mjs';
import { projectGitManifest } from './workspace/gitTransform.mjs';

async function removeExtensionBuildDependencies(directory) {
  for (const item of await readdir(directory, { withFileTypes: true })) {
    const entry = join(directory, item.name);
    if (item.name === 'node_modules') await rm(entry, { recursive: true });
    else if (item.isDirectory()) await removeExtensionBuildDependencies(entry);
  }
}

// 在构建目录运行官方扩展脚本，绝不向固定上游子模块写入生成文件。
export async function buildExtensions(root, dist, transformSource) {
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
  const dependencies = await extensionDependencies(root);
  const webDependencies = Object.keys(JSON.parse(await readFile(join(root, 'upstream/remote/web/package.json'), 'utf8')).dependencies);
  async function buildExtension(name) {
    const folder = join(stage, 'extensions', name);
    const items = await readdir(folder, { withFileTypes: true }).catch(error => {
      if (error.code === 'ENOTDIR') return [];
      throw error;
    });
    if (!items.some(item => item.name === 'package.json')) return;
    for (const sourcePath of transformedSourcePaths.filter(path => path.startsWith(`extensions/${name}/`))) {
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
        const process = spawn('bun', [join(folder, script.name)], { cwd: root, stdio: 'inherit' });
        process.on('error', reject);
        process.on('exit', code => code === 0 ? fulfill() : reject(new Error(`扩展编译失败：${name}/${script.name} (${code})`)));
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
    return { extensionPath: name, packageJSON: manifest, packageNLS };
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
  return extensions.filter(Boolean);
}
