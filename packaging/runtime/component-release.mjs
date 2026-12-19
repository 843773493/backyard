import { createPrivateKey, createPublicKey, randomUUID, sign } from "node:crypto";
import { constants, createWriteStream } from "node:fs";
import { copyFile, link, mkdir, readFile, readdir, rename, rm, stat, writeFile } from "node:fs/promises";
import path from "node:path";
import { pipeline } from "node:stream/promises";
import { createGzip } from "node:zlib";
import { c as createTar } from "tar";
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

export async function buildComponentRelease({ root, output, target, version, commit, reuseFrom }) {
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
  // 只读取显式指定的可信本机构建产物，不另存缓存清单或继承旧版发行身份。
  let previous;
  if (reuseFrom) {
    const candidate = JSON.parse(await readFile(path.join(reuseFrom, "manifest.unsigned.json"), "utf8"));
    previous = readComponentManifest(candidate, target, candidate.version);
  }
  await mkdir(output, { recursive: true });
  const layout = await componentLayout(root, target);
  for (const id of ["application", "python", "python-dependencies", "node", "chromium", "workbench",
    ...(target === "windows-x64" ? ["electron-runtime", "desktop-app"] : [])]) {
    if (!layout.has(id)) throw new Error(`组装结果缺少组件: ${target}/${id}`);
  }
  async function buildArchive([id, paths]) {
    const { digest, bytes, stats } = await inspectComponent(root, paths, target);
    const reusable = previous?.components.find((component) =>
      component.id === id && component.content_sha256 === digest && component.content_bytes === bytes &&
      component.paths.length === paths.length && component.paths.every((entry, index) => entry === paths[index]));
    if (reusable) {
      // 清单校验已检查 layout 版本与归档地址；还要核实实际保留下来的压缩字节。
      const source = path.resolve(reuseFrom, reusable.archive);
      const destination = path.resolve(output, reusable.archive);
      if (source === destination) {
        await verifyComponentArchive(source, reusable);
      } else {
        await placeFixed(destination, reusable.archive_sha256, async (file) => {
          await copyFile(source, file, constants.COPYFILE_FICLONE);
          await verifyComponentArchive(file, reusable);
        });
      }
      console.log(`[component-archive] 复用 ${id} (${reusable.archive_bytes} bytes)`);
      return reusable;
    }
    const temporary = path.join(output, `${id}.${randomUUID()}.part`);
    try {
      const tar = createTar({
        cwd: root, portable: true, noMtime: true, noDirRecurse: true, strict: true, statCache: stats,
      }, [...stats.keys()].map((entry) => path.relative(root, entry).split(path.sep).join("/")));
      // tar 自带的 gzip 在调用线程压缩。异步 zlib 可并行处理独立归档。
      const gzip = createGzip({ level: 6 });
      gzip.once("data", (header) => { header[9] = 255; }); // 保持 portable gzip 原有的 OS 标记。
      await pipeline(tar, gzip, createWriteStream(temporary));
      const archiveSha = await sha256File(temporary);
      const archive = componentObject(archiveSha);
      const destination = path.join(output, archive);
      const { size } = await stat(temporary);
      await placeFixed(destination, archiveSha, (file) => link(temporary, file));
      return {
        id, layout: 1, paths, content_sha256: digest, content_bytes: bytes,
        archive, archive_sha256: archiveSha, archive_bytes: size,
      };
    } finally {
      await rm(temporary, { force: true });
    }
  }
  const entries = [...layout];
  // Windows 归档独立，限制同时读取和压缩的组件数。失败后等本批完成清理，按原顺序写清单。
  const batchSize = target.startsWith("windows-") ? 2 : 1;
  for (let offset = 0; offset < entries.length; offset += batchSize) {
    const results = await Promise.allSettled(entries.slice(offset, offset + batchSize).map(buildArchive));
    for (const result of results) {
      if (result.status === "rejected") throw result.reason;
      manifest.components.push(result.value);
    }
  }
  readComponentManifest(manifest, target, version);
  await writeFile(path.join(output, "manifest.unsigned.json"), JSON.stringify(manifest, null, 2) + "\n");
  return manifest;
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

export async function publishComponentRelease({ source, destination, privateKey, channel }) {
  const key = createPrivateKey(privateKey);
  if (key.asymmetricKeyType !== "ed25519") throw new Error("发行签名需要 Ed25519 私钥");
  const manifest = JSON.parse(await readFile(path.join(source, "manifest.unsigned.json"), "utf8"));
  readComponentManifest(manifest, manifest.target, manifest.version);
  for (const component of [...manifest.components, ...(manifest.executor ? [manifest.executor] : [])]) {
    const from = path.join(source, component.archive);
    if (await sha256File(from) !== component.archive_sha256 || (await stat(from)).size !== component.archive_bytes) {
      throw new Error(`发行组件不符合清单: ${from}`);
    }
    await placeFixed(path.join(destination, component.archive), component.archive_sha256, (file) => copyFile(from, file));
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
