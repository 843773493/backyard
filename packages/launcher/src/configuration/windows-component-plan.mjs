import { randomUUID } from "node:crypto";
import { mkdir, readdir, rm, stat, statfs, writeFile } from "node:fs/promises";
import path from "node:path";
import {
  COMPONENT_PROTOCOL, compareReleaseVersions, componentChannelObject, componentOrigin, GITHUB_UPDATE_ORIGIN,
  missingComponents, pinnedComponentOrigin, readComponentChannel, readComponentManifest, readSignedObject, sha256,
} from "./component-manifest.mjs";
import { installedComponentMatches } from "./component-roots.mjs";
import { fetchComponent, fetchReleaseDocument, verifyComponentArchive } from "./component-files.mjs";
import { readWindowsInstallation, readWindowsVersionManifest, windowsVersionRoot } from './windows-installation.mjs';
import { automaticCandidateAllowed } from './installation-selection.mjs';

const sha = /^[a-f\d]{64}$/;

export async function readWindowsComponentInstallation(root) {
  const state = await readWindowsInstallation(root).catch(error => {
    if (error.code === 'ENOENT') return null;
    throw error;
  });
  if (!state || !state.trust || !state.current) return null;
  const versionRoot = windowsVersionRoot(root, state.current);
  const manifest = await readWindowsVersionManifest(root, state.current, state.edition);
  if (manifest.commit !== state.current.commit) {
    throw new Error('当前 Windows 安装代的组件登记与安装选择不一致');
  }
  const installed = { target: manifest.target, protocol: manifest.protocol,
    version: manifest.version, commit: manifest.commit,
    generation: state.current.manifest_sha256,
    digests: new Map(manifest.components.map(component => [component.id, component.content_sha256])) };
  const trust = state.trust;
  if (trust.protocol !== COMPONENT_PROTOCOL || !/^[a-z][a-z0-9-]*$/.test(trust.channel) ||
      typeof trust.public_key !== "string") throw new Error("系统安装内的 Windows 更新信任记录无效");
  return { root, versionRoot, state, installed, trust, accepted: state.accepted ?? null };
}

export function windowsUpdateDefaultOrigin(channel) {
  return channel === "stable" || channel === "insiders" ? componentOrigin(GITHUB_UPDATE_ORIGIN) : null;
}

export async function validateWindowsUpdate(installation, indexBytes, manifestBytes, { automatic = false } = {}) {
  const { installed, trust, accepted, versionRoot } = installation;
  const index = readComponentChannel(indexBytes, { target: installed.target, publicKey: trust.public_key, channel: trust.channel, accepted });
  const comparison = compareReleaseVersions(index.version, installed.version);
  if (comparison < 0) throw new Error(`拒绝从 ${installed.version} 降级到 ${index.version}`);
  const { document } = readSignedObject(manifestBytes, trust.public_key, index.manifest_sha256);
  const manifest = readComponentManifest(document, installed.target, index.version, trust.edition ?? "stable");
  if (comparison === 0) {
    if (manifest.commit !== installed.commit) throw new Error("渠道与本机同版本指向不同候选，需离线维护");
    return { status: "current", installed, index };
  }
  if (automatic && !automaticCandidateAllowed(installation.state, { manifest_sha256: sha256(JSON.stringify(manifest)) })) {
    return { status: "skipped", installed };
  }
  const required = missingComponents(manifest, installed.digests);
  return { status: "available", root: installation.root, versionRoot, installed, index, manifest, required,
    bytes: required.reduce((total, component) => total + component.archive_bytes, 0) };
}

// 可用空间已经扣除当前代和上一代。新增占用包括安装盘的展开内容和待下载的缓存。
export async function checkWindowsUpdateSpace(plan, cache, downloadBytes = 0) {
  async function check(folder, needed, label) {
    const space = await statfs(folder, { bigint: true });
    if (space.bavail * space.bsize < needed) throw new Error(`${label}空间不足，至少需要 ${needed} 字节`);
  }
  let required = plan.required.reduce((sum, component) =>
    sum + BigInt(component.content_bytes), 0n);
  if (downloadBytes) {
    const [installDisk, cacheDisk] = await Promise.all([stat(plan.root), stat(cache)]);
    if (installDisk.dev === cacheDisk.dev) required += BigInt(downloadBytes);
    else await check(cache, BigInt(downloadBytes), '下载缓存盘');
  }
  await check(plan.root, required, '安装盘');
}

