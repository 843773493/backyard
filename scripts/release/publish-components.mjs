import { readFile } from "node:fs/promises";
import path from "node:path";
import { parseArgs } from "node:util";
import { componentChannelObject } from "../../packages/launcher/src/configuration/component-manifest.mjs";
import { publishComponentRelease } from "../../packaging/runtime/component-release.mjs";
import { packComponentNpmPackage, stageComponentNpmPackage } from "../../packaging/runtime/component-npm.mjs";
import { assertReleaseSource, migrationComparison } from "./source-policy.mjs";
import { repositoryContext } from "../launch/worktree/repository.mjs";

const { values } = parseArgs({ options: {
  "project-root": { type: "string" },
  "component-output": { type: "string" },
  "destination": { type: "string" },
  "signing-key": { type: "string" },
  "npm-component-url": { type: "string" },
  "npm-channel": { type: "string" },
  "channel": { type: "string" },
  "sequence": { type: "string" },
  "expires-at": { type: "string" },
  "from": { type: "string", multiple: true },
  "compatibility-evidence": { type: "string" },
  "isolated-channel": { type: "boolean" },
  "development": { type: "boolean" },
} });
for (const option of ["component-output", "destination", "signing-key"]) {
  if (!values[option]) throw new Error(`必须显式提供 --${option}`);
}
const root = path.resolve(values["project-root"] ?? process.cwd());
const source = path.resolve(values["component-output"]);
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
if (values["npm-channel"] !== undefined) {
  if (!values["npm-component-url"] || manifest.target !== "linux-x64") {
    throw new Error("--npm-channel 需要 Linux x64 GNU 组件和 --npm-component-url");
  }
  componentChannelObject(manifest.target, values["npm-channel"]);
}
if (values["isolated-channel"] && (values.channel === "stable" || values["npm-channel"] === "stable")) {
  throw new Error("隔离签名渠道不能使用 stable 名称");
}
if (values.channel) {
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
    const comparison = migrationComparison(context, { source: from, candidate: release.commit });
    if (!values["isolated-channel"] && !comparison.source_in_release_window) {
      throw new Error(`在线来源不在最近两次已验收发布中：${from}`);
    }
    const differences = comparison.contracts.filter((entry) => entry.status !== "unchanged");
    const review = reviews.find(item => item.from === from);
    if (review) {
      const reviewed = review.contracts ?? {};
      if (!differences.length || differences.some(entry =>
        entry.status !== "same-version-contract-files-changed" ||
        entry.added_migrations.length || entry.removed_migrations.length ||
        JSON.stringify(entry.changed_contract_files) !== JSON.stringify(reviewed[entry.id])) ||
        Object.keys(reviewed).length !== differences.length) {
        throw new Error(`兼容证据只适用于已核对的同版变更：${from} ${JSON.stringify(differences)}`);
      }
      console.error(`已核对同版数据兼容性：${from} → ${release.commit}，证据 ${review.evidence}`);
      continue;
    }
    if (differences.length) {
      throw new Error(`此来源需要显式维护，不能发布为在线更新：${from} ${JSON.stringify(differences)}`);
    }
  }
}
const signed = await publishComponentRelease({
  source, destination,
  privateKey: await readFile(path.resolve(values["signing-key"])),
  channel: values.channel && {
    name: values.channel,
    sequence: Number(values.sequence),
    expiresAt: values["expires-at"],
    sources: values.from ?? [],
  },
});
let platformTarball;
if (values["npm-component-url"]) {
  const packageRoot = await stageComponentNpmPackage({
    projectRoot: root, directory: path.join(source, "npm-stage"), signed, baseUrl: values["npm-component-url"],
    channel: values["npm-channel"],
  });
  platformTarball = await packComponentNpmPackage(packageRoot, path.join(source, "npm-tarballs"));
}
console.log(JSON.stringify({ commit: release.commit, version, destination, manifest: signed.object,
  sha256: signed.digest, platform_tarball: platformTarball }));
