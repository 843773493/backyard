import { createHash, createPrivateKey, createPublicKey, randomUUID, sign } from "node:crypto";
import { constants, createWriteStream } from "node:fs";
import { availableParallelism } from "node:os";
import { copyFile, link, mkdir, readFile, readdir, rename, rm, stat, writeFile } from "node:fs/promises";
import path from "node:path";
import { Transform } from "node:stream";
import { pipeline } from "node:stream/promises";
import { createGzip } from "node:zlib";
import { c as createTar, x as extractTar } from "tar";
import { inspectComponent, sha256File, verifyComponentArchive } from "../../packages/launcher/src/configuration/component-files.mjs";
import {
  COMPONENT_PROTOCOL, componentChannelObject, componentObject, componentTargets, manifestObject, readComponentChannel, readComponentManifest,
  readSignedObject, sha256,
} from "../../packages/launcher/src/configuration/component-manifest.mjs";

const runtimeGroups = [
  ["python-dependencies", "python/Lib/site-packages", "python/lib/python3.12/site-packages"],
  ["node", "node"],
  ["chromium", "chromium"],
  ["workbench", "web"],
];

export async function componentLayout(root, target) {
  const windows = target === "windows-x64";
  const prefix = windows ? "runtime/" : "";
  const candidates = new Map();
  for (const [id, ...locations] of runtimeGroups) {
    for (const location of locations) candidates.set(prefix + location, id);
  }
  const desktop = "runtime/desktop/";
  if (windows) candidates.set(desktop + "resources/app.asar", "desktop-app");
  const groups = new Map();
  async function partition(relative) {
    for (const name of (await readdir(path.join(root, relative))).sort()) {
      const entry = relative ? relative + "/" + name : name;
      if (!windows && entry === "package.json") continue;
      const group = candidates.get(entry);
      if (!group && [...candidates.keys()].some((candidate) => candidate.startsWith(entry + "/"))) {
        await partition(entry);
        continue;
      }
      const id = group ?? (entry.startsWith(prefix + "python/") ? "python"
        : windows && entry.startsWith(desktop) ? "electron-runtime" : "application");
      if (!groups.has(id)) groups.set(id, []);
      groups.get(id).push(entry);
    }
  }
  await partition("");
  return groups;
}

export async function placeFixed(destination, expected, stage) {
  await mkdir(path.dirname(destination), { recursive: true });
  const temporary = `${destination}.${randomUUID()}.part`;
  try {
    await stage(temporary);
    try {
      await link(temporary, destination);
    } catch (error) {
      if (error.code !== "EEXIST") throw error;
      if (await sha256File(destination) !== expected) throw new Error(`固定发行对象已存在且摘要冲突: ${destination}`);
    }
  } finally {
    await rm(temporary, { force: true });
  }
}

export async function linkArchive(source, destination) {
  try {
    await link(source, destination);
  } catch (error) {
    if (error.code !== "EXDEV") throw error;
    await copyFile(source, destination, constants.COPYFILE_FICLONE);
  }
}

export async function readComponentReuse(output, target, reuseFrom) {
  const root = reuseFrom ?? output;
  const bytes = await readFile(path.join(root, "manifest.unsigned.json"), "utf8").catch(error => {
    if (!reuseFrom && error.code === "ENOENT") return null;
    throw error;
  });
  if (bytes === null) return null;
  const manifest = JSON.parse(bytes);
  return { root, manifest: readComponentManifest(manifest, target, manifest.version) };
}

export function componentInputMatch(previous, id, input, componentPath) {
  if (!input || previous?.manifest.build_inputs?.[id] !== input) return undefined;
  return previous.manifest.components.find(component =>
    component.id === id && component.paths.length === 1 && component.paths[0] === componentPath);
}

export async function materializeBuildComponent(previous, component, root) {
  // 此入口仅消费本机可信构建的归档。读取归档前核对原构建清单，安装端仍使用原解包验证。
  const file = path.join(previous.root, component.archive);
  await verifyComponentArchive(file, component);
  await extractTar({ file, cwd: root, strict: true, preserveOwner: false, umask: 0 });
}

