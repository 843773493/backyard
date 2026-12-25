import { randomUUID } from "node:crypto";
import { createWriteStream } from "node:fs";
import { copyFile, mkdir, readdir, readFile, rename, rm, writeFile } from "node:fs/promises";
import path from "node:path";
import { pipeline } from "node:stream/promises";
import {
  compareReleaseVersions, componentAssetUrl, componentChannelObject, componentOrigin, githubVersionOrigin,
  GITHUB_PRODUCT_REPOSITORY, GITHUB_UPDATE_ORIGIN,
  pinnedComponentOrigin, readComponentChannel, readComponentManifest, readSignedObject, windowsChannelSourceObject,
} from "../../packages/launcher/src/configuration/component-manifest.mjs";
import {
  fetchComponent, fetchReleaseDocument, readReleaseResponse, sha256File, verifyComponentArchive,
} from "../../packages/launcher/src/configuration/component-files.mjs";
import { assertReleaseSource } from "./source-policy.mjs";
import { desktopInstallerFilename, productEdition } from "../../packages/launcher/src/configuration/product-edition.mjs";

const versionPath = /^(?:0|[1-9]\d*)\.(?:0|[1-9]\d*)\.(?:0|[1-9]\d*)$/;
const immutableObject = /^(?:components\/[a-f\d]{64}\.tar\.gz|manifests\/windows-x64\/[\d.]+\/[a-f\d]{64}\.json)$/;
// TODO: 1.0.7 首跳退出支持范围后，删除旧地址及镜像选项。
const firstHopIndex = "channels/insiders.json";

async function readWindowsFirstHop(directory, publicKey) {
  const target = "windows-x64";
  const index = await readFile(path.join(directory, firstHopIndex));
  const release = readComponentChannel(index, { target, channel: "insiders", publicKey, now: 0 });
  const expires = Date.parse(release.expires_at);
  if (expires <= Date.now()) return;
  const manifest = await readFile(path.join(directory, release.manifest));
  const { document: { executor, ...components } } = readSignedObject(manifest, publicKey, release.manifest_sha256);
  readComponentManifest(components, target, release.version, "insiders");
  if (executor?.id !== "windows-executor" || !Number.isSafeInteger(executor.archive_bytes) || executor.archive_bytes < 1 ||
      !/^[a-f\d]{64}$/.test(executor.archive_sha256) ||
      executor.archive !== `executors/${executor.archive_sha256}.exe`) {
    throw new Error("Windows Insiders 1.0.7 首跳执行器声明无效");
  }
  const objects = [release.manifest, executor.archive, ...components.components.map(component => component.archive)];
  const files = new Map(objects.map(object => [object, path.join(directory, object)]));
  for (const asset of [executor, ...components.components]) {
    await verifyComponentArchive(files.get(asset.archive), asset);
  }
  return { index, files, version: release.version, expires };
}

async function atomicWrite(file, bytes) {
  const temporary = file + "." + randomUUID();
  try {
    await writeFile(temporary, bytes, { flag: "wx" });
    await rename(temporary, file);
  } finally {
    await rm(temporary, { force: true });
  }
}

async function prepareInstaller(base, file, digest, localRelease) {
  const temporary = file + "." + randomUUID();
  try {
    const installer = path.basename(file);
    if (localRelease) {
      await copyFile(path.join(localRelease, installer), temporary);
    } else {
      const signal = AbortSignal.timeout(15 * 60_000);
      const response = await readReleaseResponse(componentAssetUrl(base, installer), signal);
      try {
        if (response.statusCode !== 200) throw new Error(`下载安装包失败: HTTP ${response.statusCode}`);
        await pipeline(response, createWriteStream(temporary, { flags: "wx" }), { signal });
      } finally {
        response.destroy();
      }
    }
    if (await sha256File(temporary) !== digest) throw new Error("完整安装包 SHA-256 不匹配");
    await rename(temporary, file);
  } finally {
    await rm(temporary, { force: true });
  }
}

