import { expect, test } from "bun:test";
import { spawnSync } from "node:child_process";
import { generateKeyPairSync, randomUUID } from "node:crypto";
import { existsSync, mkdirSync, readFileSync, realpathSync, readdirSync, statSync, writeFileSync } from "node:fs";
import path from "node:path";

const projectRoot = process.cwd();
const outputRoot = path.resolve("out/tests/scripts/release/internal/package-product");
const runId = randomUUID();

function fixture(name, git = true) {
  const workspace = path.join(outputRoot, "workspace", runId, name);
  const artifacts = path.join(outputRoot, "artifacts", runId, name);
  mkdirSync(workspace, { recursive: true });
  mkdirSync(artifacts, { recursive: true });
  // 仅创建隔离 Git 来源；实际打包阶段由进程创建边界替身记录，不下载或启动服务。
  if (git) for (const args of [["init", "-q"], ["-c", "user.name=Packaging Test", "-c", "user.email=packaging@example.invalid", "commit", "--allow-empty", "-qm", "fixture"]]) {
    const result = spawnSync("git", args, { cwd: workspace, encoding: "utf8", timeout: 5_000 });
    expect(result.status).toBe(0);
  }
  return { workspace, artifacts };
}

function releaseFixture(name) {
  const { workspace: primary, artifacts } = fixture(name);
  writeFileSync(path.join(primary, ".git/info/exclude"), "/out/\n");
  const workspace = path.join(primary, "out/worktrees/release");
  const git = (cwd, args) => {
    const result = spawnSync("git", args, { cwd, encoding: "utf8", timeout: 5_000 });
    expect(result.status).toBe(0);
    return result.stdout.trim();
  };
  git(primary, ["worktree", "add", "--detach", workspace, "HEAD"]);
  writeFileSync(path.join(git(workspace, ["rev-parse", "--absolute-git-dir"]), "backyard-worktree.json"), JSON.stringify({
    schema_version: 1, role: "release", primary_root: primary, base_commit: git(workspace, ["rev-parse", "HEAD"]),
  }));
  return { workspace, artifacts };
}

