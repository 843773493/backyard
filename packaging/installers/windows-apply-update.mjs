import { spawn } from 'node:child_process';
import { once } from 'node:events';
import { copyFile, lstat, mkdir, readFile, realpath, rm, writeFile } from 'node:fs/promises';
import path from 'node:path';
import { createReadStream } from 'node:fs';
import { setTimeout as delay } from 'node:timers/promises';
import { checkWindowsUpdateSpace, readWindowsComponentInstallation, validateWindowsUpdate } from '../../packages/launcher/src/configuration/windows-component-plan.mjs';
import { prepareWindowsGeneration, readComponentUpdateSource } from '../../packages/launcher/src/configuration/component-installation.mjs';
import { sha256File, writeVerifiedComponentArchive } from '../../packages/launcher/src/configuration/component-files.mjs';
import { sha256 } from '../../packages/launcher/src/configuration/component-manifest.mjs';
import { beginWindowsSwitch, cleanWindowsVersions, readWindowsInstallation, settleWindowsSwitch,
  readWindowsVersionManifest, verifyWindowsVersion, windowsVersionRoot } from '../../packages/launcher/src/configuration/windows-installation.mjs';
import { readWindowsInstalledHome } from '../../packages/launcher/src/configuration/windows-trial.mjs';
import { closeInstalledDesktop, matchesWindowsProcess, queryWindows, stopInstalledWindowsLauncher, versionOccupants } from './windows-lifecycle.mjs';
import { productEdition } from '../../packages/launcher/src/configuration/product-edition.mjs';
import { loadRuntimeManifest } from '../../packages/launcher/src/configuration/runtime-manifest.mjs';
import { verifyRollback } from '../../packages/launcher/src/rollback.mjs';

const sha = /^[a-f0-9]{64}$/;
const uuid = /^[a-f0-9-]{36}$/;

function registeredInstall(edition) {
  const name = productEdition(edition).name;
  const key = `SOFTWARE\\Microsoft\\Windows\\CurrentVersion\\Uninstall\\${name}`;
  return queryWindows(`$h=[Microsoft.Win32.RegistryKey]::OpenBaseKey('CurrentUser','Registry64');` +
    `$k=$h.OpenSubKey('${key}');if (!$k) {throw '安装登记缺失'};[string]$k.GetValue('InstallLocation')`);
}

async function directFile(file, expectedSize) {
  const candidate = path.resolve(file);
  const info = await lstat(candidate);
  if (!info.isFile() || info.isSymbolicLink() || info.nlink !== 1 ||
      await realpath(candidate) !== candidate ||
      (expectedSize !== undefined && info.size !== expectedSize)) {
    throw new Error(`更新文件无效或被重定向：${candidate}`);
  }
  return candidate;
}

async function request(descriptor, rootArg) {
  if (!rootArg || !path.isAbsolute(rootArg)) throw new Error('更新入口缺少安装位置');
  const root = path.resolve(rootArg);
  const installation = await readWindowsComponentInstallation(root);
  if (!installation) throw new Error('当前安装不支持组件在线更新，请使用完整离线包');
  if ((await realpath(registeredInstall(installation.state.edition))).toLowerCase() !==
      (await realpath(root)).toLowerCase()) throw new Error('当前进程不属于 Windows 已登记安装');
  const home = readWindowsInstalledHome(root);
  if (home !== installation.state.home) throw new Error('Windows 安装 Home 归属不一致');
  const id = uuid.test(descriptor) ? descriptor : /^plan-([a-f0-9-]{36})\.part$/.exec(path.basename(descriptor))?.[1]
    ?? /^([a-f0-9-]{36}):\d+\.\d+\.\d+$/.exec(descriptor)?.[1];
  if (!id) throw new Error('更新计划身份无效');
  const runRoot = path.join(root, '.backyard-updates', id);
  return { root, installation, home, id, runRoot };
}

