import { afterAll, expect, test } from "bun:test";
import { chmodSync, copyFileSync, existsSync, mkdirSync, readFileSync, rmSync, statSync, symlinkSync, writeFileSync } from "node:fs";
import path from "node:path";
import { randomUUID } from "node:crypto";
import { spawnSync } from "node:child_process";
import { main } from "../worktree.mjs";
import { git, gitText, readMetadata, repositoryContext } from "../worktree/repository.mjs";
import { setupWorktree } from "../worktree/configuration.mjs";
import { main as releasePolicy } from "../../release/policy.mjs";
import { assertReleaseSource } from "../../release/source-policy.mjs";
import { archiveWorktree } from "../worktree/lifecycle.mjs";

const project = process.cwd();
const runId = randomUUID();
const output = path.join(project, "out/tests/scripts/launch/tests/worktree");
const workspace = path.join(output, "workspace", runId);
const artifacts = path.join(output, "artifacts", runId);
mkdirSync(workspace, { recursive: true });
mkdirSync(artifacts, { recursive: true });
const observations = [];
afterAll(() => writeFileSync(path.join(artifacts, "observations.json"), JSON.stringify(observations, null, 2)));

function fixture(name) {
  const root = path.join(workspace, name);
  mkdirSync(path.join(root, "configs"), { recursive: true });
  git(root, ["init", "-q"]);
  git(root, ["config", "user.email", "fixture@example.invalid"]);
  git(root, ["config", "user.name", "Fixture"]);
  for (const file of ["worktree_inline.jsonc", "worktree_schema.jsonc"]) copyFileSync(path.join(project, "configs", file), path.join(root, "configs", file));
  writeFileSync(path.join(root, ".gitignore"), "out/\n.env*\n*_local.jsonc\n");
  writeFileSync(path.join(root, "tracked.txt"), "base\n");
  writeFileSync(path.join(root, "delete.txt"), "delete\n");
  writeFileSync(path.join(root, "package.json"), '{"name":"fixture","version":"0.0.2"}\n');
  git(root, ["add", "."]); git(root, ["commit", "-qm", "initial"]);
  return root;
}

test("真实 Git CLI 创建、配置复制、增量同步和冲突保护保留源 index", async () => {
  const root = fixture("sync");
  writeFileSync(path.join(root, ".env"), "PRIVATE_TOKEN=fixture-do-not-log\n");
  writeFileSync(path.join(root, "configs/worktree_local.jsonc"), '{"runtime":{"worktrees":{"setup_scopes":[]}}}');
  mkdirSync(path.join(root, "out/development-runtime/backyard-home"), { recursive: true });
  writeFileSync(path.join(root, "out/development-runtime/backyard-home/private"), "not copied");
  const result = await main(["create", "dev", "HEAD", "--no-setup"], path.join(root, "configs"));
  const target = result.target;
  expect(readFileSync(path.join(target, ".env"), "utf8")).toContain("PRIVATE_TOKEN");
  expect(JSON.stringify(result)).not.toContain("fixture-do-not-log");
  expect(existsSync(path.join(target, "out/development-runtime/backyard-home/private"))).toBe(false);
  writeFileSync(path.join(root, "tracked.txt"), "staged\n");
  git(root, ["add", "tracked.txt"]);
  writeFileSync(path.join(root, "tracked.txt"), "unstaged final\n");
  writeFileSync(path.join(root, "new.bin"), Buffer.from([0, 255, 1, 2]));
  rmSync(path.join(root, "delete.txt"));
  const index = readFileSync(path.join(root, ".git/index"));
  const first = await main(["sync", "dev", "tracked.txt", "new.bin", "delete.txt"], root);
  expect(first.changed).toBe(true);
  expect(readFileSync(path.join(target, "tracked.txt"), "utf8")).toBe("unstaged final\n");
  expect(readFileSync(path.join(target, "new.bin"))).toEqual(Buffer.from([0, 255, 1, 2]));
  expect(existsSync(path.join(target, "delete.txt"))).toBe(false);
  expect(readFileSync(path.join(root, ".git/index"))).toEqual(index);
  expect((await main(["sync", "dev", "tracked.txt", "new.bin", "delete.txt"], root)).changed).toBe(false);
  if (process.platform !== "win32") {
    chmodSync(path.join(root, "tracked.txt"), 0o755);
    await main(["sync", "dev", "tracked.txt"], root);
    expect(statSync(path.join(target, "tracked.txt")).mode & 0o100).toBe(0o100);
  }
  writeFileSync(path.join(target, "unrelated.txt"), "another agent\n");
  writeFileSync(path.join(root, "tracked.txt"), "next\n");
  await main(["sync", "dev", "tracked.txt"], root);
  expect(readFileSync(path.join(target, "unrelated.txt"), "utf8")).toBe("another agent\n");
  writeFileSync(path.join(target, "tracked.txt"), "conflict\n");
  writeFileSync(path.join(root, "new.txt"), "atomic check\n");
  await expect(main(["sync", "dev", "new.txt", "tracked.txt"], root)).rejects.toThrow("重叠修改");
  expect(existsSync(path.join(target, "new.txt"))).toBe(false);
  await expect(main(["sync", "dev", ".env"], root)).rejects.toThrow("忽略文件");
  const experiment = await main(["create", "experiment", "HEAD", "nested", "--no-setup"], target);
  expect(experiment.target).toStartWith(path.join(root, "out/worktrees"));
  expect(repositoryContext(experiment.target).root).toBe(root);
  expect(experiment.port_offset).not.toBe(result.port_offset);
  observations.push({ name: "sync", first, experiment, sourceIndexPreserved: true });
}, 30000);

