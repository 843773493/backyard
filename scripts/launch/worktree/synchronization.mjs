import { existsSync, lstatSync, readFileSync, rmSync } from "node:fs";
import path from "node:path";
import { randomUUID } from "node:crypto";
import { assertNoLinkedParents, atomicJson, commitFor, git, gitText, metadataPath, relativeFile } from "./repository.mjs";
import { assertCleanCheckout, syncDevEnvironment } from "./configuration.mjs";

function privateIndex(checkout, action) {
  const index = path.join(gitText(checkout, ["rev-parse", "--absolute-git-dir"]), `backyard-index-${randomUUID()}`);
  const run = (args, options = {}) => git(checkout, args, { ...options, environment: { GIT_INDEX_FILE: index } });
  try { return action(run); }
  finally { rmSync(index, { force: true }); rmSync(`${index}.lock`, { force: true }); }
}

function entries(checkout, tree) {
  const result = new Map();
  for (const raw of git(checkout, ["ls-tree", "-r", "-z", "--full-tree", tree]).stdout.toString().split("\0")) {
    if (!raw) continue;
    const separator = raw.indexOf("\t");
    const [mode, , hash] = raw.slice(0, separator).split(" ");
    result.set(raw.slice(separator + 1), { mode, hash });
  }
  return result;
}

const same = (first, second) => first?.mode === second?.mode && first?.hash === second?.hash;
const nulPaths = files => Buffer.from(files.map(file => `${file}\0`).join(""));

function validateFiles(checkout, files, baseline, { committed = false } = {}) {
  for (const file of files) {
    const absolute = path.join(checkout, file);
    assertNoLinkedParents(checkout, absolute);
    if (existsSync(absolute) && !lstatSync(absolute).isFile()) throw new Error(`只能同步普通文件或删除: ${file}`);
    if (baseline.get(file) && !["100644", "100755"].includes(baseline.get(file).mode)) {
      throw new Error(`同步路径不是普通 blob: ${file}`);
    }
  }
  // 忽略检查一次消费全部未跟踪候选，不逐文件启动 Git，也不枚举 node_modules。
  const untracked = committed ? [] : files.filter(file => !baseline.has(file));
  if (untracked.length) {
    // check-ignore 的 stdin 本来就是字面路径，不支持全局 literal pathspec magic。
    const ignored = git(checkout, ["--no-literal-pathspecs", "check-ignore", "--no-index", "--stdin", "-z"], { input: nulPaths(untracked), allowFailure: true });
    if (ignored.status !== 0 && ignored.status !== 1) throw new Error(`Git 忽略检查失败: ${ignored.stderr}`);
    if (ignored.stdout.length) throw new Error(`拒绝通过源码补丁同步忽略文件: ${ignored.stdout.toString().split("\0")[0]}`);
  }
}

function snapshot(checkout, files, head, baseline) {
  return privateIndex(checkout, run => {
    run(["read-tree", head]);
    const selected = files.filter(file => existsSync(path.join(checkout, file)) || baseline.has(file));
    if (selected.length) run(["add", "-f", "-A", "--pathspec-from-file=-", "--pathspec-file-nul"], { input: nulPaths(selected) });
    return run(["write-tree"]).stdout.toString().trim();
  });
}

function hasStaging(checkout, selected) {
  // 改名按删除和新增检查，避免只返回新名而漏掉选中的旧路径。
  return git(checkout, ["diff", "--cached", "--no-renames", "--name-only", "-z"]).stdout.toString()
    .split("\0").some(file => file && (selected === null || selected.has(file)));
}

