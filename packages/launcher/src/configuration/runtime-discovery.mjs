import { createRequire } from "node:module";
import { readFileSync } from "node:fs";
import path from "node:path";
import { npmRuntimePackage } from "./npm-component-packages.mjs";
import { productEdition } from "./product-edition.mjs";

import {
  assertRuntimeResources,
  loadRuntimeManifest,
  resolveNodeExecutable,
} from "./runtime-manifest.mjs";

const require = createRequire(import.meta.url);

const PLATFORM_RUNTIME_TARGETS = new Map([
  ["linux:x64", "linux-x64"],
  ["win32:x64", "windows-npm-x64"],
  ["darwin:arm64", "macos-arm64"],
  ["darwin:x64", "macos-x64"],
]);

function platformKey(platform, architecture) {
  return `${platform}:${architecture}`;
}

export function runtimePackageName(
  platform = process.platform,
  architecture = process.arch,
) {
  const target = PLATFORM_RUNTIME_TARGETS.get(platformKey(platform, architecture));
  return target ? npmRuntimePackage(target) : null;
}

export function discoverNpmComponentRelease(version, edition, entry) {
  const { platform, arch } = process;
  const target = PLATFORM_RUNTIME_TARGETS.get(platformKey(platform, arch));
  if (!target || (platform === "linux" && !process.report.getReport().header.glibcVersionRuntime)) {
    throw new Error(`当前平台没有匹配的 Backyard 运行时: os=${platform} cpu=${arch}${platform === "linux" ? "，需要 GNU libc" : ""}`);
  }
  const product = productEdition(edition);
  const packageName = npmRuntimePackage(target, edition);
  let file;
  try {
    file = (entry ? createRequire(entry) : require).resolve(`${packageName}/component-release.json`);
  } catch (error) {
    throw new Error(`缺少 ${packageName}@${version}；请重新安装 ${product.npmPackage}@${version} 并允许匹配的平台依赖。`, { cause: error });
  }
  const release = JSON.parse(readFileSync(file, "utf8"));
  if (release.target !== target || release.version !== version || productEdition(release.edition) !== product) {
    throw new Error(`npm 运行时选择与 Launcher 不一致: ${file}，应为 ${packageName}@${version}`);
  }
  return { ...release, directory: path.dirname(file) };
}

export function discoverRuntimeManifestPath({
  environment = process.env,
} = {}) {
  const explicitPath = environment.BACKYARD_RUNTIME_MANIFEST?.trim();
  if (explicitPath) {
    return path.resolve(explicitPath);
  }

  throw new Error("缺少 Backyard 运行时代清单");
}

export function discoverRuntime(options = {}) {
  const manifestPath = discoverRuntimeManifestPath(options);
  const manifest = loadRuntimeManifest(manifestPath);
  assertRuntimeResources(manifest);
  return Object.freeze({
    ...manifest,
    nodeExecutable: resolveNodeExecutable(manifest),
  });
}
