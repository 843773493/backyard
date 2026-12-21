import { build } from 'esbuild';
import { cp, mkdir, readFile, readdir, rm, writeFile } from 'node:fs/promises';
import { createRequire } from 'node:module';
import { dirname, resolve, join } from 'node:path';
import { spawnSync } from 'node:child_process';
import { parseArgs } from 'node:util';
import { productEdition } from '../../packages/launcher/src/configuration/product-edition.mjs';

const { values } = parseArgs({ options: { 'project-root': { type: 'string' }, 'output-root': { type: 'string' },
  'prepared-renderer': { type: 'boolean' } } });
const projectRoot = resolve(values['project-root'] || process.env.BACKYARD_PROJECT_ROOT || process.cwd());
const output = resolve(values['output-root'] ?? join(projectRoot, 'out/packaging/electron'));
const appRoot = join(output, 'app');
const renderer = join(appRoot, 'renderer');
const project = JSON.parse(await readFile(join(projectRoot, 'package.json'), 'utf8'));
const edition = productEdition(process.env.BACKYARD_PACKAGE_EDITION);
if (values['prepared-renderer']) {
  for (const entry of await readdir(appRoot)) {
    if (entry !== 'renderer') await rm(join(appRoot, entry), { recursive: true, force: true });
  }
} else {
  await rm(appRoot, { recursive: true, force: true });
  const result = spawnSync('bun', [join(projectRoot, 'src/clients/workbench/scripts/build.mjs'),
    '--entry', join(projectRoot, 'src/clients/electron-web/main.ts'), '--outdir', renderer],
  { cwd: projectRoot, stdio: 'inherit' });
  if (result.error) throw result.error;
  if (result.status !== 0) throw new Error(`Electron renderer 构建失败：exit=${result.status}`);
}
await build({
  absWorkingDir: projectRoot, entryPoints: ['src/clients/electron/main/main.mjs'],
  outfile: join(appRoot, 'main.mjs'), platform: 'node', format: 'esm', target: 'node22',
  bundle: true, external: ['electron'],
  // http-proxy-3 的 CommonJS 代码在主进程 bundle 内解析 Node 内置模块。
  banner: { js: "import { createRequire as createNativeRequire } from 'node:module'; const require = createNativeRequire(import.meta.url);" },
});
await build({
  absWorkingDir: projectRoot, entryPoints: ['src/clients/electron/preload/window-controls.mjs'],
  outfile: join(appRoot, 'window-controls.cjs'), platform: 'node', format: 'cjs', target: 'node22',
  bundle: true, external: ['electron'],
});
await writeFile(join(appRoot, 'package.json'), JSON.stringify({ name: `${edition.artifactName}-desktop`, productName: edition.name,
  backyardEdition: edition.id,
  version: project.version, license: project.license, type: 'module', main: 'main.mjs', private: true }, null, 2) + '\n');
await cp(join(projectRoot, 'LICENSE'), join(appRoot, 'LICENSE'));
await cp(join(renderer, 'LICENSE.txt'), join(appRoot, 'LICENSE.txt'));
// 附上主进程代理及其打包进去的依赖许可，沿 Workbench 的解析入口取实际版本。
const workbenchRequire = createRequire(join(projectRoot, 'src/clients/workbench/package.json'));
const proxyPackage = workbenchRequire.resolve('http-proxy-3/package.json');
const proxyRequire = createRequire(proxyPackage);
const debugPackage = proxyRequire.resolve('debug/package.json');
const proxyLicenses = [
  [proxyPackage, 'LICENSE'],
  [debugPackage, 'LICENSE'],
  [createRequire(debugPackage).resolve('ms/package.json'), 'license.md'],
  [proxyRequire.resolve('follow-redirects/package.json'), 'LICENSE'],
];
const notices = await Promise.all([
  readFile(join(renderer, 'ThirdPartyNotices.txt'), 'utf8'),
  ...proxyLicenses.map(async ([path, license]) => {
    const { name, version } = JSON.parse(await readFile(path, 'utf8'));
    return `${name}@${version}\n${await readFile(join(dirname(path), license), 'utf8')}`;
  }),
]);
await writeFile(join(appRoot, 'ThirdPartyNotices.txt'), notices.join('\n\n'));
const manifest = { version: project.version,
  workbench: JSON.parse(await readFile(join(renderer, 'version.json'), 'utf8')) };
await writeFile(join(appRoot, 'build.json'), JSON.stringify(manifest, null, 2) + '\n');
console.log(`Electron 应用构建完成：${appRoot}`);
