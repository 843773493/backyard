import { randomUUID } from "node:crypto";
import { link, lstat, mkdir, readdir, readlink, realpath, rename, symlink } from "node:fs/promises";
import path from "node:path";
import { componentMatches } from "./component-files.mjs";

// 仅挂接完整的独立目录。解释器、稳定入口和 Electron 相邻文件保留实际版本路径。
export function independentRoot(component) {
  if (["python-dependencies", "chromium", "workbench"].includes(component.id) && component.paths.length === 1) {
    return component.paths[0];
  }
}

export function componentKey(target, component) {
  return [target, component.id, component.layout, component.content_sha256].join("-");
}

export async function directDirectory(root, relative) {
  const location = path.join(root, relative);
  if (!relative || relative.startsWith("..") || path.isAbsolute(relative)) throw new Error(`组件目录越界：${location}`);
  if (!(await lstat(location)).isDirectory() || path.relative(await realpath(root), await realpath(location)) !== relative) {
    throw new Error(`组件路径被重定向：${location}`);
  }
  return location;
}

async function attach(source, destination, published = destination) {
  await mkdir(path.dirname(destination), { recursive: true });
  // Windows 只创建受管的本机目录联接，普通用户无需符号链接权限。
  if (process.platform === "win32") await symlink(source, destination, "junction");
  else await symlink(path.relative(path.dirname(published), source), destination, "dir");
}

// Windows 独立根从暂存移出一次。损坏重装使用新对象，绝不覆盖另一代仍引用的内容。
export async function publishWindowsRoot(root, stage, component, versionRoot = stage, created) {
  const entry = independentRoot(component);
  if (!entry) return;
  await mkdir(path.join(root, "components"), { recursive: true });
  const store = await directDirectory(root, "components");
  const object = path.join(store, component.content_sha256 + "-" + randomUUID());
  const source = path.join(stage, entry);
  if (!(await lstat(source)).isDirectory()) throw new Error(`组件不是独立目录：${entry}`);
  await rename(source, object);
  created?.push(object);
  await attach(object, source, path.join(versionRoot, entry));
}

export async function referencedRoot(root, versionRoot, component, target) {
  const entry = independentRoot(component);
  const store = await directDirectory(root, "components");
  const parent = await directDirectory(root, path.relative(root, path.dirname(path.join(versionRoot, entry))));
  const file = path.join(parent, path.basename(entry));
  const destination = path.resolve(parent, await readlink(file));
  const relative = path.relative(store, destination);
  const key = relative.split(path.sep)[0];
  const valid = target === "windows-x64"
    ? relative === key && key.startsWith(component.content_sha256 + "-") && /^[a-f0-9]{64}-[a-f0-9-]{36}$/.test(key)
    : relative === path.join(key, "payload", entry) && key.startsWith(componentKey(target, component) + "-") && /^[a-f0-9-]{36}$/.test(key.slice(componentKey(target, component).length + 1));
  if (!valid) throw new Error(`组件目录引用越界：${file}`);
  await directDirectory(store, relative);
  return destination;
}

export async function installedComponentMatches(root, versionRoot, component, target, signal) {
  try {
    const entry = independentRoot(component);
    if (entry) {
      const directory = await referencedRoot(root, versionRoot, component, target);
      return componentMatches(versionRoot, component, target, signal, directory);
    }
    await checkParents(root, versionRoot, component);
    return componentMatches(versionRoot, component, target, signal);
  } catch (error) {
    if (["ENOENT", "ENOTDIR", "EINVAL"].includes(error.code)) return false;
    throw error;
  }
}

async function checkParents(root, source, component) {
  const parents = new Set(component.paths.map(name => path.dirname(path.join(source, name))));
  for (const parent of parents) await directDirectory(root, path.relative(root, parent));
}

async function linkAdjacent(source, destination) {
  const type = await lstat(source);
  if (type.isDirectory()) {
    await mkdir(destination, { recursive: true });
    for (const name of await readdir(source)) {
      await linkAdjacent(path.join(source, name), path.join(destination, name));
    }
  } else if (type.isSymbolicLink()) {
    await symlink(await readlink(source), destination);
  } else {
    await link(source, destination);
  }
}

export async function assembleComponent(root, source, stage, component, target, published = stage) {
  const entry = independentRoot(component);
  if (entry) {
    const directory = target === "windows-x64" ? await referencedRoot(root, source, component, target)
      : await directDirectory(root, path.relative(root, path.join(source, entry)));
    await attach(directory, path.join(stage, entry), path.join(published, entry));
    return;
  }
  await checkParents(root, source, component);
  for (const name of component.paths) {
    const file = path.join(stage, name);
    await mkdir(path.dirname(file), { recursive: true });
    await linkAdjacent(path.join(source, name), file);
  }
}
