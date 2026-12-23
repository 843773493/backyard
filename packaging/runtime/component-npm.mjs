import { createReadStream, createWriteStream } from "node:fs";
import { generateKeyPairSync } from "node:crypto";
import { copyFile, mkdir, readdir, readFile, rm, writeFile } from "node:fs/promises";
import path from "node:path";
import { pipeline } from "node:stream/promises";
import crossSpawn from "cross-spawn";
import { componentChannelObject } from "../../packages/launcher/src/configuration/component-manifest.mjs";
import { sha256File } from "../../packages/launcher/src/configuration/component-files.mjs";
import {
  npmComponentArchive, npmComponentPackages, npmComponentPartBytes, npmRuntimePackage, npmSignedChannel, npmSignedManifest,
} from "../../packages/launcher/src/configuration/npm-component-packages.mjs";
import { linkArchive, publishComponentRelease } from "./component-release.mjs";

async function readNpmComponentReceipt(buildResultPath) {
  const text = await readFile(buildResultPath, "utf8").catch(error => {
    if (error.code !== "ENOENT") throw error;
  });
  if (!text) return new Map();
  let receipt;
  try {
    receipt = JSON.parse(text);
  } catch (error) {
    if (!(error instanceof SyntaxError)) throw error;
    console.warn(`[package:npm] 上次构建回执不可读，重新封装组件：${buildResultPath}`);
  }
  const components = receipt?.npm_components;
  const tarballs = path.join(path.dirname(buildResultPath), "tarballs");
  return new Map(Array.isArray(components) ? components.filter(entry => typeof entry?.filename === "string").map(entry => [
    entry.filename, { sha256: entry.sha256, file: path.join(tarballs, entry.filename) },
  ]) : []);
}

export async function readPreviousNpmComponents(buildResultPath, previousComponents) {
  const current = await readNpmComponentReceipt(buildResultPath);
  if (!previousComponents) return current;
  const cached = await readNpmComponentReceipt(path.join(path.dirname(previousComponents), "build-result.json"));
  return new Map([...cached, ...current]);
}

async function stageComponentNpmPackage({ projectRoot, directory, storage, signed, channel, previous, destination }) {
  const { manifest, digest, publicKey } = signed;
  if (manifest.product !== "runtime") throw new Error("桌面更新清单不能作为 npm 后台运行时");
  const descriptor = {
    target: manifest.target, version: manifest.version,
    manifest_sha256: digest, public_key: publicKey, ...(channel && { channel }),
    ...(manifest.edition && { edition: manifest.edition }),
  };
  const platform = { os: [manifest.os], cpu: [manifest.arch], ...(manifest.os === "linux" && { libc: ["glibc"] }) };
  const componentParts = [];
  const dependencies = { "@lickle/lock": "0.0.1", tar: "7.5.22" };
  for (const component of manifest.components) {
    const parts = npmComponentPackages(manifest.target, component, manifest.edition);
    for (const [index, { name, version }] of parts.entries()) {
      dependencies[name] = version;
      // npm 组件版本包含原归档摘要。沿用上次构建回执中同名外层包的完整摘要。
      const filename = `${name.slice(1).replace("/", "-")}-${version}.tgz`;
      const file = path.join(destination, filename);
      const candidate = previous?.get(filename);
      if (candidate?.sha256) {
        const actual = await sha256File(file).catch(error => {
          if (error.code !== "ENOENT") throw error;
        });
        if (actual === candidate.sha256) {
          componentParts.push({ file, sha256: actual });
          continue;
        }
        if (candidate.file !== file) {
          const cached = await sha256File(candidate.file).catch(error => {
            if (error.code !== "ENOENT") throw error;
          });
          if (cached === candidate.sha256) {
            if (actual) await rm(file);
            await linkArchive(candidate.file, file);
            componentParts.push({ file, sha256: cached });
            continue;
          }
        }
        if (actual) console.error(`[package:npm] 本地组件包摘要变化，将重新封装 ${filename}`);
      }
      // 重新封装前释放旧文件名，避免覆盖从构建缓存硬链接的内容。
      await rm(file, { force: true });
      const root = path.join(directory, name.split("/")[1]);
      await mkdir(root, { recursive: true });
      await writeFile(path.join(root, "package.json"), JSON.stringify({
        name, version, ...platform, files: [npmComponentArchive],
        exports: { ["./" + npmComponentArchive]: "./" + npmComponentArchive },
      }, null, 2) + "\n");
      const archive = path.join(storage, component.archive);
      const output = path.join(root, npmComponentArchive);
      if (parts.length === 1) {
        await linkArchive(archive, output);
      } else {
        const start = index * npmComponentPartBytes;
        const end = Math.min(start + npmComponentPartBytes, component.archive_bytes) - 1;
        await pipeline(createReadStream(archive, { start, end }), createWriteStream(output));
      }
      componentParts.push({ root });
    }
  }
  const source = path.join(projectRoot, "packages/launcher/src/configuration");
  const root = path.join(directory, manifest.target);
  await mkdir(root, { recursive: true });
  const packageJson = {
    name: npmRuntimePackage(manifest.target, manifest.edition),
    description: `Backyard runtime for ${manifest.target}`,
    version: manifest.version, type: "module", license: "MIT",
    ...platform, dependencies,
    exports: { "./component-release.json": "./component-release.json" },
    scripts: { postinstall: "node prepare-npm-runtime.mjs" },
    files: ["component-release.json", "component-*.mjs", "installation-selection.mjs", "npm-component-packages.mjs", "product-edition.mjs", "prepare-npm-runtime.mjs",
      npmSignedManifest, ...(channel ? [npmSignedChannel] : [])],
  };
  await Promise.all([
    copyFile(path.join(projectRoot, "LICENSE"), path.join(root, "LICENSE")),
    writeFile(path.join(root, "package.json"), JSON.stringify(packageJson, null, 2) + "\n"),
    writeFile(path.join(root, "component-release.json"), JSON.stringify(descriptor, null, 2) + "\n"),
    copyFile(path.join(storage, signed.object), path.join(root, npmSignedManifest)),
    ...(channel ? [copyFile(path.join(storage, componentChannelObject(manifest.target, channel)), path.join(root, npmSignedChannel))] : []),
    ...["manifest", "files", "installation"].map((file) =>
      copyFile(path.join(source, `component-${file}.mjs`), path.join(root, `component-${file}.mjs`))),
    copyFile(path.join(projectRoot, "scripts/install/prepare-npm-runtime.mjs"), path.join(root, "prepare-npm-runtime.mjs")),
    copyFile(path.join(source, "installation-selection.mjs"), path.join(root, "installation-selection.mjs")),
    copyFile(path.join(source, "npm-component-packages.mjs"), path.join(root, "npm-component-packages.mjs")),
    copyFile(path.join(source, "product-edition.mjs"), path.join(root, "product-edition.mjs")),
  ]);
  return { root, componentParts };
}

