import { expect, test } from 'bun:test';
import { randomUUID } from 'node:crypto';
import { mkdir, readdir, readFile, rm, writeFile } from 'node:fs/promises';
import path from 'node:path';
import { beginWindowsSwitch, cleanWindowsVersions, readWindowsInstallation,
  readWindowsStartupCredentialSource, settleWindowsSwitch } from './windows-installation.mjs';
import { componentObject, sha256 } from './component-manifest.mjs';
import { readWindowsTrial, recoverWindowsTrial } from './windows-trial.mjs';
import { writeInstallationRecord } from './installation-selection.mjs';

const output = path.resolve('out/tests/packages/launcher/src/configuration/windows-installation');
const older = { version: '1.2.3', manifest_sha256: 'a'.repeat(64) };
const newer = { version: '1.2.4', manifest_sha256: 'b'.repeat(64) };

test('Gateway 启动只接受本 Home 已提交安装的核实凭据来源', async () => {
  const root = path.join(output, 'workspace', randomUUID());
  const home = path.join(root, 'home');
  const runtime = { version: newer.version, edition: 'insiders',
    runtimeRoot: path.join(root, 'versions', newer.manifest_sha256, 'runtime') };
  const file = path.join(root, 'installation.json');
  const source = 'd35ea6a012424ce71014b0a1d14e5f67af5f8fe0';
  async function installVersion(commit, version = '1.0.23') {
    const hash = 'a'.repeat(64);
    const manifest = JSON.stringify({
      protocol: 1, target: 'windows-x64', product: 'desktop', os: 'win32', arch: 'x64', abi: 'msvc',
      version, edition: 'insiders', commit,
      components: [{ id: 'node', layout: 1, content_sha256: hash, content_bytes: 1,
        archive_sha256: hash, archive_bytes: 1, archive: componentObject(hash), paths: ['runtime/node'] }],
    });
    const manifestDigest = sha256(manifest);
    const generation = path.join(root, 'versions', manifestDigest);
    await mkdir(generation, { recursive: true });
    await writeFile(path.join(generation, '.backyard-release.json'), manifest);
    return { version, manifest_sha256: manifestDigest, commit };
  }
  const previous = await installVersion(source);
  const unrelated = await installVersion('f'.repeat(40));
  const state = { protocol: 2, edition: 'insiders', home, current: newer, previous, pending: null };
  await writeInstallationRecord(file, state);
  expect(await readWindowsStartupCredentialSource(root, runtime, home)).toBe('1.0.23-insiders');
  expect(await readWindowsStartupCredentialSource(root, runtime, path.join(root, 'other'))).toBeNull();
  expect(await readWindowsStartupCredentialSource(root, { ...runtime, runtimeRoot: root }, home)).toBeNull();
  for (const selection of [{ ...state, previous: unrelated }, { ...state, pending: { target: newer } }]) {
    await writeInstallationRecord(file, selection);
    expect(await readWindowsStartupCredentialSource(root, runtime, home)).toBeNull();
  }
  const broken = await installVersion('f4ea4320f989205191c20e9dfc519d60167c67b3', '1.0.24');
  const upgrading = { ...state, current: broken };
  await mkdir(path.dirname(runtime.runtimeRoot), { recursive: true });
  await writeInstallationRecord(file, upgrading);
  const pending = await beginWindowsSwitch(root, upgrading, newer);
  await settleWindowsSwitch(root, await readWindowsInstallation(root), pending, null,
    { accepted: true, verifiedRuntime: true });
  const committed = await readWindowsInstallation(root);
  expect(committed.previous).toEqual({ ...broken, credential_source_commit: source });
  await rm(path.join(root, 'versions', previous.manifest_sha256), { recursive: true });
  expect(await readWindowsStartupCredentialSource(root, runtime, home)).toBe('1.0.23-insiders');
});