test("首次同步接受源中新提交，同时保护目标尚未同步过的独有编辑", async () => {
  const root = fixture("committed-sync");
  const {target} = await main(["create", "dev", "HEAD", "--no-setup"], root);
  writeFileSync(path.join(root, "tracked.txt"), "committed source\n");
  writeFileSync(path.join(root, "delete.txt"), "another committed change\n");
  git(root, ["add", "tracked.txt", "delete.txt"]);
  git(root, ["commit", "-qm", "source advances after dev creation"]);
  writeFileSync(path.join(target, "delete.txt"), "target private edit\n");
  await expect(main(["sync", "dev", "tracked.txt", "delete.txt"], root)).rejects.toThrow("重叠修改");
  expect(readFileSync(path.join(target, "tracked.txt"), "utf8")).toBe("base\n");
  await main(["sync", "dev", "tracked.txt"], root);
  expect(readFileSync(path.join(target, "tracked.txt"), "utf8")).toBe("committed source\n");
  expect(readFileSync(path.join(target, "delete.txt"), "utf8")).toBe("target private edit\n");
});

test("创建互斥、失败初始化可重试、setup 顺序及未知范围拒绝", async () => {
  const root = fixture("locking");
  const results = await Promise.allSettled([main(["create", "dev", "HEAD", "--no-setup"], root), main(["create", "dev", "HEAD", "--no-setup"], root)]);
  expect(results.filter((result) => result.status === "fulfilled")).toHaveLength(1);
  expect(results.filter((result) => result.status === "rejected")).toHaveLength(1);
  const calls = [];
  setupWorktree(root, ["python", "root", "web", "workbench"], (command, args) => { calls.push([command, args]); return { status: 0 }; });
  expect(calls.map(([command]) => command)).toEqual(["git", "bun", "uv", "bun", "bun", "bun", "bun"]);
  const releaseCalls = setupWorktree(root, ["python", "root"], () => ({ status: 0 }), { frozen: true });
  expect(releaseCalls.slice(0, 3)).toEqual([
    ["bun", ["scripts/plugins/prepare-product-sdk.mjs", "--check", "node", "python"]],
    ["uv", ["sync", "--frozen", "--no-editable"]],
    ["bun", ["install", "--cwd", ".", "--frozen-lockfile"]],
  ]);
  expect(() => setupWorktree(root, ["python"], () => ({ status: 7 }))).toThrow("可重跑 setup");
  await main(["setup", "dev", "--scopes="], root);
  await expect(main(["setup", "dev", "--scopes=unknown"], root)).rejects.toThrow("未知依赖范围");
  observations.push({ name: "locking", calls });
}, 30000);

test("独立 CLI 进程从子目录创建并读取相同受管池", () => {
  const root = fixture("process");
  const command = [path.join(project, "scripts/launch/worktree.mjs"), "create", "experiment", "HEAD", "cli", "--no-setup"];
  const created = spawnSync(process.execPath, command, { cwd: path.join(root, "configs"), timeout: 15000, encoding: "utf8" });
  writeFileSync(path.join(artifacts, "cli-create.json"), JSON.stringify({ command, status: created.status, stdout: created.stdout, stderr: created.stderr }));
  expect(created.status).toBe(0);
  const target = JSON.parse(created.stdout).target;
  const listed = spawnSync(process.execPath, [path.join(project, "scripts/launch/worktree.mjs"), "list"], { cwd: target, timeout: 15000, encoding: "utf8" });
  expect(listed.status).toBe(0);
  expect(JSON.parse(listed.stdout).map((record) => record.target)).toEqual([root, target]);
}, 30000);

test("真实打包和安装 CLI 在写产物前拒绝根 checkout 正式发布", () => {
  const root = fixture("source-guard");
  for (const script of ["scripts/release/package-runtime.mjs", "scripts/release/package-desktop.mjs", "scripts/install/install-release.mjs"]) {
    const result = spawnSync(process.execPath, [path.join(project, script)], { cwd: root, env: { ...process.env, BACKYARD_PROJECT_ROOT: root }, timeout: 15000, encoding: "utf8" });
    expect(result.status).toBe(1);
    expect(result.stderr).toContain("正式发布必须从受管");
    expect(existsSync(path.join(root, "out/packaging"))).toBe(false);
    observations.push({ name: "source-guard", script, status: result.status, stderr: result.stderr });
  }
}, 30000);

