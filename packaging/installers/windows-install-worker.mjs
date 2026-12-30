import { verifyUpgrade } from '../../packages/launcher/src/config-bootstrap.mjs';
import { loadRuntimeManifest } from '../../packages/launcher/src/configuration/runtime-manifest.mjs';
import { matchesWindowsProcess, versionOccupants } from './windows-lifecycle.mjs';
import { lstat, mkdir, readFile, rename, rm, writeFile } from 'node:fs/promises';
import path from 'node:path';
import { setTimeout as delay } from 'node:timers/promises';
import { readComponentManifest, sha256 } from '../../packages/launcher/src/configuration/component-manifest.mjs';
import { assembleComponent, directDirectory, installedComponentMatches, publishWindowsRoot } from '../../packages/launcher/src/configuration/component-roots.mjs';
import { inspectComponent } from '../../packages/launcher/src/configuration/component-files.mjs';
import { beginWindowsSwitch, cleanWindowsVersions, readWindowsInstallation,
  settleWindowsSwitch, windowsVersionRoot } from '../../packages/launcher/src/configuration/windows-installation.mjs';

const [phase, root, incoming, metadataFile, home, edition, transactionId, extracted] = process.argv.slice(2);
if (!['prepare', 'verify', 'commit', 'reject'].includes(phase) || !root || !incoming ||
    !metadataFile || !home || !edition || !transactionId) {
  throw new Error('Windows 安装 worker 参数无效');
}
if (!/^[a-f0-9-]{36}$/.test(transactionId) || transactionId !== transactionId.toLowerCase()) {
  throw new Error('Windows 安装事务身份无效');
}
const metadata = JSON.parse(await readFile(metadataFile, 'utf8'));
if ((metadata.target && metadata.target !== 'windows-x64') ||
    !/^(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)$/.test(metadata.version) ||
    !Array.isArray(metadata.components) || !metadata.components.length ||
    (metadata.edition && metadata.edition !== edition)) {
  throw new Error('离线安装组件清单无效');
}
const manifest = metadata;
if (manifest.runtime_only) {
  if (manifest.target !== 'windows-x64' || manifest.product !== 'runtime' ||
      manifest.edition && manifest.edition !== edition) {
    throw new Error('独立后台发行身份无效');
  }
  if (!manifest.components.every(component => Array.isArray(component.paths) && component.paths.length &&
      /^[a-f0-9]{64}$/.test(component.content_sha256) && Number.isSafeInteger(component.content_bytes))) {
    throw new Error('独立后台组件清单无效');
  }
} else readComponentManifest(manifest, 'windows-x64', manifest.version, edition);
const digest = sha256(JSON.stringify(metadata));
const target = { version: manifest.version, manifest_sha256: digest, commit: manifest.commit };
const recordFile = path.join(root, 'installation.json');

async function pendingState() {
  const state = await readWindowsInstallation(root);
  if (state.pending?.id !== transactionId || state.pending.target.manifest_sha256 !== digest || state.home !== home) {
    throw new Error('安装事务与当前选择不一致');
  }
  return state;
}

