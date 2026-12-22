import { expect, test } from "bun:test";
import { spawnSync } from "node:child_process";
import { generateKeyPairSync, randomUUID } from "node:crypto";
import { copyFile, mkdir, readFile, readdir, writeFile } from "node:fs/promises";
import path from "node:path";
import { buildComponentRelease } from "../../packaging/runtime/component-release.mjs";
import { packComponentNpmPackage, packLocalRuntimeNpmPackages } from "../../packaging/runtime/component-npm.mjs";
import { COMPONENT_PROTOCOL, componentChannelObject, readComponentChannel, sha256,
  windowsExecutorObject } from "../../packages/launcher/src/configuration/component-manifest.mjs";
import { desktopInstallerFilename, productEdition } from "../../packages/launcher/src/configuration/product-edition.mjs";
import { createWorktree } from "../launch/worktree/lifecycle.mjs";
import { git, repositoryContext } from "../launch/worktree/repository.mjs";
import { serveUpdateMirror } from "./serve-update-mirror.mjs";

test("Windows 桌面签发失败时保留两平台原始包，修复输入后可复用产物完成签发", async () => {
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
  // 用同候选的小型构建产物代替耗时的原生打包，签发和 npm pack 走真实入口。
  await put(path.join(repository, "scripts/release/package-runtime.mjs"), `
    import { cp } from "node:fs/promises";
    import { parseArgs } from "node:util";
    const {values} = parseArgs({options: {insiders: {type:"boolean"}, "output-root": {type:"string"}}});
    if (!values.insiders || process.env.BACKYARD_PROJECT_ROOT !== process.cwd()) throw new Error("构建入口上下文不匹配");
    await cp(${JSON.stringify(linuxFixture)}, values["output-root"], {recursive: true});
  `);
  const configuration = "packages/launcher/src/configuration";
  for (const file of ["LICENSE", "scripts/install/prepare-npm-runtime.mjs", ...[
    "component-manifest.mjs", "component-files.mjs", "component-installation.mjs", "npm-component-packages.mjs", "product-edition.mjs",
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
    const manifest = await buildComponentRelease({ root, output, target, version, commit });
    if (desktop) {
      const executor = "fixture-executor";
      const archive = windowsExecutorObject(sha256(executor));
      await put(path.join(output, archive), executor);
      manifest.executor = { id: "windows-executor", archive, archive_sha256: sha256(executor), archive_bytes: executor.length };
      await put(path.join(output, "manifest.unsigned.json"), JSON.stringify(manifest));
    }
    return manifest;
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
  await components("windows-npm-x64", path.join(windows, "runtime/component-release"));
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
  const archive = path.join(windowsComponents, manifest.executor.archive);
  const original = await readFile(archive);
  await writeFile(archive, "corrupted");
  const args = ["--no-env-file", entry, "--windows", windows, "--destination", destination,
    "--sequence", "1", "--expires-at", new Date(Date.now() + 300_000).toISOString()];
  const run = (...extra) => spawnSync(process.execPath, [...args, ...extra], {
    cwd: projectRoot, encoding: "utf8", timeout: 35_000,
    env: { ...process.env, npm_config_registry: "http://127.0.0.1:1/", npm_config_fetch_retries: "0",
      npm_config_cache: path.join(workspace, "npm-cache") },
  });
  const missingKey = run("--signing-key", path.join(workspace, "missing.pem"), ...(nativeLinux ? [] : ["--linux", linux]));
  expect(missingKey.status).not.toBe(0);
  expect(missingKey.stderr).toContain("missing.pem");
  expect(await readdir(destination)).toEqual(["existing.txt"]);
  expect(await readFile(path.join(linux, "component-release/manifest.unsigned.json"), "utf8"))
    .toBe(await readFile(path.join(linuxFixture, "component-release/manifest.unsigned.json"), "utf8"));

  const failed = run("--signing-key", signingKey, "--publish-npm", "--linux", linux);
  expect(failed.status).not.toBe(0);
  expect(failed.stderr).toContain("发行组件不符合清单");
  expect(await readdir(destination)).toEqual(["existing.txt"]);
  expect(await readFile(unchanged, "utf8")).toBe("原镜像内容");
  expect(await readFile(installer, "utf8")).toBe("fixture-installer");
  expect(await readdir(path.join(linux, "component-release"))).not.toContain("npm-tarballs");

  await writeFile(archive, original);
  const successful = run("--signing-key", signingKey, "--linux", linux);
  expect(successful.status).toBe(0);
  expect(successful.stderr.trim().split("\n")).toEqual([
    expect.stringMatching(new RegExp(`^\\[package:npm\\] reused=${npmComponents.length} packed=0 ms=\\d+$`)),
    expect.stringMatching(/^\[package:npm\] reused=0 packed=[1-9]\d* ms=\d+$/),
  ]);
  const result = JSON.parse(successful.stdout);
  expect(result.desktop.destination).toBe(destination);
  expect(result.npm.every(record => record.platform_tarball.startsWith(destination + path.sep))).toBe(true);
  for (const target of ["linux-x64", desktopTarget]) {
    const index = await readFile(path.join(destination, componentChannelObject(target, edition.id)));
    expect(readComponentChannel(index, { target, publicKey: publicPem, channel: edition.id }).version).toBe(version);
  }
  expect(await readFile(path.join(destination, installerName), "utf8")).toBe("fixture-installer");
  const mirror = await serveUpdateMirror({ root: path.join(workspace, "served"), publicKey: publicPem,
    host: "127.0.0.1", port: 0, channel: edition.id, localRelease: destination });
  try {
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
}, 80_000);
