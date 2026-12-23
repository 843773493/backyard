import { expect, test } from 'bun:test';
import { createPackage, extractFile } from '@electron/asar';
import { spawnSync } from 'node:child_process';
import { createHash, randomUUID } from 'node:crypto';
import { chmodSync, cpSync, existsSync, mkdirSync, readdirSync, readFileSync, rmSync, statSync, symlinkSync, writeFileSync } from 'node:fs';
import { createRequire } from 'node:module';
import path from 'node:path';
import { inspectComponent } from '../../packages/launcher/src/configuration/component-files.mjs';

const outputRoot = path.resolve('out/tests/packaging/electron/package');
const runId = randomUUID();
const entry = new URL('./assemble-distribution.mjs', import.meta.url).href;
const targetPlatform = ({ win32: 'windows', darwin: 'macos' })[process.platform] ?? process.platform;
const nsis = process.env.BACKYARD_NSIS_BIN ?? Bun.which('makensis');
const electron = path.resolve('src/clients/electron/node_modules/electron/dist',
  process.platform === 'win32' ? 'electron.exe' : process.platform === 'darwin' ? 'Electron.app/Contents/MacOS/Electron' : 'electron');

test.skipIf(!existsSync(electron))('Electron 与打包进程对同一 ASAR 计算相同的组件摘要与字节数', async () => {
  const root = path.join(outputRoot, 'workspace', runId, '组件校验');
  const app = path.join(root, 'app');
  mkdirSync(app, { recursive: true });
  writeFileSync(path.join(app, 'main.mjs'), 'export const version = 1;');
  await createPackage(app, path.join(root, 'app.asar'));
  const { digest, bytes } = await inspectComponent(root, ['app.asar'], 'windows-x64');
  const source = new URL('../../packages/launcher/src/configuration/component-files.mjs', import.meta.url);
  const result = spawnSync(electron, ['--input-type=module', '-e', `
    import { inspectComponent } from ${JSON.stringify(source.href)};
    const { digest, bytes } = await inspectComponent(process.cwd(), ['app.asar'], 'windows-x64');
    console.log(JSON.stringify({ digest, bytes }));
  `], { cwd: root, env: { ...process.env, ELECTRON_RUN_AS_NODE: '1' }, encoding: 'utf8', timeout: 15_000 });
  expect(result.status, result.stderr).toBe(0);
  expect(JSON.parse(result.stdout)).toEqual({ digest, bytes });
}, 20_000);

const esbuildBinary = process.platform === 'win32' ? undefined
  : createRequire(import.meta.resolve('esbuild')).resolve(`@esbuild/${process.platform}-${process.arch}/bin/esbuild`);

