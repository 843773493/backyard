import { createRequire } from "node:module";
import path from "node:path";
import { productEdition } from "./product-edition.mjs";

export const npmComponentArchive = "component.tar.gz";
export const npmSignedManifest = "manifest.signed.json";
export const npmSignedChannel = "channel.signed.json";
// npm 发布请求用 Base64 包装 tarball。将大组件分包，控制单个请求的大小。
export const npmComponentPartBytes = 64 * 1024 * 1024;

export function npmRuntimePackage(target, edition) {
  return `${productEdition(edition).runtimePrefix}-${target === "windows-npm-x64" ? "windows-x64" : target}`;
}

export function npmComponentPackages(target, component, edition) {
  const count = Math.ceil(component.archive_bytes / npmComponentPartBytes);
  const name = `${npmRuntimePackage(target, edition)}-${component.id}`;
  return Array.from({ length: count }, (_, index) => ({
    name: count === 1 ? name : `${name}-part-${index + 1}`,
    version: `0.0.0-sha256.h${component.archive_sha256}`,
  }));
}

export function installedNpmComponent(release, component) {
  const require = createRequire(path.join(release.directory, "package.json"));
  return npmComponentPackages(release.target, component, release.edition).map(({ name, version }) => {
    try {
      return require.resolve(`${name}/${npmComponentArchive}`);
    } catch (error) {
      throw new Error(`缺少 npm 组件 ${name}@${version}，请重新安装 ${productEdition(release.edition).npmPackage}@${release.version}`, { cause: error });
    }
  });
}