test("release 来源、基线证据及版本范围不会隐式认定验收", async () => {
  const root = fixture("release");
  expect((await releasePolicy(["compare", "HEAD"], root)).status).toBe("missing-release-baseline");
  await expect(releasePolicy(["record", "HEAD"], root)).rejects.toThrow("完整验收");
  const previous = gitText(root, ["rev-parse", "HEAD"]);
  await releasePolicy(["record", previous, "--accepted-by-user", "--evidence=fixture acceptance and deployment 1"], root);
  writeFileSync(path.join(root, "configs/change.jsonc"), "{}\n");
  git(root, ["add", "."]); git(root, ["commit", "-qm", "second"]);
  const current = gitText(root, ["rev-parse", "HEAD"]);
  await releasePolicy(["record", current, "--accepted-by-user", "--evidence=fixture acceptance and deployment 2"], root);
  const comparison = await releasePolicy(["compare"], root);
  expect(comparison.from).toBe(previous);
  expect(comparison.to).toBe(current);
  expect(comparison.files.join("\n")).toContain("configs/change.jsonc");
  expect(() => assertReleaseSource(root)).toThrow("正式发布");
  expect(assertReleaseSource(root, { development: true }).purpose).toBe("development-verification");
  const checkoutAlias = path.join(workspace, "release-alias");
  symlinkSync(root, checkoutAlias, process.platform === "win32" ? "junction" : "dir");
  expect(assertReleaseSource(checkoutAlias, { development: true }).purpose).toBe("development-verification");
  const release = await main(["create", "release", current, "--no-setup"], root);
  expect(assertReleaseSource(release.target).commit).toBe(current);
  writeFileSync(path.join(release.target, ".env.private"), "must not affect release\n");
  expect(() => assertReleaseSource(release.target)).toThrow("开发本地配置");
  rmSync(path.join(release.target, ".env.private"));
  writeFileSync(path.join(release.target, "tracked.txt"), "dirty");
  expect(() => assertReleaseSource(release.target)).toThrow("未提交源码");
  await expect(main(["sync", "release", "tracked.txt"], root)).rejects.toThrow("release 不接收");
  observations.push({ name: "release", comparison, release });
}, 30000);

test("dev 通过提交同步子模块，拒绝覆盖本地编辑，并保留本机配置", async () => {
  const root = fixture("dev-modules");
  const module = fixture("dev-module-src");
  writeFileSync(path.join(root, ".env"), "PRIVATE_TOKEN=test\n");
  git(root, ["-c", "protocol.file.allow=always", "submodule", "add", module, "vendor"]);
  git(root, ["commit", "-qm", "add submodule"]);
  const { target, commit } = await main(["create", "dev", "HEAD", "--no-setup"], root);
  git(target, ["-c", "protocol.file.allow=always", "submodule", "update", "--init"]);
  const vendor = path.join(target, "vendor");
  git(vendor, ["config", "protocol.file.allow", "always"]);
  git(module, ["commit", "--allow-empty", "-qm", "update"]);
  git(root, ["-c", "protocol.file.allow=always", "submodule", "update", "--remote"]);
  git(root, ["commit", "-qam", "update dependency"]);
  const file = path.join(vendor, "tracked.txt");
  writeFileSync(file, "private edit\n");
  await expect(main(["sync", "dev", "--ref", "HEAD"], root)).rejects.toThrow("未提交源码");
  expect(gitText(target, ["rev-parse", "HEAD"])).toBe(commit);
  expect(readFileSync(file, "utf8")).toBe("private edit\n");
  writeFileSync(file, "base\n");
  git(vendor, ["remote", "set-url", "origin", path.join(workspace, "missing")]);
  await expect(main(["sync", "dev", "--ref", "HEAD"], root)).rejects.toThrow("submodule");
  git(vendor, ["remote", "set-url", "origin", module]);
  expect((await main(["sync", "dev", "--ref", "HEAD"], root)).changed).toBe(true);
  expect(gitText(vendor, ["rev-parse", "HEAD"])).toBe(gitText(module, ["rev-parse", "HEAD"]));
  expect(readFileSync(path.join(target, ".env"), "utf8")).toBe("PRIVATE_TOKEN=test\n");
  expect((await main(["sync", "dev", "--ref", "HEAD"], root)).changed).toBe(false);
}, 30000);