function fixture(scenario, platform = process.platform, installerFailure = false, windowsArtifacts, development = false) {
  const workspace = path.join(outputRoot, 'workspace', runId, scenario);
  const artifacts = path.join(outputRoot, 'artifacts', runId, scenario);
  const output = path.join(workspace, '发布 with spaces %&');
  const bundle = path.join(output, 'bundles', 'Backyard 中文.app');
  const installStagingDir = path.join(workspace, 'install-staging-dir');
  mkdirSync(artifacts, { recursive: true });
  const json = (relative, value) => {
    const file = path.join(workspace, relative);
    mkdirSync(path.dirname(file), { recursive: true });
    writeFileSync(file, JSON.stringify(value));
  };
  json(path.relative(workspace, path.join(output, 'app/package.json')), { version: '1.2.3' });
  json(path.relative(workspace, path.join(output, 'app/build.json')), { version: '1.2.3', workbench: { commit: 'fixture' } });
  json('src/clients/electron/package.json', { devDependencies: { electron: '39.0.0' } });
  json('src/clients/electron/node_modules/electron/checksums.json', {});
  const iconName = platform === 'win32' ? 'icon.ico' : platform === 'darwin' ? 'icon.icns' : 'icon.png';
  const icon = path.join(output, 'app/renderer/out/branding', iconName);
  mkdirSync(path.dirname(icon), { recursive: true });
  writeFileSync(icon, readFileSync(new URL(`../../resources/branding/${iconName}`, import.meta.url)));

  mkdirSync(path.join(workspace, 'packaging/installers'), { recursive: true });
  writeFileSync(path.join(workspace, 'packaging/installers/windows-lifecycle.mjs'), readFileSync(new URL('../installers/windows-lifecycle.mjs', import.meta.url)));
  writeFileSync(path.join(workspace, 'packaging/installers/windows-processes.nsh'), readFileSync(new URL('../installers/windows-processes.nsh', import.meta.url)));
  writeFileSync(path.join(workspace, 'packaging/installers/windows.nsi'), installerFailure
    ? '!error "installer build failure probe"\n'
    : readFileSync(new URL('../installers/windows.nsi', import.meta.url), 'utf8')
      .replace('Unicode true', 'Unicode true\n!verbose 4'));
  const driver = path.join(artifacts, 'packager-driver.mjs');
  // 只替代 Electron 下载和平台 bundle 生成；归档、NSIS、摘要和清单走真实发布入口。
  writeFileSync(driver, `import { mock } from 'bun:test';
mock.module('@electron/packager', () => ({ packager: async (options) => {
  if (options.icon !== ${JSON.stringify(icon)}) throw new Error('没有使用本平台品牌图标');
if (${JSON.stringify(platform)} !== 'darwin' &&
    (options.asar || !options.ignore('/renderer') || options.ignore('/main.mjs') || options.ignore('/package.json'))) {
  throw new Error('Packager 不应复制 renderer 或重复生成 ASAR');
}
if (${JSON.stringify(platform)} === 'win32' && options.appVersion !== options.electronVersion) {
    throw new Error('Windows 的 Electron 可执行文件必须独立于桌面应用版本和 ASAR 摘要');
  }
  return [${JSON.stringify(bundle)}];
} }));
Object.defineProperty(process, 'platform', { value: ${JSON.stringify(platform)} });
process.argv = [process.execPath, ${JSON.stringify(entry)}, '--project-root', ${JSON.stringify(workspace)}, '--output-root', ${JSON.stringify(output)},
  ...${JSON.stringify(platform === 'win32' ? ['--install-staging-dir', installStagingDir,
    '--windows-artifacts', windowsArtifacts ?? 'portable'] : [])}, ...${JSON.stringify(development ? ['--development'] : [])}];
await import(${JSON.stringify(entry)});
`);
  function run(label, command, environment = process.env) {
    const result = spawnSync(command[0], command.slice(1), {
      cwd: workspace, env: environment, encoding: 'utf8', timeout: 15_000,
    });
    writeFileSync(path.join(artifacts, `${label}.stdout.raw`), result.stdout ?? '');
    writeFileSync(path.join(artifacts, `${label}.stderr.raw`), result.stderr ?? '');
    writeFileSync(path.join(artifacts, `${label}.result.json`), JSON.stringify({ command, cwd: workspace,
      status: result.status, signal: result.signal, error: result.error?.message ?? null }));
    expect(result.error).toBeUndefined();
    expect(result.signal).toBeNull();
    return result;
  }
  return { workspace, artifacts, output, bundle, installStagingDir, run,
    package() { return run('package', [process.execPath, driver], { ...process.env, PATH: '',
      ...(esbuildBinary && { ESBUILD_BINARY_PATH: esbuildBinary }),
      BACKYARD_RELEASE_COMMIT: 'a'.repeat(40), ...(nsis ? { BACKYARD_NSIS_BIN: nsis } : {}) }); },
  };
}