test('Windows 试启只提交匹配安装、Home 和清单的目标', async () => {
  const root = path.join(output, 'workspace', randomUUID());
  const home = path.join(root, 'home');
  await mkdir(path.join(root, 'versions', older.manifest_sha256), { recursive: true });
  await mkdir(path.join(root, 'versions', newer.manifest_sha256));
  const state = { protocol: 2, edition: 'stable', home, current: older, previous: null, pending: null };
  await writeInstallationRecord(path.join(root, 'installation.json'), state);
  const id = randomUUID();
  await mkdir(path.join(root, '.backyard-updates', id), { recursive: true });
  await writeFile(path.join(root, '.backyard-updates', id, 'receipt-plan.json'), '{}');
  const pending = await beginWindowsSwitch(root, state, newer, { id });
  const trial = readWindowsTrial(root, id);
  const active = path.join(root, '.backyard-updates', 'active.json');
  for (const changed of [{ backyardHome: root }, { receipt: path.join(root, 'other.json') },
    { manifestSha256: older.manifest_sha256 }, { indexDigest: 'c'.repeat(64) }]) {
    await writeInstallationRecord(active, { ...trial, ...changed });
    expect(() => readWindowsTrial(root, id)).toThrow('事务');
  }
  await writeInstallationRecord(active, trial);
  expect(readWindowsTrial(root, id, true)).toEqual(trial);
  const frozen = await readWindowsInstallation(root);
  expect(frozen.current).toEqual(older);
  expect(frozen.pending.target).toEqual(newer);
  const result = { id: pending.id, version: newer.version, manifest_sha256: newer.manifest_sha256,
    installation: root, backyardHome: home, pid: process.pid,
    current_version: newer.version, operation: pending.id, status: 'ready' };
  await expect(settleWindowsSwitch(root, frozen, pending, { ...result, backyardHome: path.join(root, 'other') },
    { accepted: true })).rejects.toThrow('回执');
  expect((await readWindowsInstallation(root)).current).toEqual(older);
  const selected = await settleWindowsSwitch(root, frozen, pending, result, { accepted: true });
  expect(selected.current).toEqual(newer);
  expect(selected.previous).toEqual(older);
  expect(selected.pending).toBeNull();
  expect(JSON.parse(await readFile(path.join(root, '.backyard-updates', pending.id, 'committed'), 'utf8')).id).toBe(pending.id);
});

test('Windows 提交标记写入失败时以已提交选择恢复标记', async () => {
  const root = path.join(output, 'workspace', randomUUID());
  const home = path.join(root, 'home');
  await mkdir(path.join(root, 'versions', newer.manifest_sha256), { recursive: true });
  const state = { protocol: 2, edition: 'stable', home, current: older, previous: null, pending: null };
  const pending = await beginWindowsSwitch(root, state, newer);
  await rm(path.join(root, '.backyard-updates', 'active.json'));
  const receipt = { id: pending.id, version: newer.version, manifest_sha256: newer.manifest_sha256,
    installation: root, backyardHome: home, pid: process.pid,
    current_version: newer.version, operation: pending.id, status: 'ready' };
  await settleWindowsSwitch(root, await readWindowsInstallation(root), pending, receipt, { accepted: true });
  const preserved = await readWindowsInstallation(root);
  expect(preserved.current).toEqual(newer);
  expect(preserved.pending).toBeNull();
});

test('Windows 启动恢复按安装选择分别结算已提交和未提交事务', async () => {
  for (const committed of [false, true]) {
    const root = path.join(output, 'workspace', randomUUID());
    const home = path.join(root, 'home');
    await mkdir(path.join(root, 'versions', newer.manifest_sha256), { recursive: true });
    const state = { protocol: 2, edition: 'stable', home, current: older, previous: null, pending: null };
    const pending = await beginWindowsSwitch(root, state, newer);
    if (committed) await writeInstallationRecord(path.join(root, 'installation.json'), {
      ...state, current: newer, previous: older, pending: null, committed_operation: pending.id,
    });
    recoverWindowsTrial(root);
    const selected = await readWindowsInstallation(root);
    expect(selected.current).toEqual(committed ? newer : older);
    expect(selected.pending).toBeNull();
    expect(JSON.parse(await readFile(path.join(root, '.backyard-updates', pending.id,
      committed ? 'committed' : 'finished'), 'utf8')).id).toBe(pending.id);
  }
});

