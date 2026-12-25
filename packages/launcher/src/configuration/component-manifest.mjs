import { createHash, createPublicKey, verify } from "node:crypto";

export const COMPONENT_PROTOCOL = 1;
export const GITHUB_PRODUCT_REPOSITORY = "843773493/backyard";
export const GITHUB_LATEST_RELEASE_ORIGIN = `https://github.com/${GITHUB_PRODUCT_REPOSITORY}/releases/latest/download/`;
export const GITHUB_UPDATE_ORIGIN = "https://843773493.github.io/backyard-updates/";
export const GITHUB_UPDATE_REPOSITORY = "843773493/backyard-updates";
const digestPattern = /^[a-f0-9]{64}$/;
const versionPattern = /^(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)$/;
const componentIdPattern = /^[a-z][a-z0-9-]*$/;
export const componentTargets = Object.freeze({
  "windows-x64": { os: "win32", arch: "x64", abi: "msvc", product: "desktop" },
  "windows-npm-x64": { os: "win32", arch: "x64", abi: "msvc", product: "runtime" },
  "linux-x64": { os: "linux", arch: "x64", abi: "gnu", product: "runtime" },
  "macos-arm64": { os: "darwin", arch: "arm64", abi: "darwin", product: "runtime" },
  "macos-x64": { os: "darwin", arch: "x64", abi: "darwin", product: "runtime" },
});

export function sha256(bytes) {
  return createHash("sha256").update(bytes).digest("hex");
}

