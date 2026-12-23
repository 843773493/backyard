import { createHash, randomUUID } from "node:crypto";
import fs from "node:fs";
import { get as httpGet } from "node:http";
import { get as httpsGet } from "node:https";
import path from "node:path";
import { Transform } from "node:stream";
import { pipeline } from "node:stream/promises";
import { x as extractTar } from "tar";
import { componentAssetUrl, componentPath, componentTargets } from "./component-manifest.mjs";

// Electron 将 app.asar 映射成虚拟目录。组件摘要按打包时的物理文件计算。
const disk = process.versions.electron ? process.getBuiltinModule("original-fs") : fs;
const { createReadStream, createWriteStream } = disk;
const { lstat, mkdir, readdir, readlink, rename, rm } = disk.promises;

function owns(paths, entry) {
  return paths.some((root) => entry === root || entry.startsWith(root + "/"));
}

function checkLink(paths, entry, link) {
  const resolved = path.posix.normalize(path.posix.join(path.posix.dirname(entry), link));
  if (link.startsWith("/") || /[\\:\x00-\x1f]/.test(link) || !owns(paths, resolved)) {
    throw new Error(`组件链接越界: ${entry} → ${link}`);
  }
}

export async function sha256File(file) {
  const hash = createHash("sha256");
  for await (const bytes of createReadStream(file)) hash.update(bytes);
  return hash.digest("hex");
}

export async function inspectComponent(root, paths, target) {
  const windows = componentTargets[target]?.os === "win32";
  const hash = createHash("sha256");
  const stats = new Map();
  const seen = new Set();
  let bytes = 0;
  async function inspect(entry) {
    componentPath(entry, target);
    const identity = windows ? entry.toLowerCase() : entry;
    if (seen.has(identity)) throw new Error(`组件路径重复: ${entry}`);
    seen.add(identity);
    const absolute = path.join(root, entry);
    const stat = await lstat(absolute);
    const type = stat.isDirectory() ? "directory" : stat.isFile() ? "file" : stat.isSymbolicLink() ? "link" : null;
    if (!type || (windows && type === "link")) throw new Error(`组件文件类型无效: ${entry}`);
    const executable = !windows && Boolean(stat.mode & 0o111);
    // 发行文件只保留需要的执行位，避免构建机权限及硬链接改变归档。
    stat.mode = (stat.mode & ~0o7777) | (type !== "file" || executable ? 0o755 : 0o644);
    stat.nlink = 1;
    let content = null;
    if (type === "link") {
      content = await readlink(absolute);
      checkLink(paths, entry, content);
    } else if (type === "file") {
      bytes += stat.size;
      content = await sha256File(absolute);
    }
    return { entry, absolute, stat, row: JSON.stringify([entry, type, executable, content]) + "\n" };
  }
  // 同层限量并行读取，按原来的深度优先顺序计算摘要和生成归档目录。
  async function visit(entries) {
    for (let i = 0; i < entries.length; i += 8) {
      const batch = await Promise.all(entries.slice(i, i + 8).map(inspect));
      for (const { entry, absolute, stat, row } of batch) {
        stats.set(absolute, stat);
        hash.update(row);
        if (stat.isDirectory()) {
          await visit((await readdir(absolute)).sort().map(name => `${entry}/${name}`));
        }
      }
    }
  }
  await visit([...paths].sort());
  return { digest: hash.digest("hex"), bytes, stats };
}

export async function verifyComponentArchive(file, component) {
  const stat = await lstat(file);
  if (!stat.isFile() || stat.size !== component.archive_bytes || await sha256File(file) !== component.archive_sha256) {
    throw new Error(`组件归档大小或 SHA-256 不匹配: ${component.id}`);
  }
}

export async function readReleaseResponse(url, signal) {
  // Electron 内置 Undici 在 Connection: close 的组件响应上可能触发
  // Parser.finish 断言。原生 IncomingMessage 直接接入 Node 流。
  for (let redirects = 0; ; redirects++) {
    const get = url.protocol === "https:" ? httpsGet : httpGet;
    const response = await new Promise((resolve, reject) => {
      get(url, { signal, headers: { "Accept-Encoding": "identity" } }, resolve).once("error", reject);
    });
    if (![301, 302, 303, 307, 308].includes(response.statusCode)) return response;
    response.destroy();
    if (redirects >= 5 || !response.headers.location) throw new Error("组件下载重定向无效或超出上限");
    const next = new URL(response.headers.location, url);
    if (next.username || next.password || (next.protocol !== "https:" &&
        !(url.protocol === "http:" && next.origin === url.origin))) {
      throw new Error("组件下载重定向必须保持同源 HTTP 或使用 HTTPS");
    }
    url = next;
  }
}

