import { randomUUID } from "node:crypto";
import { lstat, mkdir, readFile, readdir, rm, writeFile } from "node:fs/promises";
import path from "node:path";
import {
  COMPONENT_PROTOCOL, compareReleaseVersions, componentChannelObject, componentOrigin, DEFAULT_COMPONENT_ORIGIN,
  missingComponents, pinnedComponentOrigin, readComponentChannel, readComponentManifest, readSignedObject,
} from "./component-manifest.mjs";
import { fetchComponent, fetchReleaseDocument, verifyComponentArchive } from "./component-files.mjs";

const uuid = /^\{[a-f\d-]{36}\}$/i;
const sha = /^[a-f\d]{64}$/;

async function optionalFile(file) {
  try { return await readFile(file); }
  catch (error) { if (error.code !== "ENOENT") throw error; return null; }
}

function installationRecord(bytes) {
  const digests = new Map();
  const installation = {};
  let section;
  for (const line of bytes.toString("utf8").split(/\r?\n/)) {
    if (line.startsWith("[")) section = line;
    const split = line.indexOf("=");
    if (split < 0) continue;
    const key = line.slice(0, split);
    const value = line.slice(split + 1);
    if (section === "[sha256-v1]" && /^[a-z][a-z0-9-]*$/.test(key) && sha.test(value)) digests.set(key, value);
    if (section === "[installation]" && ["target", "protocol", "version", "commit", "generation"].includes(key)) {
      installation[key] = value;
    }
  }
  return { ...installation, digests };
}

export async function readWindowsComponentInstallation(root) {
  const record = await optionalFile(path.join(root, "runtime", ".backyard-components.ini"));
  const trusted = await optionalFile(path.join(root, "runtime", ".backyard-update-trust.json"));
  if (!record || !trusted) return null;
  const installed = installationRecord(record);
  if (installed.target !== "windows-x64" || installed.protocol !== String(COMPONENT_PROTOCOL) ||
      !/^[a-f0-9]{40}$/.test(installed.commit) || !uuid.test(installed.generation)) return null;
  const trust = JSON.parse(trusted);
  if (trust.protocol !== COMPONENT_PROTOCOL || !/^[a-z][a-z0-9-]*$/.test(trust.channel) ||
      typeof trust.public_key !== "string") throw new Error("系统安装内的 Windows 更新信任记录无效");
  const base = componentOrigin(trust.base_url, { allowHttp: trust.edition === "insiders" });
  const accepted = await optionalFile(path.join(root, ".backyard-updates", "accepted.json"));
  return { root, installed, base, trust, accepted: accepted && JSON.parse(accepted) };
}

export async function readWindowsDefaultUpdateSource(root) {
  return (await readWindowsComponentInstallation(root))?.base.href ?? DEFAULT_COMPONENT_ORIGIN;
}

export async function validateWindowsUpdate(installation, indexBytes, manifestBytes) {
  const { installed, trust, accepted, root } = installation;
  const index = readComponentChannel(indexBytes, { target: installed.target, publicKey: trust.public_key, channel: trust.channel, accepted });
  const comparison = compareReleaseVersions(index.version, installed.version);
  if (comparison < 0) throw new Error(`拒绝从 ${installed.version} 降级到 ${index.version}`);
  const { document } = readSignedObject(manifestBytes, trust.public_key, index.manifest_sha256);
  const manifest = readComponentManifest(document, installed.target, index.version, trust.edition ?? "stable");
  if (comparison === 0) {
    if (manifest.commit !== installed.commit) throw new Error("渠道与本机同版本指向不同候选，需离线维护");
    return { status: "current", installed, index };
  }
  if (!manifest.executor) throw new Error("目标未发布与当前安装协议匹配的增量执行器");
  const selected = new Map(installed.digests);
  for (const component of manifest.components) {
    if (selected.get(component.id) !== component.content_sha256) continue;
    for (const entry of component.paths) {
      const resource = await lstat(path.join(root, entry)).catch((error) => {
        if (error.code !== "ENOENT") throw error;
        return null;
      });
      if (!resource || resource.isSymbolicLink()) {
        selected.delete(component.id);
        break;
      }
    }
  }
  const required = missingComponents(manifest, selected);
  const transfers = [...required, manifest.executor];
  return { status: "available", installed, index, manifest, required, transfers,
    bytes: transfers.reduce((total, component) => total + component.archive_bytes, 0) };
}

export async function checkWindowsUpdate(root, { signal, source } = {}) {
  const installation = await readWindowsComponentInstallation(root);
  if (!installation) return { status: "offline-required" };
  const { installed, trust, accepted } = installation;
  const origin = source ?? installation.base;
  const indexBytes = await fetchReleaseDocument(origin, componentChannelObject(installed.target, trust.channel), signal);
  const index = readComponentChannel(indexBytes, { target: installed.target, publicKey: trust.public_key, channel: trust.channel, accepted });
  if (compareReleaseVersions(index.version, installed.version) < 0) {
    return { status: "current", installed };
  }
  const base = pinnedComponentOrigin(origin, index.version);
  const manifestBytes = await fetchReleaseDocument(base, index.manifest, signal);
  const plan = await validateWindowsUpdate(installation, indexBytes, manifestBytes);
  return { ...plan, indexBytes, manifestBytes, base };
}

export async function stageWindowsUpdate(plan, cache, { signal, onProgress } = {}) {
  if (plan.status !== "available" || Date.parse(plan.index.expires_at) <= Date.now()) throw new Error("Windows 更新计划已经失效");
  const folder = path.join(cache, plan.index.digest);
  await mkdir(folder, { mode: 0o700, recursive: true });
  for (const entry of await readdir(cache, { withFileTypes: true })) {
    if (entry.isDirectory() && sha.test(entry.name) && entry.name !== plan.index.digest) {
      await rm(path.join(cache, entry.name), { recursive: true });
    }
  }
  let reused = 0;
  const missing = [];
  for (const component of plan.transfers) {
    signal?.throwIfAborted();
    const target = path.join(folder, component.archive_sha256 + ".tar.gz");
    try {
      await verifyComponentArchive(target, component);
      reused += component.archive_bytes;
    } catch (error) {
      if (error.code !== "ENOENT") await rm(target);
      missing.push({ component, target });
    }
  }
  let received = 0;
  const planned = plan.bytes - reused;
  onProgress?.({ received, planned, reused });
  for (const { component, target } of missing) {
    signal?.throwIfAborted();
    await fetchComponent(plan.base, component, target, { signal, onBytes(bytes) {
      received += bytes;
      onProgress?.({ received, planned, reused });
    } });
  }
  signal?.throwIfAborted();
  const id = randomUUID();
  const temporary = path.join(folder, `plan-${id}.part`);
  await writeFile(temporary, JSON.stringify({
    generation: plan.installed.generation,
    index: plan.indexBytes.toString("base64"),
    manifest: plan.manifestBytes.toString("base64"),
  }), { flag: "wx", mode: 0o600 });
  return { id, folder, descriptor: temporary, received };
}