function runEntry(probe, { product, platform = process.platform, arch = "x64", args = [], failure = null,
  outputName = "产物 with spaces", mockVersion = "0.0.1", agentReview = [] }) {
  const entry = path.join(projectRoot, `scripts/release/package-${product}.mjs`);
  const output = path.join(probe.workspace, outputName);
  const callsPath = path.join(probe.artifacts, "calls.json");
  const driver = path.join(probe.artifacts, "driver.mjs");
  writeFileSync(driver, `import childProcess from 'node:child_process';
import fs from 'node:fs';
import { syncBuiltinESMExports } from 'node:module';
import { existsSync, mkdirSync, writeFileSync } from 'node:fs';
import path from 'node:path';
import { COMPONENT_PROTOCOL, componentObject, componentTargets, sha256 } from ${JSON.stringify(new URL("../../../packages/launcher/src/configuration/component-manifest.mjs", import.meta.url).href)};
import { agentCapabilities } from ${JSON.stringify(new URL("../agent-capabilities.mjs", import.meta.url).href)};
import { repositoryContext } from ${JSON.stringify(new URL("../../launch/worktree/repository.mjs", import.meta.url).href)};
const original = childProcess.spawnSync;
const calls = [];
const workspace = ${JSON.stringify(probe.workspace)};
const version = ${JSON.stringify(mockVersion)};
const mkdtemp = fs.mkdtempSync;
fs.mkdtempSync = (prefix) => mkdtemp(path.basename(prefix) === 'bkyd-' ? path.join(workspace, 'bkyd-') : prefix);
function writeComponentBuild(output, target, env, directory = 'component-release') {
  const source = path.join(output, directory);
  const bytes = target + version;
  const digest = sha256(bytes);
  const archive = componentObject(digest);
  mkdirSync(path.join(source, 'components'), { recursive: true });
  writeFileSync(path.join(source, archive), bytes);
  writeFileSync(path.join(source, 'manifest.unsigned.json'), JSON.stringify({
    protocol: COMPONENT_PROTOCOL, ...componentTargets[target], target, version,
    commit: env.BACKYARD_RELEASE_COMMIT, edition: env.BACKYARD_PACKAGE_EDITION,
    components: [{ id: 'application', layout: 1, paths: ['application'], archive, archive_sha256: digest,
      archive_bytes: bytes.length, content_sha256: digest, content_bytes: bytes.length }],
  }));
  if (target !== 'windows-x64') {
    const filename = 'component-' + version + '.tgz';
    mkdirSync(path.join(output, 'tarballs'), { recursive: true });
    writeFileSync(path.join(output, 'tarballs', filename), bytes);
    writeFileSync(path.join(output, 'build-result.json'), JSON.stringify({ npm_components: [{ filename, sha256: digest }] }));
  }
}
childProcess.spawnSync = (command, args, options) => {
  if (command === 'git' && args.includes('cat-file') && args.at(-1).endsWith(':package.json')) {
    return { status: 0, stdout: Buffer.from(JSON.stringify({ version })) };
  }
  if (command === 'git' && args.includes('archive')) return { status: 0 };
  if (command === 'uv') {
    const archiveDigest = args.at(-1);
    return { status: 0, stdout: JSON.stringify({
      tools: {}, skills: { "sample/SKILL.md": [] }, plugins: {}, errors: [],
      ...(archiveDigest && { application_archive_sha256: archiveDigest }),
    }) };
  }
  if (args[0]?.startsWith(path.join(workspace, 'packaging'))) {
    const script = path.relative(workspace, args[0]).replaceAll('\\\\', '/');
    const standalone = args.indexOf('--install-staging-dir');
    calls.push({ script, command, args, cwd: options.cwd, root: options.env.BACKYARD_PROJECT_ROOT,
      commit: options.env.BACKYARD_RELEASE_COMMIT, date: options.env.BACKYARD_RELEASE_DATE,
      edition: options.env.BACKYARD_PACKAGE_EDITION,
      windowsTrust: options.env.BACKYARD_WINDOWS_UPDATE_TRUST,
      installStagingPresent: standalone !== -1 && existsSync(args[standalone + 1]),
      staleRelease: existsSync(path.join(${JSON.stringify(output)}, 'release.json')),
      stagePresent: existsSync(path.join(args[2], script.startsWith('packaging/electron/') ? 'runtime/stage' : 'stage')) });
    writeFileSync(${JSON.stringify(callsPath)}, JSON.stringify(calls));
    if (script === ${JSON.stringify(failure)}) return { status: 23, signal: null };
    if (script.includes('build-windows')) mkdirSync(path.join(args[2], 'stage'), { recursive: true });
    if (script.endsWith('build-windows-x64.mjs') && !args.includes('--prepare-install-payload')) {
      writeComponentBuild(args[2], 'windows-npm-x64', options.env);
    }
    if (script.endsWith('build-posix.mjs')) writeComponentBuild(args[2], 'linux-x64', options.env);
    if (process.platform === 'win32' && script.endsWith('assemble-distribution.mjs')) {
      const mode = args[args.indexOf('--windows-artifacts') + 1];
      writeComponentBuild(args[2], 'windows-x64', options.env, mode === 'installer' ? 'component-cache' : 'component-release');
    }
    return { status: 0, signal: null };
  }
  return original(command, args, options);
};
syncBuiltinESMExports();
await import('@lickle/lock');
Object.defineProperty(process, 'platform', { value: ${JSON.stringify(platform)} });
Object.defineProperty(process, 'arch', { value: ${JSON.stringify(arch)} });
const args = ${JSON.stringify(args)};
if (!args.includes('--development') && existsSync(path.join(workspace, '.git'))) {
  const targets = ['linux-x64', 'windows-x64', 'windows-npm-x64'].filter(target => !${JSON.stringify(agentReview)}.includes(target));
  const evidence = path.join(${JSON.stringify(probe.artifacts)}, 'agent-review.json');
  const reviews = Object.fromEntries(targets.map(target => {
    const { fingerprint } = agentCapabilities(repositoryContext(workspace), { target });
    return [target, { fingerprint, decisions: {
      'missing-release-baseline': { status: 'verified', reason: '隔离正式入口装具' },
    } }];
  }));
  writeFileSync(evidence, JSON.stringify({ reviews }));
  args.push('--agent-capability-evidence', evidence);
}
process.argv = [process.execPath, ${JSON.stringify(entry)}, ...args, '--project-root', workspace, '--output-root', ${JSON.stringify(output)}];
await import(${JSON.stringify(new URL(`../package-${product}.mjs`, import.meta.url).href)});
`);
  const command = ["node", driver];
  const result = spawnSync(command[0], command.slice(1), {
    cwd: probe.workspace, env: { ...process.env, BACKYARD_PROJECT_ROOT: path.join(probe.workspace, "错误环境根") },
    timeout: 10_000, encoding: "utf8",
  });
  writeFileSync(path.join(probe.artifacts, "stdout.raw"), result.stdout ?? "");
  writeFileSync(path.join(probe.artifacts, "stderr.raw"), result.stderr ?? "");
  writeFileSync(path.join(probe.artifacts, "result.json"), JSON.stringify({ command, cwd: probe.workspace, status: result.status, signal: result.signal, error: result.error?.message }));
  expect(result.error).toBeUndefined();
  expect(result.signal).toBeNull();
  return { result, output, calls: existsSync(callsPath) ? JSON.parse(readFileSync(callsPath, "utf8")) : [] };
}

