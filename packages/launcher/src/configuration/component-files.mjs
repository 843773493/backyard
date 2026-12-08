import { createHash, randomUUID } from "node:crypto";
import { createReadStream, createWriteStream } from "node:fs";
import { lstat, mkdir, readdir, readlink, rename, rm } from "node:fs/promises";
import path from "node:path";
import { Readable, Transform } from "node:stream";
import { pipeline } from "node:stream/promises";
import { x as extractTar } from "tar";
import { componentPath } from "./component-manifest.mjs";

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
  const hash = createHash("sha256");
  const stats = new Map();
  const seen = new Set();
  let bytes = 0;
  async function visit(entry) {
    componentPath(entry, target);
    const identity = target === "windows-x64" ? entry.toLowerCase() : entry;
    if (seen.has(identity)) throw new Error(`组件路径重复: ${entry}`);
    seen.add(identity);
    const absolute = path.join(root, entry);
    const stat = await lstat(absolute);
    const type = stat.isDirectory() ? "directory" : stat.isFile() ? "file" : stat.isSymbolicLink() ? "link" : null;
    if (!type || (target === "windows-x64" && type === "link")) throw new Error(`组件文件类型无效: ${entry}`);
    const executable = target !== "windows-x64" && Boolean(stat.mode & 0o111);
    // 发行文件只保留需要的执行位，避免构建机权限及硬链接改变归档。
    stat.mode = (stat.mode & ~0o7777) | (type !== "file" || executable ? 0o755 : 0o644);
    stat.nlink = 1;
    stats.set(absolute, stat);
    let content = null;
    if (type === "link") {
      content = await readlink(absolute);
      checkLink(paths, entry, content);
    } else if (type === "file") {
      bytes += stat.size;
      content = await sha256File(absolute);
    }
    hash.update(JSON.stringify([entry, type, executable, content]) + "\n");
    if (type === "directory") {
      for (const name of (await readdir(absolute)).sort()) await visit(`${entry}/${name}`);
    }
  }
  for (const entry of [...paths].sort()) await visit(entry);
  return { digest: hash.digest("hex"), bytes, stats };
}

export async function verifyComponentArchive(file, component) {
  const stat = await lstat(file);
  if (!stat.isFile() || stat.size !== component.archive_bytes || await sha256File(file) !== component.archive_sha256) {
    throw new Error(`组件归档大小或 SHA-256 不匹配: ${component.id}`);
  }
}

export async function fetchReleaseDocument(base, object, signal) {
  const controller = new AbortController();
  try {
    const response = await fetch(new URL(object, base), {
      redirect: "error",
      signal: AbortSignal.any([controller.signal, AbortSignal.timeout(30_000), ...(signal ? [signal] : [])]),
    });
    if (!response.ok || !response.body) throw new Error(`下载发行清单失败: HTTP ${response.status} (${object})`);
    const chunks = [];
    let size = 0;
    for await (const chunk of response.body) {
      size += chunk.length;
      if (size > 256 * 1024) throw new Error(`发行清单超过 256 KiB: ${object}`);
      chunks.push(chunk);
    }
    return Buffer.concat(chunks, size);
  } finally {
    controller.abort();
  }
}

export async function fetchComponent(base, component, file, { signal, onBytes } = {}) {
  const part = `${file}.${randomUUID()}.part`;
  const hash = createHash("sha256");
  let size = 0;
  const output = new Transform({
    transform(bytes, _encoding, callback) {
      size += bytes.length;
      if (size > component.archive_bytes) return callback(new Error(`组件下载超出清单大小: ${component.id}`));
      hash.update(bytes);
      onBytes?.(bytes.length);
      callback(null, bytes);
    },
  });
  const controller = new AbortController();
  try {
    const response = await fetch(new URL(component.archive, base), {
      redirect: "error",
      signal: AbortSignal.any([controller.signal, AbortSignal.timeout(15 * 60 * 1000), ...(signal ? [signal] : [])]),
    });
    if (!response.ok || !response.body) throw new Error(`下载组件 ${component.id} 失败: HTTP ${response.status}`);
    await pipeline(Readable.fromWeb(response.body), output, createWriteStream(part, { flags: "wx", mode: 0o600 }));
    if (size !== component.archive_bytes || hash.digest("hex") !== component.archive_sha256) {
      throw new Error(`下载组件大小或 SHA-256 不匹配: ${component.id}`);
    }
    await rename(part, file);
    return size;
  } finally {
    controller.abort();
    await rm(part, { force: true });
  }
}

// root 必须是安装方创建且当前没有别的写入方的暂存目录。
export async function extractComponent(file, root, component, target) {
  await mkdir(root, { recursive: true, mode: 0o700 });
  const seen = new Set();
  let size = 0;
  let invalid;
  await extractTar({
    file, cwd: root, strict: true, preserveOwner: false, umask: 0,
    filter(entry, header) {
      try {
        const relative = componentPath(entry.replace(/\/$/, ""), target);
        const identity = target === "windows-x64" ? relative.toLowerCase() : relative;
        if (!owns(component.paths, relative) || seen.has(identity)) {
          throw new Error(`组件归档路径重复或越界: ${entry}`);
        }
        seen.add(identity);
        if (header.type === "SymbolicLink" && target !== "windows-x64") {
          checkLink(component.paths, relative, header.linkpath);
        } else if (header.type !== "Directory" && header.type !== "File") {
          throw new Error(`组件归档条目类型无效: ${entry} (${header.type})`);
        }
        size += header.size;
        if (size > component.content_bytes) throw new Error(`组件解包超出清单大小: ${component.id}`);
        return true;
      } catch (error) {
        invalid ??= error;
        return false;
      }
    },
  });
  if (invalid) throw invalid;
  const actual = await inspectComponent(root, component.paths, target);
  if (actual.bytes !== component.content_bytes || actual.digest !== component.content_sha256) {
    throw new Error(`解包后组件内容不匹配: ${component.id}`);
  }
}
