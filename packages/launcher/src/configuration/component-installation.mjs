import { lstat, link, mkdir, mkdtemp, readFile, readdir, readlink, rename, rm, symlink, writeFile } from "node:fs/promises";
import path from "node:path";
import {
  componentOrigin, manifestObject, readComponentManifest, readSignedObject,
} from "./component-manifest.mjs";
import { extractComponent, fetchComponent, fetchReleaseDocument } from "./component-files.mjs";

const complete = ".boxteam-complete.json";
const digestName = /^[a-f\d]{64}$/;

function optionalFile(file) {
  return readFile(file, "utf8").catch((error) => {
    if (error.code !== "ENOENT") throw error;
    return null;
  });
}

export function generationLocation(boxteamHome, release) {
  manifestObject(release.target, release.version, release.manifest_sha256);
  return path.join(boxteamHome, "installations", "generations", release.manifest_sha256);
}

export async function preparedGeneration(boxteamHome, release) {
  const root = generationLocation(boxteamHome, release);
  const bytes = await optionalFile(path.join(root, complete));
  if (bytes === null) return null;
  const expected = JSON.parse(bytes);
  if (expected.digest !== release.manifest_sha256 ||
      expected.target !== release.target || expected.version !== release.version) {
    throw new Error(`运行时代登记与 npm 所选发行不一致: ${root}`);
  }
  return root;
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

async function withInstallations(boxteamHome, operation) {
  const root = path.join(boxteamHome, "installations");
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

async function collect(installationRoot, boxteamHome, retain, keepRecent) {
  const roots = path.join(installationRoot, "generations");
  const pins = path.join(installationRoot, "uses");
  const components = path.join(installationRoot, "components");
  const names = async (directory) => readdir(directory).catch((error) => {
    if (error.code !== "ENOENT") throw error;
    return [];
  });
  const retained = new Set(retain ? [retain] : []);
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
  const state = path.join(boxteamHome, "state");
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

export async function cleanRuntimeInstallations(boxteamHome) {
  await withInstallations(boxteamHome, (root) => collect(root, boxteamHome, null, 0));
}

export async function prepareRuntimeGeneration({ boxteamHome, release, onComponent, pin = false }) {
  const root = generationLocation(boxteamHome, release);
  return withInstallations(boxteamHome, async (installationRoot) => {
    if (!await preparedGeneration(boxteamHome, release)) {
      await assembleRuntimeGeneration(boxteamHome, installationRoot, root, release, onComponent);
      await collect(installationRoot, boxteamHome, release.manifest_sha256, 2);
    }
    if (pin) {
      const uses = path.join(installationRoot, "uses");
      await mkdir(uses, { mode: 0o700, recursive: true });
      await writeFile(path.join(uses, process.pid + ".json"), release.manifest_sha256, { mode: 0o600 });
    }
    return root;
  });
}

async function assembleRuntimeGeneration(boxteamHome, installationRoot, root, release, onComponent) {
  let temporary;
  try {
    const base = componentOrigin(release.base_url);
    const object = manifestObject(release.target, release.version, release.manifest_sha256);
    const { document, digest } = readSignedObject(await fetchReleaseDocument(base, object), release.public_key, release.manifest_sha256);
    const manifest = readComponentManifest(document, release.target, release.version);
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
        const archive = path.join(temporary, component.archive_sha256 + ".tar.gz");
        transferred = await fetchComponent(base, component, archive);
        const unpack = path.join(temporary, component.id);
        const payload = path.join(unpack, "payload");
        await extractComponent(archive, payload, component, manifest.target);
        await writeFile(path.join(unpack, complete), cacheKey);
        await mkdir(path.dirname(cache), { recursive: true, mode: 0o700 });
        await rename(unpack, cache);
        await rm(archive);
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
