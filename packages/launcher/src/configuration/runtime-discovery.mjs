import { createRequire } from "node:module";
import { readFileSync } from "node:fs";
import path from "node:path";

import {
  assertRuntimeResources,
  loadRuntimeManifest,
  resolveNodeExecutable,
} from "./runtime-manifest.mjs";

const require = createRequire(import.meta.url);

const PLATFORM_RUNTIME_PACKAGES = new Map([
  ["linux:x64", "@boxteam/runtime-linux-x64"],
  ["win32:x64", "@boxteam/runtime-windows-x64"],
  ["darwin:arm64", "@boxteam/runtime-macos-arm64"],
  ["darwin:x64", "@boxteam/runtime-macos-x64"],
]);

function platformKey(platform, architecture) {
  return `${platform}:${architecture}`;
}

export function runtimePackageName(
  platform = process.platform,
  architecture = process.arch,
) {
  return PLATFORM_RUNTIME_PACKAGES.get(platformKey(platform, architecture)) ?? null;
}

export function discoverNpmComponentRelease(version) {
  const { platform, arch } = process;
  const packageName = runtimePackageName(platform, arch);
  if (!packageName || (platform === "linux" && !process.report.getReport().header.glibcVersionRuntime)) {
    throw new Error(`当前平台没有匹配的 BoxTeam 运行时: os=${platform} cpu=${arch}${platform === "linux" ? "，需要 GNU libc" : ""}`);
  }
  let file;
  try {
    file = require.resolve(`${packageName}/component-release.json`);
  } catch (error) {
    throw new Error(`缺少 ${packageName}@${version}；请重新安装 boxteam@${version} 并允许匹配的平台依赖。`, { cause: error });
  }
  const release = JSON.parse(readFileSync(file, "utf8"));
  if (`@boxteam/runtime-${release.target}` !== packageName || release.version !== version) {
    throw new Error(`npm 运行时选择与 Launcher 不一致: ${file}，应为 ${packageName}@${version}`);
  }
  return release;
}

export function discoverRuntimeManifestPath({
  environment = process.env,
  platform = process.platform,
  architecture = process.arch,
  resolvePackage = (specifier) => require.resolve(specifier),
} = {}) {
  const explicitPath = environment.BOXTEAM_RUNTIME_MANIFEST?.trim();
  if (explicitPath) {
    return path.resolve(explicitPath);
  }

  const packageName = runtimePackageName(platform, architecture);
  if (packageName === null) {
    throw new Error(
      `BoxTeam 暂不支持当前平台: os=${platform} cpu=${architecture}。` +
        "未找到匹配的内置运行时，且不会回退到系统 Python。",
    );
  }
  try {
    return resolvePackage(`${packageName}/runtime-manifest.json`);
  } catch (error) {
    throw new Error(
      `缺少 BoxTeam 平台运行时 ${packageName}: ${
        error instanceof Error ? error.message : String(error)
      }。请重新安装 boxteam，Launcher 不会回退到系统 Python。`,
    );
  }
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