export function synchronize(context, target, metadata, inputFiles, { ref } = {}) {
  const committed = ref !== undefined;
  const release = metadata.role === "release";
  if (release && !committed) throw new Error("release 不接收文件同步；请使用 sync release --ref <提交>");
  if (metadata.sync_source && metadata.sync_source !== context.root) throw new Error("同步来源与已有记录不一致");
  const sourceHead = committed ? commitFor(context.root, ref) : gitText(context.root, ["rev-parse", "HEAD"]);
  const targetHead = gitText(target, ["rev-parse", "HEAD"]);
  const sourceBase = entries(context.root, sourceHead);
  const targetBase = entries(target, targetHead);
  if (metadata.role === "dev" && (sourceBase.has(".env") || targetBase.has(".env"))) {
    throw new Error("固定 dev 不接受跟踪 .env 的源码");
  }
  let files;
  if (committed) {
    const directory = gitText(target, ["rev-parse", "--absolute-git-dir"]);
    const operation = ["MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD", "rebase-merge", "rebase-apply", "sequencer"]
      .find(name => existsSync(path.join(directory, name)));
    if (operation) throw new Error(`目标存在未完成的 Git 操作，请先完成或中止: ${operation}`);
    const ancestor = git(target, ["merge-base", "--is-ancestor", targetHead, sourceHead], { allowFailure: true });
    if (ancestor.status !== 0) throw new Error(`目标提交不能快进到所选提交，保留现状: ${targetHead} -> ${sourceHead}`);
    // 只接管确实需要更新的路径；未涉及的目标独有编辑和本地文件保持原样。
    const candidates = new Set([...sourceBase.keys(), ...targetBase.keys(), ...Object.keys(metadata.synced_files ?? {})]);
    files = [...candidates].filter(file => !same(sourceBase.get(file), targetBase.get(file)) ||
      (Object.hasOwn(metadata.synced_files ?? {}, file) && !same(metadata.synced_files[file], sourceBase.get(file))));
  } else {
    files = [...new Set(inputFiles)];
    if (!files.length) throw new Error("sync 必须指定 --ref 或完整切片的文件");
  }
  const updatesModules = files.some(file => sourceBase.get(file)?.mode === "160000" || targetBase.get(file)?.mode === "160000");
  const devModules = committed && metadata.role === "dev" && (updatesModules || metadata.pending_submodules);
  if (release || devModules) {
    if (release && git(target, ["symbolic-ref", "-q", "HEAD"], { allowFailure: true }).status !== 1) throw new Error("release 必须为 detached HEAD");
    const pendingSubmodules = release ? targetHead === sourceHead && metadata.base_commit !== sourceHead
      : metadata.pending_submodules === targetHead;
    assertCleanCheckout(target, { pendingSubmodules, release });
    if (files.some(file => targetBase.get(file)?.mode === "160000" && sourceBase.get(file)?.mode !== "160000")) {
      throw new Error("所选提交移除或替换了子模块路径，请单独处理原目录");
    }
    if (devModules) syncDevEnvironment(context, target);
    const changed = targetHead !== sourceHead || pendingSubmodules;
    // 含子模块的快进统一交给 Git，普通文件补丁无法表达 gitlink。
    if (targetHead !== sourceHead) {
      git(target, ["-c", "merge.autoStash=false", "-c", "submodule.recurse=false", "merge", "--ff-only", "--no-overwrite-ignore", sourceHead]);
    }
    if (pendingSubmodules || updatesModules) {
      if (devModules) atomicJson(metadataPath(target), { ...metadata, pending_submodules: sourceHead });
      git(target, ["submodule", "update", "--init", "--recursive", "--checkout"]);
      assertCleanCheckout(target, { release });
    }
    if (changed) {
      if (gitText(target, ["rev-parse", "HEAD"]) !== sourceHead) throw new Error("目标 HEAD 与本次候选不一致，未更新记录");
      const { synced_files, pending_submodules, ...retained } = metadata;
      atomicJson(metadataPath(target), release ? { ...metadata, base_commit: sourceHead } : { ...retained, sync_source: context.root });
    }
    return { target, mode: "commit", source_commit: sourceHead, target_commit: sourceHead, file_count: files.length, changed };
  }
  for (const file of files) relativeFile(file);
  const stagedScope = committed ? null : new Set(files);
  if (hasStaging(target, stagedScope)) throw new Error("目标同步范围已有暂存改动，请先处理");
  if (!committed) validateFiles(context.root, files, sourceBase);
  validateFiles(target, files, targetBase, { committed });
  for (const file of files) {
    const entry = sourceBase.get(file);
    if (entry && !["100644", "100755"].includes(entry.mode)) throw new Error(`同步路径不是普通 blob，请单独处理子模块: ${file}`);
  }
  const sourceTree = committed ? sourceHead : snapshot(context.root, files, sourceHead, sourceBase);
  const desiredEntries = committed ? sourceBase : entries(context.root, sourceTree);
  const targetTree = snapshot(target, files, targetHead, targetBase);
  const actual = entries(target, targetTree);
  const desired = Object.create(null);
  for (const file of files) {
    const expected = Object.hasOwn(metadata.synced_files ?? {}, file) ? metadata.synced_files[file] : targetBase.get(file);
    desired[file] = desiredEntries.get(file) ?? null;
    if (!same(actual.get(file), expected) && !same(actual.get(file), desired[file])) throw new Error(`目标存在重叠修改或基础不兼容: ${file}`);
  }
  const desiredTree = committed ? sourceHead : privateIndex(target, run => {
    run(["read-tree", targetTree]);
    const updates = files.map(file => desired[file]
      ? `${desired[file].mode} ${desired[file].hash}\t${file}\0`
      : `0 ${"0".repeat(40)}\t${file}\0`).join("");
    run(["update-index", "-z", "--index-info"], { input: Buffer.from(updates) });
    return run(["write-tree"]).stdout.toString().trim();
  });
  const patch = git(context.root, ["diff", "--binary", "--full-index", targetTree, desiredTree]).stdout;
  if ((!committed && (gitText(context.root, ["rev-parse", "HEAD"]) !== sourceHead || snapshot(context.root, files, sourceHead, sourceBase) !== sourceTree)) ||
      gitText(target, ["rev-parse", "HEAD"]) !== targetHead || snapshot(target, files, targetHead, targetBase) !== targetTree ||
      hasStaging(target, stagedScope)) {
    throw new Error("同步准备期间源码或暂存区变化，请重试本次同步");
  }
  if (patch.length) {
    git(target, ["apply", "--check", "--binary", "--whitespace=nowarn", "-"], { input: patch });
  }
  const envUpdated = metadata.role === "dev" && syncDevEnvironment(context, target);
  if (patch.length) {
    git(target, ["apply", "--binary", "--whitespace=nowarn", "-"], { input: patch });
  }
  if (committed) {
    // 已核验并应用的同步内容先成为目标 index，Git 才能接管旧文件同步留下的脏状态。
    // 不切换分支、不 stash/reset，根 worktree 的 index 始终不参与写入。
    git(target, ["read-tree", sourceHead]);
    git(target, ["-c", "merge.autoStash=false", "merge", "--ff-only", sourceHead]);
    const { synced_files: _syncedFiles, ...retained } = metadata;
    atomicJson(metadataPath(target), { ...retained, sync_source: context.root });
  } else {
    atomicJson(metadataPath(target), { ...metadata, sync_source: context.root, synced_files: { ...metadata.synced_files, ...desired } });
  }
  return { target, mode: committed ? "commit" : "files", source_commit: sourceHead,
    target_commit: committed ? sourceHead : targetHead, file_count: files.length,
    changed: envUpdated || patch.length > 0 || (committed && sourceHead !== targetHead) };
}

export function readSyncFiles(file) {
  const names = JSON.parse(readFileSync(file, "utf8"));
  if (!Array.isArray(names) || names.some(name => typeof name !== "string")) throw new Error("--files-from 要求 JSON 字符串数组");
  return names;
}