for (const [product, platform, stages] of [
  ["runtime", "linux", ["runtime/build-posix.mjs", "runtime/verification/verify-posix.mjs"]],
  ["runtime", "win32", ["runtime/build-windows-x64.mjs", "runtime/verification/verify-windows-x64.mjs"]],
  ["desktop", "win32", ["runtime/build-windows-x64.mjs", "electron/build-app.mjs", "electron/assemble-distribution.mjs"]],
  ["desktop", "linux", ["electron/build-app.mjs", "electron/assemble-distribution.mjs"]],
]) test(`真实${product}入口/${platform}共用源码与输出根并按顺序执行`, () => {
  const probe = releaseFixture(`${product}-${platform}`);
  const shared = product === "desktop" && platform === "win32";
  const reuse = path.join(probe.artifacts, "previous output", "component-release");
  if (shared) {
    mkdirSync(reuse, { recursive: true });
    writeFileSync(path.join(reuse, "manifest.unsigned.json"), "{}");
  }
  const { result, output, calls } = runEntry(probe, { product, platform, args: [
    "--platform", platform === "win32" ? "windows-x64" : "linux-x64",
    ...(shared ? ["--reuse-components-from", path.relative(probe.workspace, reuse)] : []),
  ] });
  expect(result.status).toBe(0);
  const identity = spawnSync("git", ["show", "-s", "--format=%H%n%cI", "HEAD"], {
    cwd: probe.workspace, encoding: "utf8", timeout: 5_000,
  });
  expect(identity.status).toBe(0);
  const [commit, date] = identity.stdout.trim().split(/\r?\n/);
  expect(calls.map(call => call.script)).toEqual(stages.map(stage => `packaging/${stage}`));
  const installStagingDir = platform === "win32" ? calls[0].args[4] : null;
  for (const call of calls) {
    expect(call.command).toBe(realpathSync(Bun.which("node")));
    expect(call.cwd).toBe(probe.workspace);
    expect(call.root).toBe(probe.workspace);
    expect([call.commit, call.date]).toEqual([commit, date]);
    const usesStage = installStagingDir && (call.script.endsWith("build-windows-x64.mjs") || call.script.endsWith("electron/assemble-distribution.mjs"));
    const sharedStageArgs = usesStage ? ["--install-staging-dir", installStagingDir] : [];
    const reuseArgs = shared && call.script.endsWith("electron/assemble-distribution.mjs") ? ["--reuse-components-from", reuse] : [];
    const prepareInstallPayload = shared && call.script.endsWith("runtime/build-windows-x64.mjs")
      ? ["--prepare-install-payload", "--desktop-component-cache", path.join(output, "component-release"),
        "--reuse-components-from", reuse] : [];
    const rendererArgs = !shared ? [] : call.script.endsWith("runtime/build-windows-x64.mjs")
      ? ["--desktop-renderer", path.join(output, "app", "renderer")]
      : call.script.endsWith("electron/build-app.mjs") ? ["--prepared-renderer"] : [];
    expect(call.args.slice(1)).toEqual([
      "--output-root", shared && call.script.startsWith("packaging/runtime/") ? path.join(output, "runtime") : output,
      ...sharedStageArgs, ...rendererArgs, ...prepareInstallPayload, ...reuseArgs,
    ]);
    expect(call.installStagingPresent).toBe(sharedStageArgs.length > 0);
    expect(call.staleRelease).toBe(false);
    if (platform === "win32" && !call.script.includes("build-windows")) expect(call.stagePresent).toBe(false);
  }
  if (installStagingDir) expect(existsSync(installStagingDir)).toBe(false);
});

