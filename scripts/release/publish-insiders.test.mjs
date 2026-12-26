import { expect, test } from "bun:test";
import { spawnSync } from "node:child_process";
import { generateKeyPairSync, randomUUID, sign } from "node:crypto";
import { copyFile, mkdir, readFile, readdir, rm, writeFile } from "node:fs/promises";
import path from "node:path";
import { buildComponentRelease } from "../../packaging/runtime/component-release.mjs";
import { packComponentNpmPackage, packLocalRuntimeNpmPackages } from "../../packaging/runtime/component-npm.mjs";
import { COMPONENT_PROTOCOL, componentChannelObject, GITHUB_PRODUCT_REPOSITORY, GITHUB_UPDATE_REPOSITORY, manifestObject, readComponentChannel, readSignedObject, sha256 } from "../../packages/launcher/src/configuration/component-manifest.mjs";
import { desktopInstallerFilename, productEdition } from "../../packages/launcher/src/configuration/product-edition.mjs";
import { createWorktree } from "../launch/worktree/lifecycle.mjs";
import { git, repositoryContext } from "../launch/worktree/repository.mjs";
import { serveUpdateMirror } from "./serve-update-mirror.mjs";

test("Insiders 本地签发可重试，显式授权时可将相同产物发布为 GitHub 预发行", async () => {
  const workspace = path.resolve("out/tests/scripts/release/publish-insiders/workspace", randomUUID());
  const repository = path.join(workspace, "repository");
  const linuxFixture = path.join(workspace, "linux");
  const nativeLinux = process.platform === "linux" && process.arch === "x64";
  const edition = productEdition("insiders");
  const version = "0.1.2";
  const entry = path.resolve("scripts/release/publish-insiders.mjs");
  async function put(file, data) {
    await mkdir(path.dirname(file), { recursive: true });
    await writeFile(file, data);
  }
  await put(path.join(repository, ".gitignore"), "out/\n");
  await put(path.join(repository, "package.json"), JSON.stringify({ version }));
  // 审查业务和装配的独立测试使用真实候选与检查器。此装具只替换 Agent 工具
  // 装配及其检查器，保留 Git 冻结、正式签发闸门、制品完整性和发布入口。
  for (const file of ["app/__init__.py", "configs/__init__.py", "resources/skills/fixture/SKILL.md",
    "sdk/python/src/fixture.py", "packages/process-runtime/bindings/python/fixture.py",
    "src/shared/fixture.mjs", "plugins/fixture/fixture.mjs", "tests/unit/agents/tools/test_web_tools.py",
    "packaging/runtime/bundled-plugin-builds.json"]) {
    await put(path.join(repository, file), "");
  }
  await put(path.join(repository, "scripts/release/inspect_agent_capabilities.py"), `
import hashlib, json, sys
from pathlib import Path
coverage = {"tools": {}, "skills": {"sample/SKILL.md": []}, "plugins": {}, "errors": []}
if sys.argv[4]:
    with Path(sys.argv[4]).open("rb") as stream:
        digest = hashlib.file_digest(stream, "sha256").hexdigest()
    if digest != sys.argv[5]:
        raise ValueError("发行组件不符合清单")
    coverage["application_archive_sha256"] = digest
print(json.dumps(coverage))
`);
  // 用同候选的小型构建产物代替耗时的原生打包，签发和 npm pack 走真实入口。
  await put(path.join(repository, "scripts/release/package-runtime.mjs"), `
    import { cp } from "node:fs/promises";
    import { parseArgs } from "node:util";
    const {values} = parseArgs({options: {insiders: {type:"boolean"}, "output-root": {type:"string"}}});
    if (!values.insiders || process.env.BACKYARD_PROJECT_ROOT !== process.cwd()) throw new Error("构建入口上下文不匹配");
    await cp(${JSON.stringify(linuxFixture)}, values["output-root"], {recursive: true});
  `);
  const configuration = "packages/launcher/src/configuration";
  for (const file of ["LICENSE", "scripts/install/prepare-npm-runtime.mjs", "packages/launcher/src/instance-lock.mjs", ...[
    "component-manifest.mjs", "component-files.mjs", "component-roots.mjs", "component-installation.mjs", "installation-selection.mjs",
    "npm-component-packages.mjs", "product-edition.mjs", "migrations/v1_json_to_v2_json.mjs",
  ].map(name => `${configuration}/${name}`)]) {
    await mkdir(path.join(repository, path.dirname(file)), { recursive: true });
    await copyFile(file, path.join(repository, file));
  }
  git(repository, ["init", "-q"]);
  git(repository, ["add", "."]);
  git(repository, ["-c", "user.name=Release Test", "-c", "user.email=release@example.invalid", "commit", "-qm", "fixture"]);
  const { target: projectRoot, commit } = createWorktree(repositoryContext(repository), "release", "HEAD", undefined, {}, { setup: false });
  const windows = path.join(workspace, "windows");
  const linux = nativeLinux ? path.join(projectRoot, "out/packaging/linux-x64-insiders") : linuxFixture;
  const windowsComponents = path.join(windows, "component-release");
  const desktopTarget = "windows-x64";

  async function components(target, output) {
    const root = path.join(workspace, "fixture", target);
    const desktop = target === desktopTarget;
    const runtime = desktop ? path.join(root, "runtime") : root;
    await put(path.join(runtime, "THIRD_PARTY_LICENSES.json"), JSON.stringify({ node_runtime: { version: "24.22.1", abi: "137" } }));
    await put(path.join(runtime, "runtime-manifest.json"), JSON.stringify({
      chromium_executable: "chromium/chromium-1273/chrome", edition: edition.id,
    }));
    const python = target === "linux-x64" ? "python/lib/python3.12/site-packages/pkg.py" : "python/Lib/site-packages/pkg.py";
    for (const file of ["python/launcher", python, "node/node", "chromium/chromium-1273/chrome", "web/index.html",
      ...(desktop ? ["desktop/electron.exe", "desktop/resources/app.asar"] : [])]) {
      await put(path.join(runtime, file), `${target}/${file}`);
    }
    return buildComponentRelease({ root, output, target, version, commit });
  }
  await components("linux-x64", path.join(linuxFixture, "component-release"));
  const { npmComponents } = await packLocalRuntimeNpmPackages({
    projectRoot, source: path.join(linuxFixture, "component-release"), stage: path.join(workspace, "linux-npm-stage"),
    destination: path.join(linuxFixture, "tarballs"), launcherTarball: path.join(linuxFixture, "tarballs", "launcher.tgz"),
  });
  await put(path.join(linuxFixture, "build-result.json"), JSON.stringify({ npm_components: npmComponents }));
  const npmLauncher = path.join(workspace, "launcher");
  await put(path.join(npmLauncher, "package.json"), JSON.stringify({ name: edition.npmPackage, version }));
  await packComponentNpmPackage(npmLauncher, path.join(linuxFixture, "tarballs"));
  const manifest = await components(desktopTarget, windowsComponents);
  const { privateKey, publicKey } = generateKeyPairSync("ed25519");
  const publicPem = publicKey.export({ format: "pem", type: "spki" });
  const signingKey = path.join(workspace, "signing.pem");
  await put(signingKey, privateKey.export({ format: "pem", type: "pkcs8" }));
  const installerName = desktopInstallerFilename(version, edition);
  const installer = path.join(windows, "releases", installerName);
  const installerDigest = sha256("fixture-installer");
  await put(installer, "fixture-installer");
  await put(installer + ".sha256", `${installerDigest}  ${installerName}\n`);
  await put(path.join(windows, "release.json"), JSON.stringify({ version, commit, edition: edition.id, installers: [{ sha256: installerDigest }],
    updateTrust: { protocol: COMPONENT_PROTOCOL, channel: edition.id, edition: edition.id, public_key: publicPem },
  }));

  const destination = path.join(workspace, "mirror");
  const unchanged = path.join(destination, "existing.txt");
  await put(unchanged, "原镜像内容");
  const archive = path.join(windowsComponents, manifest.components[0].archive);
  const original = await readFile(archive);
  await writeFile(archive, "corrupted");
  const bin = path.join(workspace, "bin");
  const githubReceipt = path.join(workspace, "github.json");
  if (process.platform !== "win32") {
    await mkdir(bin);
    await writeFile(path.join(bin, "gh"), `#!/usr/bin/env bun
      import { appendFile } from "node:fs/promises";
      import { basename } from "node:path";
      const args = process.argv.slice(2);
      if (args[0] === "api") {
        if (!["example/backyard", "843773493/backyard"].some(repo => args[1] === "repos/" + repo + "/commits/refs%2Ftags%2Fv${version}-insiders")) process.exit(1);
        console.log(${JSON.stringify(commit)});
      } else {
        const assets = args.filter(arg => arg.startsWith("/"));
        const files = Object.fromEntries(await Promise.all(assets.map(async file => [basename(file),
          new Bun.CryptoHasher("sha256").update(await Bun.file(file).arrayBuffer()).digest("hex")])));
        await appendFile(${JSON.stringify(githubReceipt)}, JSON.stringify({ args: args.filter(arg => !assets.includes(arg)), files }) + "\\n");
        console.log("https://github.com/" + args[args.indexOf("--repo") + 1] + "/releases/tag/v${version}-insiders");
      }
    `, { mode: 0o755 });
  }
  const args = ["--no-env-file", entry, "--windows", windows, "--destination", destination,
    "--sequence", "1", "--expires-at", new Date(Date.now() + 300_000).toISOString()];
  const inspectionEnv = { ...process.env,
    UV_PROJECT_ENVIRONMENT: path.resolve(".venv"),
    PATH: bin + path.delimiter + process.env.PATH,
  };
  const evidence = path.join(workspace, "agent-review.json");
  const reviews = {};
  for (const target of ["linux-x64", desktopTarget, "windows-npm-x64"]) {
    const report = spawnSync(process.execPath, [path.resolve("scripts/release/policy.mjs"), "agent-capabilities", "--target", target],
      { cwd: projectRoot, env: inspectionEnv, encoding: "utf8", timeout: 10_000 });
    expect(report.status, report.stderr).toBe(1);
    const { fingerprint, findings } = JSON.parse(report.stdout);
    expect(findings.map(item => item.id)).toEqual(["missing-release-baseline"]);
    reviews[target] = { fingerprint, decisions: { "missing-release-baseline": { status: "verified", reason: "隔离签发流程装具" } } };
  }
  await put(evidence, JSON.stringify({ reviews }));
  const run = (...extra) => spawnSync(process.execPath, [...args, ...extra], {
    cwd: projectRoot, encoding: "utf8", timeout: 35_000,
    env: { ...inspectionEnv,
      npm_config_registry: "http://127.0.0.1:1/", npm_config_fetch_retries: "0",
      npm_config_cache: path.join(workspace, "npm-cache") },
  });
  const missingKey = run("--signing-key", path.join(workspace, "missing.pem"), ...(nativeLinux ? [] : ["--linux", linux]));
  expect(missingKey.status).not.toBe(0);
  expect(missingKey.stderr).toContain("missing.pem");
  expect(await readdir(destination)).toEqual(["existing.txt"]);
  expect(await readFile(path.join(linux, "component-release/manifest.unsigned.json"), "utf8"))
    .toBe(await readFile(path.join(linuxFixture, "component-release/manifest.unsigned.json"), "utf8"));

  const missingWindowsNpm = run("--signing-key", signingKey, "--publish-npm", "--linux", linux);
  expect(missingWindowsNpm.status).not.toBe(0);
  expect(missingWindowsNpm.stderr).toContain(path.join(windows, "runtime", "component-release", "manifest.unsigned.json"));
  expect(await readdir(destination)).toEqual(["existing.txt"]);

  const failed = run("--signing-key", signingKey, "--linux", linux, "--agent-capability-evidence", evidence);
  expect(failed.status).not.toBe(0);
  expect(failed.stderr).toContain("发行组件不符合清单");
  expect(await readdir(destination)).toEqual(["existing.txt"]);
  expect(await readFile(unchanged, "utf8")).toBe("原镜像内容");
  expect(await readFile(installer, "utf8")).toBe("fixture-installer");
  expect(await readdir(path.join(linux, "component-release"))).not.toContain("npm-tarballs");

  await writeFile(archive, original);
  const unreviewed = run("--signing-key", signingKey, "--linux", linux);
  expect(unreviewed.status).not.toBe(0);
  expect(unreviewed.stderr).toContain("missing-release-baseline");
  expect(await readdir(destination)).toEqual(["existing.txt"]);
  args.push("--agent-capability-evidence", evidence);
  const successful = run("--signing-key", signingKey, "--linux", linux);
  expect(successful.status).toBe(0);
  expect(successful.stderr.trim().split("\n")).toEqual([
    expect.stringMatching(new RegExp(`^\\[package:npm\\] reused=${npmComponents.length} packed=0 ms=\\d+$`)),
  ]);
  const result = JSON.parse(successful.stdout);
  expect(result.desktop.destination).toBe(destination);
  expect(result.npm).toHaveLength(1);
  expect(result.npm[0].platform_tarball.startsWith(path.join(destination, "npm", "linux-x64") + path.sep)).toBe(true);
  expect((await readdir(path.join(destination, "npm"))).sort()).toEqual([`${version}.json`, "linux-x64"]);
  for (const target of ["linux-x64", desktopTarget]) {
    const index = await readFile(path.join(destination, componentChannelObject(target, edition.id)));
    expect(readComponentChannel(index, { target, publicKey: publicPem, channel: edition.id }).version).toBe(version);
  }
  expect(await readFile(path.join(destination, installerName), "utf8")).toBe("fixture-installer");
  expect(result.githubRelease).toBeUndefined();
  expect(await Bun.file(githubReceipt).exists()).toBe(false);
  if (process.platform !== "win32") {
    const published = run("--signing-key", signingKey, "--linux", linux, "--publish-github", "example/backyard");
    expect(published.stderr).not.toContain("失败");
    expect(published.status).toBe(0);
    expect(JSON.parse(published.stdout).githubRelease).toBe(`https://github.com/example/backyard/releases/tag/v${version}-insiders`);
    const [{ args: githubArgs, files }] = (await readFile(githubReceipt, "utf8")).trim().split("\n").map(line => JSON.parse(line));
    expect(githubArgs.slice(0, 8)).toEqual(["release", "create", `v${version}-insiders`, "--repo", "example/backyard",
      "--verify-tag", "--prerelease", "--latest=false"]);
    expect(files).toEqual(Object.fromEntries(await Promise.all([
      ...result.desktop.github_assets,
      { object: installerName, name: installerName },
      { object: installerName + ".sha256", name: installerName + ".sha256" },
    ].map(async ({ object, name }) => [name, sha256(await readFile(path.join(destination, object)))]))));
    const split = run("--signing-key", signingKey, "--linux", linux, "--publish-github", GITHUB_UPDATE_REPOSITORY);
    expect(split.status).toBe(0);
    const [, splitRelease, productRelease] = (await readFile(githubReceipt, "utf8")).trim().split("\n").map(line => JSON.parse(line));
    expect(splitRelease.args.slice(0, 7)).toEqual(["release", "create", `v${version}-insiders`, "--repo", GITHUB_UPDATE_REPOSITORY,
      "--prerelease", "--latest=false"]);
    expect(splitRelease.files).toEqual(Object.fromEntries([...result.desktop.github_assets.map(({ name }) => name),
      installerName + ".sha256"].map(name => [name, files[name]])));
    expect(productRelease.args.slice(0, 8)).toEqual(["release", "create", `v${version}-insiders`, "--repo", GITHUB_PRODUCT_REPOSITORY,
      "--verify-tag", "--prerelease", "--latest=false"]);
    expect(productRelease.files).toEqual({ [installerName]: files[installerName] });
  }
  const windowsIndex = componentChannelObject(desktopTarget, edition.id);
  const regular = readComponentChannel(await readFile(path.join(destination, windowsIndex)), {
    target: desktopTarget, channel: edition.id, publicKey: publicPem,
  });
  const windowsFirstHop = path.join(workspace, "windows-first-hop");
  const oldIndex = "channels/insiders.json";
  const executor = { id: "windows-executor", archive: `executors/${installerDigest}.exe`,
    archive_sha256: installerDigest, archive_bytes: Buffer.byteLength("fixture-installer") };
  const signed = document => {
    const payload = Buffer.from(JSON.stringify(document));
    return JSON.stringify({ payload: payload.toString("base64"), signature: sign(null, payload, privateKey).toString("base64") });
  };
  const { document } = readSignedObject(await readFile(path.join(destination, regular.manifest)), publicPem, regular.manifest_sha256);
  const legacyManifest = signed({ ...document, executor });
  const legacyManifestSha = sha256(legacyManifest);
  const legacyManifestPath = manifestObject(desktopTarget, version, legacyManifestSha);
  const legacy = { protocol: COMPONENT_PROTOCOL, target: desktopTarget, product: "desktop", channel: edition.id,
    version, sequence: 2, manifest_sha256: legacyManifestSha };
  const activeIndex = signed({ ...legacy, expires_at: new Date(Date.now() + 300_000).toISOString() });
  await put(path.join(windowsFirstHop, oldIndex), activeIndex);
  await put(path.join(windowsFirstHop, legacyManifestPath), legacyManifest);
  await put(path.join(windowsFirstHop, executor.archive), await readFile(installer));
  for (const asset of manifest.components) {
    await put(path.join(windowsFirstHop, asset.archive), await readFile(path.join(destination, asset.archive)));
  }
  const serve = () => serveUpdateMirror({ root: path.join(workspace, "served"), publicKey: publicPem,
    host: "127.0.0.1", port: 0, channel: edition.id, localRelease: destination, windowsFirstHop });
  const mirror = await serve();
  try {
    for (const [object, file] of [
      [windowsIndex, path.join(destination, windowsIndex)],
      [oldIndex, path.join(windowsFirstHop, oldIndex)],
      [legacyManifestPath, path.join(windowsFirstHop, legacyManifestPath)],
      [executor.archive, installer],
      [manifest.components[0].archive, archive],
      ["installers/latest.exe", installer],
    ]) {
      const response = await fetch(new URL(object, mirror.url));
      expect(response.status).toBe(200);
      expect(Buffer.from(await response.arrayBuffer())).toEqual(await readFile(file));
    }
    const response = await fetch(new URL(`npm/${edition.npmPackage}`, mirror.url));
    expect(response.status).toBe(200);
    const packument = await response.json();
    expect(packument["dist-tags"].latest).toBe(version);
    const tarball = await fetch(packument.versions[version].dist.tarball);
    expect(tarball.status).toBe(200);
    expect(Buffer.from(await tarball.arrayBuffer())).toEqual(await readFile(path.join(linux, "tarballs", `${edition.npmPackage}-${version}.tgz`)));
  } finally {
    await mirror.stop();
  }
  await put(path.join(windowsFirstHop, oldIndex), signed({ ...legacy, expires_at: new Date(1).toISOString() }));
  await rm(path.join(windowsFirstHop, executor.archive));
  const afterExpiry = await serve();
  try {
    expect((await fetch(new URL(oldIndex, afterExpiry.url))).status).toBe(404);
    expect((await fetch(new URL(windowsIndex, afterExpiry.url))).status).toBe(200);
  } finally {
    await afterExpiry.stop();
  }
}, 80_000);