test.each([false, true])('没有外部 tar 时仍生成可迁移归档（开发试装 %s）', (development) => {
  const probe = fixture(`roundtrip-${development}`, process.platform, false, undefined, development);
  mkdirSync(path.join(probe.bundle, 'empty'), { recursive: true });
  mkdirSync(path.join(probe.bundle, 'Contents/Frameworks'), { recursive: true });
  if (process.platform !== 'darwin') mkdirSync(path.join(probe.bundle, 'resources/app'), { recursive: true });
  const binary = Buffer.alloc(1024 * 1024);
  for (let index = 0; index < binary.length; index++) binary[index] = index % 251;
  const executable = path.join(probe.bundle, 'backyard');
  writeFileSync(executable, binary);
  chmodSync(executable, 0o755);
  const executableMode = statSync(executable).mode & 0o777;
  writeFileSync(path.join(probe.bundle, '.hidden'), '隐藏内容\n');
  if (process.platform !== 'win32') {
    symlinkSync('../../backyard', path.join(probe.bundle, 'Contents/Frameworks/Current'));
  }
  const result = probe.package();
  expect(result.status).toBe(0);
  const manifest = JSON.parse(readFileSync(path.join(probe.output, 'release.json'), 'utf8'));
  expect(manifest.workbench).toEqual({ commit: 'fixture' });
  expect(manifest.platform).toBe(process.platform);
  expect(manifest.arch).toBe(process.arch);
  expect(manifest.archives).toHaveLength(1);
  const { archive, sha256 } = manifest.archives[0];
  expect(() => statSync(probe.bundle)).toThrow();
  expect(path.basename(archive)).toBe(`backyard-desktop-${targetPlatform}-${process.arch}-1.2.3.tar.gz`);
  expect(sha256).toBe(createHash('sha256').update(readFileSync(archive)).digest('hex'));
  expect(readFileSync(`${archive}.sha256`, 'utf8')).toBe(`${sha256}  ${path.basename(archive)}\n`);
  const verifier = path.join(probe.artifacts, 'verify-archive.py');
  // 独立标准库核对归档并迁移解压，不让写入库和读取库互相掩盖问题。
  writeFileSync(verifier, `import hashlib, os, sys, tarfile
from pathlib import Path
archive, output, top, digest, mode = sys.argv[1:]
with tarfile.open(archive, 'r:gz') as source:
    names = set(source.getnames())
    assert names == (
        {top, top+'/backyard', top+'/.hidden', top+'/empty', top+'/Contents', top+'/Contents/Frameworks'}
        | ({top+'/Contents/Frameworks/Current'} if os.name != 'nt' else set())
        | ({top+'/resources', top+'/resources/app.asar'} if sys.platform != 'darwin' else set())
    )
    assert source.getmember(top+'/backyard').mode & 0o777 == int(mode)
    source.extractall(output, filter='data')
root = Path(output) / top
assert hashlib.sha256((root/'backyard').read_bytes()).hexdigest() == digest
assert (root/'.hidden').read_text() == '隐藏内容\\n'
assert (root/'empty').is_dir()
if os.name != 'nt':
    link = root/'Contents/Frameworks/Current'
    assert link.is_symlink() and os.readlink(link) == '../../backyard'
    assert link.read_bytes() == (root/'backyard').read_bytes()
`);
  expect(probe.run('verify', ['uv', 'run', '--no-sync', '--project', process.cwd(), 'python', verifier, archive,
    path.join(probe.workspace, '迁移位置'), path.basename(probe.bundle),
    createHash('sha256').update(binary).digest('hex'), String(executableMode)]).status).toBe(0);
}, 25_000);

test('bundle 缺失时归档失败，不能生成摘要或成功清单', () => {
  const probe = fixture('missing-bundle');
  mkdirSync(path.dirname(probe.bundle), { recursive: true });
  const result = probe.package();
  expect(result.status).not.toBe(0);
  expect(result.stderr).toContain('ENOENT');
  expect(() => readFileSync(path.join(probe.output, 'release.json'))).toThrow();
  const archive = path.join(probe.output, 'releases', `backyard-desktop-${targetPlatform}-${process.arch}-1.2.3.tar.gz`);
  expect(() => readFileSync(`${archive}.sha256`)).toThrow();
});