test("release 原地快进已初始化子模块的 checkout，并登记候选提交", async () => {
  const root = fixture("release-sync");
  const module = fixture("release-sync-submodule");
  git(root, ["-c", "protocol.file.allow=always", "submodule", "add", module, "vendor"]);
  git(root, ["commit", "-qm", "add submodule"]);
  const { target, commit: base } = await main(["create", "release", "HEAD", "--no-setup"], root);
  git(target, ["-c", "protocol.file.allow=always", "submodule", "update", "--init"]);
  const submodule = gitText(path.join(target, "vendor"), ["rev-parse", "HEAD"]);
  mkdirSync(path.join(target, "out"));
  const outputFile = path.join(target, "out", "artifact.txt");
  writeFileSync(outputFile, "previous artifact\n");

  writeFileSync(path.join(root, "tracked.txt"), "release candidate\n");
  git(root, ["commit", "-qam", "release candidate"]);
  const candidate = gitText(root, ["rev-parse", "HEAD"]);
  writeFileSync(path.join(root, "tracked.txt"), "uncommitted draft\n");
  const tracked = path.join(target, "tracked.txt");
  writeFileSync(tracked, "private edit\n");
  await expect(main(["sync", "release", "--ref", candidate], root)).rejects.toThrow("未提交源码");
  expect(gitText(target, ["rev-parse", "HEAD"])).toBe(base);
  expect(readMetadata(target).base_commit).toBe(base);
  expect(readFileSync(tracked, "utf8")).toBe("private edit\n");
  writeFileSync(tracked, "base\n");

  const sync = await main(["sync", "release", "--ref", candidate], root);
  expect(sync).toMatchObject({ mode: "commit", target_commit: candidate, file_count: 1, changed: true });
  expect((await releasePolicy(["check"], target)).commit).toBe(candidate);
  expect(readFileSync(tracked, "utf8")).toBe("release candidate\n");
  expect(readFileSync(outputFile, "utf8")).toBe("previous artifact\n");
  expect(gitText(path.join(target, "vendor"), ["rev-parse", "HEAD"])).toBe(submodule);
  expect((await main(["sync", "release", "--ref", candidate], root)).changed).toBe(false);
  await expect(main(["sync", "release", "--ref", base], root)).rejects.toThrow("不能快进");

  git(module, ["commit", "--allow-empty", "-qm", "upstream update"]);
  const newSubmodule = gitText(module, ["rev-parse", "HEAD"]);
  const sourceVendor = path.join(root, "vendor");
  git(sourceVendor, ["-c", "protocol.file.allow=always", "fetch", "origin"]);
  git(sourceVendor, ["checkout", "--detach", newSubmodule]);
  git(root, ["add", "vendor"]);
  git(root, ["commit", "-qm", "pin upstream update"]);
  const newCandidate = gitText(root, ["rev-parse", "HEAD"]);
  const releaseVendor = path.join(target, "vendor");
  git(releaseVendor, ["config", "protocol.file.allow", "always"]);
  git(releaseVendor, ["remote", "set-url", "origin", path.join(workspace, "unavailable")]);
  await expect(main(["sync", "release", "--ref", newCandidate], root)).rejects.toThrow("submodule");
  expect(gitText(target, ["rev-parse", "HEAD"])).toBe(newCandidate);
  expect(readMetadata(target).base_commit).toBe(candidate);
  expect(() => assertReleaseSource(target)).toThrow("与选定提交不一致");

  git(releaseVendor, ["remote", "set-url", "origin", module]);
  const edited = path.join(releaseVendor, "tracked.txt");
  writeFileSync(edited, "private submodule edit\n");
  await expect(main(["sync", "release", "--ref", newCandidate], root)).rejects.toThrow("未提交源码");
  expect(readFileSync(edited, "utf8")).toBe("private submodule edit\n");
  writeFileSync(edited, "base\n");
  await main(["sync", "release", "--ref", newCandidate], root);
  expect(assertReleaseSource(target).commit).toBe(newCandidate);
  expect(gitText(releaseVendor, ["rev-parse", "HEAD"])).toBe(newSubmodule);

  git(root, ["rm", "vendor"]);
  git(root, ["commit", "-qm", "remove submodule"]);
  await expect(main(["sync", "release", "--ref", "HEAD"], root)).rejects.toThrow("移除或替换了子模块路径");
  expect(assertReleaseSource(target).commit).toBe(newCandidate);
  observations.push({ name: "release-fast-forward", sync, submodule, newSubmodule, newCandidate });
}, 30000);

test("release 比较两个 Git ref 时直接读取版本声明和维护登记", async () => {
  const root = fixture("release-version-declarations");
  const legacy = gitText(root, ["rev-parse", "HEAD"]);
  const schema = (version) => [
    'raise RuntimeError("历史源码不可执行")',
    'VERSION: Annotated[int, "backyard.version:test.schema", "backyard.contract-files:migrations/*.sql"] = ' + version,
    "",
  ].join("\n");
  const commit = (message) => {
    git(root, ["add", "-A"]);
    git(root, ["commit", "-qm", message]);
    return gitText(root, ["rev-parse", "HEAD"]);
  };
  const declaration = path.join(root, "configs/schema.py");
  writeFileSync(declaration, schema(35));
  const source = commit("声明版本");
  writeFileSync(path.join(root, "notes.txt"), "同版本的另一提交\n");
  const differentSource = commit("另一来源");
  writeFileSync(path.join(root, "notes.txt"), "同版本但未经核验的提交\n");
  const unverifiedSource = commit("未核验来源");
  writeFileSync(declaration, schema(36));
  const missing = commit("提升版本但缺少转换");
  const registry = path.join(root, "configs/maintenance.py");
  writeFileSync(registry, [
    'SOURCE = "' + source + '"',
    'SECOND_SOURCE = "' + differentSource + '"',
    'MIGRATIONS: Annotated[dict, "backyard.migrations:test.schema", "backyard.plan:fixture",',
    '    "backyard.source:SOURCE", "backyard.source:SECOND_SOURCE"] = {(35, 36): upgrade}',
    "",
  ].join("\n"));
  const registered = commit("登记转换");
  const ddl = "configs/migrations/execution/schema.sql";
  mkdirSync(path.dirname(path.join(root, ddl)), { recursive: true });
  writeFileSync(path.join(root, ddl), "CREATE TABLE demo(value INTEGER);\n");
  rmSync(registry);
  const drift = commit("同版本改动结构并移除登记");
  writeFileSync(declaration, schema(99));

  const compare = async (before, after) => {
    const report = await releasePolicy(["compare", before, after], root);
    expect(report.baselines).toEqual([]);
    expect(report.comparison_basis).toBe("explicit-refs");
    expect(report.contracts).toHaveLength(1);
    return report.contracts[0];
  };
  expect(await compare(legacy, registered)).toMatchObject({ from_version: null, status: "missing-source-declaration" });
  expect(await compare(source, missing)).toMatchObject({ status: "migration-path-missing", registered_path: null });
  expect(await compare(source, registered)).toMatchObject({
    id: "test.schema", from_version: 35, to_version: 36, status: "fixed-maintenance-review",
    registered_path: null, added_migrations: [{ from: 35, to: 36, handler: "upgrade" }],
    fixed_migrations: [{ plan: "fixture", matches_source_ref: true }],
  });
  expect(await compare(differentSource, registered)).toMatchObject({
    status: "fixed-maintenance-review",
    fixed_migrations: [{ plan: "fixture", source_commits: [source, differentSource], matches_source_ref: true }],
  });
  expect(await compare(unverifiedSource, registered)).toMatchObject({
    status: "fixed-maintenance-source-mismatch", registered_path: null,
    fixed_migrations: [{ plan: "fixture", matches_source_ref: false }],
  });
  writeFileSync(declaration, schema(36));
  writeFileSync(registry, [
    'SOURCE = "' + legacy + '"',
    'MIGRATIONS: Annotated[dict, "backyard.migrations:test.schema", "backyard.plan:fixture",',
    '    "backyard.source:SOURCE"] = {(35, 36): upgrade}',
    "",
  ].join("\n"));
  const undeclaredSource = commit("登记没有版本标记的固定发行来源");
  expect(await compare(legacy, undeclaredSource)).toMatchObject({
    from_version: 35, to_version: 36, status: "fixed-maintenance-review",
    fixed_migrations: [{ matches_source_ref: true }],
  });
  expect(await compare(registered, drift)).toMatchObject({
    from_version: 36, to_version: 36, status: "same-version-contract-files-changed",
    changed_contract_files: [ddl], removed_migrations: [{ from: 35, to: 36 }],
  });
}, 30000);

