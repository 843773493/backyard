import { createHash, randomUUID } from "node:crypto";
import fs from "node:fs";
import { get as httpGet } from "node:http";
import { Agent as HttpsAgent, get as httpsGet } from "node:https";
import path from "node:path";
import { createGunzip } from "node:zlib";
import { Transform, Writable } from "node:stream";
import { pipeline } from "node:stream/promises";
import { Parser } from "tar";
import { componentAssetUrl, componentPath, componentTargets, GITHUB_UPDATE_ORIGIN } from "./component-manifest.mjs";

// Electron 将 app.asar 映射成虚拟目录。组件摘要按打包时的物理文件计算。
const disk = process.versions.electron ? process.getBuiltinModule("original-fs") : fs;
const { createReadStream, createWriteStream } = disk;
const { lstat, mkdir, readdir, readlink, rename, rm } = disk.promises;
const githubPagesOrigin = new URL(GITHUB_UPDATE_ORIGIN).origin;
let githubAgent;

function owns(paths, entry) {
  return paths.some((root) => entry === root || entry.startsWith(root + "/"));
}

function checkLink(paths, entry, link) {
  const resolved = path.posix.normalize(path.posix.join(path.posix.dirname(entry), link));
  if (link.startsWith("/") || /[\\:\x00-\x1f]/.test(link) || !owns(paths, resolved)) {
    throw new Error(`组件链接越界: ${entry} → ${link}`);
  }
}

export async function sha256File(file, signal) {
  const hash = createHash("sha256");
  for await (const bytes of createReadStream(file, { signal })) hash.update(bytes);
  return hash.digest("hex");
}

function componentRow(entry, type, executable, content) {
  return JSON.stringify([entry, type, executable, content]) + "\n";
}

