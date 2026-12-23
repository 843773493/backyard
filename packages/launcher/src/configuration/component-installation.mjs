import { lstat, link, mkdir, mkdtemp, readFile, readdir, readlink, rename, rm, symlink, writeFile } from "node:fs/promises";
import { createReadStream } from "node:fs";
import path from "node:path";
import {
  COMPONENT_PROTOCOL, componentChannelObject, componentOrigin, compareReleaseVersions, manifestObject,
  readComponentChannel, readComponentManifest, readSignedObject, sha256,
} from "./component-manifest.mjs";
import { automaticCandidateAllowed, rejectInstallation, selectInstallation, writeInstallationRecord } from "./installation-selection.mjs";
import { extractComponent, inspectComponent, verifyComponentArchive, writeVerifiedComponentArchive } from "./component-files.mjs";
import { installedNpmComponent, npmSignedManifest } from "./npm-component-packages.mjs";
import { readNpmSwitch } from "../instance-lock.mjs";
import { migrateNpmSelection } from "./migrations/v1_json_to_v2_json.mjs";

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

// 只有用户回退时才重读整代。普通状态查询不扫描已展开的组件。
export async function verifyNpmGeneration(backyardHome, release) {
  const root = await preparedGeneration(backyardHome, release);
  if (!root) throw new Error("上一版程序资源缺失");
  const bytes = await readFile(path.join(root, npmSignedManifest));
  const { document } = readSignedObject(bytes, release.public_key, release.manifest_sha256);
  const manifest = readComponentManifest(document, release.target, release.version, release.edition ?? "stable");
  for (const component of manifest.components) {
    const actual = await inspectComponent(root, component.paths, manifest.target);
    if (actual.digest !== component.content_sha256 || actual.bytes !== component.content_bytes) {
      throw new Error(`上一版组件损坏：${component.id}`);
    }
  }
  return root;
}

function npmStatePath(backyardHome, entry) {
  return path.join(backyardHome, "installations", "npm-entries", sha256(entry) + ".json");
}

async function loadNpmState(file, entry) {
  const bytes = await optionalFile(file);
  if (bytes === null) return { state: {} };
  const state = JSON.parse(bytes);
  // TODO：退出条件是已支持的发行来源和已安装 npm 入口都已写入 v2。
  if (state && !Object.hasOwn(state, "protocol")) {
    return { state: migrateNpmSelection(state, file, entry), legacy: state };
  }
  if (state?.protocol !== COMPONENT_PROTOCOL || typeof state.entry !== "string" ||
      (entry !== undefined && state.entry !== entry) ||
      path.basename(file) !== sha256(state.entry) + ".json" ||
      (state.current && !digestName.test(state.npm_digest)) ||
      (state.previous && !state.current)) throw new Error(`npm 安装记录身份或协议无效：${file}`);
  for (const item of [state.current, state.previous]) {
    if (item) manifestObject("linux-x64", item.version, item.manifest_sha256);
  }
  return { state };
}

async function preserveLegacyNpmState(file, legacy) {
  if (legacy) {
    const backup = `${file}.v1.${sha256(JSON.stringify(legacy))}.bak`;
    if (await optionalFile(backup) === null) await writeInstallationRecord(backup, legacy);
  }
}

