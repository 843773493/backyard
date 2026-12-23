import { execFile } from "node:child_process";
import { mkdir, readFile, rm } from "node:fs/promises";
import path from "node:path";
import { productEdition } from "./product-edition.mjs";
import { promisify } from "node:util";
import { x as extractTar } from "tar";
import { compareReleaseVersions, readComponentManifest, readSignedObject } from "./component-manifest.mjs";
import {
  npmComponentArchive, npmComponentPackages, npmComponentPartBytes, npmRuntimePackage, npmSignedChannel, npmSignedManifest,
} from "./npm-component-packages.mjs";

const exec = promisify(execFile);
const descriptorFile = "component-release.json";

export function npmRegistry({ node, directory, environment }) {
  const cli = path.resolve(path.dirname(node), "../lib/node_modules/npm/bin/npm-cli.js");
  async function npm(args) {
    // npm 的错误输出可能含带凭据的 registry 地址和请求头，公共回执只显示操作与错误码。
    try {
      const result = await exec(node, [cli, ...args, "--json"], {
        cwd: directory, env: environment, timeout: 15 * 60_000,
      });
      return JSON.parse(result.stdout);
    } catch (error) {
      const code = /npm (?:error|ERR!) code ([A-Z0-9_]+)/.exec(error.stderr ?? "")?.[1] ?? error.code;
      throw new Error(`npm ${args[0]} 失败（${code ?? "返回格式异常"}），请检查 registry 地址、网络和认证`, { cause: error });
    }
  }

  async function unpack(name, version, files, destination) {
    const [packed] = await npm(["pack", `${name}@${version}`, "--ignore-scripts", "--pack-destination", directory]);
    if (packed.name !== name || packed.version !== version || path.basename(packed.filename) !== packed.filename) {
      throw new Error(`npm registry 返回的包与请求不一致：${name}@${version}`);
    }
    await mkdir(destination);
    const expected = new Set(files.map(file => "package/" + file));
    const seen = new Set();
    let invalid;
    const archive = path.join(directory, packed.filename);
    try {
      await extractTar({
        file: archive, cwd: destination, strip: 1, strict: true,
        filter(entry, header) {
          if (!expected.has(entry)) return false;
          const limit = entry === "package/" + npmComponentArchive ? npmComponentPartBytes : 4 * 1024 * 1024;
          if (header.type !== "File" || seen.has(entry) || header.size > limit) {
            invalid ??= entry;
            return false;
          }
          seen.add(entry);
          return true;
        },
      });
    } finally {
      await rm(archive, { force: true });
    }
    if (invalid) throw new Error(`npm 归档包含无效条目：${invalid}`);
    if (seen.size !== expected.size) throw new Error(`npm 归档缺少文件：${name}@${version}`);
  }

  return {
    async origin() {
      const { stdout } = await exec(node, [cli, "config", "get", "registry"], {
        cwd: directory, env: environment, timeout: 5_000,
      });
      const url = new URL(stdout.trim());
      if (!["https:", "http:"].includes(url.protocol)) throw new Error("npm registry 不是 HTTP 地址");
      return url.origin;
    },
    async candidate(release, current) {
      const edition = productEdition(release.edition);
      const version = await npm(["view", `${edition.npmPackage}@latest`, "version", "--prefer-online"]);
      if (typeof version !== "string") throw new Error(`npm registry 未返回唯一版本：${edition.npmPackage}`);
      const order = compareReleaseVersions(version, current.version);
      if (order === 0) return null;
      if (order < 0) throw new Error(`npm latest ${version} 早于已启用版本 ${current.version}`);
      const target = path.join(directory, "release");
      await unpack(npmRuntimePackage(release.target, edition.id), version, [descriptorFile, npmSignedManifest, npmSignedChannel], target);
      const candidate = JSON.parse(await readFile(path.join(target, descriptorFile), "utf8"));
      if (candidate.target !== release.target || candidate.version !== version || productEdition(candidate.edition) !== edition ||
          candidate.channel !== release.channel || candidate.public_key !== release.public_key ||
          typeof candidate.manifest_sha256 !== "string") {
        throw new Error("npm 平台包与当前平台、签名渠道或公钥不一致");
      }
      const bytes = await readFile(path.join(target, npmSignedManifest));
      const { document } = readSignedObject(bytes, release.public_key, candidate.manifest_sha256);
      readComponentManifest(document, release.target, version, edition.id);
      return {
        release: { ...candidate, directory: target },
        indexBytes: await readFile(path.join(target, npmSignedChannel)),
      };
    },
    async component(target, component, edition) {
      const archives = [];
      for (const { name, version } of npmComponentPackages(target, component, edition)) {
        const destination = path.join(directory, name.split("/")[1]);
        await unpack(name, version, [npmComponentArchive], destination);
        archives.push(path.join(destination, npmComponentArchive));
      }
      return archives;
    },
  };
}