test("release 显式方案分开报告，有序库检查既有步骤，客户端与 Graph 仅作兼容审查", async () => {
  const root = fixture("release-version-kinds");
  const ordered = (files) =>
    'MIGRATIONS: Annotated[tuple, "backyard.version:test.ordered"] = (' + files.map((file) => JSON.stringify(file)).join(",") + ',)\n';
  const writeVersion = (version) => {
    writeFileSync(path.join(root, "configs/store.py"),
      'V: Annotated[int, "backyard.version:test.fixed"] = ' + version + '\n' +
      'GRAPH: Annotated[int, "backyard.version:test.graph", "backyard.review:checkpoint-resume"] = ' + version + '\n');
    writeFileSync(path.join(root, "browser.ts"),
      '// backyard.version:test.browser\nexport const VERSION = ' + version + ';\n');
  };
  const commit = (message) => {
    git(root, ["add", "-A"]);
    git(root, ["commit", "-qm", message]);
    return gitText(root, ["rev-parse", "HEAD"]);
  };
  const schema = path.join(root, "configs/ordered.py");
  const originalSql = path.join(root, "configs/first.sql");
  writeFileSync(originalSql, "CREATE TABLE demo(x INTEGER);\n");
  writeFileSync(schema, ordered(["first.sql"]));
  writeVersion(1);
  const source = commit("首个源码契约");
  writeVersion(3);
  writeFileSync(schema, ordered(["first.sql", "second.sql"]));
  writeFileSync(path.join(root, "configs/second.sql"), "ALTER TABLE demo ADD COLUMN y TEXT;\n");
  writeFileSync(path.join(root, "configs/maintenance.py"), [
    '# backyard.migrations:test.fixed:1:2',
    '# backyard.plan:one',
    'def first(): pass',
    '# backyard.migrations:test.fixed:2:3',
    '# backyard.plan:two',
    'def second(): pass',
    "",
  ].join("\n"));
  const compare = async (to) => {
    const result = await releasePolicy(["compare", source, to], root);
    return Object.fromEntries(result.contracts.map((item) => [item.id, item]));
  };
  const next = await compare(commit("独立维护方案及有序步骤"));
  expect(next["test.fixed"]).toMatchObject({
    status: "migration-path-missing", registered_path: null, fixed_migrations: [{ plan: "one" }, { plan: "two" }],
  });
  expect(next["test.ordered"]).toMatchObject({ status: "ordered-path-registered", registered_path: [1, 2] });
  expect(next["test.browser"]).toMatchObject({ status: "contract-version-changed", review: "client-reading-state" });
  expect(next["test.graph"]).toMatchObject({ status: "contract-version-changed", review: "checkpoint-resume" });

  writeFileSync(originalSql, "CREATE TABLE demo(x TEXT);\n");
  const changed = await compare(commit("改写旧 SQL 步骤"));
  expect(changed["test.ordered"]).toMatchObject({ status: "ordered-history-changed", changed_ordered_steps: [1], registered_path: null });
}, 30000);

test("固定 dev 跟随根 .env，其他私有覆盖仍受保护，tracked 模板只取 base-ref", async () => {
  const root = fixture("config-conflict");
  writeFileSync(path.join(root, ".env.example"), "committed template\n");
  git(root, ["add", "-f", ".env.example"]); git(root, ["commit", "-qm", "template"]);
  writeFileSync(path.join(root, ".env.example"), "uncommitted template\n");
  writeFileSync(path.join(root, ".env"), "source local\n");
  const { target } = await main(["create", "dev", "HEAD", "--no-setup"], root);
  expect(readFileSync(path.join(target, ".env.example"), "utf8")).toBe("committed template\n");
  writeFileSync(path.join(target, ".env"), "target local\n");
  expect((await main(["setup", "dev", "--scopes="], root)).copied).toEqual([".env"]);
  expect(readFileSync(path.join(target, ".env"), "utf8")).toBe("source local\n");
  writeFileSync(path.join(root, ".env"), "HYF_API_KEY=fixture-rotated\r\n");
  const result = await main(["sync", "dev", "tracked.txt"], target);
  expect(result.changed).toBe(true);
  expect(JSON.stringify(result)).not.toContain("fixture-rotated");
  expect(readFileSync(path.join(target, ".env"))).toEqual(readFileSync(path.join(root, ".env")));
  if (process.platform !== "win32") expect(statSync(path.join(target, ".env")).mode & 0o777).toBe(0o600);
  writeFileSync(path.join(root, ".env.local"), "root local\n");
  writeFileSync(path.join(target, ".env.local"), "target local\n");
  await expect(main(["setup", "dev", "--scopes="], root)).rejects.toThrow("内容不同");
  expect(readFileSync(path.join(target, ".env.local"), "utf8")).toBe("target local\n");
  rmSync(path.join(root, ".env"));
  writeFileSync(path.join(root, "tracked.txt"), "pending\n");
  await expect(main(["sync", "dev", "tracked.txt"], root)).rejects.toThrow(".env");
  expect(readFileSync(path.join(target, "tracked.txt"), "utf8")).toBe("base\n");
}, 30000);