test("正式构建可显式同时生成独立 Windows 后台产物", () => {
  const { result, output, calls } = runEntry(releaseFixture("desktop-with-standalone-runtime-packages"), {
    product: "desktop", platform: "win32", args: ["--with-standalone-runtime-packages"],
  });
  expect(result.status).toBe(0);
  expect(calls[0].script).toBe("packaging/runtime/build-windows-x64.mjs");
  expect(calls[0].args.slice(3)).toEqual(["--install-staging-dir", calls[0].args[4],
    "--desktop-renderer", path.join(output, "app", "renderer")]);
  expect(calls.at(-1).script).toBe("packaging/electron/assemble-distribution.mjs");
});

test("正式 Windows 构建在任何打包阶段前要求两个目标均完成审查", () => {
  const { result, calls, output } = runEntry(releaseFixture("windows-review-before-build"), {
    product: "desktop", platform: "win32", args: ["--with-standalone-runtime-packages"], agentReview: ["windows-npm-x64"],
  });
  expect(result.status).not.toBe(0);
  expect(result.stderr).toContain("Agent 能力发布检查未通过");
  expect(result.stderr).toContain("windows-npm-x64");
  expect(calls).toEqual([]);
  expect(existsSync(output)).toBe(false);
});

test("Windows 联合打包优先使用显式来源的桌面组件和同级后台组件", () => {
  const probe = releaseFixture("windows-explicit-reuse-over-local");
  const outputName = "out/packaging/current";
  const previous = path.join(probe.workspace, "out/packaging/previous");
  const desktop = path.join(previous, "component-release");
  const runtime = path.join(previous, "runtime/component-release");
  for (const directory of [desktop, runtime, path.join(probe.workspace, outputName, "runtime/component-release")]) {
    mkdirSync(directory, { recursive: true });
    writeFileSync(path.join(directory, "manifest.unsigned.json"), "{}");
  }
  const { result, calls } = runEntry(probe, { product: "desktop", platform: "win32", outputName, mockVersion: "0.0.2",
    args: ["--with-standalone-runtime-packages", "--reuse-components-from", desktop],
  });
  expect(result.status).toBe(0);
  expect(calls[0].args.slice(-2)).toEqual(["--reuse-components-from", runtime]);
  expect(calls.at(-1).args.slice(-2)).toEqual(["--reuse-components-from", desktop]);
});

test("Windows 正式联合打包默认跨目录复用桌面和后台，失败保留缓存且成功只保留一代", () => {
  const probe = releaseFixture("windows-cross-candidate-reuse");
  const options = { product: "desktop", platform: "win32", args: ["--with-standalone-runtime-packages"] };
  const first = runEntry(probe, { ...options, outputName: "out/packaging/release-1", mockVersion: "0.0.1" });
  expect(first.result.status).toBe(0);
  const root = path.join(probe.workspace, "out/packaging/.component-cache/stable/windows-x64");
  const generation = slot => JSON.parse(readFileSync(path.join(root, slot, "current.json"), "utf8")).generation;
  const runtime = generation("runtime");
  const desktop = generation("desktop");
  const receipt = path.join(root, "runtime", runtime, "tarballs", "component-0.0.1.tgz");
  expect(statSync(receipt).nlink).toBe(2);
  const failed = runEntry(probe, { ...options, outputName: "out/packaging/failed",
    mockVersion: "0.0.2", failure: "packaging/electron/assemble-distribution.mjs" });
  expect(failed.result.status).toBe(1);
  expect(generation("runtime")).toBe(runtime);
  expect(generation("desktop")).toBe(desktop);
  const next = runEntry(probe, { ...options, outputName: "out/packaging/release-2", mockVersion: "0.0.2" });
  expect(next.result.status).toBe(0);
  expect(next.calls[0].args.slice(-2)).toEqual([
    "--reuse-components-from", path.join(root, "runtime", runtime, "component-release"),
  ]);
  expect(next.calls.at(-1).args.slice(-2)).toEqual([
    "--reuse-components-from", path.join(root, "desktop", desktop, "component-release"),
  ]);
  for (const slot of ["runtime", "desktop"]) {
    expect(readdirSync(path.join(root, slot)).sort()).toEqual([generation(slot), "current.json"]);
  }
  expect(existsSync(receipt)).toBe(false);
  expect(statSync(path.join(first.output, "runtime/tarballs/component-0.0.1.tgz")).nlink).toBe(1);
});

