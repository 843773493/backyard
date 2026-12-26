import { createPublicKey } from "node:crypto";
import { copyFile, link, mkdir, mkdtemp, readdir, readFile, rm, writeFile } from "node:fs/promises";
import path from "node:path";
import { spawnSync } from "node:child_process";
import { fileURLToPath } from "node:url";
import { parseArgs } from "node:util";
import { COMPONENT_PROTOCOL, componentChannelObject, GITHUB_PRODUCT_REPOSITORY, GITHUB_UPDATE_REPOSITORY,
  readComponentManifest } from "../../packages/launcher/src/configuration/component-manifest.mjs";
import { sha256File } from "../../packages/launcher/src/configuration/component-files.mjs";
import { desktopInstallerFilename, productEdition } from "../../packages/launcher/src/configuration/product-edition.mjs";
import { activateComponentChannel, placeFixed } from "../../packaging/runtime/component-release.mjs";
import { packageIntegrity, packageMetadata, publishNpmRelease } from "./internal/publish-npm.mjs";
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
  "compatibility-evidence": { type: "string" },
  "agent-capability-evidence": { type: "string" },
  "publish-npm": { type: "boolean" },
  "publish-github": { type: "string" },
  help: { type: "boolean", short: "h" },
} });
if (values.help) {
  console.log(`用法：bun run release:insiders [--windows <桌面产物>] [--linux <后台产物>]
  --destination <本地镜像来源目录> [--signing-key <测试私钥>]
  --sequence <递增序号> --expires-at <UTC ISO 时间>
  [--from <允许 Linux npm 在线升级的旧提交 SHA>] [--publish-npm] [--project-root <release checkout>]
  [--compatibility-evidence <Linux 在线升级验收记录>] [--agent-capability-evidence <文件>]
  [--publish-github <owner/repo>]

省略本机产物路径时执行原生打包，另一个目标须提供同一提交的产物。
Windows 打包使用 BACKYARD_COMPONENT_PUBLIC_KEY 中的 Ed25519 公钥。
Windows Insiders 使用本地镜像时，在应用的「设置 → 软件更新」中填写镜像地址。
可重复指定 --from。省略时 Linux npm 仅支持显式安装此版本。
私钥可通过 BACKYARD_COMPONENT_SIGNING_KEY_FILE 指定。
默认发布 Windows 桌面与 Linux npm 产物到本地镜像目录。
指定 --publish-npm 时还须构建或提供同一提交的 Windows 独立后台产物，用于公开 npm 发布。
指定 --publish-github 时发布 Windows 完整包和签名更新附件到 v<版本>-insiders 预发行；
该 Git 标签需已存在于指定 GitHub 仓库，且指向当前候选。
指定官方产品或更新仓库时，完整包发布到产品仓库，校验和及签名附件发布到更新仓库。`);
  process.exit(0);
}
const signingKey = values["signing-key"] ?? process.env.BACKYARD_COMPONENT_SIGNING_KEY_FILE?.trim();
const publishNpm = values["publish-npm"];
const githubRepository = values["publish-github"];
const splitGithubFeed = [GITHUB_PRODUCT_REPOSITORY, GITHUB_UPDATE_REPOSITORY].includes(githubRepository?.toLowerCase());
const buildWindows = !values.windows;
const buildLinux = !values.linux;
const x64 = process.arch === "x64";
if ((buildWindows && (!x64 || process.platform !== "win32")) ||
    (buildLinux && (!x64 || process.platform !== "linux"))) {
  throw new Error("请提供另一目标的同提交产物");
}
if (!values.destination ||
    !/^[1-9]\d*$/.test(values.sequence ?? "") || !Number.isSafeInteger(Number(values.sequence)) ||
    !(Date.parse(values["expires-at"]) > Date.now())) {
  throw new Error("请指定镜像来源目录、递增序号及有效期。用 --help 查看用法。");
}
const root = path.resolve(values["project-root"] ?? process.cwd());
const { commit } = assertReleaseSource(root);
const { version } = JSON.parse(await readFile(path.join(root, "package.json"), "utf8"));
const githubTag = `v${version}-insiders`;
function github(args) {
  const result = spawnSync("gh", args, { cwd: root, encoding: "utf8", stdio: ["ignore", "pipe", "inherit"] });
  if (result.error) throw result.error;
  if (result.status !== 0) throw new Error(`GitHub ${args.slice(0, 2).join(" ")} 失败，退出码 ${result.status ?? result.signal}`);
  return result.stdout.trim();
}
if (githubRepository !== undefined) {
  if (!/^[a-z\d][a-z\d-]*\/[a-z\d_.-]+$/i.test(githubRepository)) throw new Error("--publish-github 需要 GitHub 的 owner/repo");
  const ref = encodeURIComponent(`refs/tags/${githubTag}`);
  const sourceRepository = splitGithubFeed ? GITHUB_PRODUCT_REPOSITORY : githubRepository;
  const tagged = github(["api", `repos/${sourceRepository}/commits/${ref}`, "--jq", ".sha"]);
  if (tagged !== commit) throw new Error(`GitHub 标签 ${githubTag} 与选定候选 ${commit} 不一致`);
}
const edition = productEdition("insiders");
const windows = path.resolve(values.windows ?? path.join(root, "out/packaging/electron-insiders"));
const linux = path.resolve(values.linux ?? path.join(root, "out/packaging/linux-x64-insiders"));
const destination = path.resolve(values.destination);
const linuxCandidate = { target: "linux-x64", source: path.join(linux, "component-release"), build: buildLinux };
const desktopCandidate = { target: "windows-x64", source: path.join(windows, "component-release"), build: buildWindows };
const windowsNpmCandidate = { target: "windows-npm-x64", source: path.join(windows, "runtime/component-release"), build: buildWindows };
const targets = [linuxCandidate, desktopCandidate, ...(publishNpm ? [windowsNpmCandidate] : [])];
const evidenceArgs = values["agent-capability-evidence"]
  ? ["--agent-capability-evidence", path.resolve(values["agent-capability-evidence"])] : [];