async function frozenPlan(descriptor, installation) {
  const frozen = JSON.parse(await readFile(await directFile(descriptor), 'utf8'));
  if (frozen.generation !== installation.installed.generation) throw new Error('准备期间安装代次已改变');
  const plan = await validateWindowsUpdate(installation, Buffer.from(frozen.index, 'base64'),
    Buffer.from(frozen.manifest, 'base64'), { verifyReuse: false });
  if (plan.status !== 'available' || Date.parse(plan.index.expires_at) <= Date.now()) {
    throw new Error('准备好的更新计划已失效');
  }
  // 签名清单决定可安装范围。下载清单还包含本地校验时发现损坏的同版本组件。
  const downloaded = new Set(frozen.archives);
  if (plan.required.some(component => !downloaded.has(component.id))) throw new Error('下载计划缺少必要组件');
  return { ...plan, required: plan.manifest.components.filter(component => downloaded.has(component.id)) };
}

async function prepare(descriptor, context) {
  const { root, installation, home, id, runRoot } = context;
  const cache = path.dirname(descriptor);
  if (path.relative(path.join(home, 'installations', 'windows-update'), cache).startsWith('..') ||
      !sha.test(path.basename(cache))) throw new Error('更新下载缓存不属于本机 Home');
  const plan = await frozenPlan(descriptor, installation);
  if (plan.index.digest !== path.basename(cache)) throw new Error('渠道索引与下载目录不一致');
  const digest = sha256(JSON.stringify(plan.manifest));
  await checkWindowsUpdateSpace(plan);
  await mkdir(runRoot, { recursive: true });
  const existing = await readFile(path.join(runRoot, 'receipt-plan.json'), 'utf8').catch(error => {
    if (error.code !== 'ENOENT') throw error;
    return null;
  });
  if (existing) {
    const settled = JSON.parse(existing);
    if (settled.id === id && settled.from === installation.installed.generation && settled.digest === digest &&
        settled.indexDigest === plan.index.digest) return;
    throw new Error('同一更新事务的目标已改变');
  }
  const archives = new Map();
  for (const component of plan.required) {
    const file = await directFile(path.join(cache, component.archive_sha256 + '.tar.gz'), component.archive_bytes);
    const protectedCopy = path.join(runRoot, component.archive_sha256 + '.tar.gz');
    const copied = await lstat(protectedCopy).catch(error => {
      if (error.code !== 'ENOENT') throw error;
      return null;
    });
    if (!copied) await writeVerifiedComponentArchive(createReadStream(file), protectedCopy, component);
    else if (copied.size !== component.archive_bytes || await sha256File(protectedCopy) !== component.archive_sha256) {
      throw new Error(`受保护暂存组件损坏：${component.id}`);
    }
    archives.set(component.id, protectedCopy);
  }
  const versionRoot = windowsVersionRoot(root, { version: plan.manifest.version, manifest_sha256: digest });
  await prepareWindowsGeneration({ installationRoot: root, manifest: plan.manifest,
    digest, previousRoot: installation.versionRoot, archives });
  for (const archive of archives.values()) await rm(archive);
  const releaseRecord = path.join(versionRoot, '.backyard-release.json');
  const signedBody = JSON.stringify(plan.manifest);
  const priorBody = await readFile(releaseRecord, 'utf8').catch(error => {
    if (error.code !== 'ENOENT') throw error;
    return null;
  });
  if (priorBody === null) await writeFile(releaseRecord, signedBody, { flag: 'wx', mode: 0o600 });
  else if (priorBody !== signedBody) throw new Error('同一 Windows 安装代的清单正文冲突');
  for (const name of ['Backyard.exe', 'BackyardDoctor.exe']) {
    if (await sha256File(path.join(root, name)) !== await sha256File(path.join(versionRoot, name))) {
      throw new Error('稳定启动入口有变化，需要使用完整离线包维护');
    }
  }
  await copyFile(process.execPath, path.join(runRoot, 'node.exe'));
  const workerPath = path.join(runRoot, 'worker.mjs');
  await copyFile(process.argv[1], workerPath);
  await writeFile(path.join(runRoot, 'receipt-plan.json'), JSON.stringify({ id, home,
    from: installation.installed.generation, to: plan.manifest.version,
    digest, indexDigest: plan.index.digest, sequence: plan.index.sequence,
    descriptor, expiresAt: Date.parse(plan.index.expires_at) }), { flag: 'wx', mode: 0o600 });
}

