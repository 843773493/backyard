import { lstat, mkdir, readdir, readFile, rename, rm, stat } from 'node:fs/promises';
import path from 'node:path';
import { randomUUID } from 'node:crypto';
import { rejectInstallation, selectInstallation, writeInstallationRecord } from './installation-selection.mjs';
import { readComponentManifest, sha256 } from './component-manifest.mjs';
import { refreshWindowsRegistration } from './windows-trial.mjs';
import { directDirectory, independentRoot, installedComponentMatches, referencedRoot } from './component-roots.mjs';

const digest = /^[a-f0-9]{64}$/;
const version = /^(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)$/;
const samePath = (left, right) => process.platform === 'win32'
  ? typeof left === 'string' && path.win32.normalize(left).toLowerCase() === path.win32.normalize(right).toLowerCase()
  : left === right;

export function windowsVersionRoot(root, selected) {
  if (!digest.test(selected?.manifest_sha256) || !version.test(selected.version)) {
    throw new Error('Windows 安装代身份无效');
  }
  return path.join(root, 'versions', selected.manifest_sha256);
}

export async function readWindowsVersionManifest(root, selected, edition) {
  const versionRoot = windowsVersionRoot(root, selected);
  const bytes = await readFile(path.join(versionRoot, '.backyard-release.json'), 'utf8');
  if (sha256(bytes) !== selected.manifest_sha256) throw new Error('Windows 已安装版本清单摘要不一致');
  return readComponentManifest(JSON.parse(bytes), 'windows-x64', selected.version, edition);
}

export async function verifyWindowsVersion(root, selected, edition) {
  const versionRoot = windowsVersionRoot(root, selected);
  const manifest = await readWindowsVersionManifest(root, selected, edition);
  for (const component of manifest.components) {
    if (!await installedComponentMatches(root, versionRoot, component, manifest.target)) {
      throw new Error(`Windows 已安装组件损坏：${component.id}`);
    }
  }
  return versionRoot;
}

export async function readWindowsInstallation(root) {
  const file = path.join(root, 'installation.json');
  const state = JSON.parse(await readFile(file, 'utf8'));
  if (state.protocol !== 2 || typeof state.home !== 'string' || !path.isAbsolute(state.home) ||
      !['stable', 'insiders'].includes(state.edition) || (!state.current && !state.pending)) {
    throw new Error(`Windows 安装记录无效：${file}`);
  }
  if (state.current) windowsVersionRoot(root, state.current);
  if (state.previous) windowsVersionRoot(root, state.previous);
  if (state.pending) windowsVersionRoot(root, state.pending.target);
  return state;
}

// TODO(1.0.23-insiders): 此来源及 1.0.24 修复跳转退出支持后与凭据迁移一并移除。
const credentialSourceCommit = 'd35ea6a012424ce71014b0a1d14e5f67af5f8fe0';
const missingCredentialSourceCommit = 'f4ea4320f989205191c20e9dfc519d60167c67b3';

async function hasCredentialSource(root, state) {
  return state.edition === 'insiders' && state.previous?.version === '1.0.23' &&
    (await readWindowsVersionManifest(root, state.previous, state.edition)).commit === credentialSourceCommit;
}

export async function readWindowsStartupCredentialSource(root, runtime, backyardHome) {
  const state = await readWindowsInstallation(root);
  if (state.pending || state.edition !== 'insiders' || runtime.edition !== state.edition ||
      !samePath(state.home, backyardHome) || runtime.version !== state.current?.version ||
      !samePath(runtime.runtimeRoot, path.join(windowsVersionRoot(root, state.current), 'runtime'))) {
    return null;
  }
  if (await hasCredentialSource(root, state)) return '1.0.23-insiders';
  const previous = state.previous;
  if (previous?.version === '1.0.24' && previous.credential_source_commit === credentialSourceCommit &&
      (await readWindowsVersionManifest(root, previous, state.edition)).commit === missingCredentialSourceCommit) {
    return '1.0.23-insiders';
  }
  return null;
}

export async function beginWindowsSwitch(root, state, target, { id = randomUUID(), indexDigest = null, rollback = false } = {}) {
  const versionRoot = windowsVersionRoot(root, target);
  if (!(await stat(versionRoot)).isDirectory()) throw new Error(`目标 Windows 安装代不存在：${versionRoot}`);
  if (state.pending) throw new Error('另一个 Windows 安装事务尚未结算');
  const updateRoot = path.join(root, '.backyard-updates');
  const runRoot = path.join(updateRoot, id);
  await mkdir(updateRoot, { recursive: true });
  await mkdir(runRoot, { recursive: true });
  const receipt = path.join(runRoot, 'ready.json');
  const pending = { id, target, from: state.current ?? null, home: state.home, receipt, indexDigest, rollback };
  const active = path.join(updateRoot, 'active.json');
  if (await stat(active).catch(error => {
    if (error.code !== 'ENOENT') throw error;
    return null;
  })) throw new Error('另一 Windows 安装事务尚未恢复');
  await writeInstallationRecord(path.join(root, 'installation.json'), { ...state, pending });
  await writeInstallationRecord(active, { id, to: target.version,
    from: state.current?.version ?? null, manifestSha256: target.manifest_sha256,
    backyardHome: state.home, indexDigest, receipt, desktopQuitReceipt: true });
  return pending;
}