export async function checkWindowsUpdate(root, { signal, source, automatic } = {}) {
  const installation = await readWindowsComponentInstallation(root);
  if (!installation) return { status: "offline-required" };
  const { installed, trust, accepted } = installation;
  const origin = source ?? windowsUpdateDefaultOrigin(trust.channel);
  if (!origin) return { status: "source-required" };
  const indexObject = origin.href === GITHUB_UPDATE_ORIGIN
    ? `updates/channels/${installed.target}/${trust.channel}.json`
    : componentChannelObject(installed.target, trust.channel);
  const indexBytes = await fetchReleaseDocument(origin, indexObject, signal);
  const index = readComponentChannel(indexBytes, { target: installed.target, publicKey: trust.public_key, channel: trust.channel, accepted });
  if (compareReleaseVersions(index.version, installed.version) < 0) {
    return { status: "current", installed };
  }
  const base = pinnedComponentOrigin(origin, index.version, index.channel);
  const manifestBytes = await fetchReleaseDocument(base, index.manifest, signal);
  const plan = await validateWindowsUpdate(installation, indexBytes, manifestBytes, { automatic });
  return { ...plan, indexBytes, manifestBytes, base };
}

export async function stageWindowsUpdate(plan, cache, { signal, onProgress, id = randomUUID() } = {}) {
  if (plan.status !== "available" || Date.parse(plan.index.expires_at) <= Date.now()) throw new Error("Windows 更新计划已经失效");
  const folder = path.join(cache, plan.index.digest);
  await mkdir(folder, { mode: 0o700, recursive: true });
  for (const entry of await readdir(cache, { withFileTypes: true })) {
    if (entry.isDirectory() && sha.test(entry.name) && entry.name !== plan.index.digest) {
      await rm(path.join(cache, entry.name), { recursive: true });
    }
  }
  // 发现阶段只比较登记。准备时检查本机内容，损坏的同版组件也需要传输。
  const required = [...plan.required];
  for (const component of plan.manifest.components) {
    if (plan.installed.digests.get(component.id) !== component.content_sha256) continue;
    signal?.throwIfAborted();
    if (!await installedComponentMatches(plan.root, plan.versionRoot, component, plan.manifest.target, signal)) required.push(component);
  }
  let reused = 0;
  const missing = [];
  for (const component of required) {
    signal?.throwIfAborted();
    const target = path.join(folder, component.archive_sha256 + ".tar.gz");
    try {
      await verifyComponentArchive(target, component, signal);
      reused += component.archive_bytes;
    } catch (error) {
      signal?.throwIfAborted();
      if (error.code !== "ENOENT") await rm(target);
      missing.push({ component, target });
    }
  }
  let received = 0;
  const planned = required.reduce((sum, item) => sum + item.archive_bytes, 0) - reused;
  await checkWindowsUpdateSpace({ ...plan, required }, folder, planned);
  onProgress?.({ received, planned, reused });
  for (const { component, target } of missing) {
    signal?.throwIfAborted();
    await fetchComponent(plan.base, component, target, { signal, onBytes(bytes) {
      received += bytes;
      onProgress?.({ received, planned, reused });
    } });
  }
  signal?.throwIfAborted();
  const temporary = path.join(folder, `plan-${id}.part`);
  await writeFile(temporary, JSON.stringify({
    generation: plan.installed.generation,
    archives: required.map(component => component.id),
    index: plan.indexBytes.toString("base64"),
    manifest: plan.manifestBytes.toString("base64"),
  }), { flag: "wx", mode: 0o600 });
  return { id, folder, descriptor: temporary, received };
}