export async function fetchReleaseDocument(base, object, signal) {
  const timeout = AbortSignal.timeout(30_000);
  const response = await readReleaseResponse(componentAssetUrl(base, object), signal ? AbortSignal.any([signal, timeout]) : timeout);
  try {
    if (response.statusCode < 200 || response.statusCode >= 300) {
      throw new Error(`下载发行清单失败: HTTP ${response.statusCode} (${object})`);
    }
    const chunks = [];
    let size = 0;
    for await (const chunk of response) {
      size += chunk.length;
      if (size > 256 * 1024) throw new Error(`发行清单超过 256 KiB: ${object}`);
      chunks.push(chunk);
    }
    return Buffer.concat(chunks, size);
  } finally {
    response.destroy();
  }
}

// 调用方持有私有暂存路径，只有校验成功后才交给解包或发布。
export async function writeVerifiedComponentArchive(source, file, component, { signal, onBytes } = {}) {
  const hash = createHash("sha256");
  let size = 0;
  const output = new Transform({
    transform(bytes, _encoding, callback) {
      size += bytes.length;
      if (size > component.archive_bytes) return callback(new Error(`组件归档超出清单大小: ${component.id}`));
      hash.update(bytes);
      onBytes?.(bytes.length);
      callback(null, bytes);
    },
  });
  await pipeline(source, output, createWriteStream(file, { flags: "wx", mode: 0o600 }), { signal });
  signal?.throwIfAborted();
  if (size !== component.archive_bytes || hash.digest("hex") !== component.archive_sha256) {
    throw new Error(`组件归档大小或 SHA-256 不匹配: ${component.id}`);
  }
  return size;
}

export async function fetchComponent(base, component, file, { signal, onBytes } = {}) {
  const part = `${file}.${randomUUID()}.part`;
  const timeout = AbortSignal.timeout(15 * 60 * 1000);
  const transferSignal = signal ? AbortSignal.any([signal, timeout]) : timeout;
  const response = await readReleaseResponse(componentAssetUrl(base, component.archive), transferSignal);
  try {
    if (response.statusCode < 200 || response.statusCode >= 300) {
      throw new Error(`下载组件 ${component.id} 失败: HTTP ${response.statusCode}`);
    }
    const size = await writeVerifiedComponentArchive(response, part, component, { signal: transferSignal, onBytes });
    await rename(part, file);
    return size;
  } finally {
    response.destroy();
    await rm(part, { force: true });
  }
}

// root 必须是安装方创建且当前没有别的写入方的暂存目录。
export async function extractComponent(file, root, component, target, onProgress) {
  const windows = componentTargets[target]?.os === "win32";
  await mkdir(root, { recursive: true, mode: 0o700 });
  const seen = new Set();
  let size = 0;
  let invalid;
  await extractTar({
    file, cwd: root, strict: true, preserveOwner: false, umask: 0,
    filter(entry, header) {
      try {
        const relative = componentPath(entry.replace(/\/$/, ""), target);
        const identity = windows ? relative.toLowerCase() : relative;
        if (!owns(component.paths, relative) || seen.has(identity)) {
          throw new Error(`组件归档路径重复或越界: ${entry}`);
        }
        seen.add(identity);
        if (header.type === "SymbolicLink" && !windows) {
          checkLink(component.paths, relative, header.linkpath);
        } else if (header.type !== "Directory" && header.type !== "File") {
          throw new Error(`组件归档条目类型无效: ${entry} (${header.type})`);
        }
        size += header.size;
        if (seen.size % 1000 === 0) onProgress?.(seen.size);
        if (size > component.content_bytes) throw new Error(`组件解包超出清单大小: ${component.id}`);
        return true;
      } catch (error) {
        invalid ??= error;
        return false;
      }
    },
  });
  if (invalid) throw invalid;
  onProgress?.(seen.size);
  const actual = await inspectComponent(root, component.paths, target);
  if (actual.bytes !== component.content_bytes || actual.digest !== component.content_sha256) {
    throw new Error(`解包后组件内容不匹配: ${component.id}`);
  }
}