export async function buildComponentRelease({ root, output, target, version, commit, reuseFrom, buildInputs = {} }) {
  const runtimeRoot = target === "windows-x64" ? path.join(root, "runtime") : root;
  const { node_runtime: { version: nodeVersion, abi: nodeAbi } } = JSON.parse(
    await readFile(path.join(runtimeRoot, "THIRD_PARTY_LICENSES.json"), "utf8"),
  );
  const { chromium_executable: chromiumExecutable, edition } = JSON.parse(
    await readFile(path.join(runtimeRoot, "runtime-manifest.json"), "utf8"),
  );
  // 目录名由锁定 Playwright 为实际目标选择，已包含平台特定的修订覆盖。
  const chromiumRevision = /^chromium[\\/]chromium-([1-9]\d*)[\\/]/.exec(chromiumExecutable)?.[1];
  if (!chromiumRevision) throw new Error(`打包的 Chromium 缺少 Playwright 修订号: ${chromiumExecutable}`);
  const manifest = {
    protocol: COMPONENT_PROTOCOL, target, ...componentTargets[target], version, commit,
    ...(edition && { edition }),
    runtime_assets: {
      node: { version: nodeVersion, abi: nodeAbi },
      chromium: { revision: chromiumRevision },
    },
    components: [],
  };
  const previous = await readComponentReuse(output, target, reuseFrom);
  await mkdir(output, { recursive: true });
  const layout = await componentLayout(root, target);
  // 组件只用于最终归档时，命中后允许完全不展开这棵树。
  const prefix = target === "windows-x64" ? "runtime/" : "";
  for (const [id, ...locations] of runtimeGroups) {
    for (const location of locations) {
      const component = componentInputMatch(previous, id, buildInputs[id], prefix + location);
      if (component && !layout.has(id)) layout.set(id, component.paths);
    }
  }
  for (const id of ["application", "python", "python-dependencies", "node", "chromium", "workbench",
    ...(target === "windows-x64" ? ["electron-runtime", "desktop-app"] : [])]) {
    if (!layout.has(id)) throw new Error(`组装结果缺少组件: ${target}/${id}`);
  }
  const buildSizes = {};
  async function buildArchive([id, paths]) {
    const started = performance.now();
    const candidate = previous?.manifest.components.find(component => component.id === id &&
      component.paths.length === paths.length && component.paths.every((entry, index) => entry === paths[index]));
    const inputMatch = !!candidate && !!buildInputs[id] && previous.manifest.build_inputs?.[id] === buildInputs[id];
    const inspected = inputMatch ? null : await inspectComponent(root, paths, target);
    // POSIX 的尺寸报告沿用原有规则，包含符号链接指向条目的长度。
    if (target !== "windows-x64" && target !== "windows-npm-x64" &&
        (id === "python-dependencies" || id === "chromium" || (id === "workbench" && buildInputs.workbench))) {
      const priorSize = previous?.manifest.build_sizes?.[id];
      if (inputMatch && Number.isSafeInteger(priorSize) && priorSize >= 0) {
        buildSizes[id] = priorSize;
      } else {
        const { bytes, stats } = inspected ?? await inspectComponent(root, paths, target);
        let size = bytes;
        for (const [file, metadata] of stats) {
          if (metadata.isSymbolicLink()) size += (await stat(file)).size;
        }
        buildSizes[id] = size;
      }
    }
    const reusable = inputMatch ||
      (candidate && candidate.content_sha256 === inspected.digest && candidate.content_bytes === inspected.bytes)
      ? candidate : undefined;
    if (reusable) {
      const source = path.resolve(previous.root, reusable.archive);
      const destination = path.resolve(output, reusable.archive);
      if (source === destination) {
        await verifyComponentArchive(source, reusable);
      } else {
        await placeFixed(destination, reusable.archive_sha256, async (file) => {
          await linkArchive(source, file);
          await verifyComponentArchive(file, reusable);
        });
      }
      console.log(`[component-archive] ${id} ${inputMatch ? "reuse-input" : "reuse-content"} bytes=${reusable.archive_bytes} ms=${Math.round(performance.now() - started)}`);
      return reusable;
    }
    const { digest, bytes, stats } = inspected;
    const temporary = path.join(output, `${id}.${randomUUID()}.part`);
    try {
      // node-tar 在 Windows 上用正斜杠查询绝对路径。命中缓存才能沿用已归一为普通文件的元数据。
      const statCache = path.sep === "\\" ? new Map([...stats].map(([file, metadata]) => [file.replaceAll("\\", "/"), metadata])) : stats;
      const tar = createTar({
        cwd: root, portable: true, noMtime: true, noDirRecurse: true, strict: true, statCache,
      }, [...stats.keys()].map((entry) => path.relative(root, entry).split(path.sep).join("/")));
      // tar 自带的 gzip 在调用线程压缩。异步 zlib 可并行处理独立归档。
      const gzip = createGzip({ level: 6 });
      gzip.once("data", (header) => { header[9] = 255; }); // 保持 portable gzip 原有的 OS 标记。
      const hash = createHash("sha256");
      const digestArchive = new Transform({
        transform(chunk, _, callback) {
          hash.update(chunk);
          callback(null, chunk);
        },
      });
      await pipeline(tar, gzip, digestArchive, createWriteStream(temporary));
      const archiveSha = hash.digest("hex");
      const archive = componentObject(archiveSha);
      const destination = path.join(output, archive);
      const { size } = await stat(temporary);
      await placeFixed(destination, archiveSha, (file) => link(temporary, file));
      console.log(`[component-archive] ${id} gzip bytes=${size} ms=${Math.round(performance.now() - started)}`);
      return {
        id, layout: 1, paths, content_sha256: digest, content_bytes: bytes,
        archive, archive_sha256: archiveSha, archive_bytes: size,
      };
    } finally {
      await rm(temporary, { force: true });
    }
  }
  const entries = [...layout];
  // Windows 原生完整组件样本中，八路压缩比四路少约 5 秒。其它目标沿用当前磁盘并发。
  const concurrency = Math.min(entries.length, availableParallelism(), target.startsWith("windows-") ? 8 : 2);
  console.log(`[component-archive] target=${target} concurrency=${concurrency}`);
  let next = 0;
  let failed = false;
  const results = await Promise.allSettled(Array.from({ length: concurrency }, async () => {
    try {
      while (!failed && next < entries.length) {
        const index = next++;
        manifest.components[index] = await buildArchive(entries[index]);
      }
    } catch (error) {
      failed = true;
      throw error;
    }
  }));
  const failure = results.find(result => result.status === "rejected");
  if (failure) throw failure.reason;
  if (Object.keys(buildInputs).length) manifest.build_inputs = buildInputs;
  if (Object.keys(buildSizes).length) manifest.build_sizes = buildSizes;
  readComponentManifest(manifest, target, version);
  await writeFile(path.join(output, "manifest.unsigned.json"), JSON.stringify(manifest, null, 2) + "\n");
  return manifest;
}

