import { packager } from '@electron/packager';
import { createPackageFromFiles } from '@electron/asar';
import { access, readFile, readdir, writeFile, mkdir, rm, cp, stat, rename, mkdtemp } from 'node:fs/promises';
import { createReadStream, createWriteStream, existsSync } from 'node:fs';
import { createHash } from 'node:crypto';
import { resolve, join, basename } from 'node:path';
import { create as createTar } from 'tar';
import { Transform } from 'node:stream';
import { pipeline } from 'node:stream/promises';
import { parseArgs } from 'node:util';
import { fileURLToPath } from 'node:url';
import { compileWindowsInstaller } from '../installers/windows-package.mjs';
import { buildComponentRelease, storeWindowsDesktopComponentCache } from '../runtime/component-release.mjs';
import { windowsExecutorObject } from '../../packages/launcher/src/configuration/component-manifest.mjs';
import { build } from 'esbuild';
import { desktopInstallerFilename, productEdition } from '../../packages/launcher/src/configuration/product-edition.mjs';

const { values } = parseArgs({ options: {
  'project-root': { type: 'string' }, 'output-root': { type: 'string' }, 'install-staging-dir': { type: 'string' },
  'reuse-components-from': { type: 'string' }, 'windows-artifacts': { type: 'string' }, development: { type: 'boolean' },
} });
const installStagingDir = values['install-staging-dir'];
const reuseFrom = values['reuse-components-from'];
const windows = process.platform === 'win32';
const directAsar = windows || process.platform === 'linux';
const windowsArtifacts = values['windows-artifacts'] ?? 'release';
const portable = !windows || windowsArtifacts === 'portable';
const offline = windows && ['release', 'installer'].includes(windowsArtifacts);
const online = windows && ['release', 'components'].includes(windowsArtifacts);
if (!['linux', 'darwin', 'win32'].includes(process.platform)) throw new Error(`不支持的桌面平台：${process.platform}`);
if (windows && !portable && !offline && !online) throw new Error(`未知的 Windows 桌面产物模式：${windowsArtifacts}`);
if ((offline || online) && !installStagingDir) throw new Error('Windows 桌面打包缺少运行时暂存目录');
if (!windows && (installStagingDir || reuseFrom || values['windows-artifacts'])) {
  throw new Error('安装负载、组件复用和 Windows 产物选择参数仅用于 Windows 桌面打包');
}
const commit = process.env.BACKYARD_RELEASE_COMMIT;
if ((offline || online) && !commit) throw new Error('Windows 完整安装包和在线组件必须通过产品打包入口');
const projectRoot = resolve(values['project-root'] || process.env.BACKYARD_PROJECT_ROOT || process.cwd());
const output = resolve(values['output-root'] ?? join(projectRoot, 'out/packaging/electron'));
await rm(join(output, 'release.json'), { force: true });
const appRoot = join(output, 'app');
const product = JSON.parse(await readFile(join(appRoot, 'package.json'), 'utf8'));
const edition = productEdition(product.backyardEdition);
const host = JSON.parse(await readFile(join(projectRoot, 'src/clients/electron/package.json'), 'utf8'));
const electronVersion = host.devDependencies.electron;
if (!/^\d+\.\d+\.\d+$/.test(electronVersion)) throw new Error('Electron 发行版本必须固定到精确版本');
const checksums = JSON.parse(await readFile(join(projectRoot, 'src/clients/electron/node_modules/electron/checksums.json'), 'utf8'));
await mkdir(join(output, 'tmp'), { recursive: true });
const icon = join(appRoot, 'renderer/out/branding', windows ? 'icon.ico' : process.platform === 'darwin' ? 'icon.icns' : 'icon.png');
await access(icon);
const shellStarted = performance.now();
const bundles = await packager({
  dir: appRoot, out: join(output, 'bundles'), name: edition.name,
  appVersion: windows ? electronVersion : product.version, electronVersion,
  icon,
  win32metadata: { CompanyName: product.productName },
  platform: process.platform, arch: process.arch,
  // Linux 与 Windows 直接生成 ASAR，只让 Packager 暂存它校验的应用清单和入口。
  // Windows 也因此不会把应用摘要写进稳定的 Electron 可执行文件。
  asar: !directAsar, overwrite: true, prune: false,
  ...(directAsar && { ignore: relative => !!relative && relative !== '/package.json' && relative !== '/main.mjs' }),
  download: { checksums, cacheRoot: join(output, 'downloads') },
  tmpdir: join(output, 'tmp'),
  // 主进程已经打成单个 ESM bundle，没有需要重建的原生业务依赖。
  executableName: 'backyard',
});
console.error(`[package:electron-shell] ms=${Math.round(performance.now() - shellStarted)}`);
await mkdir(join(output, 'releases'), { recursive: true });
const targetPlatform = ({ win32: 'windows', darwin: 'macos' })[process.platform] ?? process.platform;
const archives = [];
async function writeChecksum(file, digest) {
  if (!digest) {
    digest = createHash('sha256');
    for await (const chunk of createReadStream(file)) digest.update(chunk);
  }
  const sha256 = digest.digest('hex');
  await writeFile(file + '.sha256', `${sha256}  ${basename(file)}\n`);
  return sha256;
}
const installers = [];
let componentRelease;
for (const bundle of bundles) {
  if (directAsar) {
    const asarStarted = performance.now();
    const resources = join(bundle, 'resources');
    const files = (await readdir(appRoot, { recursive: true })).sort().map(file => join(appRoot, file));
    await createPackageFromFiles(appRoot, join(resources, 'app.asar'), files);
    await rm(join(resources, 'app'), { recursive: true });
    console.error(`[package:electron-asar] ms=${Math.round(performance.now() - asarStarted)}`);
  }
  if (portable) {
    const archive = join(output, 'releases', `${edition.artifactName}-desktop-${targetPlatform}-${process.arch}-${product.version}.tar.gz`);
    const digest = createHash('sha256');
    const checksum = new Transform({
      transform(chunk, _, callback) {
        digest.update(chunk);
        callback(null, chunk);
      },
    });
    const gzip = values.development ? { level: 3 } : true;
    const tar = createTar({ gzip, cwd: resolve(bundle, '..'), strict: true }, [basename(bundle)]);
    await pipeline(tar, checksum, createWriteStream(archive));
    archives.push({ archive, sha256: await writeChecksum(archive, digest) });
  }
  if (offline || online) {
    const installer = join(output, 'releases', desktopInstallerFilename(product.version, edition));
    const packageRoot = join(installStagingDir, `${edition.artifactName}-runtime-windows-x64-${product.version}`);
    const manifestPath = join(packageRoot, 'runtime/runtime-manifest.json');
    const runtimeManifest = JSON.parse(await readFile(manifestPath, 'utf8'));
    if (runtimeManifest.version !== product.version || productEdition(runtimeManifest.edition) !== edition) {
      throw new Error('Electron 与本机运行时的版本或发行类别不一致');
    }
    const desktopRoot = join(packageRoot, 'runtime/desktop');
    try {
      await rename(bundle, desktopRoot);
    } catch (error) {
      if (error.code !== 'EXDEV') throw error;
      await cp(bundle, desktopRoot, { recursive: true });
    }
    runtimeManifest.desktop_executable = 'desktop/backyard.exe';
    await writeFile(manifestPath, JSON.stringify(runtimeManifest, null, 2) + '\n');
    const trust = process.env.BACKYARD_WINDOWS_UPDATE_TRUST;
    if (trust) await writeFile(join(packageRoot, 'runtime/.backyard-update-trust.json'), trust + '\n');
    await build({ absWorkingDir: projectRoot, entryPoints: [fileURLToPath(new URL('../installers/windows-apply-update.mjs', import.meta.url))],
      outfile: join(packageRoot, 'launcher/windows-apply-update.mjs'),
      bundle: true, platform: 'node', format: 'esm', target: 'node22',
      banner: { js: "import { createRequire as createNativeRequire } from 'node:module'; const require = createNativeRequire(import.meta.url);" } });
    const componentStore = join(output, 'component-release');
    const componentOutput = online ? componentStore : await mkdtemp(join(output, 'tmp', 'offline-components-'));
    const offlineCache = join(output, 'component-cache');
    const previousComponents = (online ? [componentStore, offlineCache] : [offlineCache, componentStore])
      .find(directory => existsSync(join(directory, 'manifest.unsigned.json')));
    const inputsFile = join(installStagingDir, 'component-inputs.json');
    const buildInputs = existsSync(inputsFile) ? JSON.parse(await readFile(inputsFile, 'utf8')) : {};
    try {
      const components = await buildComponentRelease({
        root: packageRoot, output: componentOutput, target: 'windows-x64', version: product.version, commit,
        reuseFrom: reuseFrom ?? previousComponents, buildInputs,
      });
      if (offline) {
        await compileWindowsInstaller({ projectRoot, packageRoot, version: product.version,
          output: installer, release: components, componentOutput, edition });
        if (!online) await storeWindowsDesktopComponentCache(components, componentOutput, offlineCache);
      }
      if (online) {
        componentRelease = join(componentOutput, 'manifest.unsigned.json');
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
        await rm(offlineCache, { recursive: true, force: true });
      }
    } finally {
      if (!online) await rm(componentOutput, { recursive: true, force: true });
    }
    if (offline) installers.push({ installer, sha256: await writeChecksum(installer) });
  }
  await rm(bundle, { recursive: true, force: true });
}
const manifest = { ...JSON.parse(await readFile(join(appRoot, 'build.json'), 'utf8')),
  electronVersion, platform: process.platform, arch: process.arch, archives,
  edition: edition.id, ...(commit && { commit }),
  ...(process.env.BACKYARD_WINDOWS_UPDATE_TRUST && { updateTrust: JSON.parse(process.env.BACKYARD_WINDOWS_UPDATE_TRUST) }),
  ...(installers.length ? { installers } : {}), ...(componentRelease ? { componentRelease } : {}) };
// 保留已登记的 Windows renderer 供下次复用。
if (!(installStagingDir && existsSync(join(output, 'runtime/workbench-renderer.json')))) {
  await rm(appRoot, { recursive: true });
}
await writeFile(join(output, 'release.json'), JSON.stringify(manifest, null, 2) + '\n');
console.log(JSON.stringify(manifest, null, 2));
