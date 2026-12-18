import { createPublicKey } from "node:crypto";
import { copyFile, readFile, writeFile } from "node:fs/promises";
import path from "node:path";
import { spawnSync } from "node:child_process";
import { fileURLToPath } from "node:url";
import { parseArgs } from "node:util";
import { COMPONENT_PROTOCOL, componentOrigin, DEFAULT_COMPONENT_ORIGIN, readComponentManifest, sha256 } from "../../packages/launcher/src/configuration/component-manifest.mjs";
import { sha256File } from "../../packages/launcher/src/configuration/component-files.mjs";
import { desktopInstallerFilename, productEdition } from "../../packages/launcher/src/configuration/product-edition.mjs";
import { placeFixed } from "../../packaging/runtime/component-release.mjs";
import { publishNpmRelease } from "./internal/publish-npm.mjs";
import { assertReleaseSource } from "./source-policy.mjs";

const { values } = parseArgs({ options: {
  "project-root": { type: "string" },
  windows: { type: "string" },
  linux: { type: "string" },
  destination: { type: "string" },
  "signing-key": { type: "string" },
  sequence: { type: "string" },
  "expires-at": { type: "string" },
  from: { type: "string", multiple: true },
  "publish-npm": { type: "boolean" },
  help: { type: "boolean", short: "h" },
} });
if (values.help) {
  console.log(`用法：bun run release:insiders --windows <桌面产物> --linux <后台产物>
  --destination <本地镜像来源目录> --signing-key <测试私钥>
  --sequence <递增序号> --expires-at <UTC ISO 时间>
  [--from <允许 Linux npm 在线升级的旧提交 SHA>] [--publish-npm] [--project-root <release checkout>]

可重复指定 --from。省略时 Linux npm 仅支持显式安装此版本。
私钥可通过 BOXTEAM_COMPONENT_SIGNING_KEY_FILE 指定。默认只准备本地签名产物。`);
  process.exit(0);
}
const signingKey = values["signing-key"] ?? process.env.BOXTEAM_COMPONENT_SIGNING_KEY_FILE?.trim();
if (!values.windows || !values.linux || !values.destination || !signingKey ||
    !/^[1-9]\d*$/.test(values.sequence ?? "") || !Number.isSafeInteger(Number(values.sequence)) ||
    !(Date.parse(values["expires-at"]) > Date.now())) {
  throw new Error("请指定 Windows 和 Linux 产物、镜像来源目录、测试私钥、递增序号及有效期。用 --help 查看用法。");
}
const root = path.resolve(values["project-root"] ?? process.cwd());
const { commit } = assertReleaseSource(root);
const { version } = JSON.parse(await readFile(path.join(root, "package.json"), "utf8"));
const edition = productEdition("insiders");
const windows = path.resolve(values.windows);
const linux = path.resolve(values.linux);
const destination = path.resolve(values.destination);
const sources = [path.join(linux, "component-release"), path.join(windows, "runtime/component-release"), path.join(windows, "component-release")];
for (const [index, target] of ["linux-x64", "windows-npm-x64", "windows-x64"].entries()) {
  const manifest = JSON.parse(await readFile(path.join(sources[index], "manifest.unsigned.json"), "utf8"));
  readComponentManifest(manifest, target, version, edition.id);
  if (manifest.commit !== commit) throw new Error(`Insiders 组件并非选定提交的构建：${sources[index]}`);
}
const release = JSON.parse(await readFile(path.join(windows, "release.json"), "utf8"));
const publicKey = createPublicKey(await readFile(signingKey));
const trust = release.updateTrust;
if (release.version !== version || release.commit !== commit || release.edition !== edition.id || trust?.protocol !== COMPONENT_PROTOCOL ||
    trust.edition !== edition.id || trust.channel !== edition.id || publicKey.asymmetricKeyType !== "ed25519" ||
    trust.public_key !== publicKey.export({ type: "spki", format: "pem" }) ||
    componentOrigin(trust.base_url, { allowHttp: true }).href === DEFAULT_COMPONENT_ORIGIN) {
  throw new Error("Windows 完整包的更新信任与 Insiders 发布不一致");
}
const name = desktopInstallerFilename(version, edition);
const installer = path.join(windows, "releases", name);
const digest = await sha256File(installer);
const checksum = await readFile(installer + ".sha256", "utf8");
if (release.installers?.length !== 1 || release.installers[0].sha256 !== digest || checksum.trim() !== `${digest}  ${name}`) {
  throw new Error("Windows 完整包与构建记录的摘要不匹配");
}
const channelArgs = ["--channel", edition.id, "--sequence", values.sequence, "--expires-at", values["expires-at"], "--isolated-channel"];
const linuxSources = (values.from ?? [commit]).flatMap(from => ["--from", from]);
const componentScript = fileURLToPath(new URL("./publish-components.mjs", import.meta.url));
function publishComponent(source, ...args) {
  const result = spawnSync(process.execPath, [componentScript, "--project-root", root, "--component-output", source,
    "--destination", destination, "--signing-key", path.resolve(signingKey), ...args], { encoding: "utf8", stdio: ["ignore", "pipe", "inherit"] });
  if (result.error) throw result.error;
  if (result.status !== 0) throw new Error(`组件发布失败：${source}，退出码 ${result.status ?? result.signal}`);
  return JSON.parse(result.stdout);
}
await placeFixed(path.join(destination, name), digest, async (temporary) => {
  await copyFile(installer, temporary);
  if (await sha256File(temporary) !== digest) throw new Error("发布前 Windows 完整包已变化");
});
await placeFixed(path.join(destination, name + ".sha256"), sha256(checksum),
  temporary => writeFile(temporary, checksum, { flag: "wx" }));
const publications = [publishComponent(sources[0], "--npm", ...channelArgs, ...linuxSources),
  publishComponent(sources[1], "--npm")];
if (values["publish-npm"]) {
  await publishNpmRelease({ launcher: path.join(linux, "tarballs", `${edition.npmPackage}-${version}.tgz`),
    records: publications, edition: edition.id, version });
}
const desktop = publishComponent(sources[2], ...channelArgs);
console.log(JSON.stringify({ commit, version, update_source: trust.base_url, destination, desktop, npm: publications }));
