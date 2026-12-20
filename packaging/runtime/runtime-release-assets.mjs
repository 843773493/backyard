import { createHash } from "node:crypto";
import {
  cpSync,
  createReadStream,
  lstatSync,
  mkdirSync,
  readFileSync,
  readdirSync,
  rmSync,
  statSync,
  writeFileSync,
} from "node:fs";
import path from "node:path";
import { productEdition } from "../../packages/launcher/src/configuration/product-edition.mjs";
import { npmRuntimePackage } from "../../packages/launcher/src/configuration/npm-component-packages.mjs";

import {
  BOXTEAM_VERSION,
} from "./versions.mjs";

const NODE_MODULES_DIRECTORY_PATH = `${path.sep}node_modules${path.sep}`;

export function stampReleasePackageManifest(packageRoot, { launcher = false, edition = productEdition() } = {}) {
  const packageJsonPath = path.join(packageRoot, "package.json");
  const packageJson = JSON.parse(readFileSync(packageJsonPath, "utf8"));
  packageJson.version = BOXTEAM_VERSION;
  if (launcher) {
    delete packageJson.scripts?.test;
    if (edition.id === "insiders") {
      packageJson.name = edition.npmPackage;
      packageJson.bin = { [edition.npmPackage]: "./bin/boxteam.mjs" };
      packageJson.boxteamEdition = edition.id;
    }
    packageJson.optionalDependencies = Object.fromEntries(["linux-x64", "windows-x64"]
      .map(target => [npmRuntimePackage(target, edition.id), BOXTEAM_VERSION]));
  }
  writeFileSync(
    packageJsonPath,
    `${JSON.stringify(packageJson, null, 2)}\n`,
  );
}

export function stageLauncherPackage(projectRoot, launcherPackageRoot, edition) {
  cpSync(path.join(projectRoot, "packages", "launcher"), launcherPackageRoot, {
    recursive: true,
    filter(source) {
      if (`${path.sep}${source}${path.sep}`.includes(NODE_MODULES_DIRECTORY_PATH)) {
        return false;
      }
      const name = path.basename(source);
      // 只排除普通开发文件；同名目录和链接仍保持原复制语义。
      return !(name === "AGENTS.md" || name.endsWith(".test.mjs")) || !lstatSync(source).isFile();
    },
  });
  cpSync(path.join(projectRoot, "LICENSE"), path.join(launcherPackageRoot, "LICENSE"));
  stampReleasePackageManifest(launcherPackageRoot, { launcher: true, edition });
}

export async function sha256File(filePath) {
  const hash = createHash("sha256");
  for await (const chunk of createReadStream(filePath)) {
    hash.update(chunk);
  }
  return hash.digest("hex");
}

/** 累加非目录条目的stat长度，沿用链接目标长度；不表示磁盘实际占用。 */
function sumDirectoryEntryBytes(root) {
  let bytes = 0;
  for (const entry of readdirSync(root, { withFileTypes: true })) {
    const target = path.join(root, entry.name);
    bytes += entry.isDirectory()
      ? sumDirectoryEntryBytes(target)
      : statSync(target).size;
  }
  return bytes;
}

export function writeRuntimeSizeReport({ runtimePackageRoot, outputRoot, npmTarballs, assetGroups, unstagedBytes = {} }) {
  const components = {};
  for (const name of ["python", "node", "application", "web", "chromium"]) {
    components[name] = name !== "python" && unstagedBytes[name] !== undefined
      ? unstagedBytes[name]
      : sumDirectoryEntryBytes(path.join(runtimePackageRoot, name)) + (unstagedBytes[name] ?? 0);
  }
  const report = {
    components,
    npm_tarballs: Object.fromEntries(
      npmTarballs.map((tarball) => [path.basename(tarball), statSync(tarball).size]),
    ),
  };
  for (const [name, assets] of Object.entries(assetGroups)) {
    report[name] = Object.fromEntries(
      assets.map((asset) => [asset.filename, statSync(asset.path).size]),
    );
  }
  const serialized = `${JSON.stringify(report, null, 2)}\n`;
  writeFileSync(path.join(outputRoot, "size-report.json"), serialized);
  process.stdout.write(serialized);
}