export async function settleWindowsSwitch(root, state, pending, receipt, { accepted, verifiedRuntime = false, attempted = true, failure }) {
  if (state.pending?.id !== pending.id || state.pending.target.manifest_sha256 !== pending.target.manifest_sha256 ||
      state.home !== pending.home) {
    throw new Error('Windows 试启动事务与安装记录不一致');
  }
  if (accepted && !verifiedRuntime && (receipt?.id !== pending.id ||
      receipt?.manifest_sha256 !== pending.target.manifest_sha256 ||
      !samePath(receipt?.installation, root) || !samePath(receipt?.backyardHome, pending.home) ||
      receipt?.version !== pending.target.version || !Number.isSafeInteger(receipt?.pid) || receipt.pid <= 0 ||
      receipt?.current_version !== pending.target.version || receipt?.operation !== pending.id || receipt?.status !== 'ready')) {
    throw new Error('Windows 试启动回执与安装、Home、事务或目标进程不一致');
  }
  const next = accepted ? selectInstallation(state, pending.target, { operation: pending.id, rollback: pending.rollback })
    : attempted ? rejectInstallation(state, pending.target) : { ...state, pending: null };
  if (accepted) {
    delete next.failure;
    // 1.0.24 已选中但首次启动未能交付来源。提交下一代前从仍可读的 1.0.23 清单结算证据。
    if (state.current?.version === '1.0.24' && state.current.commit === missingCredentialSourceCommit &&
        next.previous?.manifest_sha256 === state.current.manifest_sha256 && await hasCredentialSource(root, state) &&
        (await readWindowsVersionManifest(root, state.current, state.edition)).commit === missingCredentialSourceCommit) {
      next.previous = { ...next.previous, credential_source_commit: credentialSourceCommit };
    }
  } else if (failure) next.failure = { operation: pending.id, version: pending.target.version, error: failure.slice(-1024) };
  const record = path.join(root, 'installation.json');
  await writeInstallationRecord(record, next);
  if (accepted) refreshWindowsRegistration(root, next);
  const active = path.join(root, '.backyard-updates', 'active.json');
  try {
    await rename(active, path.join(root, '.backyard-updates', pending.id,
      accepted ? 'committed' : 'finished'));
  } catch (error) {
    // installation.json 是唯一提交点；标记失败由启动恢复补齐，不能倒退已选定的版本。
    console.error('Windows 安装选择已提交，事务标记待启动恢复', error);
  }
  return next;
}

export async function cleanWindowsVersions(root, state, occupied) {
  if (typeof occupied !== 'function') throw new Error('清理 Windows 旧版本前必须核验进程占用');
  const versions = await directDirectory(root, 'versions');
  const updates = await directDirectory(root, '.backyard-updates');
  const protectedDigests = new Set([state.current?.manifest_sha256, state.previous?.manifest_sha256,
    state.pending?.target?.manifest_sha256]);
  for (const entry of await readdir(updates, { withFileTypes: true })) {
    if (!entry.isDirectory() || !/^[a-f0-9-]{36}$/.test(entry.name) || entry.name === state.pending?.id) continue;
    const run = path.join(updates, entry.name);
    const plan = await readFile(path.join(run, 'receipt-plan.json'), 'utf8').catch(error => {
      if (error.code !== 'ENOENT') throw error;
      return null;
    });
    if (plan && entry.name !== state.committed_operation) {
      const ready = JSON.parse(plan);
      if (ready.id === entry.name && ready.home === state.home && ready.from === state.current?.manifest_sha256 &&
          ready.digest !== state.skipped_digest && ready.expiresAt > Date.now()) {
        protectedDigests.add(ready.digest);
        continue;
      }
    }
    if (await occupied(run)) continue;
    // 仍持有安装互斥。保留最近一次提交的小回执，清掉已经退出的独立 worker 和失效暂存。
    if (entry.name === state.committed_operation) {
      for (const name of ['node.exe', 'worker.mjs']) await rm(path.join(run, name), { force: true });
    } else {
      await rm(run, { recursive: true });
    }
  }
  const store = path.join(root, 'components');
  const exists = await lstat(store).catch(error => {
    if (error.code !== 'ENOENT') throw error;
    return null;
  });
  if (exists) await directDirectory(root, 'components');
  const referenced = new Set();
  for (const entry of await readdir(versions, { withFileTypes: true })) {
    if (!digest.test(entry.name) && !/^\.preparing-[\da-zA-Z]{6}$/.test(entry.name)) continue;
    if (!entry.isDirectory()) throw new Error('版本目录被重定向：' + entry.name);
    const candidate = path.join(versions, entry.name);
    if (!protectedDigests.has(entry.name) && !await occupied(candidate)) {
      await rm(candidate, { recursive: true });
      continue;
    }
    if (!exists) continue;
    // 未能证实仍在使用的代引用了哪些对象时，禁止猜测和回收。
    const bytes = await readFile(path.join(candidate, '.backyard-release.json'), 'utf8');
    if (sha256(bytes) !== entry.name) throw new Error('回收时安装代清单摘要不一致：' + entry.name);
    const document = JSON.parse(bytes);
    const manifest = readComponentManifest(document, 'windows-x64', document.version, state.edition);
    for (const component of manifest.components) {
      if (independentRoot(component)) referenced.add(path.basename(await referencedRoot(root, candidate, component, manifest.target)));
    }
  }
  if (!exists) return;
  for (const entry of await readdir(store, { withFileTypes: true })) {
    if (referenced.has(entry.name) || !entry.isDirectory() || !/^[a-f0-9]{64}-[a-f0-9-]{36}$/.test(entry.name)) continue;
    const object = path.join(store, entry.name);
    if (!await occupied(object)) await rm(object, { recursive: true });
  }
}
