import { lstat, link, mkdir, mkdtemp, readFile, readdir, readlink, rename, rm, symlink, writeFile } from "node:fs/promises";
import { randomUUID } from "node:crypto";
import { createReadStream } from "node:fs";
import path from "node:path";
import {
  COMPONENT_PROTOCOL, componentChannelObject, componentOrigin, compareReleaseVersions, manifestObject,
  readComponentChannel, readComponentManifest, readSignedObject, sha256,
} from "./component-manifest.mjs";
import { extractComponent, verifyComponentArchive, writeVerifiedComponentArchive } from "./component-files.mjs";
import { installedNpmComponent, npmSignedManifest } from "./npm-component-packages.mjs";

const complete = ".backyard-complete.json";
const digestName = /^[a-f\d]{64}$/;

function optionalFile(file) {
  return readFile(file, "utf8").catch((error) => {
    if (error.code !== "ENOENT") throw error;
    return null;
  });
}

export function generationLocation(backyardHome, release) {
  manifestObject(release.target, release.version, release.manifest_sha256);
  return path.join(backyardHome, "installations", "generations", release.manifest_sha256);
}

export async function preparedGeneration(backyardHome, release) {
  const root = generationLocation(backyardHome, release);
  const bytes = await optionalFile(path.join(root, complete));
  if (bytes === null) return null;
  const expected = JSON.parse(bytes);
  if (expected.digest !== release.manifest_sha256 ||
      expected.target !== release.target || expected.version !== release.version) {
    throw new Error(`运行时代登记与 npm 所选发行不一致: ${root}`);
  }
  return root;
}

function npmStatePath(backyardHome, entry) {
  return path.join(backyardHome, "installations", "npm-entries", sha256(entry) + ".json");
}

async function readNpmState(file) {
  return JSON.parse(await optionalFile(file)) ?? {};
}

async function writeInstallationRecord(file, state) {
  await mkdir(path.dirname(file), { recursive: true, mode: 0o700 });
  const stage = file + "." + randomUUID();
  try {
    await writeFile(stage, JSON.stringify(state), { mode: 0o600, flag: "wx" });
    await rename(stage, file);
  } finally {
    await rm(stage, { force: true });
  }
}

function updateSourcePath(backyardHome) {
  return path.join(backyardHome, "installations", "update-source.json");
}

export async function readComponentUpdateSource(backyardHome) {
  const bytes = await optionalFile(updateSourcePath(backyardHome));
  if (bytes === null) return null;
  const record = JSON.parse(bytes);
  if (record?.protocol !== COMPONENT_PROTOCOL || typeof record.source_url !== "string") {
    throw new Error("本机组件更新地址记录无效");
  }
  return componentOrigin(record.source_url, { allowHttp: true });
}

/** @param {string} backyardHome @param {string | null} value */
export async function writeComponentUpdateSource(backyardHome, value) {
  const file = updateSourcePath(backyardHome);
  if (value === null) {
    await rm(file, { force: true });
    return null;
  }
  if (typeof value !== "string" || !value.trim()) throw new Error("请填写更新地址或恢复默认地址");
  const url = new URL(value.trim());
  if (!url.pathname.endsWith("/")) url.pathname += "/";
  const source = componentOrigin(url.href, { allowHttp: true }).href;
  await writeInstallationRecord(file, { protocol: COMPONENT_PROTOCOL, source_url: source });
  return source;
}

export async function enabledNpmRelease(backyardHome, entry, release) {
  const { enabled } = await readNpmState(npmStatePath(backyardHome, entry));
  if (enabled?.npm_digest !== release.manifest_sha256) return null;
  const selected = { ...release, version: enabled.version, manifest_sha256: enabled.manifest_sha256 };
  if (!await preparedGeneration(backyardHome, selected)) {
    throw new Error(`已启用的 npm 运行时代缺失：${generationLocation(backyardHome, selected)}`);
  }
  return selected;
}

export async function enableNpmRelease(backyardHome, entry, release, selected) {
  await withInstallations(backyardHome, async () => {
    const file = npmStatePath(backyardHome, entry);
    const state = await readNpmState(file);
    if (selected.manifest_sha256 !== release.manifest_sha256) {
      if (!await preparedGeneration(backyardHome, selected)) throw new Error("不能启用未准备完成的 npm 运行时代");
      state.enabled = { entry, npm_digest: release.manifest_sha256, version: selected.version, manifest_sha256: selected.manifest_sha256 };
    } else {
      delete state.enabled;
    }
    await writeInstallationRecord(file, state);
  });
}