test("归档保留 staged/unstaged/untracked/ignored 全部数据，活动实例阻止归档", async () => {
  const root = fixture("archive");
  const { target } = await main(["create", "dev", "HEAD", "--no-setup"], root);
  writeFileSync(path.join(target, "tracked.txt"), "staged\n"); git(target, ["add", "tracked.txt"]);
  writeFileSync(path.join(target, "tracked.txt"), "unstaged\n");
  writeFileSync(path.join(target, "new.txt"), "new\n");
  writeFileSync(path.join(target, ".env"), "private\n");
  const state = gitText(target, ["status", "--porcelain"]);
  const runtime = path.join(target, "out/development-runtime"); mkdirSync(runtime, { recursive: true });
  const ready = path.join(runtime, "detached-ready.json"); writeFileSync(ready, JSON.stringify({ pid: process.pid }));
  await expect(main(["archive", "dev", "retained", "--checked-references"], root)).rejects.toThrow("活动实例");
  rmSync(ready);
  await expect(main(["archive", "dev", "retained"], root)).rejects.toThrow("checked-references");
  const context = repositoryContext(root);
  const metadata = readMetadata(target);
  expect(() => archiveWorktree(context, target, metadata, "retained", {
    assertIdle: () => { throw new Error("fixture systemd active"); },
  })).toThrow("fixture systemd active");
  const archived = archiveWorktree(context, target, metadata, "retained", {
    assertIdle: () => ({ unit: "fixture-unit", state: { activeState: "inactive" } }),
  });
  expect(existsSync(target)).toBe(false);
  expect(gitText(archived.target, ["status", "--porcelain"])).toBe(state);
  expect(readFileSync(path.join(archived.target, ".env"), "utf8")).toBe("private\n");
  expect(readMetadata(archived.target).archived).toBe(true);
  observations.push({ name: "archive", archived });
}, 30000);

test.skipIf(process.platform === "win32")("拒绝复制经过符号链接的本地配置", async () => {
  const root = fixture("symlink");
  writeFileSync(path.join(root, "outside"), "secret");
  symlinkSync("outside", path.join(root, ".env"));
  await expect(main(["create", "dev", "HEAD", "--no-setup"], root)).rejects.toThrow("符号链接");
  expect(existsSync(path.join(root, "out/worktrees/dev/.env"))).toBe(false);
});

test("按提交同步接管旧切片、快进 HEAD，并保留根草稿和目标无关内容", async () => {
  const root = fixture("adopt-commit");
  const { target } = await main(["create", "dev", "HEAD", "--no-setup"], root);
  const branch = gitText(target, ["symbolic-ref", "HEAD"]);
  writeFileSync(path.join(root, "tracked.txt"), "selected snapshot\n");
  writeFileSync(path.join(root, "new.bin"), Buffer.from([0, 255, 17]));
  rmSync(path.join(root, "delete.txt"));
  await main(["sync", "dev", "tracked.txt", "new.bin", "delete.txt"], root);
  // 模拟本次部署：内容已经同步，目标 HEAD 和 index 仍处于旧提交。
  writeFileSync(path.join(root, ".env.example"), "public committed template\n");
  git(root, ["add", "-A"]);
  git(root, ["add", "-f", ".env.example"]);
  git(root, ["commit", "-qm", "complete selected snapshot"]);
  const commit = gitText(root, ["rev-parse", "HEAD"]);
  writeFileSync(path.join(root, "tracked.txt"), "later root draft\n");
  writeFileSync(path.join(root, "root-index.txt"), "staged root work\n");
  git(root, ["add", "root-index.txt"]);
  const sourceIndex = readFileSync(path.join(root, ".git/index"));
  writeFileSync(path.join(target, "package.json"), '{"name":"target-private"}\n');
  writeFileSync(path.join(target, "unrelated.txt"), "another task\n");
  writeFileSync(path.join(target, ".env"), "local fixture secret\n");
  writeFileSync(path.join(root, ".env"), "root fixture secret\n");
  const homeFile = path.join(target, "out/development-runtime/backyard-home/retained");
  mkdirSync(path.dirname(homeFile), { recursive: true }); writeFileSync(homeFile, "existing business data\n");
  const result = await main(["sync", "dev", "--ref", "HEAD"], target);
  expect(result.mode).toBe("commit");
  expect(result.source_commit).toBe(commit);
  expect(result.target_commit).toBe(commit);
  expect(gitText(target, ["rev-parse", "HEAD"])).toBe(commit);
  expect(gitText(target, ["symbolic-ref", "HEAD"])).toBe(branch);
  expect(gitText(target, ["diff", "--cached", "--name-only"])).toBe("");
  expect(readFileSync(path.join(target, "tracked.txt"), "utf8")).toBe("selected snapshot\n");
  expect(readFileSync(path.join(target, "new.bin"))).toEqual(Buffer.from([0, 255, 17]));
  expect(existsSync(path.join(target, "delete.txt"))).toBe(false);
  expect(readFileSync(path.join(target, ".env.example"), "utf8")).toBe("public committed template\n");
  expect(readFileSync(path.join(target, "package.json"), "utf8")).toContain("target-private");
  expect(readFileSync(path.join(target, "unrelated.txt"), "utf8")).toBe("another task\n");
  expect(readFileSync(path.join(target, ".env"), "utf8")).toBe("root fixture secret\n");
  expect(readFileSync(homeFile, "utf8")).toBe("existing business data\n");
  expect(readFileSync(path.join(root, ".git/index"))).toEqual(sourceIndex);
  expect(readFileSync(path.join(root, "tracked.txt"), "utf8")).toBe("later root draft\n");
  expect(readMetadata(target).synced_files).toBeUndefined();
  expect((await main(["sync", "dev", "--ref", commit], root)).changed).toBe(false);
  observations.push({ name: "adopt-commit", result, sourceIndexPreserved: true, homePreserved: true });
}, 30000);