test("Windows CI 可跳过后台 EXE，仍以 release 模式组装桌面", () => {
  const { result, calls } = runEntry(releaseFixture("desktop-release-runtime-npm-and-zip"), {
    product: "desktop", platform: "win32",
    args: ["--windows-artifacts", "release", "--with-standalone-runtime-packages", "--skip-runtime-installer"],
  });
  expect(result.status).toBe(0);
  expect(calls[0].script).toBe("packaging/runtime/build-windows-x64.mjs");
  expect(calls[0].args.at(-1)).toBe("--skip-runtime-installer");
  expect(calls[0].args).not.toContain("--prepare-install-payload");
  expect(calls.at(-1).args.slice(-2)).toEqual(["--windows-artifacts", "release"]);
  expect(calls.at(-1).args).not.toContain("--skip-runtime-installer");
});

test("Windows 桌面独立打包不接受跳过后台安装器或歧义的 all 模式", () => {
  for (const args of [["--skip-runtime-installer"], ["--windows-artifacts", "all"]]) {
    const { result, calls, output } = runEntry(fixture(`windows-invalid-${args[0]}`, false), {
      product: "desktop", platform: "win32", args,
    });
    expect(result.status).not.toBe(0);
    expect(result.stderr).toContain(args[0]);
    expect(calls).toEqual([]);
    expect(existsSync(output)).toBe(false);
  }
});

test("Linux 联合打包把同一次 Workbench 构建交给桌面和后台", () => {
  const { result, output, calls } = runEntry(releaseFixture("desktop-linux-with-standalone-runtime-packages"), {
    product: "desktop", platform: "linux", args: ["--with-standalone-runtime-packages"],
  });
  expect(result.status).toBe(0);
  expect(calls.map(({ script }) => script)).toEqual([
    "packaging/runtime/build-posix.mjs", "packaging/electron/build-app.mjs",
    "packaging/electron/assemble-distribution.mjs", "packaging/runtime/verification/verify-posix.mjs",
  ]);
  expect(calls[0].args.slice(3)).toEqual(["--desktop-renderer", path.join(output, "app", "renderer")]);
  expect(calls[1].args.slice(3)).toEqual(["--prepared-renderer"]);
  expect(result.stdout.indexOf("[package:ready]")).toBeLessThan(result.stdout.indexOf("runtime/verification/verify-posix.mjs"));
});

test("开发后台产物和摘要就绪后直接返回", () => {
  const { result, calls, output } = runEntry(fixture("runtime-build-only"), {
    product: "runtime", platform: "linux", args: ["--development"],
  });
  expect(result.status).toBe(0);
  expect(calls.map(call => call.script)).toEqual(["packaging/runtime/build-posix.mjs"]);
  const ready = result.stdout.split("\n").find(line => line.startsWith("[package:ready] "));
  expect(JSON.parse(ready.slice("[package:ready] ".length))).toMatchObject({
    development: true, result: path.join(output, "build-result.json"),
  });
});

test("Windows 试装默认从当前目录复用缓存并只封装完整 EXE", () => {
  const probe = fixture("desktop-development");
  const cache = path.join(probe.workspace, "产物 with spaces", "component-cache");
  mkdirSync(cache, { recursive: true });
  writeFileSync(path.join(cache, "manifest.unsigned.json"), "{}");
  const { result, calls } = runEntry(probe, {
    product: "desktop", platform: "win32", args: ["--development"],
  });
  expect(result.status).toBe(0);
  expect(calls[0].args.slice(-2)).toEqual(["--desktop-component-cache", cache]);
  expect(calls.at(-1).args.slice(-3)).toEqual(["--development", "--windows-artifacts", "installer"]);
});