async function verifyCandidate({ target, source }) {
  const manifest = JSON.parse(await readFile(path.join(source, "manifest.unsigned.json"), "utf8"));
  readComponentManifest(manifest, target, version, edition.id);
  if (manifest.commit !== commit) throw new Error(`Insiders 组件并非选定提交的构建：${source}`);
}
function run(script, args, capture = false) {
  const result = spawnSync(process.execPath, [script, ...args], {
    cwd: root, env: { ...process.env, BACKYARD_PROJECT_ROOT: root },
    encoding: "utf8", stdio: capture ? ["ignore", "pipe", "inherit"] : "inherit",
  });
  if (result.error) throw result.error;
  if (result.status !== 0) throw new Error(`${script} 失败，退出码 ${result.status ?? result.signal}`);
  return result.stdout;
}

// 保留原始包。所有签名都在临时目录完成，公布渠道前才转入镜像来源。
await Promise.all(targets.filter(({ build }) => !build).map(verifyCandidate));
await mkdir(destination, { recursive: true });
const staging = await mkdtemp(path.join(destination, ".insiders-"));
try {
  if (buildLinux) run(path.join(root, "scripts/release/package-runtime.mjs"), ["--insiders", "--output-root", linux, ...evidenceArgs]);
  if (buildWindows) {
    const publicKey = process.env.BACKYARD_COMPONENT_PUBLIC_KEY?.trim();
    if (!publicKey) throw new Error("Windows Insiders 打包需要在 .env 设置 BACKYARD_COMPONENT_PUBLIC_KEY");
    const publicFile = path.join(staging, "public.pem");
    await writeFile(publicFile, publicKey);
    run(path.join(root, "scripts/release/package-desktop.mjs"), ["--insiders",
      ...(publishNpm ? ["--with-standalone-runtime-packages", "--skip-runtime-installer"] : []), "--output-root", windows,
      "--windows-channel-public-key", publicFile, ...evidenceArgs]);
    if (publishNpm) {
      run(path.join(root, "packaging/runtime/verification/verify-windows-x64.mjs"), ["--output-root", path.join(windows, "runtime")]);
    }
  }
  await Promise.all(targets.filter(({ build }) => build).map(verifyCandidate));

  if (!signingKey) throw new Error("Insiders 签发需要 --signing-key 或 BACKYARD_COMPONENT_SIGNING_KEY_FILE");
  const publicKey = createPublicKey(await readFile(signingKey));
  if (publicKey.asymmetricKeyType !== "ed25519") throw new Error("Insiders 签发需要 Ed25519 私钥");
  const publicPem = publicKey.export({ type: "spki", format: "pem" });
  const release = JSON.parse(await readFile(path.join(windows, "release.json"), "utf8"));
  const trust = release.updateTrust;
  if (release.version !== version || release.commit !== commit || release.edition !== edition.id || trust?.protocol !== COMPONENT_PROTOCOL ||
      trust.edition !== edition.id || trust.channel !== edition.id || trust.public_key !== publicPem) {
    throw new Error("Windows 完整包的更新信任与 Insiders 发布不一致");
  }
  const name = desktopInstallerFilename(version, edition);
  const installer = path.join(windows, "releases", name);
  const digest = await sha256File(installer);
  const checksum = await readFile(installer + ".sha256", "utf8");
  if (release.installers?.length !== 1 || release.installers[0].sha256 !== digest || checksum.trim() !== `${digest}  ${name}`) {
    throw new Error("Windows 完整包与构建记录的摘要不匹配");
  }

  const storage = path.join(staging, "release");
  const channelTargets = [linuxCandidate.target, desktopCandidate.target];
  const indices = channelTargets.map(target => componentChannelObject(target, edition.id));
  for (const index of indices) {
    const current = await readFile(path.join(destination, index)).catch(error => {
      if (error.code !== "ENOENT") throw error;
      return null;
    });
    if (current) {
      const file = path.join(storage, index);
      await mkdir(path.dirname(file), { recursive: true });
      await writeFile(file, current);
    }
  }
  const channelArgs = ["--channel", edition.id, "--sequence", values.sequence, "--expires-at", values["expires-at"], "--isolated-channel"];
  const linuxSources = (values.from ?? [commit]).flatMap(from => ["--from", from]);
  const componentScript = fileURLToPath(new URL("./publish-components.mjs", import.meta.url));
  function signComponent({ source }, ...args) {
    return JSON.parse(run(componentScript, ["--project-root", root, "--component-source", source,
      "--destination", storage, "--signing-key", path.resolve(signingKey), ...evidenceArgs, ...args], true));
  }
  const linuxReview = values["compatibility-evidence"];
  const linuxNpm = signComponent(linuxCandidate, "--npm", ...channelArgs, ...linuxSources,
    ...(linuxReview ? ["--compatibility-evidence", path.resolve(linuxReview)] : []));
  const publications = [linuxNpm];
  if (publishNpm) publications.push(signComponent(windowsNpmCandidate, "--npm"));
  const desktop = signComponent(desktopCandidate, ...channelArgs);
  const signedIndices = await Promise.all(indices.map(index => readFile(path.join(storage, index))));
  const launcher = path.join(linux, "tarballs", `${edition.npmPackage}-${version}.tgz`);
  const launcherPackage = await packageMetadata(launcher);
  if (launcherPackage.name !== edition.npmPackage || launcherPackage.version !== version) {
    throw new Error("Insiders Linux 主包的名称与版本和候选不一致");
  }
  const localLauncher = path.join(storage, "npm/linux-x64", path.basename(launcher));
  await copyFile(launcher, localLauncher);
  const packages = {};
  for (const archive of [localLauncher, linuxNpm.platform_tarball, ...linuxNpm.component_tarballs]) {
    const pkg = await packageMetadata(archive);
    packages[pkg.name] = { ...pkg, dist: { file: path.basename(archive), integrity: await packageIntegrity(archive) } };
  }
  await writeFile(path.join(storage, "npm", `${version}.json`), JSON.stringify(packages));

  // 来源和镜像目录可能位于不同文件系统。先冻结完整包，其余暂存产物与目标同卷。
  await copyFile(installer, path.join(storage, name));
  if (await sha256File(path.join(storage, name)) !== digest) throw new Error("发布前 Windows 完整包已变化");
  await writeFile(path.join(storage, name + ".sha256"), checksum);
  async function retainFiles(directory = "") {
    for (const entry of await readdir(path.join(storage, directory), { withFileTypes: true })) {
      const object = path.posix.join(directory, entry.name);
      if (entry.isDirectory()) {
        await retainFiles(object);
      } else if (!indices.includes(object) && !object.endsWith(".lock")) {
        const file = path.join(storage, object);
        await placeFixed(path.join(destination, object), await sha256File(file), temporary => link(file, temporary));
      }
    }
  }
  await retainFiles();
  const publishedPath = file => path.join(destination, path.relative(storage, file));
  const npm = publications.map(record => ({ ...record, platform_tarball: publishedPath(record.platform_tarball),
    component_tarballs: record.component_tarballs.map(publishedPath) }));
  if (publishNpm) {
    await publishNpmRelease({ launcher, records: npm, edition: edition.id, version });
  }
  for (const [index, target] of channelTargets.entries()) {
    await activateComponentChannel({ destination, target, channel: edition.id, index: signedIndices[index], publicKey: publicPem });
  }
  let githubRelease;
  let githubUpdatesRelease;
  if (githubRepository) {
    const attachments = path.join(staging, "github-assets");
    await mkdir(attachments);
    await Promise.all(desktop.github_assets.map(({ object, name }) => link(path.join(storage, object), path.join(attachments, name))));
    const releaseArgs = ["--prerelease", "--latest=false", "--title", `Backyard Insiders ${version}`];
    const installerAsset = path.join(storage, name);
    const updateAssets = [installerAsset + ".sha256", ...desktop.github_assets.map(({ name }) => path.join(attachments, name))];
    const notes = `Insiders · ${commit}`;
    if (splitGithubFeed) {
      githubUpdatesRelease = github(["release", "create", githubTag, "--repo", GITHUB_UPDATE_REPOSITORY,
        ...releaseArgs, "--notes", notes, ...updateAssets]);
      githubRelease = github(["release", "create", githubTag, "--repo", GITHUB_PRODUCT_REPOSITORY, "--verify-tag",
        ...releaseArgs, "--notes", `${notes}\n\nSHA-256 和更新组件：${githubUpdatesRelease}`, installerAsset]);
    } else {
      githubRelease = github(["release", "create", githubTag, "--repo", githubRepository, "--verify-tag",
        ...releaseArgs, "--notes", notes, installerAsset, ...updateAssets]);
    }
  }
  console.log(JSON.stringify({ commit, version, destination, desktop: { ...desktop, destination }, npm, githubRelease, githubUpdatesRelease }));
} finally {
  await rm(staging, { recursive: true, force: true });
}