export async function storeWindowsDesktopComponentCache(release, source, output) {
  // 前端变化时后台应用和 Electron 运行时可以按内容复用；其它缓存由锁定输入确定。
  const components = release.components.filter(component =>
    ["application", "electron-runtime"].includes(component.id) || release.build_inputs?.[component.id]);
  if (!components.length) return;
  const manifestFile = path.join(output, "manifest.unsigned.json");
  const previous = await readComponentReuse(output, release.target);
  for (const component of components) {
    const file = path.join(output, component.archive);
    await placeFixed(file, component.archive_sha256, temporary =>
      linkArchive(path.join(source, component.archive), temporary));
  }
  const temporary = `${manifestFile}.${randomUUID()}.part`;
  try {
    await writeFile(temporary, JSON.stringify({ ...release, components }, null, 2) + "\n");
    await rename(temporary, manifestFile);
  } finally {
    await rm(temporary, { force: true });
  }
  const kept = new Set(components.map(component => component.archive));
  for (const component of previous?.manifest.components ?? []) {
    if (!kept.has(component.archive)) await rm(path.join(output, component.archive), { force: true });
  }
}

function signedObject(document, key) {
  const payload = Buffer.from(JSON.stringify(document));
  return Buffer.from(JSON.stringify({
    payload: payload.toString("base64"),
    signature: sign(null, payload, key).toString("base64"),
  }) + "\n");
}

