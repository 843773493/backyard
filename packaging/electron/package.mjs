import { packager } from '@electron/packager';
import { createPackageFromFiles } from '@electron/asar';
import { access, readFile, readdir, writeFile, mkdir, rm, cp, stat, rename } from 'node:fs/promises';
import { createReadStream } from 'node:fs';
import { createHash } from 'node:crypto';
import { resolve, join, basename } from 'node:path';
import { create as createTar } from 'tar';
import { parseArgs } from 'node:util';
import { compileWindowsInstaller } from '../installers/windows-package.mjs';
import { buildComponentRelease } from '../runtime/component-release.mjs';
import { windowsExecutorObject } from '../../packages/launcher/src/configuration/component-manifest.mjs';
import { build } from 'esbuild';
import { desktopInstallerFilename, productEdition } from '../../packages/launcher/src/configuration/product-edition.mjs';

const { values } = parseArgs({ options: {
  'project-root': { type: 'string' }, 'output-root': { type: 'string' }, 'standalone-stage': { type: 'string' },
  'reuse-components-from': { type: 'string' },
} });
const standaloneStage = values['standalone-stage'];
const reuseFrom = values['reuse-components-from'];
const windows = process.platform === 'win32';
if (!['linux', 'darwin', 'win32'].includes(process.platform)) throw new Error(`不支持的桌面平台：${process.platform}`);
if (windows && !standaloneStage) throw new Error('Windows 桌面打包缺少便携目录');
if (!windows && (standaloneStage || reuseFrom)) throw new Error('便携目录和组件复用参数仅用于 Windows 桌面打包');
const commit = process.env.BOXTEAM_RELEASE_COMMIT;
if (reuseFrom && !commit) throw new Error('复用组件归档必须通过产品打包入口');
const projectRoot = resolve(values['project-root'] || process.env.BOXTEAM_PROJECT_ROOT || process.cwd());
const output = resolve(values['output-root'] ?? join(projectRoot, 'out/packaging/electron'));
await rm(join(output, 'release.json'), { force: true });
const appRoot = join(output, 'app');
const product = JSON.parse(await readFile(join(appRoot, 'package.json'), 'utf8'));
const edition = productEdition(product.boxteamEdition);
const host = JSON.parse(await readFile(join(projectRoot, 'src/clients/electron/package.json'), 'utf8'));
const electronVersion = host.devDependencies.electron;
if (!/^\d+\.\d+\.\d+$/.test(electronVersion)) throw new Error('Electron 发行版本必须固定到精确版本');
const checksums = JSON.parse(await readFile(join(projectRoot, 'src/clients/electron/node_modules/electron/checksums.json'), 'utf8'));
await mkdir(join(output, 'tmp'), { recursive: true });
const icon = join(appRoot, 'renderer/out/branding', windows ? 'icon.ico' : process.platform === 'darwin' ? 'icon.icns' : 'icon.png');
await access(icon);
const bundles = await packager({
  dir: appRoot, out: join(output, 'bundles'), name: edition.name,
  appVersion: windows ? electronVersion : product.version, electronVersion,
  icon,
  win32metadata: { CompanyName: product.productName },
  platform: process.platform, arch: process.arch,
  // Windows ASAR 单独打包，避免 Packager 把应用摘要写进稳定的 Electron 可执行文件。
  asar: !windows, overwrite: true, prune: false,
  download: { checksums, cacheRoot: join(output, 'downloads') },
  tmpdir: join(output, 'tmp'),
  // 主进程已经打成单个 ESM bundle，没有需要重建的原生业务依赖。
  executableName: 'boxteam',
});
await mkdir(join(output, 'releases'), { recursive: true });
const targetPlatform = ({ win32: 'windows', darwin: 'macos' })[process.platform] ?? process.platform;
const archives = [];
async function writeChecksum(file) {
  const digest = createHash('sha256');
  for await (const chunk of createReadStream(file)) digest.update(chunk);
  const sha256 = digest.digest('hex');
  await writeFile(file + '.sha256', `${sha256}  ${basename(file)}\n`);
  return sha256;
}
const installers = [];
let componentRelease;
for (const bundle of bundles) {
  if (windows) {
    const resources = join(bundle, 'resources');
    // ASAR 使用原始产品版本，Windows PE 元数据则跟随 Electron 版本。
    const files = (await readdir(appRoot, { recursive: true })).sort().map(file => join(appRoot, file));
    await createPackageFromFiles(appRoot, join(resources, 'app.asar'), files);
    await rm(join(resources, 'app'), { recursive: true });
  }
  const archive = join(output, 'releases', `${edition.npmPackage}-desktop-${targetPlatform}-${process.arch}-${product.version}.tar.gz`);
  await createTar({ gzip: true, file: archive, cwd: resolve(bundle, '..'), strict: true }, [basename(bundle)]);
  const sha256 = await writeChecksum(archive);
  archives.push({ archive, sha256, bundle });
  if (windows) {
    const installer = join(output, 'releases', desktopInstallerFilename(product.version, edition));
    const packageRoot = join(standaloneStage, `${edition.npmPackage}-runtime-windows-x64-${product.version}`);
    const manifestPath = join(packageRoot, 'runtime/runtime-manifest.json');
    const runtimeManifest = JSON.parse(await readFile(manifestPath, 'utf8'));
    if (runtimeManifest.version !== product.version || productEdition(runtimeManifest.edition) !== edition) {
      throw new Error('Electron 与本机运行时的版本或发行类别不一致');
    }
    await cp(bundle, join(packageRoot, 'runtime/desktop'), { recursive: true });
    runtimeManifest.desktop_executable = 'desktop/boxteam.exe';
    await writeFile(manifestPath, JSON.stringify(runtimeManifest, null, 2) + '\n');
    const trust = process.env.BOXTEAM_WINDOWS_UPDATE_TRUST;
    if (trust) await writeFile(join(packageRoot, 'runtime/.boxteam-update-trust.json'), trust + '\n');
    if (commit) {
      const componentOutput = join(output, 'component-release');
      await build({ absWorkingDir: projectRoot, entryPoints: ['packaging/installers/windows-apply-update.mjs'],
        outfile: join(packageRoot, 'launcher/windows-apply-update.mjs'),
        bundle: true, platform: 'node', format: 'esm', target: 'node22',
        banner: { js: "import { createRequire as createNativeRequire } from 'node:module'; const require = createNativeRequire(import.meta.url);" } });
      const components = await buildComponentRelease({
        root: packageRoot, output: componentOutput, target: 'windows-x64', version: product.version, commit,
        reuseFrom,
      });
      componentRelease = join(componentOutput, 'manifest.unsigned.json');
      await compileWindowsInstaller({ projectRoot, packageRoot, version: product.version, output: installer, release: components, edition });
      const transaction = join(componentOutput, 'install-online.exe');
      await compileWindowsInstaller({
        projectRoot, packageRoot, version: product.version, output: transaction, release: components, online: true, edition,
      });
      const archiveSha = await writeChecksum(transaction);
      const archive = windowsExecutorObject(archiveSha);
      const { size } = await stat(transaction);
      await mkdir(join(componentOutput, 'executors'), { recursive: true });
      await rename(transaction, join(componentOutput, archive));
      await rm(transaction + '.sha256');
      components.executor = { id: 'windows-executor', archive, archive_sha256: archiveSha, archive_bytes: size };
      await writeFile(componentRelease, JSON.stringify(components, null, 2) + '\n');
    } else {
      await compileWindowsInstaller({ projectRoot, packageRoot, version: product.version, output: installer, edition });
    }
    installers.push({ installer, sha256: await writeChecksum(installer) });
  }
}
const manifest = { ...JSON.parse(await readFile(join(appRoot, 'build.json'), 'utf8')),
  electronVersion, platform: process.platform, arch: process.arch, archives,
  edition: edition.id, ...(commit && { commit }),
  ...(process.env.BOXTEAM_WINDOWS_UPDATE_TRUST && { updateTrust: JSON.parse(process.env.BOXTEAM_WINDOWS_UPDATE_TRUST) }),
  ...(installers.length ? { installers } : {}), ...(componentRelease ? { componentRelease } : {}) };
await writeFile(join(output, 'release.json'), JSON.stringify(manifest, null, 2) + '\n');
console.log(JSON.stringify(manifest, null, 2));
