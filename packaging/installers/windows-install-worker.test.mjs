import { expect, test } from 'bun:test';
import { randomUUID } from 'node:crypto';
import { mkdirSync, readFileSync, renameSync, writeFileSync } from 'node:fs';
import path from 'node:path';
import { inspectComponent } from '../../packages/launcher/src/configuration/component-files.mjs';
import { sha256 } from '../../packages/launcher/src/configuration/component-manifest.mjs';

test('离线同摘要修复将缺文件的旧版本移走后安装完整版本', async () => {
  const root = path.resolve('out/tests/packaging/installers/windows-install-worker/workspace', randomUUID());
  const incoming = path.join(root, '.backyard-incoming');
  const home = path.join(root, 'home');
  const relative = 'runtime/node/node.exe';
  mkdirSync(path.dirname(path.join(incoming, relative)), { recursive: true });
  writeFileSync(path.join(incoming, relative), '完整组件');
  writeFileSync(path.join(incoming, 'runtime', '.backyard-update-trust.json'), JSON.stringify({ channel: 'new' }));
  const content = await inspectComponent(incoming, [relative], 'windows-x64');
  const manifest = { protocol: 1, target: 'windows-x64', product: 'desktop', os: 'win32', arch: 'x64', abi: 'msvc',
    version: '1.2.3', commit: 'a'.repeat(40), components: [{ id: 'node', layout: 1, paths: [relative],
      content_sha256: content.digest, content_bytes: content.bytes,
      archive: `components/${'b'.repeat(64)}.tar.gz`, archive_sha256: 'b'.repeat(64), archive_bytes: 1 }] };
  const metadata = path.join(root, 'payload.json');
  const body = JSON.stringify(manifest);
  writeFileSync(metadata, body);
  const digest = sha256(body);
  const versionRoot = path.join(root, 'versions', digest);
  mkdirSync(versionRoot, { recursive: true });
  writeFileSync(path.join(versionRoot, 'old.txt'), '旧损坏代');
  writeFileSync(path.join(root, 'installation.json'), JSON.stringify({ protocol: 2, edition: 'stable', home,
    trust: { channel: 'original' }, current: { version: manifest.version, manifest_sha256: digest, commit: manifest.commit }, previous: null, pending: null }));
  const id = randomUUID();
  const result = Bun.spawnSync([process.execPath, path.resolve('packaging/installers/windows-install-worker.mjs'),
    'prepare', root, incoming, metadata, home, 'stable', id], { timeout: 10_000 });
  expect(result.exitCode).toBe(0);
  expect(readFileSync(path.join(versionRoot, relative), 'utf8')).toBe('完整组件');
  expect(readFileSync(path.join(root, '.backyard-updates', id, 'replaced-version', 'old.txt'), 'utf8')).toBe('旧损坏代');
  const state = JSON.parse(readFileSync(path.join(root, 'installation.json'), 'utf8'));
  expect(state.pending.id).toBe(id);
  expect(state.trust.channel).toBe('original');
  writeFileSync(path.join(root, 'installation.json'), JSON.stringify({ ...state, current: state.pending.target,
    pending: null, committed_operation: id }));
  renameSync(path.join(root, '.backyard-updates', 'active.json'),
    path.join(root, '.backyard-updates', id, 'committed'));
  const repeated = Bun.spawnSync([process.execPath, path.resolve('packaging/installers/windows-install-worker.mjs'),
    'commit', root, incoming, metadata, home, 'stable', id], { timeout: 10_000 });
  expect(repeated.exitCode).toBe(0);
});

test('独立后台安装校验组件后提交选择，无桌面试启动回执', async () => {
  const root = path.resolve('out/tests/packaging/installers/windows-install-worker/workspace', randomUUID());
  const incoming = path.join(root, '.backyard-incoming');
  const home = path.join(root, 'home');
  const relative = 'runtime/node/node.exe';
  mkdirSync(path.dirname(path.join(incoming, relative)), { recursive: true });
  writeFileSync(path.join(incoming, relative), '独立后台 Node');
  const application = path.join(incoming, 'runtime/application');
  mkdirSync(path.join(application, 'configs'), { recursive: true });
  for (const domain of ['gateway', 'workspace']) {
    writeFileSync(path.join(application, 'configs', domain + '.jsonc'), '新包 ' + domain);
  }
  const binding = path.join(application, 'packages/process-runtime/bindings/node/process-runtime.mjs');
  mkdirSync(path.dirname(binding), { recursive: true });
  writeFileSync(path.join(incoming, 'runtime/runtime-manifest.json'), JSON.stringify({
    schema_version: 1, distribution: 'standalone', version: '1.2.3', python_executable: 'python', application_root: 'application',
    config_resources: Object.fromEntries(['gateway_inline', 'gateway_schema', 'workspace_inline', 'workspace_schema'].map(key => [key, key])),
    skill_resources: 'skills', bundled_plugins: [], node: { source: 'bundled', executable: 'node/node.exe' },
  }));
  writeFileSync(binding, `
    export function processSupervisorPath(root) { return root; }
    export function spawnOwnedProcess(root, command) {
      if (!command.includes('--package-defaults') || !command.includes('--preview')) throw new Error('缺少预检');
      return { capture: () => ({ stdout: JSON.stringify({ action: 'migrate', read_only: true,
        upgrade_required: false, upgrades: {} }) }) };
    }
  `);
  const content = await inspectComponent(incoming, [relative], 'windows-x64');
  const manifest = { runtime_only: true, product: 'runtime', target: 'windows-x64',
    version: '1.2.3', components: [{ id: 'node', paths: [relative],
      content_sha256: content.digest, content_bytes: content.bytes }] };
  const metadata = path.join(root, 'payload.json');
  const body = JSON.stringify(manifest);
  writeFileSync(metadata, body);
  const id = randomUUID();
  const worker = path.resolve('packaging/installers/windows-install-worker.mjs');
  const args = [root, incoming, metadata, home, 'stable', id];
  const prepared = Bun.spawnSync([process.execPath, worker, 'prepare', ...args], { timeout: 10_000 });
  expect(prepared.stderr.toString()).toBe('');
  expect(prepared.exitCode).toBe(0);
  expect(Bun.spawnSync([process.execPath, worker, 'commit', ...args], { timeout: 10_000 }).exitCode).toBe(0);
  const selected = JSON.parse(readFileSync(path.join(root, 'installation.json'), 'utf8'));
  expect(selected.current.manifest_sha256).toBe(sha256(body));
  expect(selected.pending).toBeNull();
  for (const domain of ['gateway', 'workspace']) {
    expect(readFileSync(path.join(home, 'config', domain + '.jsonc'), 'utf8')).toBe('新包 ' + domain);
  }
});
