import path from "node:path";
import { spawnSync } from "node:child_process";
import { realpathSync } from "node:fs";
import { randomUUID } from "node:crypto";
import { fileURLToPath } from "node:url";
import { assertCleanCheckout } from "../launch/worktree/configuration.mjs";
import { commitFor, git, gitText, readMetadata, repositoryContext } from "../launch/worktree/repository.mjs";

const prefix = "refs/backyard/releases/";

export function releaseBaselines(context) {
  const refs = gitText(context.root, ["for-each-ref", "--format=%(refname)", prefix]).split("\n").filter(Boolean);
  return refs.map((ref) => {
    const tag = gitText(context.root, ["cat-file", "tag", ref]);
    const record = JSON.parse(tag.slice(tag.indexOf("\n\n") + 2));
    if (record.schema_version !== 1 || typeof record.evidence !== "string" || !record.evidence.trim() ||
        !record.accepted_by_user || !record.recorded_at || commitFor(context.root, record.commit) !== record.commit || commitFor(context.root, ref) !== record.commit) throw new Error(`发布基线记录非法: ${ref}`);
    return { ...record, ref };
  }).sort((a, b) => b.recorded_at.localeCompare(a.recorded_at) || b.ref.localeCompare(a.ref));
}

export function recordAcceptedRelease(context, ref, evidence, acceptedByUser) {
  if (!acceptedByUser || !evidence?.trim()) throw new Error("仅在用户完整验收并已用于发布后，显式提供 --accepted-by-user --evidence=<验收及发布记录>");
  const commit = commitFor(context.checkout, ref);
  if (releaseBaselines(context).some((record) => record.commit === commit)) throw new Error("该提交已登记发布基线");
  const record = { schema_version: 1, commit, accepted_by_user: true, evidence, recorded_at: new Date().toISOString() };
  const name = `${prefix}${record.recorded_at.replaceAll(/[:.]/g, "-")}-${randomUUID().slice(0, 8)}`;
  const identity = gitText(context.root, ["var", "GIT_COMMITTER_IDENT"]);
  const tag = git(context.root, ["mktag"], { input: `object ${commit}\ntype commit\ntag ${name.slice(prefix.length)}\ntagger ${identity}\n\n${JSON.stringify(record)}\n` }).stdout.toString().trim();
  git(context.root, ["update-ref", name, tag, ""]);
  return { ...record, ref: name };
}

function versionDeclarations(root, commit) {
  const args = ["grep", "-l", "-z", "-I", "-F", "-e", "backyard.version:", "-e", "backyard.migrations:", commit, "--"];
  const result = git(root, args, { allowFailure: true });
  if (result.status === 1 && !result.stderr.length && !result.stdout.length) return {};
  if (result.status !== 0) throw new Error(`读取 ${commit} 的持久化版本声明失败: ${result.stderr}`);
  return Object.fromEntries(result.stdout.toString("utf8").split("\0").filter((object) => /\.(py|ts)$/.test(object)).map((object) => [
    object.slice(commit.length + 1), git(root, ["cat-file", "blob", object]).stdout.toString("utf8"),
  ]));
}

function compareVersionDeclarations(context, from, to) {
  const before = versionDeclarations(context.root, from);
  const after = versionDeclarations(context.root, to);
  if (!Object.keys(before).length && !Object.keys(after).length) return [];
  const changedFiles = gitText(context.root, ["diff", "--name-only", "--no-renames", "-z", from, to, "--"])
    .split("\0").filter(Boolean);
  const checker = fileURLToPath(new URL("./version-declarations.py", import.meta.url));
  const result = spawnSync("uv", ["run", "--no-project", "--no-python-downloads", "--offline", "python", "-IB", checker], {
    cwd: context.checkout, input: JSON.stringify({ before, after, changedFiles, from }),
    encoding: "utf8", timeout: 30_000, windowsHide: true,
  });
  if (result.error) throw result.error;
  if (result.status !== 0) throw new Error(`持久化版本检查失败: ${result.stderr}`);
  return JSON.parse(result.stdout);
}

export function migrationComparison(context, { source, candidate } = {}) {
  const baselines = releaseBaselines(context).slice(0, 2);
  const current = baselines[0]?.commit;
  const previous = baselines[1]?.commit;
  const explicit = source !== undefined;
  const to = candidate === undefined ? current : commitFor(context.checkout, candidate);
  const from = explicit ? commitFor(context.checkout, source) : candidate === undefined ? previous : current;
  if (!from || !to) return { baselines, from: from ?? null, to: to ?? null, status: "missing-release-baseline", files: [], note: "不能将开发 HEAD/HEAD~1 当作已验收版本；未自动迁移任何数据" };
  return {
    baselines, from, to, status: "review-required",
    comparison_basis: explicit ? "explicit-refs" : "release-baselines",
    source_in_release_window: baselines.some((entry) => entry.commit === from),
    files: gitText(context.root, ["diff", "--name-status", from, to, "--", "configs", "app", "protocol", "packages/launcher"]).split("\n").filter(Boolean),
    contracts: compareVersionDeclarations(context, from, to),
    note: "有序路径只表示原清单覆盖。显式维护按方案列出，运行条件及跨资源发布顺序由原入口核验。",
  };
}

export function assertReleaseSource(projectRoot, { development = false } = {}) {
  const context = repositoryContext(projectRoot);
  const requestedRoot = development
    ? realpathSync.native(projectRoot)
    : path.resolve(projectRoot);
  if (context.checkout !== requestedRoot) throw new Error("打包目录必须为 checkout 根目录");
  const [commit, date] = gitText(projectRoot, ["show", "-s", "--format=%H%n%cI", "HEAD"]).split(/\r?\n/);
  if (development) return { projectRoot, commit, date, purpose: "development-verification" };
  const metadata = readMetadata(projectRoot);
  if (projectRoot !== path.join(context.pool, "release") || metadata?.role !== "release" || metadata.primary_root !== context.root || metadata.archived) throw new Error("正式发布必须从受管 out/worktrees/release 构建；定向构建验证请显式传 --development");
  if (git(projectRoot, ["symbolic-ref", "-q", "HEAD"], { allowFailure: true }).status === 0) throw new Error("release 必须 detached，先选定明确提交");
  if (metadata.base_commit !== commit) throw new Error("release HEAD 与选定提交不一致，请运行 bun run worktree sync release --ref <候选提交>");
  assertCleanCheckout(projectRoot);
  return { projectRoot, commit, date, purpose: "release-candidate" };
}
