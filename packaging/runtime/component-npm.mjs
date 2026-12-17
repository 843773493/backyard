import { spawnSync } from "node:child_process";
import { copyFile, mkdir, readFile, writeFile } from "node:fs/promises";
import path from "node:path";
import { componentChannelObject, componentOrigin } from "../../packages/launcher/src/configuration/component-manifest.mjs";

export async function stageComponentNpmPackage({ projectRoot, directory, signed, baseUrl, channel }) {
  const { manifest, digest, publicKey } = signed;
  if (manifest.os === "win32") throw new Error("Windows 桌面更新清单不能作为 npm 后台运行时");
  const descriptor = {
    target: manifest.target, version: manifest.version,
    manifest_sha256: digest, public_key: publicKey, base_url: componentOrigin(baseUrl).href,
  };
  if (channel !== undefined) {
    componentChannelObject(manifest.target, channel);
    descriptor.channel = channel;
  }
  const source = path.join(projectRoot, "packages/launcher/src/configuration");
  const root = path.join(directory, manifest.target);
  await mkdir(root, { recursive: true });
  const packageJson = {
    name: `@boxteam/runtime-${manifest.target}`,
    description: `BoxTeam runtime for ${manifest.target}`,
    version: manifest.version, type: "module", license: "MIT",
    os: [manifest.os], cpu: [manifest.arch], ...(manifest.os === "linux" && { libc: ["glibc"] }),
    dependencies: {
      "@lickle/lock": "0.0.1",
      tar: "7.5.22",
    },
    exports: { "./component-release.json": "./component-release.json" },
    scripts: { postinstall: "node prepare-npm-runtime.mjs" },
    files: ["component-release.json", "component-*.mjs", "prepare-npm-runtime.mjs"],
  };
  await Promise.all([
    copyFile(path.join(projectRoot, "LICENSE"), path.join(root, "LICENSE")),
    writeFile(path.join(root, "package.json"), JSON.stringify(packageJson, null, 2) + "\n"),
    writeFile(path.join(root, "component-release.json"), JSON.stringify(descriptor, null, 2) + "\n"),
    ...["manifest", "files", "installation"].map((file) =>
      copyFile(path.join(source, `component-${file}.mjs`), path.join(root, `component-${file}.mjs`))),
    copyFile(path.join(projectRoot, "scripts/install/prepare-npm-runtime.mjs"), path.join(root, "prepare-npm-runtime.mjs")),
  ]);
  return root;
}

export async function packComponentNpmPackage(root, destination) {
  await mkdir(destination, { recursive: true });
  const { name, version } = JSON.parse(await readFile(path.join(root, "package.json"), "utf8"));
  const result = spawnSync("npm", ["pack", "--json", "--pack-destination", destination],
    { cwd: root, encoding: "utf8", shell: process.platform === "win32" });
  if (result.error) throw result.error;
  if (result.status !== 0) throw new Error(`npm 打包 ${name}@${version} 失败: ${result.stderr}`);
  const [packed] = JSON.parse(result.stdout);
  if (packed.name !== name || packed.version !== version) throw new Error("npm 打包目标不一致");
  return path.join(destination, packed.filename);
}