export async function activateComponentChannel({ destination, target, channel, index, publicKey }) {
  const { sequence } = readComponentChannel(index, { target, channel, publicKey });
  const channelPath = path.join(destination, componentChannelObject(target, channel));
  // 固定序号先写入，禁止发布重试用同一序号替换索引内容。
  await placeFixed(path.join(destination, componentChannelObject(target, channel, sequence)),
    sha256(index), (temporary) => writeFile(temporary, index, { flag: "wx" }));
  const { Lock, openLock } = await import("@lickle/lock");
  const guard = await openLock(channelPath + ".lock", Lock.Exclusive, { timeout: 5_000 });
  const temporary = channelPath + "." + randomUUID();
  try {
    const previous = await readFile(channelPath).catch((error) => {
      if (error.code !== "ENOENT") throw error;
      return null;
    });
    if (previous) {
      const { document } = readSignedObject(previous, publicKey);
      if (document.sequence > sequence || (document.sequence === sequence && !previous.equals(index))) {
        throw new Error(`拒绝回退或覆盖已经公开的渠道序号: ${channel}`);
      }
    }
    await writeFile(temporary, index, { flag: "wx" });
    await rename(temporary, channelPath);
  } finally {
    try { await rm(temporary, { force: true }); }
    finally { await guard.drop(); }
  }
}

export async function publishComponentRelease({ source, destination, privateKey, channel, applicationDigest }) {
  const key = createPrivateKey(privateKey);
  if (key.asymmetricKeyType !== "ed25519") throw new Error("发行签名需要 Ed25519 私钥");
  const { build_inputs: _buildInputs, build_sizes: _buildSizes, ...manifest } = JSON.parse(await readFile(path.join(source, "manifest.unsigned.json"), "utf8"));
  readComponentManifest(manifest, manifest.target, manifest.version);
  if (applicationDigest && manifest.components.find(component => component.id === "application")?.archive_sha256 !== applicationDigest) {
    throw new Error("签发的应用组件与已核验内容不一致");
  }
  for (const component of manifest.components) {
    const from = path.join(source, component.archive);
    if (await sha256File(from) !== component.archive_sha256 || (await stat(from)).size !== component.archive_bytes) {
      throw new Error(`发行组件不符合清单: ${from}`);
    }
    await placeFixed(path.join(destination, component.archive), component.archive_sha256, (file) => linkArchive(from, file));
  }
  const bytes = signedObject(manifest, key);
  const digest = sha256(bytes);
  const object = manifestObject(manifest.target, manifest.version, digest);
  // 每个目标版本只发布一份固定清单。摘要路径负责读验证，版本入口拒绝重试时换内容。
  await placeFixed(path.join(destination, "manifests", manifest.target, manifest.version, "release.json"),
    digest, (temporary) => writeFile(temporary, bytes, { flag: "wx" }));
  await placeFixed(path.join(destination, object), digest, (temporary) => writeFile(temporary, bytes, { flag: "wx" }));
  const publicKey = createPublicKey(key).export({ type: "spki", format: "pem" });
  if (channel) {
    if (!(Date.parse(channel.expiresAt) > Date.now())) throw new Error("组件渠道发布有效期无效");
    const linuxChannel = manifest.target === "linux-x64";
    if (linuxChannel && (!channel.sources?.length || channel.sources.some((commit) => !/^[a-f0-9]{40}$/.test(commit)))) {
      throw new Error("Linux 组件渠道需要有效的来源提交");
    }
    const index = signedObject({
      protocol: COMPONENT_PROTOCOL, product: manifest.product, target: manifest.target, channel: channel.name,
      sequence: channel.sequence, expires_at: channel.expiresAt,
      ...(linuxChannel && { sources: channel.sources }),
      version: manifest.version, manifest_sha256: digest,
    }, key);
    await activateComponentChannel({ destination, target: manifest.target, channel: channel.name, index, publicKey });
  }
  return { object, digest, publicKey, manifest };
}
