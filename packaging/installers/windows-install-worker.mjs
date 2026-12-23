import { matchesWindowsProcess, versionOccupants } from './windows-lifecycle.mjs';
import { lstat, mkdir, readFile, rename, rm, writeFile } from 'node:fs/promises';
import path from 'node:path';
import { setTimeout as delay } from 'node:timers/promises';
import { readComponentManifest, sha256 } from '../../packages/launcher/src/configuration/component-manifest.mjs';
import { inspectComponent } from '../../packages/launcher/src/configuration/component-files.mjs';
import { beginWindowsSwitch, cleanWindowsVersions, readWindowsInstallation,
  settleWindowsSwitch } from '../../packages/launcher/src/configuration/windows-installation.mjs';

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
  for (const component of manifest.components) {
    // 归档组件已在 extractComponent 内逐一校验展开内容。仅 Node 通过 NSIS 直接释放。
    if (extracted === '--archives-verified' && component.id !== 'node') continue;
    console.log('检查安装组件', component.id);
    const actual = await inspectComponent(incoming, component.paths, manifest.target);
    if (actual.digest !== component.content_sha256 ||
        (component.content_bytes !== undefined && actual.bytes !== component.content_bytes)) {
      throw new Error(`离线组件内容损坏：${component.id}`);
    }
  }
  const versionRoot = path.join(root, 'versions', digest);
  await mkdir(path.dirname(versionRoot), { recursive: true });
  const replaced = path.join(root, '.backyard-updates', transactionId, 'replaced-version');
  const location = await lstat(versionRoot).catch(error => {
    if (error.code !== 'ENOENT') throw error;
    return null;
  });
  if (location) {
    if (!location.isDirectory() || location.isSymbolicLink()) throw new Error('版本目录不是普通目录');
    let complete = true;
    for (const component of manifest.components) {
      console.log('检查已安装组件', component.id);
      const actual = await inspectComponent(versionRoot, component.paths, manifest.target).catch(error => {
        if (error.code !== 'ENOENT') throw error;
        return null;
      });
      if (!actual || actual.digest !== component.content_sha256 || actual.bytes !== component.content_bytes) {
        complete = false;
        break;
      }
    }
    if (complete) await rm(incoming, { recursive: true });
    else {
      if (old?.current?.manifest_sha256 !== digest) throw new Error('已存在的非当前版本目录损坏');
      await mkdir(path.dirname(replaced), { recursive: true });
      await rename(versionRoot, replaced);
      await rename(incoming, versionRoot);
    }
  } else await rename(incoming, versionRoot);
  const state = old ?? { protocol: 2, edition, home, current: null, previous: null, pending: null,
    skipped_digest: null, committed_operation: null };
  const releaseRecord = path.join(versionRoot, '.backyard-release.json');
  const body = JSON.stringify(metadata);
  const previousBody = await readFile(releaseRecord, 'utf8').catch(error => {
    if (error.code !== 'ENOENT') throw error;
    return null;
  });
  if (previousBody === null) await writeFile(releaseRecord, body, { flag: 'wx', mode: 0o600 });
  else if (previousBody !== body) throw new Error('同一版本目录的发行清单正文冲突');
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
    if (manifest.runtime_only) {
      const versionRoot = path.join(root, 'versions', digest);
      for (const component of manifest.components) {
        console.log('提交前核验组件', component.id);
        const actual = await inspectComponent(versionRoot, component.paths, manifest.target);
        if (actual.digest !== component.content_sha256 || actual.bytes !== component.content_bytes) {
          throw new Error(`独立后台安装组件损坏：${component.id}`);
        }
      }
      await settleWindowsSwitch(root, state, state.pending, null, { accepted: true, verifiedRuntime: true });
    } else {
      const receipt = await verifyTrial(state.pending, 1000);
      await settleWindowsSwitch(root, state, state.pending, receipt, { accepted: true });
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
  // 仅将没有安装引用的失败代交回安装器，由原回滚路径回收。
  if (![state.current, state.previous].some(entry => entry?.manifest_sha256 === digest)) {
    await rename(path.join(root, 'versions', digest), incoming);
  }
  if (!state.current) await rm(recordFile);
}