test("Windows 后台构建失败后不组装桌面也不保留旧成功清单", () => {
  const failure = "packaging/runtime/build-windows-x64.mjs";
  const probe = fixture("desktop-runtime-build-failure");
  const output = path.join(probe.workspace, "产物 with spaces");
  mkdirSync(output);
  writeFileSync(path.join(output, "release.json"), '{"version":"stale"}');
  const { result, calls } = runEntry(probe, { product: "desktop", platform: "win32", args: ["--development"], failure });
  expect(result.status).not.toBe(0);
  expect(result.stderr).toContain("exit=23");
  expect(calls.at(-1).script).toBe(failure);
  expect(calls.some(call => call.script.startsWith("packaging/electron/"))).toBe(false);
  expect(existsSync(path.join(output, "release.json"))).toBe(false);
  expect(calls[0].installStagingPresent).toBe(true);
  expect(existsSync(calls[0].args[4])).toBe(false);
});

test("Windows 桌面打包仅接受 Ed25519 SPKI，私钥在构建前拒绝", () => {
  const probe = fixture("desktop-update-trust");
  const { publicKey, privateKey } = generateKeyPairSync("ed25519");
  const pem = publicKey.export({ type: "spki", format: "pem" });
  const keyPath = path.join(probe.workspace, "key.pem");
  const options = { product: "desktop", platform: "win32", args: [
    "--development", "--windows-channel-name", "test",
    "--windows-channel-public-key", keyPath,
  ] };
  writeFileSync(keyPath, privateKey.export({ type: "pkcs8", format: "pem" }));
  const keyRejected = runEntry(probe, options);
  expect(keyRejected.result.stderr).toContain("需要 Ed25519 SPKI 公钥");
  expect(keyRejected.calls).toEqual([]);

  const accepted = fixture("desktop-update-trust-accepted");
  writeFileSync(keyPath, pem);
  const build = runEntry(accepted, options);
  expect(build.result.status).toBe(0);
  expect(JSON.parse(build.calls.at(-1).windowsTrust)).toEqual({
    protocol: 1, channel: "test", public_key: pem,
  });
  const stable = runEntry(fixture("desktop-update-trust-stable"), { ...options,
    args: ["--development", "--windows-channel-public-key", keyPath] });
  expect(stable.result.status).toBe(0);
  expect(JSON.parse(stable.calls.at(-1).windowsTrust)).toEqual({
    protocol: 1, channel: "stable", public_key: pem,
  });
  const insiders = runEntry(fixture("desktop-update-trust-insiders"), { ...options,
    args: ["--development", "--insiders", "--windows-channel-public-key", keyPath] });
  expect(insiders.result.status).toBe(0);
  expect(insiders.calls.map(call => call.edition)).toEqual(["insiders", "insiders", "insiders"]);
  expect(JSON.parse(insiders.calls.at(-1).windowsTrust)).toEqual({
    protocol: 1, channel: "insiders", edition: "insiders", public_key: pem,
  });
});

for (const product of ["runtime", "desktop"]) test(`${product}帮助不要求Git来源、不创建产物`, () => {
  const probe = fixture(`help-${product}`, false);
  const { result, output, calls } = runEntry(probe, { product, args: ["--help"] });
  expect(result.status).toBe(0);
  expect(result.stdout).toContain(`bun run package:${product}`);
  expect(result.stdout).toContain("--platform");
  expect(result.stdout).toContain("--reuse-components-from");
  expect(result.stdout.includes("--with-standalone-runtime-packages")).toBe(product === "desktop");
  expect(result.stdout.includes("release     完整离线 EXE")).toBe(product === "desktop");
  expect(result.stdout).toContain("--skip-runtime-installer");
  expect(result.stdout).toContain("不支持交叉构建");
  expect(result.stdout).not.toContain("[release-source]");
  expect(calls).toEqual([]);
  expect(existsSync(output)).toBe(false);
});

test("目标与未知参数在来源检查和写产物前拒绝", () => {
  for (const args of [["--platform", "windows-x64"], ["--platform", "unknown"], ["--cross"], ["--output-root"],
    ["--reuse-components-from", "previous"], ["--with-standalone-runtime-packages"], ["--skip-runtime-installer"]]) {
    const probe = fixture(`invalid-${randomUUID()}`);
    const { result, output, calls } = runEntry(probe, { product: "runtime", platform: "linux", args });
    expect(result.status).not.toBe(0);
    expect(result.stdout).not.toContain("[release-source]");
    expect(calls).toEqual([]);
    expect(existsSync(output)).toBe(false);
  }
});