async function waitForTrial(pending, targetExe, child) {
  const deadline = performance.now() + 90_000;
  while (performance.now() < deadline) {
    const bytes = await readFile(pending.receipt, 'utf8').catch(error => {
      if (error.code !== 'ENOENT') throw error;
      return null;
    });
    if (bytes) {
      const receipt = JSON.parse(bytes);
      if (receipt.error) throw new Error(`目标桌面试启动失败：${receipt.error}`);
      if (receipt.pid !== child.pid || !matchesWindowsProcess(targetExe, receipt.pid)) {
        throw new Error('试启动回执未对应目标桌面进程');
      }
      return receipt;
    }
    if (child.exitCode !== null || child.signalCode !== null) throw new Error('目标桌面在返回试启动回执前退出');
    await delay(250);
  }
  throw new Error('目标桌面未在期限内提供试启动回执');
}

function assertReleased(versionRoot) {
  const occupied = versionOccupants(versionRoot);
  if (occupied) throw new Error(`旧安装代仍被进程占用：${occupied}`);
}

async function switchVersion(context, idle, rollback = false) {
  const { root, home, id, runRoot } = context;
  const ready = JSON.parse(await readFile(path.join(runRoot, 'receipt-plan.json'), 'utf8'));
  if (ready.id !== id || ready.home !== home || ready.expiresAt <= Date.now()) throw new Error('准备好的计划已失效');
  const installation = await readWindowsComponentInstallation(root);
  let plan;
  if (!rollback) {
    plan = await frozenPlan(ready.descriptor, installation);
    if (ready.from !== installation.installed.generation || ready.indexDigest !== plan.index.digest ||
        ready.digest !== sha256(JSON.stringify(plan.manifest))) throw new Error('准备后安装或目标清单发生变化');
  } else if (ready.from !== installation.installed.generation) {
    throw new Error('回退准备后当前安装代发生变化');
  }
  const state = await readWindowsInstallation(root);
  if (!rollback && state.accepted && (plan.index.sequence < state.accepted.sequence ||
      (plan.index.sequence === state.accepted.sequence && plan.index.digest !== state.accepted.digest))) {
    throw new Error('渠道序号低于本机已接受记录');
  }
  const target = rollback ? state.previous :
    { version: plan.manifest.version, manifest_sha256: ready.digest, commit: plan.manifest.commit };
  if (!rollback) await verifyWindowsVersion(root, target, state.edition);
  if (rollback) {
    if (!target || target.manifest_sha256 !== ready.digest) throw new Error('回退目标已变化');
    const runtime = loadRuntimeManifest(path.join(windowsVersionRoot(root, target), 'runtime', 'runtime-manifest.json'));
    await verifyRollback(runtime, { ...process.env, BACKYARD_HOME: home });
  }
  // 先持久化已验签的最高序号。保存否决、断电或试启动失败均不能允许重放旧索引。
  const accepted = rollback ? state : { ...state, accepted: { sequence: plan.index.sequence, digest: plan.index.digest } };
  const pending = await beginWindowsSwitch(root, accepted, target, { id, indexDigest: ready.indexDigest, rollback });
  const targetExe = path.join(windowsVersionRoot(root, target), 'runtime', 'desktop', 'backyard.exe');
  let committed = false;
  let attempted = false;
  let closed = false;
  try {
    await closeInstalledDesktop(root, home, id);
    closed = true;
    const stopped = await stopInstalledWindowsLauncher({ installationRoot: root, backyardHome: home,
      requireIdle: idle });
    if (!stopped) throw new Error('后台仍有任务在用，推迟自动更新');
    if (rollback) {
      const runtime = loadRuntimeManifest(path.join(windowsVersionRoot(root, target), 'runtime', 'runtime-manifest.json'));
      await verifyRollback(runtime, { ...process.env, BACKYARD_HOME: home });
    }
    assertReleased(installation.versionRoot);
    attempted = true;
    const child = spawn(targetExe, ['--installed-tray', `--update-trial=${id}`],
      { cwd: windowsVersionRoot(root, target), detached: true, windowsHide: true, stdio: 'ignore' });
    await once(child, 'spawn');
    child.unref();
    const receipt = await waitForTrial(pending, targetExe, child);
    const selected = await readWindowsInstallation(root);
    await settleWindowsSwitch(root, selected, pending, receipt, { accepted: true });
    committed = true;
    const normal = spawn(path.join(root, 'Backyard.exe'), ['--desktop-after-switch', '--installed-tray', ...(idle ? [] : ['--show-client'])],
      { cwd: root, detached: true, windowsHide: true, stdio: 'ignore' });
    await once(normal, 'spawn');
    normal.unref();
  } catch (error) {
    if (!committed) {
      if (attempted) await closeInstalledDesktop(root, home, id, true);
      const current = await readWindowsInstallation(root);
      await settleWindowsSwitch(root, current, pending, null, { accepted: false, attempted,
        failure: error.message });
      if (!closed) throw error;
      const old = spawn(path.join(root, 'Backyard.exe'), ['--desktop-after-switch', '--installed-tray', ...(idle ? [] : ['--show-client'])],
        { cwd: root, detached: true, windowsHide: true, stdio: 'ignore' });
      await once(old, 'spawn');
      old.unref();
    }
    throw error;
  } finally {
    // 保存否决或后台忙时保留已准备的程序，下一次可以直接重试。
    if (attempted) {
      try {
        await cleanWindowsVersions(root, await readWindowsInstallation(root), async candidate => Boolean(versionOccupants(candidate)));
      } catch (error) {
        console.error('Windows 安装事务结束后的版本清理失败', error);
      }
    }
  }
}