test('离线关闭回执只能用于同一 Home 的退出，不能作为目标试启动凭据', async () => {
  const root = path.join(output, 'workspace', randomUUID());
  const home = path.join(root, 'home');
  const id = randomUUID();
  await writeInstallationRecord(path.join(root, 'installation.json'), { protocol: 2, edition: 'stable', home, current: older });
  const descriptor = path.join(root, '.backyard-updates', 'active.json');
  const request = { id, backyardHome: home, desktopQuitReceipt: true, closeOnly: true };
  await writeInstallationRecord(descriptor, request);
  expect(readWindowsTrial(root, id, true)).toEqual(request);
  expect(() => readWindowsTrial(root, id)).toThrow('退出请求');
  recoverWindowsTrial(root);
  expect(readWindowsTrial(root)).toBeNull();
  await writeInstallationRecord(descriptor, { ...request, backyardHome: root });
  expect(() => readWindowsTrial(root, id, true)).toThrow('安装事务与选择不一致');
});

test('在发布试启动凭据前中断可以重复恢复，退出否决不跳过候选', async () => {
  const root = path.join(output, 'workspace', randomUUID());
  const home = path.join(root, 'home');
  const state = { protocol: 2, edition: 'stable', home, current: older, previous: null, pending: null };
  await mkdir(path.join(root, 'versions', newer.manifest_sha256), { recursive: true });
  const accepted = { sequence: 20, digest: 'c'.repeat(64) };
  const pending = await beginWindowsSwitch(root, { ...state, accepted }, newer);
  expect((await readWindowsInstallation(root)).accepted).toEqual(accepted);
  await settleWindowsSwitch(root, await readWindowsInstallation(root), pending, null, { accepted: false, attempted: false });
  expect(await readWindowsInstallation(root)).toEqual({ ...state, accepted });
  await beginWindowsSwitch(root, await readWindowsInstallation(root), newer);
  await rm(path.join(root, '.backyard-updates', 'active.json'));
  recoverWindowsTrial(root);
  recoverWindowsTrial(root);
  const restored = await readWindowsInstallation(root);
  expect(restored.pending).toBeNull();
  expect(restored.current).toEqual(older);
  expect(restored.failure.version).toBe(newer.version);
  expect(restored.skipped_digest).toBeUndefined();
  expect(restored.accepted).toEqual(accepted);
});

test('回收只移除无引用且未占用的受管版本及暂存', async () => {
  const root = path.join(output, 'workspace', randomUUID());
  const current = { manifest_sha256: 'c'.repeat(64) };
  const pending = { id: randomUUID(), target: newer };
  const busy = 'd'.repeat(64);
  const unused = 'e'.repeat(64);
  const abandoned = randomUUID();
  const retained = [older.manifest_sha256, newer.manifest_sha256, current.manifest_sha256, busy, 'external'];
  const versions = path.join(root, 'versions');
  const updates = path.join(root, '.backyard-updates');
  for (const name of [...retained, unused, '.preparing-123abc']) await mkdir(path.join(versions, name), { recursive: true });
  for (const name of [pending.id, abandoned, 'external']) await mkdir(path.join(updates, name), { recursive: true });
  await cleanWindowsVersions(root, { current, previous: older, pending }, async dir => path.basename(dir) === busy);
  expect((await readdir(versions)).sort()).toEqual(retained.sort());
  expect((await readdir(updates)).sort()).toEqual([pending.id, 'external'].sort());
});