export async function acceptNpmUpdate({ backyardHome, entry, release, current, candidate, indexBytes }) {
  const object = componentChannelObject(release.target, release.channel);
  const file = npmStatePath(backyardHome, entry);
  // 已接受序号归同一个平台、渠道和发行公钥。
  const channelKey = sha256(JSON.stringify([object, release.public_key]));
  const metadata = JSON.parse(await readFile(path.join(generationLocation(backyardHome, current), complete), "utf8"));
  return withInstallations(backyardHome, async () => {
    const state = await readNpmState(file);
    const channels = state.channels ?? {};
    const index = readComponentChannel(indexBytes, {
      target: release.target, publicKey: release.public_key, channel: release.channel,
      accepted: channels[channelKey],
    });
    if (index.version !== candidate.version || index.manifest_sha256 !== candidate.manifest_sha256) {
      throw new Error("npm 平台包与发布签名索引不一致");
    }
    if (index.manifest_sha256 === current.manifest_sha256) return null;
    if (compareReleaseVersions(index.version, current.version) <= 0 || !index.sources.includes(metadata.commit)) {
      throw new Error(`渠道候选 ${index.version} 不适用于当前运行时代 ${current.version} (${metadata.commit})`);
    }
    if (channels[channelKey]?.digest !== index.digest) {
      channels[channelKey] = { sequence: index.sequence, digest: index.digest };
      await writeInstallationRecord(file, { ...state, channels });
    }
    return {
      async assertCurrent() {
        const latest = await readNpmState(file);
        if (latest.channels?.[channelKey]?.digest !== index.digest || Date.parse(index.expires_at) <= Date.now()) {
          throw new Error("已准备的渠道候选过期或被替代，请重新检查");
        }
      },
    };
  });
}

async function linkTree(source, destination) {
  const type = await lstat(source);
  if (type.isDirectory()) {
    await mkdir(destination, { recursive: true });
    for (const name of await readdir(source)) {
      await linkTree(path.join(source, name), path.join(destination, name));
    }
  } else if (type.isSymbolicLink()) {
    await symlink(await readlink(source), destination);
  } else {
    await link(source, destination);
  }
}

async function withInstallations(backyardHome, operation) {
  const root = path.join(backyardHome, "installations");
  await mkdir(root, { recursive: true, mode: 0o700 });
  const { Lock, openLock } = await import("@lickle/lock");
  const guard = await openLock(path.join(root, "prepare.lock"), Lock.Exclusive, { timeout: 20 * 60_000 });
  try { return await operation(root); }
  finally { await guard.drop(); }
}

function pidIsAlive(pid) {
  try { process.kill(pid, 0); return true; }
  catch (error) {
    if (error.code === "ESRCH") return false;
    if (error.code === "EPERM") return true;
    throw error;
  }
}

async function collect(installationRoot, backyardHome, retain, keepRecent) {
  const roots = path.join(installationRoot, "generations");
  const pins = path.join(installationRoot, "uses");
  const components = path.join(installationRoot, "components");
  const names = async (directory) => readdir(directory).catch((error) => {
    if (error.code !== "ENOENT") throw error;
    return [];
  });
  const retained = new Set(retain ? [retain] : []);
  const entries = path.join(installationRoot, "npm-entries");
  for (const name of await names(entries)) {
    if (!name.endsWith(".json")) continue;
    const file = path.join(entries, name);
    const state = await readNpmState(file);
    if (!state.enabled) continue;
    const installed = await lstat(state.enabled.entry).catch((error) => {
      if (error.code !== "ENOENT") throw error;
      return null;
    });
    if (installed) {
      retained.add(state.enabled.manifest_sha256);
    } else {
      delete state.enabled;
      await writeInstallationRecord(file, state);
    }
  }
  for (const name of await names(pins)) {
    if (!/^[1-9]\d*\.json$/.test(name)) continue;
    const pin = path.join(pins, name);
    if (pidIsAlive(Number.parseInt(name, 10))) {
      const generation = await readFile(pin, "utf8");
      if (!digestName.test(generation)) throw new Error(`运行使用记录无效：${pin}`);
      retained.add(generation);
    } else {
      await rm(pin);
    }
  }
  const protectManifest = (file) => {
    if (typeof file !== "string") return;
    const directory = path.dirname(file);
    if (path.dirname(directory) === roots && digestName.test(path.basename(directory))) {
      retained.add(path.basename(directory));
    }
  };
  const state = path.join(backyardHome, "state");
  const switching = JSON.parse(await optionalFile(path.join(state, "npm-switch.json")));
  if (switching) {
    protectManifest(switching.from);
    protectManifest(switching.to);
  }
  const launcher = JSON.parse(await optionalFile(path.join(state, "launcher.lock")));
  if (launcher && Number.isInteger(launcher.pid) && launcher.pid > 0 && pidIsAlive(launcher.pid)) {
    protectManifest(launcher.manifest_path);
  }
  const records = await Promise.all((await names(roots)).filter((name) => digestName.test(name)).map(async (name) => {
    const file = path.join(roots, name, complete);
    const stat = await lstat(file);
    const record = JSON.parse(await readFile(file, "utf8"));
    if (record.digest !== name || !Array.isArray(record.cacheKeys)) throw new Error(`运行时代登记无效：${file}`);
    return { name, time: stat.mtimeMs, keys: record.cacheKeys };
  }));
  const references = new Set();
  for (const record of records.sort((a, b) => b.time - a.time)) {
    if (retained.has(record.name) || keepRecent-- > 0) {
      for (const key of record.keys) references.add(key);
    } else {
      await rm(path.join(roots, record.name), { recursive: true });
    }
  }
  for (const name of await names(components)) {
    if (/^[a-z\d-]+-[a-f\d]{64}$/.test(name) && !references.has(name)) {
      await rm(path.join(components, name), { recursive: true });
    }
  }
  for (const name of await names(installationRoot)) {
    if (name.startsWith(".preparing-")) await rm(path.join(installationRoot, name), { recursive: true });
  }
}