async function readTrialState(root, id) {
  const state = await readWindowsInstallation(root);
  const pending = state.pending;
  if (!uuid.test(id) || pending?.id !== id || state.home !== pending.home) {
    throw new Error('试启动与当前安装事务不一致');
  }
  const version = windowsVersionRoot(root, pending.target);
  if (path.relative(version, process.argv[1]) !== path.join('launcher', 'windows-apply-update.mjs')) {
    throw new Error('试启动调用的更新入口不属于目标安装代');
  }
  const manifest = await readWindowsVersionManifest(root, pending.target, state.edition);
  const source = await readComponentUpdateSource(state.home);
  return { current_version: manifest.version, previous_version: state.current?.version ?? null,
    backend_status: 'not-started', error: null, stage: 'trial', status: 'ready',
    operation: pending.id, version: manifest.version, source_url: source?.href ?? null };
}

const [arg, mode, installRoot] = process.argv.slice(2);
if (mode === '--trial-state') {
  // 首装尚未登记卸载项，试启动只能读取本次安装选择，禁止进入切换和错误写入路径。
  process.stdout.write(JSON.stringify(await readTrialState(installRoot, arg)));
} else try {
  if (!['--prepare', '--restart', '--when-idle', '--prepare-rollback', '--rollback'].includes(mode)) throw new Error('未知 Windows 更新动作');
  const context = await request(arg, installRoot);
  if (mode === '--prepare') await prepare(arg, context);
  else if (mode === '--prepare-rollback') {
    const requested = /^([a-f0-9-]{36}):(\d+\.\d+\.\d+)$/.exec(arg);
    const previous = context.installation.state.previous;
    if (!requested || !previous || previous.version !== requested[2]) throw new Error('回退目标与上一版不一致');
    await verifyWindowsVersion(context.root, previous, context.installation.state.edition);
    await mkdir(context.runRoot, { recursive: true });
    await copyFile(process.execPath, path.join(context.runRoot, 'node.exe'));
    await copyFile(process.argv[1], path.join(context.runRoot, 'worker.mjs'));
    await writeFile(path.join(context.runRoot, 'receipt-plan.json'), JSON.stringify({ id: context.id,
      home: context.home, from: context.installation.installed.generation,
      to: previous.version, digest: previous.manifest_sha256, indexDigest: null,
      expiresAt: Date.now() + 300_000 }), { flag: 'wx', mode: 0o600 });
  } else await switchVersion(context, mode === '--when-idle', mode === '--rollback');
} catch (error) {
  console.error(error);
  if (installRoot && arg) {
    const id = uuid.test(arg) ? arg : /^plan-([a-f0-9-]{36})\.part$/.exec(path.basename(arg))?.[1]
      ?? /^([a-f0-9-]{36}):\d+\.\d+\.\d+$/.exec(arg)?.[1];
    if (id) {
      const runRoot = path.join(installRoot, '.backyard-updates', id);
      await mkdir(runRoot, { recursive: true });
      await writeFile(path.join(runRoot, 'error.txt'), error instanceof Error && error.stack?.includes(error.message)
        ? error.stack : String(error));
    }
  }
  process.exitCode = 1;
}
