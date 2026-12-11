import { cp, mkdir, readdir, readFile, writeFile, symlink, rm, lstat } from 'node:fs/promises';
import { basename, join, relative, resolve, sep } from 'node:path';
import { spawn } from 'node:child_process';
import { extensionDependencies, isBuiltinExtensionFolder } from './dependencies.mjs';
import { transformedSourcePaths } from './sourceTransform.mjs';
import { projectGitManifest } from './workspace/gitTransform.mjs';

// 在构建目录运行官方扩展脚本，绝不向固定上游子模块写入生成文件。
export async function buildExtensions(root, dist, transformSource) {
  const stage = join(dist, '.build/upstream');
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
  const extensions = [];
  const dependencies = await extensionDependencies(root);
  const webDependencies = Object.keys(JSON.parse(await readFile(join(root, 'upstream/remote/web/package.json'), 'utf8')).dependencies);
  for (const name of await readdir(join(stage, 'extensions'))) {
    if (name === 'node_modules') continue; // Stage 内用于构建的依赖链接。
    const folder = join(stage, 'extensions', name);
    const items = await readdir(folder, { withFileTypes: true }).catch(error => {
      if (error.code === 'ENOTDIR') return [];
      throw error;
    });
    if (!items.some(item => item.name === 'package.json')) continue;
    for (const sourcePath of transformedSourcePaths.filter(path => path.startsWith(`extensions/${name}/`))) {
      const path = join(stage, sourcePath);
      await writeFile(path, await transformSource(join(source, sourcePath), await readFile(path, 'utf8')));
    }
    let manifest = JSON.parse(await readFile(join(folder, 'package.json'), 'utf8'));
    if (name === 'git') {
      // 该清单只接通已验证的原生贡献；不能激活上游 Node main。
      manifest = projectGitManifest(manifest);
      const packageNLS = JSON.parse(await readFile(join(folder, 'package.nls.json'), 'utf8'));
      extensions.push({ extensionPath: name, packageJSON: manifest, packageNLS });
      const output = join(dist, 'extensions', name);
      await cp(join(folder, 'resources/icons'), join(output, 'resources/icons'), { recursive: true });
      await writeFile(join(output, 'package.json'), JSON.stringify(manifest));
      continue;
    }
    if (manifest.main && !manifest.browser) continue;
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
    extensions.push({ extensionPath: name, packageJSON: manifest, packageNLS });
    await cp(folder, join(dist, 'extensions', name), {
      recursive: true,
      filter: path => !relative(folder, path).split(sep).includes('node_modules'),
    });
  }
  await rm(join(dist, '.build'), { recursive: true });
  return extensions;
}