export function componentPath(value, target) {
  if (typeof value !== "string" || value.split("/").some((part) =>
    !part || part === "." || part === ".." || /[\x00-\x1f\\:]/.test(part) ||
    (componentTargets[target]?.os === "win32" && (/[<>|"*?]|[. ]$/.test(part) ||
      /^(?:con|prn|aux|nul|com[1-9¹²³]|lpt[1-9¹²³])(?:\.|$)/i.test(part))))) {
    throw new Error(`组件安装路径无效: ${String(value)}`);
  }
  return value;
}

// 下载路径由摘要推导，签名正文无需接受任意 URL。
export function componentObject(digest) {
  if (!digestPattern.test(digest)) throw new Error("组件归档 SHA-256 无效");
  return `components/${digest}.tar.gz`;
}

export function manifestObject(target, version, digest) {
  if (!Object.hasOwn(componentTargets, target) || !versionPattern.test(version) || !digestPattern.test(digest)) {
    throw new Error("固定版本清单地址无效");
  }
  return `manifests/${target}/${version}/${digest}.json`;
}

export function componentChannelObject(target, channel, sequence) {
  if ((target !== "windows-x64" && target !== "linux-x64") || typeof channel !== "string" || !/^[a-z][a-z0-9-]*$/.test(channel)) {
    throw new Error(`组件更新渠道无效: ${target}/${channel}`);
  }
  if (sequence !== undefined && (!Number.isSafeInteger(sequence) || sequence < 1)) {
    throw new Error("组件更新渠道序号无效");
  }
  // Windows Insiders 使用目标路径，旧地址留给 1.0.7 的一次性首跳。
  const root = target === "windows-x64" && channel !== "insiders" ? "channels" : `channels/${target}`;
  return sequence === undefined ? `${root}/${channel}.json` : `${root}/${channel}/${sequence}.json`;
}

export function componentOrigin(value, { allowHttp = false } = {}) {
  const url = new URL(value);
  const loopback = url.hostname === "127.0.0.1" || url.hostname === "[::1]";
  if ((url.protocol !== "https:" && !((loopback || allowHttp) && url.protocol === "http:")) ||
      url.username || url.password || url.search || url.hash || !url.pathname.endsWith("/")) {
    throw new Error(allowHttp ? "更新地址必须是目录型 HTTP 或 HTTPS 地址，且不能带凭据、查询或片段"
      : "组件下载源必须是目录型 HTTPS 地址，隔离渠道可使用回环 HTTP");
  }
  return url;
}

export function githubReleaseAssetName(object) {
  return object.replaceAll("/", "--");
}

export function pinnedComponentOrigin(base, version, channel) {
  if (base.href === GITHUB_UPDATE_ORIGIN) return githubVersionOrigin(GITHUB_UPDATE_REPOSITORY, version, channel);
  if (base.href === GITHUB_LATEST_RELEASE_ORIGIN) return githubVersionOrigin(GITHUB_PRODUCT_REPOSITORY, version, "stable");
  return base;
}

export function githubVersionOrigin(repository, version, channel) {
  if (!versionPattern.test(version)) throw new Error("固定发行地址需要稳定版本号");
  if (channel !== "stable" && channel !== "insiders") throw new Error(`官方更新源不提供 ${channel} 渠道`);
  const tag = channel === "insiders" ? `v${version}-insiders` : `v${version}`;
  return new URL(`https://github.com/${repository}/releases/download/${tag}/`);
}

export function windowsChannelSourceObject(base, channel) {
  return base.href === GITHUB_UPDATE_ORIGIN
    ? `updates/channels/windows-x64/${channel}.json`
    : componentChannelObject("windows-x64", channel);
}

export function componentAssetUrl(base, object) {
  const github = base.href === GITHUB_LATEST_RELEASE_ORIGIN || (base.origin === "https://github.com" &&
    /^\/[^/]+\/[^/]+\/releases\/download\/v\d+\.\d+\.\d+(?:-insiders)?\/$/.test(base.pathname));
  return new URL(github ? githubReleaseAssetName(object) : object, base);
}

export function compareReleaseVersions(left, right) {
  if (!versionPattern.test(left) || !versionPattern.test(right)) throw new Error("发行版本必须是稳定的三段版本号");
  const before = left.split(".").map(BigInt);
  const after = right.split(".").map(BigInt);
  for (const [index, number] of before.entries()) {
    if (number !== after[index]) return number < after[index] ? -1 : 1;
  }
  return 0;
}

export function readComponentManifest(manifest, target, version, edition) {
  const platform = Object.hasOwn(componentTargets, target) && componentTargets[target];
  if (!platform || manifest?.protocol !== COMPONENT_PROTOCOL ||
      manifest.target !== target || manifest.product !== platform.product ||
      manifest.os !== platform.os || manifest.arch !== platform.arch || manifest.abi !== platform.abi ||
      manifest.version !== version || !versionPattern.test(version) ||
      !/^[a-f0-9]{40}$/.test(manifest.commit) ||
      !Array.isArray(manifest.components) || !manifest.components.length) {
    throw new Error(`组件清单不适用: ${target}@${version}`);
  }
  if (edition !== undefined && (manifest.edition ?? "stable") !== edition) {
    throw new Error(`组件清单的发行类别与本机安装不一致: ${target}@${version}`);
  }
  const assets = manifest.runtime_assets;
  if (assets !== undefined && (
    typeof assets?.node?.version !== "string" || !versionPattern.test(assets.node.version) ||
    typeof assets.node.abi !== "string" || !/^[1-9]\d*$/.test(assets.node.abi) ||
    typeof assets.chromium?.revision !== "string" || !/^[1-9]\d*$/.test(assets.chromium.revision)
  )) {
    throw new Error(`组件清单运行时版本无效: ${target}@${version}`);
  }
  const ids = new Set();
  const paths = [];
  for (const component of manifest.components) {
    if (typeof component.id !== "string" || !componentIdPattern.test(component.id) || ids.has(component.id) || component.layout !== 1 ||
        !digestPattern.test(component.content_sha256) ||
        !Number.isSafeInteger(component.archive_bytes) || component.archive_bytes <= 0 ||
        !Number.isSafeInteger(component.content_bytes) || component.content_bytes < 0 ||
        !Array.isArray(component.paths) || component.paths.length === 0 ||
        component.archive !== componentObject(component.archive_sha256)) {
      throw new Error(`组件声明无效: ${String(component.id)}`);
    }
    ids.add(component.id);
    for (const entry of component.paths) {
      const relative = componentPath(entry, target);
      paths.push(platform.os === "win32" ? relative.toLowerCase() : relative);
    }
  }
  paths.sort();
  const installed = new Set(paths);
  for (const entry of paths) {
    const segments = entry.split("/");
    segments.pop();
    while (segments.length) {
      if (installed.has(segments.join("/"))) throw new Error(`组件安装范围重叠: ${entry}`);
      segments.pop();
    }
  }
  if (installed.size !== paths.length) throw new Error("组件安装路径重复");
  if (manifest.executor !== undefined) throw new Error("组件清单不再接受在线安装执行器");
  return manifest;
}

export function readSignedObject(bytes, publicKey, expectedSha) {
  const digest = sha256(bytes);
  if (expectedSha !== undefined && digest !== expectedSha) throw new Error("签名对象 SHA-256 不匹配");
  const envelope = JSON.parse(Buffer.from(bytes).toString("utf8"));
  if (typeof envelope.payload !== "string" || typeof envelope.signature !== "string") {
    throw new Error("签名对象缺少正文或签名");
  }
  const payload = Buffer.from(envelope.payload, "base64");
  const signature = Buffer.from(envelope.signature, "base64");
  const key = createPublicKey(publicKey);
  if (key.asymmetricKeyType !== "ed25519" || signature.length !== 64 || !verify(null, payload, key, signature)) {
    throw new Error("Backyard 发行签名无效");
  }
  return { document: JSON.parse(payload.toString("utf8")), digest };
}

export function readComponentChannel(bytes, { target, publicKey, channel, accepted, now = Date.now() }) {
  const { document, digest } = readSignedObject(bytes, publicKey);
  componentChannelObject(target, channel);
  if (document.protocol !== COMPONENT_PROTOCOL || document.target !== target ||
      document.product !== componentTargets[target].product || document.channel !== channel ||
      !Number.isSafeInteger(document.sequence) || document.sequence <= 0 ||
      !Number.isFinite(Date.parse(document.expires_at)) || Date.parse(document.expires_at) <= now ||
      (target === "linux-x64" && (!Array.isArray(document.sources) || document.sources.length === 0 ||
        document.sources.some((commit) => !/^[a-f0-9]{40}$/.test(commit))))) {
    throw new Error(`组件更新渠道不适用或已过期: ${target}/${channel}`);
  }
  if (accepted && (document.sequence < accepted.sequence ||
      (document.sequence === accepted.sequence && digest !== accepted.digest))) {
    throw new Error(`组件更新渠道序号已被替代: ${target}/${channel}`);
  }
  return { ...document, digest, manifest: manifestObject(document.target, document.version, document.manifest_sha256) };
}

export function missingComponents(manifest, installedDigests) {
  return manifest.components.filter((candidate) => installedDigests.get(candidate.id) !== candidate.content_sha256);
}
