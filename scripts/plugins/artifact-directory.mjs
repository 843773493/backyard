import { createHash } from "node:crypto";
import { createWriteStream, readdirSync, readFileSync, writeFileSync } from "node:fs";
import path from "node:path";
import { finished } from "node:stream/promises";
import yazl from "yazl";
import { parse } from "jsonc-parser";

export function pluginFiles(root, directory = root) {
  return readdirSync(directory, { withFileTypes: true }).flatMap(entry => {
    const file = path.join(directory, entry.name);
    const relative = path.relative(root, file).split(path.sep).join("/");
    if (entry.isSymbolicLink()) throw new Error(`插件制品不能包含符号链接: ${relative}`);
    return entry.isDirectory() ? pluginFiles(root, file) : [[file, relative]];
  }).sort((left, right) => Buffer.compare(Buffer.from(left[1]), Buffer.from(right[1])));
}

// 与安装 owner 的原目录摘要合同一致：有序 UTF-8 路径和正文均带 uint64 长度。
export function pluginDirectoryDigest(root, ignored = []) {
  const hash = createHash("sha256");
  const length = value => { const bytes = Buffer.alloc(8); bytes.writeBigUInt64BE(BigInt(value)); return bytes; };
  for (const [file, relative] of pluginFiles(root)) {
    if (ignored.includes(relative)) continue;
    const name = Buffer.from(relative);
    const content = readFileSync(file);
    hash.update(length(name.length)).update(name).update(length(content.length)).update(content);
  }
  return hash.digest("hex");
}

export async function archivePluginDirectory(directory, output, { bundled = false } = {}) {
  const manifestPath = path.join(directory, "plugin.jsonc");
  const manifest = parse(readFileSync(manifestPath, "utf8"));
  if (bundled) {
    // 完整组装后的字节包括 SDK、原生模块、锁、目标运行时和资源；与应用发版号无关。
    const separator = manifest.version.includes("+") ? "." : "+";
    // 128 位内容标识足够区分制品，同时给 Windows 的包内路径留出空间。
    manifest.version += separator + "bundle." + pluginDirectoryDigest(directory).slice(0, 32);
    writeFileSync(manifestPath, JSON.stringify(manifest, null, 2) + "\n");
  }
  const zip = new yazl.ZipFile();
  // yazl 的 DOS 时间使用本地字段；内置包只写 DOS 时间，跨时区也得到同一份 ZIP。
  const mtime = bundled ? new Date(2000, 0, 1) : new Date("2000-01-01T00:00:00Z");
  for (const [file, relative] of pluginFiles(directory)) {
    // Gateway 解包不继承归档权限；内置制品的 ZIP 不随打包机 umask 变化。
    zip.addFile(file, relative, { compress: true, mtime, ...(bundled ? { mode: 0o100644, forceDosTimestamp: true } : {}) });
  }
  const stream = createWriteStream(output, { flags: "wx" });
  const closed = finished(stream);
  zip.outputStream.pipe(stream);
  zip.end();
  await closed;
  return { package_id: manifest.package_id, package_version: manifest.version };
}