test.skipIf(!nsis)('Windows 完整包与组件可独立生成，失败时不发布成功清单', () => {
  let onlineStore;
  for (const [mode, failure, reuse] of [
    ['release', true], ['release', false], ['installer', false], ['components', false], ['installer', false, true],
  ]) {
    const probe = fixture(`windows-installer-${mode}-${failure}-${Boolean(reuse)}`, 'win32', failure, mode);
    mkdirSync(path.join(probe.bundle, 'resources/app'), { recursive: true });
    writeFileSync(path.join(probe.bundle, 'backyard.exe'), 'MZ application fixture');
    if (failure) writeFileSync(path.join(probe.output, 'release.json'), '{"version":"stale"}');
    const runtimePackage = path.join(probe.installStagingDir, 'backyard-runtime-windows-x64-1.2.3');
    mkdirSync(path.join(runtimePackage, 'runtime'), { recursive: true });
    const installerIcon = path.join(runtimePackage, 'runtime/application/resources/branding/icon.ico');
    mkdirSync(path.dirname(installerIcon), { recursive: true });
    writeFileSync(installerIcon, readFileSync(new URL('../../resources/branding/icon.ico', import.meta.url)));

    writeFileSync(path.join(runtimePackage, 'Backyard.exe'), 'MZ launcher fixture');
    writeFileSync(path.join(runtimePackage, 'runtime/runtime-manifest.json'),
      JSON.stringify({ version: '1.2.3', chromium_executable: 'chromium/chromium-1273/chrome.exe' }));
    writeFileSync(path.join(runtimePackage, 'runtime/THIRD_PARTY_LICENSES.json'),
      JSON.stringify({ node_runtime: { version: '22.17.0', abi: '127' } }));
    for (const file of ['node/node.exe', 'python/python.exe', 'python/Lib/site-packages/example.py',
      'chromium/chromium-1273/chrome.exe', 'web/index.html']) {
      const target = path.join(runtimePackage, 'runtime', file);
      mkdirSync(path.dirname(target), { recursive: true });
      writeFileSync(target, file === 'web/index.html' ? 'w'.repeat(1024 * 1024) : file);
    }
    const componentStore = path.join(probe.output, 'component-release');
    if (reuse) cpSync(onlineStore, componentStore, { recursive: true });
    const result = probe.package();
    if (failure) {
      expect(result.status).not.toBe(0);
      expect(result.stderr).toContain('Windows 安装器构建失败');
      expect(() => readFileSync(path.join(probe.output, 'release.json'))).toThrow();
      continue;
    }
    expect(result.status).toBe(0);
    const manifest = JSON.parse(readFileSync(path.join(probe.output, 'release.json'), 'utf8'));
    expect(manifest.archives).toEqual([]);
    if (mode !== 'installer') {
      const components = JSON.parse(readFileSync(manifest.componentRelease, 'utf8'));
      expect(components.components).toHaveLength(8);
      expect(components).not.toHaveProperty('executor');
      expect(components.components.find(({ id }) => id === 'application').paths).toContain('launcher');
      expect(statSync(path.join(runtimePackage, 'launcher/windows-apply-update.mjs')).size).toBeGreaterThan(0);
    } else {
      expect(manifest.componentRelease).toBeUndefined();
      if (reuse) {
        expect(result.stdout).toContain('workbench reuse');
        expect(readFileSync(path.join(componentStore, 'manifest.unsigned.json'), 'utf8'))
          .toBe(readFileSync(path.join(onlineStore, 'manifest.unsigned.json'), 'utf8'));
      } else {
        expect(() => statSync(componentStore)).toThrow();
      }
      expect(readdirSync(path.join(probe.output, 'tmp'))).toEqual([]);
    }
    if (mode === 'components') {
      onlineStore = componentStore;
      expect(manifest.installers).toBeUndefined();
      continue;
    }
    expect(manifest.installers).toHaveLength(1);
    const { installer, sha256 } = manifest.installers[0];
    expect(path.basename(installer)).toBe(`backyard-desktop-windows-${process.arch}-1.2.3-setup.exe`);
    expect(sha256).toBe(createHash('sha256').update(readFileSync(installer)).digest('hex'));
    expect(readFileSync(`${installer}.sha256`, 'utf8')).toBe(`${sha256}  ${path.basename(installer)}\n`);
    if (mode === 'release') expect(result.stdout).toMatch(/AddSize: 102[0-4] kb/);
    const sevenZip = Bun.which('7z');
    if (sevenZip && mode === 'release') {
      const components = JSON.parse(readFileSync(path.join(probe.output, 'component-release/manifest.unsigned.json'), 'utf8'));
      const web = components.components.find(({ id }) => id === 'workbench');
      const embedded = spawnSync(sevenZip, ['x', '-so', installer, '*/workbench.tar.gz'], { timeout: 10_000 });
      expect(embedded.status).toBe(0);
      expect(createHash('sha256').update(embedded.stdout).digest('hex')).toBe(web.archive_sha256);
    }
    expect(readFileSync(path.join(runtimePackage, 'runtime/desktop/backyard.exe'), 'utf8')).toBe('MZ application fixture');
    const asar = path.join(runtimePackage, 'runtime/desktop/resources/app.asar');
    expect(JSON.parse(extractFile(asar, 'package.json').toString()).version).toBe('1.2.3');
    expect(() => statSync(path.join(runtimePackage, 'runtime/desktop/resources/app'))).toThrow();
  }
}, 45_000);

test('品牌资源缺失时拒绝打包，不隐式使用 Electron 默认图标', () => {
  const probe = fixture('missing-branding');
  rmSync(path.join(probe.output, 'app/renderer/out/branding'), { recursive: true });
  const result = probe.package();
  expect(result.status).not.toBe(0);
  expect(result.stderr).toContain('ENOENT');
  expect(() => readFileSync(path.join(probe.output, 'release.json'))).toThrow();
});
