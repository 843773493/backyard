import { constants, createReadStream, createWriteStream } from "node:fs";
import { generateKeyPairSync } from "node:crypto";
import { copyFile, mkdir, readFile, writeFile } from "node:fs/promises";
import path from "node:path";
import { pipeline } from "node:stream/promises";
import crossSpawn from "cross-spawn";
import { componentChannelObject } from "../../packages/launcher/src/configuration/component-manifest.mjs";
import {
  npmComponentArchive, npmComponentPackages, npmComponentPartBytes, npmRuntimePackage, npmSignedChannel, npmSignedManifest,
} from "../../packages/launcher/src/configuration/npm-component-packages.mjs";
import { publishComponentRelease } from "./component-release.mjs";

async function stageComponentNpmPackage({ projectRoot, directory, storage, signed, channel }) {
  const { manifest, digest, publicKey } = signed;
  if (manifest.product !== "runtime") throw new Error("桌面更新清单不能作为 npm 后台运行时");
  const descriptor = {
    target: manifest.target, version: manifest.version,
    manifest_sha256: digest, public_key: publicKey, ...(channel && { channel }),
    ...(manifest.edition && { edition: manifest.edition }),
  };
  const platform = { os: [manifest.os], cpu: [manifest.arch], ...(manifest.os === "linux" && { libc: ["glibc"] }) };
  const componentRoots = [];
  const dependencies = { "@lickle/lock": "0.0.1", tar: "7.5.22" };
  for (const component of manifest.components) {
    const parts = npmComponentPackages(manifest.target, component, manifest.edition);
    for (const [index, { name, version }] of parts.entries()) {
      const root = path.join(directory, name.split("/")[1]);
      await mkdir(root, { recursive: true });
      await writeFile(path.join(root, "package.json"), JSON.stringify({
        name, version, ...platform, files: [npmComponentArchive],
        exports: { ["./" + npmComponentArchive]: "./" + npmComponentArchive },
      }, null, 2) + "\n");
      const archive = path.join(storage, component.archive);
      const output = path.join(root, npmComponentArchive);
      if (parts.length === 1) {
        await copyFile(archive, output, constants.COPYFILE_FICLONE);
      } else {
        const start = index * npmComponentPartBytes;
        const end = Math.min(start + npmComponentPartBytes, component.archive_bytes) - 1;
        await pipeline(createReadStream(archive, { start, end }), createWriteStream(output));
      }
      dependencies[name] = version;
      componentRoots.push(root);
    }
  }
  const source = path.join(projectRoot, "packages/launcher/src/configuration");
  const root = path.join(directory, manifest.target);
  await mkdir(root, { recursive: true });
  const packageJson = {
    name: npmRuntimePackage(manifest.target, manifest.edition),
    description: `BoxTeam runtime for ${manifest.target}`,
    version: manifest.version, type: "module", license: "MIT",
    ...platform, dependencies,
    exports: { "./component-release.json": "./component-release.json" },
    scripts: { postinstall: "node prepare-npm-runtime.mjs" },
    files: ["component-release.json", "component-*.mjs", "npm-component-packages.mjs", "product-edition.mjs", "prepare-npm-runtime.mjs",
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
    copyFile(path.join(source, "npm-component-packages.mjs"), path.join(root, "npm-component-packages.mjs")),
    copyFile(path.join(source, "product-edition.mjs"), path.join(root, "product-edition.mjs")),
  ]);
  return { root, componentRoots };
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
  const { root, componentRoots } = await stageComponentNpmPackage(options);
  const componentTarballs = [];
  for (const component of componentRoots) componentTarballs.push(await packComponentNpmPackage(component, destination));
  return { platformTarball: await packComponentNpmPackage(root, destination), componentTarballs };
}

export async function packLocalRuntimeNpmPackages({ projectRoot, source, stage, destination }) {
  const storage = path.join(stage, "signed");
  const { privateKey } = generateKeyPairSync("ed25519");
  const signed = await publishComponentRelease({
    source, destination: storage, privateKey: privateKey.export({ type: "pkcs8", format: "pem" }),
  });
  return packRuntimeNpmPackages({ projectRoot, signed, storage, directory: path.join(stage, "packages") }, destination);
}