export async function inspectComponent(root, paths, target, { signal, directory, collectStats = true } = {}) {
  const windows = componentTargets[target]?.os === "win32";
  const hash = createHash("sha256");
  const stats = new Map();
  const seen = new Set();
  let bytes = 0;
  async function inspect(entry) {
    signal?.throwIfAborted();
    componentPath(entry, target);
    const identity = windows ? entry.toLowerCase() : entry;
    if (seen.has(identity)) throw new Error(`组件路径重复: ${entry}`);
    seen.add(identity);
    const absolute = directory ? path.join(directory, entry.slice(paths[0].length)) : path.join(root, entry);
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
      content = stat.size <= 64 * 1024
        ? createHash("sha256").update(await disk.promises.readFile(absolute, { signal })).digest("hex")
        : await sha256File(absolute, signal);
    }
    return { entry, absolute, stat, row: componentRow(entry, type, executable, content) };
  }
  // 同层限量并行读取，按原来的深度优先顺序计算摘要和生成归档目录。
  async function visit(entries) {
    for (let i = 0; i < entries.length; i += 8) {
      const batch = await Promise.allSettled(entries.slice(i, i + 8).map(inspect));
      for (const result of batch) {
        if (result.status === "rejected") throw result.reason;
        const { entry, absolute, stat, row } = result.value;
        if (collectStats) stats.set(absolute, stat);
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

export async function componentMatches(root, component, target, signal, directory) {
  try {
    const actual = await inspectComponent(root, component.paths, target, { signal, directory, collectStats: false });
    return actual.digest === component.content_sha256 && actual.bytes === component.content_bytes;
  } catch (error) {
    if (error.code === "ENOENT" || error.code === "ENOTDIR") return false;
    throw error;
  }
}

export async function verifyComponentArchive(file, component, signal) {
  const stat = await lstat(file);
  if (!stat.isFile() || stat.size !== component.archive_bytes || await sha256File(file, signal) !== component.archive_sha256) {
    throw new Error(`组件归档大小或 SHA-256 不匹配: ${component.id}`);
  }
}

export async function readReleaseResponse(url, signal) {
  // Electron 内置 Undici 在 Connection: close 的组件响应上可能触发
  // Parser.finish 断言。原生 IncomingMessage 直接接入 Node 流。
  const github = url.protocol === "https:" && (url.hostname === "github.com" || url.origin === githubPagesOrigin);
  const agent = github ? (githubAgent ??= new HttpsAgent({ proxyEnv: process.env })) : undefined;
  for (let redirects = 0; ; redirects++) {
    const get = url.protocol === "https:" ? httpsGet : httpGet;
    const response = await new Promise((resolve, reject) => {
      get(url, { agent, signal, headers: { "Accept-Encoding": "identity" } }, resolve).once("error", reject);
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
function archiveVerifier(component, onBytes) {
  const hash = createHash("sha256");
  let size = 0;
  return new Transform({
    transform(bytes, _encoding, callback) {
      size += bytes.length;
      if (size > component.archive_bytes) return callback(new Error(`组件归档超出清单大小: ${component.id}`));
      hash.update(bytes);
      onBytes?.(bytes.length);
      callback(null, bytes);
    },
    flush(callback) {
      if (size !== component.archive_bytes || hash.digest("hex") !== component.archive_sha256) {
        callback(new Error(`组件归档大小或 SHA-256 不匹配: ${component.id}`));
      } else callback();
    },
  });
}

export async function writeVerifiedComponentArchive(source, file, component, { signal, onBytes } = {}) {
  await pipeline(source, archiveVerifier(component, onBytes), createWriteStream(file, { flags: "wx", mode: 0o600 }), { signal });
  signal?.throwIfAborted();
  return component.archive_bytes;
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

// 安装 worker 用固定大小的块驱动同步解包器，一次只有一个文件在写入。
// 归档、文件内容和目录摘要分别校验，所有校验通过前只能写入私有暂存。
export async function extractComponent(files, root, component, target, onProgress, signal) {
  const windows = componentTargets[target]?.os === "win32";
  root = path.resolve(root);
  await mkdir(root, { recursive: true, mode: 0o700 });
  if (!(await lstat(root)).isDirectory()) throw new Error("解包暂存目录不能重定向");
  const rows = new Map();
  const seen = new Set();
  let size = 0;
  // 仅向私有空暂存写入。延后创建链接，使后续条目无法沿归档自己的链接写到外部。
  const links = [];
  const directories = new Set([root]);
  function directory(folder) {
    if (directories.has(folder)) return;
    directory(path.dirname(folder));
    try { disk.mkdirSync(folder, { mode: 0o755 }); }
    catch (error) {
      if (error.code !== "EEXIST" || !disk.lstatSync(folder).isDirectory()) throw error;
    }
    directories.add(folder);
  }
  let fd;
  const unpack = new Parser({ strict: true });
  unpack.on("entry", header => {
    const relative = componentPath(header.path.replace(/\/$/, ""), target);
    const identity = windows ? relative.toLowerCase() : relative;
    if (!owns(component.paths, relative) || seen.has(identity)) {
      throw new Error(`组件归档路径重复或越界: ${header.path}`);
    }
    seen.add(identity);
    size += header.size;
    if (size > component.content_bytes) throw new Error(`组件解包超出清单大小: ${component.id}`);
    const executable = !windows && Boolean(header.mode & 0o111);
    const file = path.join(root, relative);
    directory(path.dirname(file));
    if (header.type === "SymbolicLink" && !windows) {
      checkLink(component.paths, relative, header.linkpath);
      links.push([file, header.linkpath]);
      rows.set(relative, componentRow(relative, "link", true, header.linkpath));
    } else if (header.type === "Directory") {
      if (!windows && !executable) throw new Error(`组件目录缺少执行权限: ${relative}`);
      directory(file);
      rows.set(relative, componentRow(relative, "directory", executable, null));
    } else if (header.type === "File") {
      const hash = createHash("sha256");
      fd = disk.openSync(file, "wx", executable ? 0o755 : 0o644);
      header.on("data", chunk => {
        // writeFileSync 针对已打开的描述符处理短写。只有成功写入的块参与摘要。
        disk.writeFileSync(fd, chunk);
        hash.update(chunk);
      });
      header.on("end", () => {
        const handle = fd;
        fd = undefined;
        disk.closeSync(handle);
        rows.set(relative, componentRow(relative, "file", executable, hash.digest("hex")));
      });
    } else throw new Error(`组件归档条目类型无效: ${relative} (${header.type})`);
    if (seen.size % 1000 === 0) onProgress?.(seen.size);
    header.resume();
  });
  async function* parts() {
    for (const file of Array.isArray(files) ? files : [files]) {
      if (!(await lstat(file)).isFile()) throw new Error(`组件归档不是普通文件: ${file}`);
      yield* createReadStream(file);
    }
  }
  try {
    await pipeline(parts(), archiveVerifier(component), createGunzip(), new Writable({
      write(chunk, _encoding, done) {
        try { unpack.write(chunk); }
        catch (error) { return done(error); }
        done();
      },
      final(done) {
        try { unpack.end(); }
        catch (error) { return done(error); }
        done();
      },
    }), { signal });
  } finally {
    if (fd !== undefined) disk.closeSync(fd);
  }
  onProgress?.(seen.size);
  // 构建端按清单根排序，再按各层文件名深度优先遍历。归档顺序不参与身份。
  const digest = createHash("sha256");
  const children = new Map();
  const roots = new Set(component.paths);
  for (const name of rows.keys()) {
    if (roots.has(name)) continue;
    const parent = path.posix.dirname(name);
    if (!children.has(parent)) children.set(parent, []);
    children.get(parent).push(name);
  }
  function visit(name) {
    if (!rows.has(name)) throw new Error(`组件归档缺少内容: ${name}`);
    digest.update(rows.get(name));
    rows.delete(name);
    for (const child of (children.get(name) ?? []).sort()) visit(child);
  }
  for (const entry of [...roots].sort()) visit(entry);
  if (rows.size || size !== component.content_bytes || digest.digest("hex") !== component.content_sha256) {
    throw new Error(`解包后组件内容不匹配: ${component.id}`);
  }
  for (const [file, link] of links) disk.symlinkSync(link, file);
}
