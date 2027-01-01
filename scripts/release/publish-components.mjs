import { mkdtemp, readFile, rm } from "node:fs/promises";
import path from "node:path";
import { parseArgs } from "node:util";
import { componentChannelObject, githubReleaseAssetName } from "../../packages/launcher/src/configuration/component-manifest.mjs";
import { productEdition } from "../../packages/launcher/src/configuration/product-edition.mjs";
import { publishComponentRelease } from "../../packaging/runtime/component-release.mjs";
import { packRuntimeNpmPackages, readPreviousNpmComponents } from "../../packaging/runtime/component-npm.mjs";
import { assertReleaseSource, migrationComparison } from "./source-policy.mjs";
import { gitText, repositoryContext } from "../launch/worktree/repository.mjs";
import { requireAgentCapabilities } from "./agent-capabilities.mjs";

const { values } = parseArgs({ options: {
  help: { type: "boolean", short: "h" },
  "project-root": { type: "string" },
  "component-source": { type: "string" },
  "agent-capability-evidence": { type: "string" },
  "destination": { type: "string" },
  "signing-key": { type: "string" },
  "npm": { type: "boolean" },
  "channel": { type: "string" },
  "sequence": { type: "string" },
  "expires-at": { type: "string" },
  "from": { type: "string", multiple: true },
  "compatibility-evidence": { type: "string" },
  "isolated-channel": { type: "boolean" },
  "development": { type: "boolean" },
} });
if (values.help) {
  console.log(`用法：bun run release:components --component-source <未签名组件目录> --destination <签发产物目录>
  [--project-root <release checkout>] [--signing-key <Ed25519 私钥文件>] [--development]
  [--agent-capability-evidence <文件>]
  [--npm] [--channel <名称> --sequence <递增序号> --expires-at <UTC ISO 时间> [--isolated-channel]]
  [--from <Linux 在线来源完整 SHA>] [--compatibility-evidence <审查记录文件>]

源目录需包含 manifest.unsigned.json。签发清单和渠道索引写入目标目录。
私钥也可通过 BACKYARD_COMPONENT_SIGNING_KEY_FILE 提供。--npm 仅用于后台组件包。`);
  process.exit(0);
}
for (const option of ["component-source", "destination"]) {
  if (!values[option]) throw new Error(`必须显式提供 --${option}`);
}
const signingKeyFile = values["signing-key"] ?? process.env.BACKYARD_COMPONENT_SIGNING_KEY_FILE?.trim();
if (!signingKeyFile) throw new Error("请提供 --signing-key 或在签发端设置 BACKYARD_COMPONENT_SIGNING_KEY_FILE");
const root = path.resolve(values["project-root"] ?? process.cwd());
const source = path.resolve(values["component-source"]);
const destination = path.resolve(values.destination);
const release = assertReleaseSource(root, { development: values.development === true });
const manifest = JSON.parse(await readFile(path.join(source, "manifest.unsigned.json"), "utf8"));
const { version } = JSON.parse(await readFile(path.join(root, "package.json"), "utf8"));
if (manifest.commit !== release.commit || manifest.version !== version) {
  throw new Error(`组件构建来源与选定发行候选不一致: ${manifest.commit}@${manifest.version}`);
}
if (!values.channel && (values.sequence || values["expires-at"] || values.from ||
    values["isolated-channel"] || values["compatibility-evidence"])) {
  throw new Error("发布序号、有效期及允许来源需要显式指定 --channel");
}
if (values.npm && manifest.product !== "runtime") throw new Error("--npm 只接受后台运行时组件");
const edition = productEdition(manifest.edition);
if (values.channel && (values.channel === "insiders") !== (edition.id === "insiders")) {
  throw new Error("Insiders 产物只能发布到 insiders 渠道，该渠道仅接受 Insiders 产物");
}
if (values["isolated-channel"] && values.channel === "stable") {
  throw new Error("隔离签名渠道不能使用 stable 名称");
}
const linuxChannel = values.channel && manifest.target === "linux-x64";
if (!linuxChannel && (values.from || values["compatibility-evidence"])) {
  throw new Error("--from 和 --compatibility-evidence 仅适用于 Linux npm 更新渠道");
}
if (linuxChannel) {
  const context = repositoryContext(root);
  const evidencePath = values["compatibility-evidence"];
  const reviews = evidencePath ? JSON.parse(await readFile(path.resolve(evidencePath), "utf8")) : [];
  if (!Array.isArray(reviews) || new Set(reviews.map(review => review.from)).size !== reviews.length ||
      reviews.some(review => review.to !== release.commit || !values.from?.includes(review.from) ||
        typeof review.evidence !== "string" || !review.evidence.trim())) {
    throw new Error("兼容证据须对应本次渠道中完整且唯一的来源和目标提交，并说明验证结果");
  }
  for (const from of values.from ?? []) {
    if (!/^[a-f\d]{40}$/.test(from)) throw new Error(`在线来源必须是完整提交 SHA：${from}`);
    // 发行自身用于首次发布或只允许完整包升级的渠道索引。
    if (from === release.commit) continue;
    const comparison = migrationComparison(context, { source: from, candidate: release.commit });
    if (!values["isolated-channel"] && !comparison.source_in_release_window) {
      throw new Error(`在线来源不在最近两次已验收发布中：${from}`);
    }
    const differences = comparison.contracts.filter((entry) => entry.status !== "unchanged");
    const review = reviews.find(item => item.from === from);
    if (review) {
      const reviewed = review.contracts ?? {};
      const ordered = review.ordered_paths ?? {};
      const fixed = review.fixed_paths ?? {};
      const addedFiles = new Set(gitText(context.root, ["diff", "--name-only", "--diff-filter=A", "--no-renames", "-z",
        from, release.commit, "--"]).split("\0"));
      const fixedEntries = differences.filter(entry => entry.status === "fixed-maintenance-review");
      if (!differences.length || differences.some(entry => {
        const { id, status } = entry;
        if (JSON.stringify(entry.changed_contract_files) !== JSON.stringify(reviewed[id])) return true;
        if (status === "fixed-maintenance-review" && values["isolated-channel"]) {
          const edges = entry.fixed_migrations.filter(step => step.from === entry.from_version);
          // 同版维护只接受当前来源新增的单一资产转换，历史步骤的变更仍须拒绝。
          if (entry.from_version === entry.to_version &&
              (entry.added_migrations.length !== 1 || entry.removed_migrations.length || !edges[0]?.artifact)) return true;
          return edges.length !== 1 || edges[0].to !== entry.to_version || !edges[0].matches_source_ref ||
            JSON.stringify(edges[0]) !== JSON.stringify(fixed[id]);
        }
        // 首次新增的 v1 owner 只初始化空库；既有文件缺声明仍由原门禁拒绝。
        if (status === "missing-source-declaration" && values["isolated-channel"] && entry.to_version === 1 &&
            !entry.fixed_migrations.length && entry.changed_contract_files.length &&
            entry.changed_contract_files.every(file => addedFiles.has(file))) return false;
        return Boolean(entry.added_migrations.length || entry.removed_migrations.length) ||
          (status !== "same-version-contract-files-changed" && (
            status !== "ordered-path-registered" || entry.changed_ordered_steps.length ||
            JSON.stringify(entry.registered_path) !== JSON.stringify(ordered[id])
          ));
      }) ||
        Object.keys(reviewed).length !== differences.length ||
        Object.keys(ordered).length !== differences.filter(entry => entry.status === "ordered-path-registered").length ||
        Object.keys(fixed).length !== fixedEntries.length) {
        throw new Error(`在线迁移验收须覆盖全部合同变更和到达目标的登记路径：${from} ${JSON.stringify(differences)}`);
      }
      console.error(`已核对在线升级来源：${from} → ${release.commit}，证据 ${review.evidence}`);
      continue;
    }
    if (differences.length) {
      throw new Error(`此来源需要显式维护，不能发布为在线更新：${from} ${JSON.stringify(differences)}`);
    }
  }
}
const signed = await publishComponentRelease({
  source, destination,
  ...(release.purpose === "release-candidate" && {
    applicationDigest: requireAgentCapabilities(root, release.commit, manifest.target, values["agent-capability-evidence"], source)
      .coverage.application_archive_sha256,
  }),
  privateKey: await readFile(path.resolve(signingKeyFile)),
  channel: values.channel && {
    name: values.channel,
    sequence: Number(values.sequence),
    expiresAt: values["expires-at"],
    ...(linuxChannel && { sources: values.from ?? [] }),
  },
});
if (values.npm) {
  const directory = await mkdtemp(path.join(destination, ".npm-"));
  try {
    const previous = await readPreviousNpmComponents(path.join(path.dirname(source), "build-result.json"));
    const { platformTarball, componentTarballs } = await packRuntimeNpmPackages({
      projectRoot: root, directory, signed, storage: destination, channel: values.channel, previous,
    }, path.join(destination, "npm", manifest.target));
    console.log(JSON.stringify({ commit: release.commit, version, platform_tarball: platformTarball, component_tarballs: componentTarballs }));
  } finally {
    await rm(directory, { recursive: true, force: true });
  }
} else {
  const objects = [signed.object, ...signed.manifest.components.map(component => component.archive)];
  if (values.channel) objects.push(componentChannelObject(manifest.target, values.channel));
  console.log(JSON.stringify({ commit: release.commit, version, destination, manifest: signed.object, sha256: signed.digest,
    github_assets: objects.map(object => ({ object, name: githubReleaseAssetName(object) })) }));
}