test("按提交同步在覆盖前拒绝目标独有修改、暂存和分叉历史", async () => {
  const root = fixture("commit-conflicts");
  const { target } = await main(["create", "dev", "HEAD", "--no-setup"], root);
  const original = gitText(target, ["rev-parse", "HEAD"]);
  writeFileSync(path.join(root, "tracked.txt"), "committed update\n");
  writeFileSync(path.join(root, "incoming.txt"), "new file\n");
  git(root, ["add", "-A"]); git(root, ["commit", "-qm", "incoming"]);
  writeFileSync(path.join(target, "tracked.txt"), "target private edit\n");
  await expect(main(["sync", "dev", "--ref", "HEAD"], root)).rejects.toThrow("重叠修改");
  expect(gitText(target, ["rev-parse", "HEAD"])).toBe(original);
  expect(existsSync(path.join(target, "incoming.txt"))).toBe(false);
  writeFileSync(path.join(target, "tracked.txt"), "base\n");
  writeFileSync(path.join(target, "delete.txt"), "staged target work\n");
  git(target, ["add", "delete.txt"]);
  const indexPath = path.join(gitText(target, ["rev-parse", "--absolute-git-dir"]), "index");
  const targetIndex = readFileSync(indexPath);
  await expect(main(["sync", "dev", "--ref", "HEAD"], root)).rejects.toThrow("暂存改动");
  expect(readFileSync(indexPath)).toEqual(targetIndex);
  expect(existsSync(path.join(target, "incoming.txt"))).toBe(false);
  git(target, ["commit", "-qm", "private target commit"]);
  const privateCommit = gitText(target, ["rev-parse", "HEAD"]);
  await expect(main(["sync", "dev", "--ref", "HEAD"], root)).rejects.toThrow("不能快进");
  expect(gitText(target, ["rev-parse", "HEAD"])).toBe(privateCommit);
  await expect(main(["sync", "dev", "--ref", "HEAD", "tracked.txt"], root)).rejects.toThrow("不能混用");
});

test("文件清单走批量 stdin，保留目标无关暂存并按字面处理特殊文件名", async () => {
  const root = fixture("files-from");
  const { target } = await main(["create", "dev", "HEAD", "--no-setup"], root);
  const files = ["with space.txt", "literal[star]*.txt", "-leading.txt", "__proto__"];
  for (const file of files) writeFileSync(path.join(root, file), file + "\n");
  const list = path.join(artifacts, "selected-files.json"); writeFileSync(list, JSON.stringify(files));
  writeFileSync(path.join(target, "delete.txt"), "unrelated staged\n"); git(target, ["add", "delete.txt"]);
  const indexPath = path.join(gitText(target, ["rev-parse", "--absolute-git-dir"]), "index");
  const index = readFileSync(indexPath);
  const result = await main(["sync", "dev", "--files-from", list], root);
  expect(result.file_count).toBe(files.length);
  for (const file of files) expect(readFileSync(path.join(target, file), "utf8")).toBe(file + "\n");
  expect(readFileSync(indexPath)).toEqual(index);
  writeFileSync(path.join(root, "__proto__"), "next content\n");
  await main(["sync", "dev", "__proto__"], root);
  expect(readFileSync(path.join(target, "__proto__"), "utf8")).toBe("next content\n");
  await expect(main(["sync", "dev", "--files-from", list, "tracked.txt"], root)).rejects.toThrow("不能混用");
  writeFileSync(list, JSON.stringify(["../outside"]));
  await expect(main(["sync", "dev", "--files-from", list], root)).rejects.toThrow("仓库内文件");
});

test("切片同步保护暂存改名的旧路径，失败不改 index 和工作文件", async () => {
  const root = fixture("staged-rename");
  const { target } = await main(["create", "dev", "HEAD", "--no-setup"], root);
  git(target, ["mv", "tracked.txt", "renamed.txt"]);
  const indexPath = path.join(gitText(target, ["rev-parse", "--absolute-git-dir"]), "index");
  const index = readFileSync(indexPath);
  rmSync(path.join(root, "tracked.txt"));
  await expect(main(["sync", "dev", "tracked.txt"], root)).rejects.toThrow("暂存改动");
  expect(readFileSync(indexPath)).toEqual(index);
  expect(existsSync(path.join(target, "tracked.txt"))).toBe(false);
  expect(readFileSync(path.join(target, "renamed.txt"), "utf8")).toBe("base\n");
});