export async function cleanRuntimeInstallations(backyardHome) {
  await withInstallations(backyardHome, (root) => collect(root, backyardHome, null, 0));
}

export async function prepareRuntimeGeneration({ backyardHome, release, onComponent, pin = false, readArchive }) {
  const root = generationLocation(backyardHome, release);
  return withInstallations(backyardHome, async (installationRoot) => {
    if (!await preparedGeneration(backyardHome, release)) {
      await assembleRuntimeGeneration(installationRoot, root, release, readArchive, onComponent);
      await collect(installationRoot, backyardHome, release.manifest_sha256, 2);
    }
    if (pin) {
      const uses = path.join(installationRoot, "uses");
      await mkdir(uses, { mode: 0o700, recursive: true });
      await writeFile(path.join(uses, process.pid + ".json"), release.manifest_sha256, { mode: 0o600 });
    }
    return root;
  });
}

async function assembleRuntimeGeneration(installationRoot, root, release, readArchive, onComponent) {
  let temporary;
  try {
    const bytes = await readFile(path.join(release.directory, npmSignedManifest));
    const { document, digest } = readSignedObject(bytes, release.public_key, release.manifest_sha256);
    const manifest = readComponentManifest(document, release.target, release.version, release.edition ?? "stable");
    temporary = await mkdtemp(path.join(installationRoot, ".preparing-"));
    const stage = path.join(temporary, "generation");
    await mkdir(stage, { mode: 0o700 });
    const cacheKeys = [];
    for (const component of manifest.components) {
      const cacheKey = `${manifest.target}-${component.id}-${component.layout}-${component.content_sha256}`;
      cacheKeys.push(cacheKey);
      const cache = path.join(installationRoot, "components", cacheKey);
      const record = await optionalFile(path.join(cache, complete));
      let transferred = 0;
      if (record !== cacheKey) {
        if (record !== null) throw new Error(`组件缓存登记损坏: ${cache}`);
        const archives = readArchive ? await readArchive(component) : installedNpmComponent(release, component);
        let [archive] = archives;
        if (archives.length === 1) {
          await verifyComponentArchive(archive, component);
        } else {
          archive = path.join(temporary, component.id + ".tar.gz");
          async function* parts() {
            for (const file of archives) yield* createReadStream(file);
          }
          await writeVerifiedComponentArchive(parts(), archive, component);
        }
        transferred = readArchive ? component.archive_bytes : 0;
        const unpack = path.join(temporary, component.id);
        const payload = path.join(unpack, "payload");
        await extractComponent(archive, payload, component, manifest.target);
        await writeFile(path.join(unpack, complete), cacheKey);
        await mkdir(path.dirname(cache), { recursive: true, mode: 0o700 });
        await rename(unpack, cache);
      }
      for (const entry of component.paths) {
        const destination = path.join(stage, entry);
        await mkdir(path.dirname(destination), { recursive: true });
        await linkTree(path.join(cache, "payload", entry), destination);
      }
      onComponent?.({ id: component.id, transferred, reused: record !== null });
    }
    await writeFile(path.join(stage, complete), JSON.stringify({
      digest, version: manifest.version, target: manifest.target, commit: manifest.commit, cacheKeys,
    }));
    await mkdir(path.dirname(root), { mode: 0o700, recursive: true });
    await rename(stage, root);
  } finally {
    if (temporary) await rm(temporary, { force: true, recursive: true });
  }
}
