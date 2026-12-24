import { expect, test } from 'bun:test';
import { randomUUID } from 'node:crypto';
import { copyFileSync, existsSync, mkdirSync, readFileSync, rmSync, writeFileSync } from 'node:fs';
import path from 'node:path';
import { compileWindowsInstaller } from './windows-package.mjs';
import { inspectComponent } from '../../packages/launcher/src/configuration/component-files.mjs';
import { productEdition } from '../../packages/launcher/src/configuration/product-edition.mjs';

test.skipIf(!Bun.which(process.env.BACKYARD_NSIS_BIN ?? 'makensis'))('版本目录安装模板可以编译为真实 NSIS 安装包', async () => {
  const workspace = path.resolve('out/tests/packaging/installers/windows/workspace', randomUUID());
  const artifacts = path.resolve('out/tests/packaging/installers/windows/artifacts', randomUUID());
  const packageRoot = path.join(workspace, 'payload');
  const files = {
    'runtime/node/node.exe': 'node',
    'runtime/desktop/backyard.exe': 'desktop',
    'Backyard.exe': 'launcher',
    'BackyardDoctor.exe': 'doctor',
    'bkyd.cmd': 'bkyd',
    'backyard-doctor.cmd': 'doctor',
    'README.txt': 'Backyard',
  };
  for (const [name, body] of Object.entries(files)) {
    const file = path.join(packageRoot, name);
    mkdirSync(path.dirname(file), { recursive: true });
    writeFileSync(file, body);
  }
  const icon = path.join(packageRoot, 'runtime/application/resources/branding/icon.ico');
  mkdirSync(path.dirname(icon), { recursive: true });
  copyFileSync('resources/branding/icon.ico', icon);
  const paths = [...Object.keys(files), 'runtime/application/resources/branding/icon.ico'];
  const content = await inspectComponent(packageRoot, paths, 'windows-x64');
  const release = { protocol: 1, target: 'windows-x64', product: 'desktop', os: 'win32', arch: 'x64', abi: 'msvc',
    version: '1.2.3', commit: 'a'.repeat(40), components: [{ id: 'fixture', layout: 1, paths,
      content_sha256: content.digest, content_bytes: content.bytes,
      archive: `components/${'b'.repeat(64)}.tar.gz`, archive_sha256: 'b'.repeat(64), archive_bytes: 1 }] };
  mkdirSync(artifacts, { recursive: true });
  const output = path.join(artifacts, 'setup.exe');
  await compileWindowsInstaller({ projectRoot: process.cwd(), packageRoot, version: release.version, output, release });
  expect(existsSync(output)).toBe(true);
  expect(readFileSync(output).subarray(0, 2).toString()).toBe('MZ');
  expect(readFileSync('packaging/installers/windows.nsi', 'utf8')).not.toContain('ONLINE_UPDATE');
  const componentOutput = path.join(workspace, 'component-release');
  const archive = path.join(componentOutput, release.components[0].archive);
  mkdirSync(path.dirname(archive), { recursive: true });
  writeFileSync(archive, '归档');
  const insidersInstaller = path.join(artifacts, 'backyard-insiders-installer.exe');
  await compileWindowsInstaller({ projectRoot: process.cwd(), packageRoot, version: release.version,
    output: insidersInstaller, release, componentOutput, edition: productEdition('insiders') });
  expect(readFileSync(insidersInstaller).subarray(0, 2).toString()).toBe('MZ');
  rmSync(path.join(packageRoot, 'runtime/desktop/backyard.exe'));
  const runtimePaths = paths.filter(entry => entry !== 'runtime/desktop/backyard.exe');
  const runtimeContent = await inspectComponent(packageRoot, runtimePaths, 'windows-x64');
  const runtimeRelease = { ...release, product: 'runtime', components: [{ ...release.components[0],
    paths: runtimePaths, content_sha256: runtimeContent.digest, content_bytes: runtimeContent.bytes }] };
  const runtimeInstaller = path.join(artifacts, 'backyard-runtime-installer.exe');
  await compileWindowsInstaller({ projectRoot: process.cwd(), packageRoot, version: release.version,
    output: runtimeInstaller, release: runtimeRelease });
  expect(readFileSync(runtimeInstaller).subarray(0, 2).toString()).toBe('MZ');
}, 60_000);