test("同步不依赖初始化配置，并拒绝其它命令的选项", async () => {
  const root = fixture("sync-options");
  const { target } = await main(["create", "dev", "HEAD", "--no-setup"], root);
  writeFileSync(path.join(root, "configs/worktree_local.jsonc"), "invalid JSONC");
  writeFileSync(path.join(root, "tracked.txt"), "repair source\n");
  const result = await main(["sync", "dev", "tracked.txt"], root);
  expect(result.changed).toBe(true);
  expect(readFileSync(path.join(target, "tracked.txt"), "utf8")).toBe("repair source\n");
  for (const args of [["sync", "dev", "--ref", "HEAD", "--no-setup"], ["sync", "dev", "tracked.txt", "--scopes", "python"],
    ["list", "--checked-references"], ["setup", "dev", "--ref", "HEAD"]]) {
    await expect(main(args, root)).rejects.toThrow("不接受选项");
  }
});

test("按提交同步在写入前拒绝未完成的 Git 合并", async () => {
  const root = fixture("unfinished-merge");
  const { target } = await main(["create", "dev", "HEAD", "--no-setup"], root);
  git(root, ["commit", "--allow-empty", "-qm", "empty merge source"]);
  git(target, ["merge", "--no-commit", "--no-ff", gitText(root, ["rev-parse", "HEAD"])]);
  writeFileSync(path.join(root, "tracked.txt"), "incoming source\n");
  git(root, ["add", "tracked.txt"]); git(root, ["commit", "-qm", "incoming"]);
  const directory = gitText(target, ["rev-parse", "--absolute-git-dir"]);
  const index = readFileSync(path.join(directory, "index"));
  const mergeHead = readFileSync(path.join(directory, "MERGE_HEAD"));
  const head = gitText(target, ["rev-parse", "HEAD"]);
  await expect(main(["sync", "dev", "--ref", "HEAD"], root)).rejects.toThrow("未完成的 Git 操作");
  expect(readFileSync(path.join(directory, "index"))).toEqual(index);
  expect(readFileSync(path.join(directory, "MERGE_HEAD"))).toEqual(mergeHead);
  expect(gitText(target, ["rev-parse", "HEAD"])).toBe(head);
  expect(readFileSync(path.join(target, "tracked.txt"), "utf8")).toBe("base\n");
});

test("三千文件真实 CLI 同步不传路径长参数、不逐文件启动 Git，回执为完整小 JSON", async () => {
  const root = fixture("large-sync");
  const { target } = await main(["create", "dev", "HEAD", "--no-setup"], root);
  const files = Array.from({ length: 3000 }, (_, index) => `${String(index).padStart(4, "0")}-${"long-path-".repeat(16)}.txt`);
  for (const file of files) writeFileSync(path.join(root, file), `payload ${file}\n`);
  const list = path.join(artifacts, "large-files.json"); writeFileSync(list, JSON.stringify(files));
  const trace = path.join(artifacts, "large-files.git-trace.log");
  const cli = [path.join(project, "scripts/launch/worktree.mjs"), "sync", "dev", "--files-from", list];
  const slice = spawnSync(process.execPath, cli, { cwd: root, encoding: "utf8", timeout: 30000, env: { ...process.env, GIT_TRACE: trace } });
  writeFileSync(path.join(artifacts, "large-slice-cli.json"), JSON.stringify({ status: slice.status, stdout: slice.stdout, stderr: slice.stderr }));
  expect(slice.status).toBe(0);
  expect(JSON.parse(slice.stdout).file_count).toBe(3000);
  expect(Buffer.byteLength(slice.stdout)).toBeLessThan(2048);
  const sliceGitCalls = (readFileSync(trace, "utf8").match(/built-in: git /g) ?? []).length;
  expect(sliceGitCalls).toBeLessThan(80);
  git(root, ["add", "-A"]); git(root, ["commit", "-qm", "large committed snapshot"]);
  const commit = gitText(root, ["rev-parse", "HEAD"]);
  writeFileSync(path.join(root, files[0]), "later root draft\n");
  const commitTrace = path.join(artifacts, "large-commit.git-trace.log");
  const adopted = spawnSync(process.execPath, [cli[0], "sync", "dev", "--ref", commit], { cwd: root, encoding: "utf8", timeout: 30000, env: { ...process.env, GIT_TRACE: commitTrace } });
  writeFileSync(path.join(artifacts, "large-commit-cli.json"), JSON.stringify({ status: adopted.status, stdout: adopted.stdout, stderr: adopted.stderr }));
  expect(adopted.status).toBe(0);
  const receipt = JSON.parse(adopted.stdout);
  expect(receipt.target_commit).toBe(commit);
  expect(Buffer.byteLength(adopted.stdout)).toBeLessThan(2048);
  expect(gitText(target, ["rev-parse", "HEAD"])).toBe(commit);
  expect(gitText(target, ["status", "--porcelain"])).toBe("");
  expect(readFileSync(path.join(target, files[0]), "utf8")).toBe(`payload ${files[0]}\n`);
  const commitGitCalls = (readFileSync(commitTrace, "utf8").match(/built-in: git /g) ?? []).length;
  expect(commitGitCalls).toBeLessThan(80);
  observations.push({ name: "large-sync", fileCount: files.length, sliceGitCalls, commitGitCalls, receipt });
}, 60000);