export async function serveUpdateMirror({
  root, publicKey, host, port, channel = "stable", localRelease, windowsFirstHop,
  upstream = componentOrigin(GITHUB_UPDATE_ORIGIN),
}) {
  const target = "windows-x64";
  const edition = productEdition(channel === "insiders" ? channel : "stable");
  const installerName = version => desktopInstallerFilename(version, edition);
  const windows = componentChannelObject(target, channel);
  const linux = channel === "insiders" && localRelease && componentChannelObject("linux-x64", channel);
  if (windowsFirstHop && !(channel === "insiders" && localRelease)) {
    throw new Error("Windows Insiders 首跳只适用于有本地发行产物的 Insiders 镜像");
  }
  const firstHop = windowsFirstHop && await readWindowsFirstHop(windowsFirstHop, publicKey);
  const readIndex = (bytes, accepted, now) => readComponentChannel(bytes, { target, publicKey, channel, accepted, now });
  const readDocument = (base, object) => localRelease
    ? readFile(path.join(localRelease, object))
    : fetchReleaseDocument(base, object);
  const snapshots = path.join(root, "releases");
  const pointer = path.join(root, "current");
  const version = await readFile(pointer, "utf8").catch(error => {
    if (error.code !== "ENOENT") throw error;
    return null;
  });
  async function readSnapshot(version) {
    if (!versionPath.test(version)) throw new Error("内网镜像发行版本记录无效");
    const directory = path.join(snapshots, version);
    const bytes = await readFile(path.join(directory, windows));
    // 频道过期时仍可服务完整安装包，客户端按真实时间拒绝过期索引。
    const win = readIndex(bytes, undefined, 0);
    if (win.version !== version) throw new Error("内网镜像与发行版本记录不一致");
    return { directory, win };
  }
  let current = version && await readSnapshot(version);
  let linuxIndex;

  async function serveLocalNpm(request, object) {
    const filename = /^npm\/tarballs\/(backyard-[a-z\d.-]+\.tgz)$/.exec(object)?.[1];
    if (filename) {
      const file = Bun.file(path.join(localRelease, "npm/linux-x64", filename));
      if (await file.exists()) return new Response(request.method === "HEAD" ? null : file, { headers: {
        "Content-Length": String(file.size), "Content-Type": "application/octet-stream",
        "Cache-Control": "public, max-age=31536000, immutable",
      } });
      return new Response(null, { status: 404 });
    }
    let name;
    try { name = decodeURIComponent(object.slice("npm/".length)); }
    catch { return new Response(null, { status: 400 }); }
    if (!linuxIndex) return new Response("尚未镜像 Linux Insiders 版本", { status: 503 });
    const metadata = Bun.file(path.join(localRelease, "npm", `${linuxIndex.version}.json`));
    if (await metadata.exists()) {
      const records = await metadata.json();
      if (Object.hasOwn(records, name)) {
        const { dist, ...pkg } = records[name];
        const tarball = new URL(`/npm/tarballs/${dist.file}`, request.url).href;
        return Response.json({ name, "dist-tags": { latest: pkg.version },
          versions: { [pkg.version]: { ...pkg, dist: { tarball, integrity: dist.integrity } } },
        }, { headers: { "Cache-Control": "no-cache" } });
      }
    }
    return Response.json({ error: "包不在当前 Insiders 镜像中" }, { status: 404 });
  }

  async function syncLinux() {
    try {
      const bytes = await readDocument(upstream, linux);
      const next = readComponentChannel(bytes, { target: "linux-x64", channel, publicKey, accepted: linuxIndex });
      if (!(await Bun.file(path.join(localRelease, "npm", `${next.version}.json`)).exists())) {
        throw new Error(`Linux Insiders ${next.version} 缺少 npm 发行元数据`);
      }
      linuxIndex = next;
    } catch (error) {
      if (error.code !== "ENOENT" || linuxIndex) console.error("刷新 Linux Insiders 镜像失败", error);
    }
  }

  async function sync() {
    if (linux) await syncLinux();
    const winBytes = await readDocument(upstream, localRelease ? windows : windowsChannelSourceObject(upstream, channel));
    const win = readIndex(winBytes, current?.win);
    if (current?.win.digest === win.digest) {
      await retireInstallers(win.version);
      return;
    }
    if (current && compareReleaseVersions(win.version, current.win.version) <= 0) {
      throw new Error("内网镜像拒绝回退或覆盖已公布的发行版本");
    }
    const base = pinnedComponentOrigin(upstream, win.version, win.channel);
    const directory = path.join(snapshots, win.version);
    const bytes = await readDocument(base, win.manifest);
    const { document } = readSignedObject(bytes, publicKey, win.manifest_sha256);
    const manifest = readComponentManifest(document, win.target, win.version, edition.id);
    for (const component of manifest.components) {
      const file = path.join(root, component.archive);
      try { await verifyComponentArchive(file, component); }
      catch (error) {
        if (error.code !== "ENOENT") throw error;
        await mkdir(path.dirname(file), { recursive: true });
        if (localRelease) {
          const temporary = file + "." + randomUUID();
          try {
            await copyFile(path.join(localRelease, component.archive), temporary);
            await verifyComponentArchive(temporary, component);
            await rename(temporary, file);
          } finally {
            await rm(temporary, { force: true });
          }
        } else {
          await fetchComponent(base, component, file);
        }
      }
    }
    const file = path.join(root, win.manifest);
    await mkdir(path.dirname(file), { recursive: true });
    await atomicWrite(file, bytes);
    const installer = installerName(win.version);
    const checksum = await readDocument(base, installer + ".sha256");
    const digest = /^([a-f\d]{64})(?:\s|$)/i.exec(checksum.toString("utf8"))?.[1].toLowerCase();
    if (!digest) throw new Error("完整安装包缺少有效的 SHA-256 校验文件");
    await mkdir(path.join(directory, path.dirname(windows)), { recursive: true });
    const installerBase = !localRelease && upstream.href === GITHUB_UPDATE_ORIGIN
      ? githubVersionOrigin(GITHUB_PRODUCT_REPOSITORY, win.version, win.channel)
      : base;
    await prepareInstaller(installerBase, path.join(directory, installer), digest, localRelease);
    await atomicWrite(path.join(directory, installer + ".sha256"), checksum);
    await atomicWrite(path.join(directory, windows), winBytes);
    await atomicWrite(pointer, win.version);
    current = { directory, win };
    await retireInstallers(win.version);
  }

  async function retireInstallers(version) {
    for (const entry of await readdir(snapshots, { withFileTypes: true })) {
      if (entry.isDirectory() && versionPath.test(entry.name) && compareReleaseVersions(entry.name, version) < 0) {
        await rm(path.join(snapshots, entry.name), { recursive: true });
      }
    }
  }

  const server = Bun.serve({ hostname: host, port, async fetch(request) {
    if (request.method !== "GET" && request.method !== "HEAD") return new Response(null, { status: 405 });
    const object = new URL(request.url).pathname.slice(1);
    if (!current) return new Response("尚未镜像任何发行版本", { status: 503 });
    if (localRelease && channel === "insiders" && object.startsWith("npm/")) return serveLocalNpm(request, object);
    const bridge = firstHop && Date.now() < firstHop.expires &&
      compareReleaseVersions(current.win.version, firstHop.version) >= 0 ? firstHop : undefined;
    if (bridge && object === firstHopIndex) {
      return new Response(request.method === "HEAD" ? null : bridge.index, { headers: {
        "Content-Length": String(bridge.index.byteLength), "Content-Type": "application/octet-stream", "Cache-Control": "no-cache",
      } });
    }
    let file, filename;
    if (object === windows) file = path.join(current.directory, object);
    else if (bridge?.files.has(object)) file = bridge.files.get(object);
    else if (immutableObject.test(object)) file = path.join(root, object);
    else if (object === "installers/latest.exe" || object === "installers/latest.exe.sha256") {
      filename = installerName(current.win.version) + (object.endsWith(".sha256") ? ".sha256" : "");
      file = path.join(current.directory, filename);
    }
    const bytes = file && Bun.file(file);
    return bytes && await bytes.exists()
      ? new Response(request.method === "HEAD" ? null : bytes, { headers: {
        "Content-Length": String(bytes.size), "Content-Type": "application/octet-stream",
        "Cache-Control": immutableObject.test(object) || bridge?.files.has(object)
          ? "public, max-age=31536000, immutable" : "no-cache",
        ...(filename && { "Content-Disposition": `attachment; filename="${filename}"` }),
      } })
      : new Response(null, { status: 404 });
  } });
  let refresh;
  try { await sync(); }
  catch (error) {
    if (!current) {
      await server.stop(true);
      throw error;
    }
    console.error("刷新内网更新镜像失败，当前提供版本", current.win.version, error);
  }
  const timer = setInterval(() => {
    refresh ??= sync().catch(error => console.error("刷新内网更新镜像失败", error)).finally(() => { refresh = undefined; });
  }, 5 * 60_000);
  return { url: server.url, async stop() {
    clearInterval(timer);
    await server.stop(true);
    await refresh;
  } };
}