async function writeNpmState(file, loaded, state, release) {
  await preserveLegacyNpmState(file, loaded.legacy);
  // TODO：旧 npm 启动器仍从 enabled 找到当前代；其余消费者只使用 current。
  // 旧启动器退出支持窗口后移除这个随选择一起提交的字段。
  if (state.current && state.current.manifest_sha256 !== state.npm_digest &&
      (state.enabled || (release && compareReleaseVersions(release.version, "1.0.9") < 0))) {
    state.enabled = { entry: state.entry, npm_digest: state.npm_digest, ...state.current };
  } else {
    delete state.enabled;
  }
  await writeInstallationRecord(file, state);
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

export async function npmSelection(backyardHome, entry) {
  const file = npmStatePath(backyardHome, entry);
  const loaded = await loadNpmState(file, entry);
  if (!loaded.legacy || readNpmSwitch(backyardHome)) return loaded.state;
  return withInstallations(backyardHome, async () => {
    const latest = await loadNpmState(file, entry);
    if (latest.legacy && !readNpmSwitch(backyardHome)) {
      const { current } = latest.state;
      if (current && !await preparedGeneration(backyardHome, { target: "linux-x64", ...current })) {
        throw new Error(`旧 npm 安装记录引用未准备的运行时代：${file}`);
      }
      await writeNpmState(file, latest, latest.state);
    }
    return latest.state;
  });
}

export async function enabledNpmRelease(backyardHome, entry, release) {
  const { current, npm_digest } = await npmSelection(backyardHome, entry);
  if (!current || npm_digest !== release.manifest_sha256) return null;
  const selected = { ...release, ...current };
  if (!await preparedGeneration(backyardHome, selected)) {
    throw new Error(`已启用的 npm 运行时代缺失：${generationLocation(backyardHome, selected)}`);
  }
  return selected;
}

export async function enableNpmRelease(backyardHome, entry, release, selected, options = {}) {
  await withInstallations(backyardHome, async () => {
    const file = npmStatePath(backyardHome, entry);
    const loaded = await loadNpmState(file, entry);
    const { state } = loaded;
    const record = ({ version, manifest_sha256 }) => ({ version, manifest_sha256 });
    const source = options.source ?? state.current ?? release;
    const selection = selectInstallation({ ...state, current: record(source) }, record(selected), options);
    if (!await preparedGeneration(backyardHome, { ...release, ...selected })) throw new Error("不能启用未准备完成的 npm 运行时代");
    await writeNpmState(file, loaded, { ...selection, protocol: COMPONENT_PROTOCOL, entry, npm_digest: release.manifest_sha256 }, release);
  });
}

export async function rejectNpmRelease(backyardHome, entry, target, { source, release } = {}) {
  await withInstallations(backyardHome, async () => {
    const file = npmStatePath(backyardHome, entry);
    const loaded = await loadNpmState(file, entry);
    await writeNpmState(file, loaded, { ...rejectInstallation(loaded.state, target), entry, protocol: COMPONENT_PROTOCOL,
      ...(source && { current: source, npm_digest: release.manifest_sha256 }) }, release);
  });
}

export async function acceptNpmUpdate({ backyardHome, entry, release, current, candidate, indexBytes, automatic = false }) {
  const object = componentChannelObject(release.target, release.channel);
  const file = npmStatePath(backyardHome, entry);
  // 已接受序号归同一个平台、渠道和发行公钥。
  const channelKey = sha256(JSON.stringify([object, release.public_key]));
  const metadata = JSON.parse(await readFile(path.join(generationLocation(backyardHome, current), complete), "utf8"));
  return withInstallations(backyardHome, async () => {
    const loaded = await loadNpmState(file, entry);
    const { state } = loaded;
    const channels = state.channels ?? {};
    const index = readComponentChannel(indexBytes, {
      target: release.target, publicKey: release.public_key, channel: release.channel,
      accepted: channels[channelKey],
    });
    if (index.version !== candidate.version || index.manifest_sha256 !== candidate.manifest_sha256) {
      throw new Error("npm 平台包与发布签名索引不一致");
    }
    if (index.manifest_sha256 === current.manifest_sha256 || (automatic && !automaticCandidateAllowed(state, candidate))) return null;
    if (compareReleaseVersions(index.version, current.version) <= 0 || !index.sources.includes(metadata.commit)) {
      throw new Error(`渠道候选 ${index.version} 不适用于当前运行时代 ${current.version} (${metadata.commit})`);
    }
    if (channels[channelKey]?.digest !== index.digest) {
      channels[channelKey] = { sequence: index.sequence, digest: index.digest };
      await writeNpmState(file, loaded, { ...state, protocol: COMPONENT_PROTOCOL, entry, channels }, release);
    }
    return {
      async assertCurrent() {
        const { state: latest } = await loadNpmState(file, entry);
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
    const loaded = await loadNpmState(file);
    const { state } = loaded;
    if (!state.current) continue;
    const installed = await lstat(state.entry).catch((error) => {
      if (error.code !== "ENOENT") throw error;
      return null;
    });
    if (installed) {
      retained.add(state.current.manifest_sha256);
      if (state.previous) retained.add(state.previous.manifest_sha256);
    } else {
      delete state.current;
      delete state.previous;
      await writeNpmState(file, loaded, state);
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

export async function cleanRuntimeInstallations(backyardHome, { releasePin = false } = {}) {
  await withInstallations(backyardHome, async root => {
    if (releasePin) await rm(path.join(root, "uses", process.pid + ".json"), { force: true });
    await collect(root, backyardHome, null, 0);
  });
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

// Windows 安装器已持有安装互斥。暂存与发布都位于用户实际选择的安装盘。
export async function prepareWindowsGeneration({ installationRoot, manifest, digest, previousRoot, archives }) {
  if (!digestName.test(digest) || manifest.target !== "windows-x64") throw new Error("Windows 版本身份无效");
  const versions = path.join(installationRoot, "versions");
  await mkdir(versions, { recursive: true });
  const destination = path.join(versions, digest);
  if (!(await lstat(versions)).isDirectory()) throw new Error("版本目录不允许重定向");
  const existing = await lstat(destination).catch(error => {
    if (error.code !== "ENOENT") throw error;
    return null;
  });
  if (existing) {
    if (!existing.isDirectory()) throw new Error("Windows 版本目录不允许重定向");
    for (const component of manifest.components) {
      const actual = await inspectComponent(destination, component.paths, manifest.target);
      if (actual.digest !== component.content_sha256 || actual.bytes !== component.content_bytes) {
        throw new Error(`已暂存 Windows 版本内容已变化: ${component.id}`);
      }
    }
    return destination;
  }
  const stage = await mkdtemp(path.join(versions, ".preparing-"));
  try {
    for (const component of manifest.components) {
      const archive = archives.get(component.id);
      if (archive) {
        await verifyComponentArchive(archive, component);
        await extractComponent(archive, stage, component, manifest.target);
      } else {
        if (!previousRoot) throw new Error(`缺少 Windows 组件: ${component.id}`);
        for (const entry of component.paths) {
          const target = path.join(stage, entry);
          await mkdir(path.dirname(target), { recursive: true });
          await linkTree(path.join(previousRoot, entry), target);
        }
        const actual = await inspectComponent(stage, component.paths, manifest.target);
        if (actual.digest !== component.content_sha256 || actual.bytes !== component.content_bytes) {
          throw new Error(`本机复用组件内容已变化: ${component.id}`);
        }
      }
    }
    await rename(stage, destination);
    return destination;
  } finally {
    await rm(stage, { recursive: true, force: true });
  }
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
    const plan = await Promise.all(manifest.components.map(async component => {
      const cacheKey = `${manifest.target}-${component.id}-${component.layout}-${component.content_sha256}`;
      const cache = path.join(installationRoot, "components", cacheKey);
      return { component, cacheKey, cache, record: await optionalFile(path.join(cache, complete)) };
    }));
    const total = readArchive ? plan.reduce((sum, item) => sum + (item.record === null ? item.component.archive_bytes : 0), 0) : 0;
    for (const { component, cacheKey, cache, record } of plan) {
      cacheKeys.push(cacheKey);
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
      await onComponent?.({ id: component.id, transferred, total, reused: record !== null });
    }
    await writeFile(path.join(stage, npmSignedManifest), bytes, { flag: "wx" });
    await writeFile(path.join(stage, complete), JSON.stringify({
      digest, version: manifest.version, target: manifest.target, commit: manifest.commit, cacheKeys,
    }));
    await mkdir(path.dirname(root), { mode: 0o700, recursive: true });
    await rename(stage, root);
  } finally {
    if (temporary) await rm(temporary, { force: true, recursive: true });
  }
}