if (phase === 'prepare') {
  let old;
  try { old = await readWindowsInstallation(root); }
  catch (error) { if (error.code !== 'ENOENT') throw error; }
  if (old && (old.home !== home || old.edition !== edition || old.pending)) {
    throw new Error('安装 Home、发行类别或待结算事务不一致');
  }
  const packed = extracted === '--archives-verified';
  const versionRoot = windowsVersionRoot(root, target);
  await mkdir(path.dirname(versionRoot), { recursive: true });
  await directDirectory(root, 'versions');
  const replaced = path.join(root, '.backyard-updates', transactionId, 'replaced-version');
  const location = await lstat(versionRoot).catch(error => {
    if (error.code !== 'ENOENT') throw error;
    return null;
  });
  if (location && !location.isDirectory()) throw new Error('版本目录不是普通目录');
  const same = old?.current?.manifest_sha256 === digest;
  const reuse = new Set();
  let complete = Boolean(location);
  for (const component of manifest.components) {
    if (packed && old) {
      const source = await readFile(path.join(path.dirname(metadataFile), 'reuse-' + component.id), 'utf8').catch(error => {
        if (error.code !== 'ENOENT') throw error;
        return null;
      });
      if (source !== null) {
        if (old.current.manifest_sha256 !== source) throw new Error('组件检查后原安装代发生变化');
        reuse.add(component.id);
      }
    }
    // 已逐流验证的归档不再读回。直接释放的引导和独立后台需要单独校验。
    if (!packed || component.id === 'node') {
      const actual = await inspectComponent(incoming, component.paths, manifest.target);
      if (actual.digest !== component.content_sha256 || actual.bytes !== component.content_bytes) {
        throw new Error('离线组件内容损坏：' + component.id);
      }
    }
    if (complete) complete = packed && same ? reuse.has(component.id)
      : await installedComponentMatches(root, versionRoot, component, manifest.target);
  }
  if (complete) {
    await rm(incoming, { recursive: true });
  } else {
    if (location && !same) throw new Error('已存在的非当前版本目录损坏');
    const created = [];
    let moved = false;
    try {
      if (packed) {
        for (const component of manifest.components) {
          if (reuse.has(component.id) && component.id !== 'node') {
            await assembleComponent(root, windowsVersionRoot(root, old.current), incoming, component, manifest.target, versionRoot);
          } else await publishWindowsRoot(root, incoming, component, versionRoot, created);
        }
      }
      await writeFile(path.join(incoming, '.backyard-release.json'), JSON.stringify(metadata), { flag: 'wx', mode: 0o600 });
      if (location) {
        await mkdir(path.dirname(replaced), { recursive: true });
        await rename(versionRoot, replaced);
        moved = true;
      }
      await rename(incoming, versionRoot);
    } catch (error) {
      if (moved) await rename(replaced, versionRoot);
      await rm(incoming, { force: true, recursive: true });
      for (const object of created) await rm(object, { recursive: true });
      throw error;
    }
  }
  const state = old ?? { protocol: 2, edition, home, current: null, previous: null, pending: null,
    skipped_digest: null, committed_operation: null };
  if (complete && await readFile(path.join(versionRoot, '.backyard-release.json'), 'utf8') !== JSON.stringify(metadata)) {
    throw new Error('同一版本目录的发行清单正文冲突');
  }
  await beginWindowsSwitch(root, state, target, { id: transactionId });
}
async function verifyTrial(pending, timeout) {
  let receipt;
  const deadline = performance.now() + timeout;
  while (performance.now() < deadline) {
    const bytes = await readFile(pending.receipt, 'utf8').catch(error => {
      if (error.code !== 'ENOENT') throw error;
      return null;
    });
    if (bytes !== null) { receipt = JSON.parse(bytes); break; }
    await delay(250);
  }
  if (!receipt) throw new Error('试启动页面未在期限内返回回执');
  if (receipt.error) throw new Error(`试启动失败：${receipt.error}`);
  if (!Number.isSafeInteger(receipt.pid) || receipt.pid <= 0) {
    throw new Error('试启动回执缺少实际桌面进程身份');
  }
  const expected = path.join(root, 'versions', digest, 'runtime', 'desktop', 'backyard.exe');
  if (!matchesWindowsProcess(expected, receipt.pid)) {
    throw new Error('试启动回执进程不属于目标桌面');
  }
  if (receipt.id !== pending.id || receipt.manifest_sha256 !== digest ||
      path.win32.normalize(receipt.installation ?? '').toLowerCase() !== path.win32.normalize(root).toLowerCase() ||
      path.win32.normalize(receipt.backyardHome ?? '').toLowerCase() !== path.win32.normalize(home).toLowerCase() ||
      receipt.version !== target.version || receipt.current_version !== target.version ||
      receipt.operation !== pending.id || receipt.status !== 'ready') {
    throw new Error('试启动回执与目标安装事务不一致');
  }
  return receipt;
}
if (phase === 'verify') {
  const state = await pendingState();
  if (!manifest.runtime_only) await verifyTrial(state.pending, 90_000);
}
if (phase === 'commit') {
  let selected = await readWindowsInstallation(root);
  if (selected.pending) {
    const state = await pendingState();
    // 仅在提交时采用完整包内的更新信任。中断或拒绝试启动时仍使用原安装的信任。
    const trustFile = path.join(root, 'versions', digest, 'runtime', '.backyard-update-trust.json');
    const trust = await readFile(trustFile, 'utf8').then(bytes => JSON.parse(bytes)).catch(error => {
      if (error.code === 'ENOENT') return state.trust ?? null;
      throw error;
    });
    state.trust = trust;
    const runtime = loadRuntimeManifest(path.join(root, 'versions', digest, 'runtime', 'runtime-manifest.json'));
    if (manifest.runtime_only) {
      const versionRoot = path.join(root, 'versions', digest);
      for (const component of manifest.components) {
        console.log('提交前核验组件', component.id);
        const actual = await inspectComponent(versionRoot, component.paths, manifest.target);
        if (actual.digest !== component.content_sha256 || actual.bytes !== component.content_bytes) {
          throw new Error(`独立后台安装组件损坏：${component.id}`);
        }
      }
      await verifyUpgrade(runtime, state.home);
      await settleWindowsSwitch(root, state, state.pending, null, { accepted: true, runtime, verifiedRuntime: true });
    } else {
      const receipt = await verifyTrial(state.pending, 1000);
      await settleWindowsSwitch(root, state, state.pending, receipt, { accepted: true, runtime });
    }
    selected = await readWindowsInstallation(root);
  } else {
    const committed = JSON.parse(await readFile(path.join(root, '.backyard-updates', transactionId, 'committed'), 'utf8'));
    if (selected.current?.manifest_sha256 !== digest || selected.committed_operation !== transactionId ||
        committed.id !== transactionId || committed.manifestSha256 !== digest) {
      throw new Error('已结算安装与本次提交事务不一致');
    }
  }
  try {
    await rm(path.join(root, '.backyard-updates', transactionId, 'replaced-version'), { recursive: true, force: true });
    await cleanWindowsVersions(root, selected, async candidate => Boolean(versionOccupants(candidate)));
  } catch (error) {
    console.error('安装已提交，旧版本清理失败', error);
  }
}
if (phase === 'reject') {
  const state = await pendingState();
  const replaced = path.join(root, '.backyard-updates', transactionId, 'replaced-version');
  const old = await lstat(replaced).catch(error => {
    if (error.code !== 'ENOENT') throw error;
    return null;
  });
  if (old) {
    await rm(path.join(root, 'versions', digest), { recursive: true });
    await rename(replaced, path.join(root, 'versions', digest));
  }
  await settleWindowsSwitch(root, state, state.pending, null, { accepted: false });
  // 由 Node 删除目录联接本身，不能让 NSIS 递归进入共享组件。
  if (![state.current, state.previous].some(entry => entry?.manifest_sha256 === digest)) {
    await rm(path.join(root, 'versions', digest), { recursive: true });
  }
  if (!manifest.runtime_only) await cleanWindowsVersions(root, { ...state, pending: null }, async candidate => Boolean(versionOccupants(candidate)));
  if (!state.current) await rm(recordFile);
}
