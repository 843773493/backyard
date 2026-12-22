import { expect, test } from 'bun:test';
import { spawnSync } from 'node:child_process';
import { randomUUID } from 'node:crypto';
import * as fs from 'node:fs';
import path from 'node:path';
import vm from 'node:vm';
import ts from 'typescript';
import { BACKYARD_VERSION } from '../versions.mjs';
import { compileWindowsInstaller } from '../../installers/windows-package.mjs';
import { productEdition } from '../../../packages/launcher/src/configuration/product-edition.mjs';

const compiler = Bun.which(process.platform === 'win32' ? 'gcc' : 'x86_64-w64-mingw32-gcc');
const resourceCompiler = Bun.which(process.platform === 'win32' ? 'windres' : 'x86_64-w64-mingw32-windres');
const nsis = process.env.BACKYARD_NSIS_BIN ?? Bun.which('makensis');
const root = path.resolve('out/tests/packaging/runtime/windows/icons');

async function verifyWindowsIcons(id) {
  const runId = randomUUID();
  const workspace = path.join(root, 'workspace', runId);
  const artifacts = path.join(root, 'artifacts', runId);
  fs.mkdirSync(workspace, { recursive: true });
  fs.mkdirSync(artifacts, { recursive: true });
  const source = ts.createSourceFile('distribution.mjs', fs.readFileSync(new URL('./distribution.mjs', import.meta.url), 'utf8'), ts.ScriptTarget.Latest, true, ts.ScriptKind.JS);
  const functions = ['buildWindowsLauncher', 'buildWindowsInstaller'].map(name => {
    const node = source.statements.find(node => ts.isFunctionDeclaration(node) && node.name?.text === name);
    expect(node).toBeDefined();
    return node.getText(source);
  });
  let sequence = 0;
  const context = vm.createContext({ ...fs, path, BACKYARD_VERSION, compileWindowsInstaller,
    process: { env: { ...process.env, BACKYARD_WINDOWS_CC: compiler, BACKYARD_NSIS_BIN: nsis } },
  });
  vm.runInContext(functions.join('\n'), context);
  function run(command, args, options) {
    const executable = command === 'windres' ? resourceCompiler : command;
    const result = spawnSync(executable, Array.from(args), { cwd: workspace, env: options.env, encoding: 'utf8', timeout: 20_000 });
    const prefix = path.join(artifacts, String(sequence++));
    fs.writeFileSync(prefix + '.stdout.raw', result.stdout ?? '');
    fs.writeFileSync(prefix + '.stderr.raw', result.stderr ?? '');
    fs.writeFileSync(prefix + '.result.json', JSON.stringify({ command: [executable, ...args], cwd: workspace, status: result.status, signal: result.signal, error: result.error?.message }));
    expect(result.error).toBeUndefined();
    expect(result.signal).toBeNull();
    if (result.status !== 0) throw new Error(`${command} exit=${result.status}: ${result.stderr}`);
  }
  const projectRoot = process.cwd();
  const edition = productEdition(id);
  const packageRoot = path.join(workspace, 'Backyard with spaces');
  const iconPath = path.join(packageRoot, 'runtime/application/resources/branding/icon.ico');
  fs.mkdirSync(path.dirname(iconPath), { recursive: true });
  const icon = fs.readFileSync(path.join(projectRoot, 'resources/branding', id === 'insiders' ? 'insiders/icon.ico' : 'icon.ico'));
  fs.writeFileSync(iconPath, icon);
  const launcher = context.buildWindowsLauncher({
    projectRoot, stageRoot: path.join(workspace, 'stage'), run, edition, brandingRoot: path.dirname(iconPath),
  });
  for (const name of ['Backyard.exe', 'BackyardDoctor.exe']) fs.copyFileSync(launcher, path.join(packageRoot, name));
  const installer = await context.buildWindowsInstaller({
    projectRoot, installerRoot: path.join(workspace, 'installer'), packageRoot, edition,
    directory: `${edition.artifactName}-runtime-windows-x64-${BACKYARD_VERSION}`,
  });
  const frames = Array.from({ length: icon.readUInt16LE(4) }, (_, index) => {
    const offset = 6 + index * 16;
    const start = icon.readUInt32LE(offset + 12);
    return icon.subarray(start, start + icon.readUInt32LE(offset + 8));
  });
  expect(frames).toHaveLength(7);
  for (const file of [launcher, installer]) {
    const pe = fs.readFileSync(file);
    expect(pe.subarray(0, 2).toString()).toBe('MZ');
    expect(pe.includes(Buffer.from('.rsrc'))).toBe(true);
    for (const frame of frames) expect(pe.includes(frame)).toBe(true);
  }
}

for (const id of ['stable', 'insiders']) {
  test.skipIf(!compiler || !resourceCompiler || !nsis)(`${id} 的 PE 启动器和 NSIS 安装器嵌入全部树叶图标尺寸`,
    () => verifyWindowsIcons(id), 30_000);
}