if (import.meta.main) {
  const project = process.cwd();
  assertReleaseSource(project);
  const port = Number(process.env.BACKYARD_UPDATE_MIRROR_PORT);
  if (!Number.isInteger(port) || port < 1 || port > 65535) throw new Error("请在镜像的 out/update-mirror/.env 中设置 BACKYARD_UPDATE_MIRROR_PORT");
  const publicKey = process.env.BACKYARD_COMPONENT_PUBLIC_KEY;
  if (!publicKey) throw new Error("请在镜像的 out/update-mirror/.env 中设置原发行公钥 BACKYARD_COMPONENT_PUBLIC_KEY");
  const localRelease = process.env.BACKYARD_UPDATE_MIRROR_LOCAL_RELEASE;
  const windowsFirstHop = process.env.BACKYARD_UPDATE_MIRROR_WINDOWS_FIRST_HOP;
  const channel = process.env.BACKYARD_UPDATE_MIRROR_CHANNEL?.trim() || "stable";
  if (channel !== "stable" && !localRelease) throw new Error("测试渠道需要设置 BACKYARD_UPDATE_MIRROR_LOCAL_RELEASE");
  const mirror = await serveUpdateMirror({
    root: path.join(project, "out", channel === "insiders" ? "update-mirror-insiders" : "update-mirror"),
    publicKey, host: "0.0.0.0", port, channel,
    localRelease: localRelease ? path.resolve(project, localRelease) : undefined,
    windowsFirstHop: windowsFirstHop ? path.resolve(project, windowsFirstHop) : undefined,
  });
  console.log(`内网更新源 ${mirror.url}，Windows 完整安装包 ${new URL("installers/latest.exe", mirror.url)}`);
}