export async function packComponentNpmPackage(root, destination) {
  await mkdir(destination, { recursive: true });
  const { name, version } = JSON.parse(await readFile(path.join(root, "package.json"), "utf8"));
  const result = crossSpawn.sync("npm", ["pack", "--ignore-scripts", "--json", "--pack-destination", destination],
    { cwd: root, encoding: "utf8" });
  if (result.error) throw result.error;
  if (result.status !== 0) throw new Error(`npm 打包 ${name}@${version} 失败: ${result.stderr}`);
  const [packed] = JSON.parse(result.stdout);
  if (packed.name !== name || packed.version !== version) throw new Error("npm 打包目标不一致");
  return path.join(destination, packed.filename);
}

export async function packRuntimeNpmPackages(options, destination) {
  const started = performance.now();
  await mkdir(destination, { recursive: true });
  const { root, componentParts } = await stageComponentNpmPackage({ ...options, destination });
  const componentTarballs = [];
  const reused = new Map();
  for (const component of componentParts) {
    const file = component.file ?? await packComponentNpmPackage(component.root, destination);
    componentTarballs.push(file);
    if (component.sha256) reused.set(file, component.sha256);
  }
  const platformTarball = await packComponentNpmPackage(root, destination);
  console.error(`[package:npm] reused=${reused.size} packed=${componentParts.length - reused.size} ms=${Math.round(performance.now() - started)}`);
  return { platformTarball, componentTarballs, reused };
}

export async function packLocalRuntimeNpmPackages({ projectRoot, source, stage, destination, launcherTarball, previous }) {
  const storage = path.join(stage, "signed");
  const { privateKey } = generateKeyPairSync("ed25519");
  const signed = await publishComponentRelease({
    source, destination: storage, privateKey: privateKey.export({ type: "pkcs8", format: "pem" }),
  });
  const { platformTarball, componentTarballs, reused } = await packRuntimeNpmPackages({
    projectRoot, signed, storage, directory: path.join(stage, "packages"), previous,
  }, destination);
  const npmComponents = await Promise.all(componentTarballs.map(async file => ({
    filename: path.basename(file), sha256: reused.get(file) ?? await sha256File(file),
  })));
  const npmTarballs = [launcherTarball, platformTarball, ...componentTarballs];
  const keep = new Set(npmTarballs.map(file => path.basename(file)));
  for (const name of await readdir(destination)) {
    if (name.endsWith(".tgz") && !keep.has(name)) await rm(path.join(destination, name), { force: true });
  }
  return { platformTarball, npmComponents, npmTarballs };
}
