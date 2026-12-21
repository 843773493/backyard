import { Lock, openLock } from "@lickle/lock";
import { existsSync, mkdirSync, mkdtempSync, readFileSync, readdirSync, rmSync } from "node:fs";
import path from "node:path";
import { linkArchive, readComponentReuse } from "../../../packaging/runtime/component-release.mjs";
import { atomicJson } from "../../launch/worktree/repository.mjs";

export async function openPackageCache(projectRoot, edition, target) {
  const root = path.join(projectRoot, "out/packaging/.component-cache", edition, target);
  mkdirSync(root, { recursive: true });
  const lock = await openLock(path.join(root, ".lock"), Lock.Exclusive, { timeout: 30_000 });
  try {
    const getSlot = (slot) => {
      const directory = path.join(root, slot);
      const pointer = path.join(directory, "current.json");
      const generation = existsSync(pointer) ? JSON.parse(readFileSync(pointer, "utf8")).generation : null;
      if (generation !== null && !/^build-[A-Za-z0-9]+$/.test(generation)) {
        throw new Error(`构建缓存代次无效: ${pointer}`);
      }
      if (existsSync(directory)) {
        for (const entry of readdirSync(directory, { withFileTypes: true })) {
          if (entry.isDirectory() && /^build-[A-Za-z0-9]+$/.test(entry.name) && entry.name !== generation) {
            rmSync(path.join(directory, entry.name), { recursive: true });
          }
        }
      }
      return {
        directory, pointer,
        components: generation === null ? null : path.join(directory, generation, "component-release"),
      };
    };
    return { runtime: getSlot("runtime"), desktop: getSlot("desktop"), close: () => lock.drop() };
  } catch (error) {
    await lock.drop();
    throw error;
  }
}

export async function rememberPackageComponents(slot, source, target, buildResultPath) {
  const release = await readComponentReuse(source, target);
  if (!release) return;
  const receipt = buildResultPath && JSON.parse(readFileSync(buildResultPath, "utf8"));
  const npmComponents = receipt?.npm_components ?? [];
  mkdirSync(slot.directory, { recursive: true });
  const stage = mkdtempSync(path.join(slot.directory, "build-"));
  const components = path.join(stage, "component-release");
  try {
    const { executor: _executor, ...manifest } = release.manifest;
    for (const archive of new Set(manifest.components.map(component => component.archive))) {
      const destination = path.join(components, archive);
      mkdirSync(path.dirname(destination), { recursive: true });
      await linkArchive(path.join(source, archive), destination);
    }
    atomicJson(path.join(components, "manifest.unsigned.json"), manifest);
    if (receipt) {
      const tarballs = path.join(stage, "tarballs");
      mkdirSync(tarballs);
      for (const { filename } of npmComponents) {
        if (!/^[a-zA-Z0-9._+-]+\.tgz$/.test(filename)) throw new Error(`无效的构建组件包名: ${filename}`);
        await linkArchive(path.join(path.dirname(buildResultPath), "tarballs", filename), path.join(tarballs, filename));
      }
      atomicJson(path.join(stage, "build-result.json"), { npm_components: npmComponents });
    }
    atomicJson(slot.pointer, { generation: path.basename(stage) });
  } catch (error) {
    rmSync(stage, { recursive: true, force: true });
    throw error;
  }
  if (slot.components) rmSync(path.dirname(slot.components), { recursive: true, force: true });
}
