import { expect, spyOn, test } from "bun:test";
import { createHash, generateKeyPairSync, randomUUID } from "node:crypto";
import { createReadStream } from "node:fs";
import { access, copyFile, link, mkdir, readdir, readFile, rm, stat, symlink, writeFile } from "node:fs/promises";
import { execFile } from "node:child_process";
import * as https from "node:https";
import { promisify } from "node:util";
import { c as createTar, t as listTar } from "tar";
import path from "node:path";
import { gunzipSync, gzipSync } from "node:zlib";
import { extractComponent, fetchReleaseDocument, inspectComponent, writeVerifiedComponentArchive } from "../../packages/launcher/src/configuration/component-files.mjs";
import { componentAssetUrl, componentChannelObject, componentObject, DEFAULT_COMPONENT_ORIGIN, pinnedComponentOrigin, readComponentChannel, readSignedObject, sha256, windowsExecutorObject } from "../../packages/launcher/src/configuration/component-manifest.mjs";
import { acceptNpmUpdate, cleanRuntimeInstallations, enabledNpmRelease, enableNpmRelease, prepareRuntimeGeneration } from "../../packages/launcher/src/configuration/component-installation.mjs";
import { scheduleComponentUpdate } from "../../packages/launcher/src/configuration/component-update-schedule.mjs";
import { checkWindowsUpdate, readWindowsComponentInstallation, stageWindowsUpdate, validateWindowsUpdate } from "../../packages/launcher/src/configuration/windows-component-plan.mjs";
import { installedUpdates } from "../../src/clients/electron/main/installed-updates.mjs";
import { packComponentNpmPackage, packRuntimeNpmPackages, readPreviousNpmComponents } from "./component-npm.mjs";
import { buildComponentRelease, publishComponentRelease, storeWindowsDesktopComponentCache } from "./component-release.mjs";
import { npmRegistry } from "../../packages/launcher/src/configuration/npm-registry.mjs";
import { npmComponentPackages, npmRuntimePackage } from "../../packages/launcher/src/configuration/npm-component-packages.mjs";
import { serveUpdateMirror } from "../../scripts/release/serve-update-mirror.mjs";
import { desktopInstallerFilename, productEdition } from "../../packages/launcher/src/configuration/product-edition.mjs";

test("GitHub Latest 只用于发现，发行对象固定到签名版本", () => {
  const latest = new URL(DEFAULT_COMPONENT_ORIGIN);
  expect(componentAssetUrl(latest, "channels/stable.json").href)
    .toBe(DEFAULT_COMPONENT_ORIGIN + "channels--stable.json");
  const version = pinnedComponentOrigin(latest, "0.0.81");
  const prerelease = new URL("https://github.com/example/backyard/releases/download/v0.0.81-insiders/");
  expect(pinnedComponentOrigin(prerelease, "0.0.81")).toBe(prerelease);
  expect(componentAssetUrl(prerelease, "channels/insiders.json").href).toBe(prerelease.href + "channels--insiders.json");
  expect(componentAssetUrl(version, `manifests/windows-x64/0.0.81/${"a".repeat(64)}.json`).href)
    .toBe(`https://github.com/843773493/backyard/releases/download/v0.0.81/manifests--windows-x64--0.0.81--${"a".repeat(64)}.json`);
  expect(componentAssetUrl(version, componentObject("b".repeat(64))).pathname)
    .toBe(`/843773493/backyard/releases/download/v0.0.81/components--${"b".repeat(64)}.tar.gz`);
});

test.each(["GitHub", "本地签名目录", "Insiders"])("内网镜像从 %s 发布原签名和完整包", async (input) => {
  const edition = productEdition(input === "Insiders" ? "insiders" : "stable");
  const workspace = path.resolve("out/tests/packaging/runtime/component-release/workspace", randomUUID());
  const origin = path.join(workspace, "origin");
  const cache = path.join(workspace, "mirror");
  const keys = generateKeyPairSync("ed25519");
  const publicKey = keys.publicKey.export({ format: "pem", type: "spki" });
  const privateKey = keys.privateKey.export({ format: "pem", type: "pkcs8" });
  let unavailable = false;
  const github = Bun.serve({ hostname: "127.0.0.1", port: 0, async fetch(request) {
    const object = new URL(request.url).pathname.slice(1);
    const file = Bun.file(path.join(origin, object));
    return unavailable || !await file.exists() ? new Response(null, { status: 503 }) : new Response(file);
  } });
  let mirror;
  async function publish(version, sequence) {
    const commit = String(sequence).repeat(40);
    const installer = desktopInstallerFilename(version, edition);
    await mkdir(origin, { recursive: true });
    await writeFile(path.join(origin, installer), version);
    await writeFile(path.join(origin, installer + ".sha256"), `${sha256(version)}  ${installer}\n`);
    const target = "windows-x64";
    const root = path.join(workspace, "build", version);
    const runtime = path.join(root, "runtime");
    for (const item of ["node/node.exe", "python/python.exe", "python/Lib/site-packages/package.py",
      "chromium/chromium-1273/chrome", "web/index.html", "desktop/backyard.exe", "desktop/resources/app.asar"]) {
      const file = path.join(runtime, item);
      await mkdir(path.dirname(file), { recursive: true });
      await writeFile(file, item);
    }
    await writeFile(path.join(runtime, "THIRD_PARTY_LICENSES.json"), JSON.stringify({ node_runtime: { version: "22.17.0", abi: "127" } }));
    await writeFile(path.join(runtime, "runtime-manifest.json"), JSON.stringify({
      chromium_executable: "chromium/chromium-1273/chrome", ...(edition.id === "insiders" && { edition: edition.id }),
    }));
    await writeFile(path.join(runtime, "version.txt"), version);
    const source = path.join(workspace, "unsigned", version);
    const manifest = await buildComponentRelease({ root, output: source, target, version, commit });
    const archive = windowsExecutorObject(sha256(version));
    await mkdir(path.join(source, "executors"), { recursive: true });
    await writeFile(path.join(source, archive), version);
    manifest.executor = { id: "windows-executor", archive, archive_sha256: sha256(version), archive_bytes: version.length };
    await writeFile(path.join(source, "manifest.unsigned.json"), JSON.stringify(manifest));
    return publishComponentRelease({ source, destination: origin, privateKey,
      channel: { name: edition.id, sequence, expiresAt: new Date(Date.now() + 60_000).toISOString() } });
  }
  const serve = () => serveUpdateMirror({
    root: cache, publicKey, host: "127.0.0.1", port: 0, upstream: github.url,
    channel: edition.id, localRelease: input === "GitHub" ? undefined : origin,
  });
  try {
    const oldVersion = "0.0.81", version = "0.0.82";
    const older = await publish(oldVersion, 1);
    mirror = await serve();
    expect((await fetchReleaseDocument(mirror.url, "installers/latest.exe")).toString()).toBe(oldVersion);
    await mirror.stop();
    await publish(version, 2);
    mirror = await serve();
    const channel = componentChannelObject("windows-x64", edition.id);
    const bytes = await fetchReleaseDocument(mirror.url, channel);
    expect(bytes).toEqual(await readFile(path.join(origin, channel)));
    const index = readComponentChannel(bytes, { target: "windows-x64", publicKey, channel: edition.id });
    expect(index.version).toBe(version);
    expect(index).not.toHaveProperty("sources");
    expect((await fetch(new URL("channels/linux-x64/stable.json", mirror.url))).status).toBe(404);
    const response = await fetch(new URL("installers/latest.exe", mirror.url));
    expect(await response.text()).toBe(version);
    expect(response.headers.get("content-disposition")).toContain(desktopInstallerFilename(version, edition));
    await expect(access(path.join(cache, "releases", oldVersion))).rejects.toHaveProperty("code", "ENOENT");
    expect(await fetchReleaseDocument(mirror.url, older.object)).toEqual(await readFile(path.join(origin, older.object)));
    expect((await fetch(new URL("current", mirror.url))).status).toBe(404);
    await mirror.stop();
    unavailable = true;
    if (input !== "GitHub") await rm(path.join(origin, channel));
    mirror = await serve();
    expect((await fetchReleaseDocument(mirror.url, "installers/latest.exe")).toString()).toBe(version);
  } finally {
    await mirror?.stop();
    await github.stop(true);
  }
});

test("后台更新首次等五分钟，结算后每小时检查，取消在途时不再调度", async () => {
  const timers = new Map();
  const errors = [];
  const first = Promise.withResolvers();
  const second = Promise.withResolvers();
  let count = 0;
  const stop = scheduleComponentUpdate(() => (++count === 1 ? first : second).promise, {
    onError: error => errors.push(error),
    setTimer: (callback, delay) => {
      const id = {};
      timers.set(id, { callback, delay });
      return id;
    },
    clearTimer: id => timers.delete(id),
  });
  function fire(delay) {
    expect(timers.size).toBe(1);
    const [[id, timer]] = timers;
    expect(timer.delay).toBe(delay);
    timers.delete(id);
    return timer.callback();
  }
  const firstRun = fire(5 * 60_000);
  expect(timers.size).toBe(0);
  const failure = new Error("下载失败");
  first.reject(failure);
  await firstRun;
  expect(errors).toEqual([failure]);
  const secondRun = fire(60 * 60_000);
  stop();
  second.resolve();
  await secondRun;
  expect(count).toBe(2);
  expect(timers.size).toBe(0);
});

test.each(["stable", "insiders"])("npm registry %s 安装精确组件，Linux 更新只取得变更的组件", async editionId => {
  const edition = productEdition(editionId);
  const workspace = path.resolve("out/tests/packaging/runtime/component-release/workspace", randomUUID());
  const root = path.join(workspace, "staging");
  const storage = path.join(workspace, "signed");
  const target = "linux-x64";
  const first = "0.0.57", second = "0.0.58";
  const channel = { name: edition.id, sequence: 1, expiresAt: new Date(Date.now() + 120_000).toISOString(), sources: ["a".repeat(40)] };
  const { privateKey } = generateKeyPairSync("ed25519");
  const key = privateKey.export({ format: "pem", type: "pkcs8" });
  for (const item of ["python/bin/python3.12", "python/lib/python3.12/site-packages/package.py",
    "chromium/chromium-1273/chrome", "node/bin/node", "web/index.html"]) {
    const file = path.join(root, item);
    await mkdir(path.dirname(file), { recursive: true });
    await writeFile(file, item);
  }
  await writeFile(path.join(root, "runtime-manifest.json"), JSON.stringify({
    chromium_executable: "chromium/chromium-1273/chrome", ...(edition.id === "insiders" && { edition: edition.id }),
  }));
  await writeFile(path.join(root, "THIRD_PARTY_LICENSES.json"), JSON.stringify({ node_runtime: { version: "22.17.0", abi: "127" } }));
  const originalOutput = path.join(workspace, "first");
  const nextOutput = editionId === "insiders" ? path.join(workspace, "next") : originalOutput;
  async function build(version, commit, sequence, output, previous) {
    const source = path.join(workspace, version);
    await buildComponentRelease({ root, output: source, target, version, commit });
    const signed = await publishComponentRelease({ source, destination: storage, privateKey: key, channel: { ...channel, sequence } });
    const packages = await packRuntimeNpmPackages({
      projectRoot: process.cwd(), directory: path.join(source, "npm"), signed, storage, channel: channel.name, previous,
    }, path.join(output, "tarballs"));
    return { signed, ...packages };
  }
  const original = await build(first, channel.sources[0], 1, originalOutput);
  const receipts = await Promise.all(original.componentTarballs.map(async file =>
    ({ filename: path.basename(file), sha256: sha256(await readFile(file)) })));
  await writeFile(path.join(originalOutput, "build-result.json"), JSON.stringify({ npm_components: receipts }));
  const reusable = await readPreviousNpmComponents(path.join(nextOutput, "build-result.json"),
    path.join(originalOutput, "component-release"));
  const damaged = original.componentTarballs.find(file => path.basename(file).includes("-node-"));
  await writeFile(damaged, "损坏的 npm 外层包");
  await writeFile(path.join(root, "web/index.html"), "新版工作台");
  const next = await build(second, "b".repeat(40), 2, nextOutput, reusable);
  expect(next.reused.size).toBe(original.componentTarballs.length - 2);
  const repaired = next.componentTarballs.find(file => path.basename(file) === path.basename(damaged));
  expect(next.reused.has(repaired)).toBe(false);
  expect(sha256(await readFile(repaired))).toBe(reusable.get(path.basename(damaged)).sha256);
  if (nextOutput !== originalOutput) {
    expect(await readFile(damaged, "utf8")).toBe("损坏的 npm 外层包");
    for (const file of next.reused.keys()) {
      const old = reusable.get(path.basename(file)).file;
      expect((await stat(file)).ino).toBe((await stat(old)).ino);
    }
  }
  const records = new Map();
  const archives = new Map();
  let latest = first;
  const requests = [];
  const server = Bun.serve({ hostname: "127.0.0.1", port: 0, fetch(request) {
    const object = decodeURIComponent(new URL(request.url).pathname.slice(1));
    if (archives.has(object)) {
      requests.push(object);
      return new Response(archives.get(object));
    }
    const versions = records.get(object);
    if (!versions) return new Response(JSON.stringify({ error: "missing" }), { status: 404 });
    const version = object === edition.npmPackage ? latest : Object.keys(versions).at(-1);
    return Response.json({ name: object, "dist-tags": { latest: version }, versions });
  } });
  try {
    for (const archive of new Set([original.platformTarball, next.platformTarball,
      ...original.componentTarballs.filter(file => file !== damaged), ...next.componentTarballs])) {
      let body = "";
      await listTar({ file: archive, onReadEntry(entry) {
        entry.on("data", bytes => { body += bytes; });
      } }, ["package/package.json"]);
      const pkg = JSON.parse(body);
      const bytes = await readFile(archive);
      const object = "packages/" + path.basename(archive);
      archives.set(object, bytes);
      if (!records.has(pkg.name)) records.set(pkg.name, {});
      records.get(pkg.name)[pkg.version] = { ...pkg, dist: {
        tarball: new URL(object, server.url).href,
        integrity: "sha512-" + createHash("sha512").update(bytes).digest("base64"),
      } };
    }
    // 为隔离 registry 提供主包选择和第三方依赖元数据；安装准备调用仓库中的真实验签和解包实现。
    records.set(edition.npmPackage, Object.fromEntries([first, second].map(version => [version, { name: edition.npmPackage, version }])));
    for (const [name, version] of [["@lickle/lock", "0.0.1"], ["tar", "7.5.22"]]) {
      const directory = path.join(workspace, name);
      await mkdir(directory, { recursive: true });
      await writeFile(path.join(directory, "package.json"), JSON.stringify({ name, version }));
      const archive = await packComponentNpmPackage(directory, path.join(workspace, "registry-tarballs"));
      const object = "packages/" + path.basename(archive);
      const bytes = await readFile(archive);
      archives.set(object, bytes);
      records.set(name, { [version]: { name, version, dist: {
        tarball: new URL(object, server.url).href,
        integrity: "sha512-" + createHash("sha512").update(bytes).digest("base64"),
      } } });
    }
    const npm = Bun.which("npm");
    const node = await import("node:fs/promises").then(fs => fs.realpath(Bun.which("node")));
    const environment = { ...process.env, npm_config_registry: server.url.href,
      npm_config_cache: path.join(workspace, "npm-cache"), npm_config_userconfig: path.join(workspace, "empty.npmrc"),
      npm_config_fetch_retries: "0", NO_PROXY: "127.0.0.1" };
    const install = path.join(workspace, "installed");
    await promisify(execFile)(npm, ["install", "--prefix", install, "--ignore-scripts", "--no-audit", "--no-fund",
      `${npmRuntimePackage(target, edition.id)}@${first}`], { cwd: workspace, env: environment, timeout: 30_000 });
    expect(requests.filter(object => original.componentTarballs.some(file => object.endsWith("/" + path.basename(file))))).toHaveLength(6);
    const directory = path.join(install, "node_modules", npmRuntimePackage(target, edition.id));
    const release = { ...JSON.parse(await readFile(path.join(directory, "component-release.json"), "utf8")), directory };
    expect(release).toMatchObject({ target, channel: channel.name, version: first, manifest_sha256: original.signed.digest });
    expect(release).not.toHaveProperty("base_url");
    const backyardHome = path.join(workspace, "home");
    const entry = path.join(directory, "package.json");
    requests.length = 0;
    const older = await prepareRuntimeGeneration({ backyardHome, release });
    expect(requests).toEqual([]);

    latest = second;
    const updateRoot = path.join(workspace, "npm-update");
    await mkdir(updateRoot);
    const registry = npmRegistry({ node, directory: updateRoot, environment });
    const candidate = await registry.candidate(release, release);
    const parameters = { backyardHome, entry, release, current: release, candidate: candidate.release };
    const update = await acceptNpmUpdate({ ...parameters, indexBytes: candidate.indexBytes });
    await expect(acceptNpmUpdate({ ...parameters, indexBytes: candidate.indexBytes.subarray(0, -2) })).rejects.toThrow();
    await expect(acceptNpmUpdate({ ...parameters, candidate: release,
      indexBytes: await readFile(path.join(release.directory, "channel.signed.json")) })).rejects.toThrow("渠道序号已被替代");
    const newer = await prepareRuntimeGeneration({
      backyardHome, release: candidate.release, readArchive: component => registry.component(target, component, edition.id),
    });
    const workbench = next.signed.manifest.components.find(component => component.id === "workbench");
    const [{ name, version }] = npmComponentPackages(target, workbench, edition.id);
    expect(requests).toEqual([
      "packages/" + path.basename(next.platformTarball),
      `packages/${name.slice(1).replace("/", "-")}-${version}.tgz`,
    ]);
    expect(await readFile(path.join(older, "web/index.html"), "utf8")).toBe("web/index.html");
    expect(await enabledNpmRelease(backyardHome, entry, release)).toBeNull();
    await update.assertCurrent();
    await enableNpmRelease(backyardHome, entry, release, candidate.release);
    await cleanRuntimeInstallations(backyardHome);
    const enabled = await enabledNpmRelease(backyardHome, entry, release);
    expect(enabled.manifest_sha256).toBe(next.signed.digest);
    expect(await readFile(path.join(newer, "web/index.html"), "utf8")).toBe("新版工作台");
    await expect(access(older)).rejects.toHaveProperty("code", "ENOENT");
    await expect(registry.candidate(release, enabled)).resolves.toBeNull();
  } finally {
    await server.stop(true);
  }
}, 60_000);

test("锁定输入命中时直接验证和复用完整归档", async () => {
  const workspace = path.resolve("out/tests/packaging/runtime/component-release/workspace", randomUUID());
  const root = path.join(workspace, "stage");
  const first = path.join(workspace, "first");
  const second = path.join(workspace, "second");
  const cache = path.join(workspace, "installer-cache");
  const source = "runtime/python/Lib/site-packages";
  const id = "python-dependencies";
  const target = "windows-x64";
  const write = async (file, contents) => {
    const destination = path.join(root, file);
    await mkdir(path.dirname(destination), { recursive: true });
    await writeFile(destination, contents);
  };
  for (const file of [`${source}/package.py`, "runtime/python/python.exe", "runtime/node/node.exe",
    "runtime/chromium/chromium-1273/chrome", "runtime/web/index.html",
    "runtime/desktop/backyard.exe", "runtime/desktop/resources/app.asar"]) await write(file, file);
  await write("runtime/runtime-manifest.json", JSON.stringify({ chromium_executable: "chromium/chromium-1273/chrome" }));
  await write("runtime/THIRD_PARTY_LICENSES.json", JSON.stringify({ node_runtime: { version: "22.17.0", abi: "127" } }));
  const buildInputs = { [id]: sha256("wheel lock") };
  const older = await buildComponentRelease({ root, output: first, target, version: "0.0.57",
    commit: "a".repeat(40), buildInputs });
  await storeWindowsDesktopComponentCache(older, first, cache);
  await rm(path.join(root, source), { recursive: true });
  await write("runtime/web/index.html", "前端独立更新");
  // 联合 Workbench 构建会留下硬链接，安装归档中的每个路径仍应对应普通文件。
  await link(path.join(root, "runtime/web/index.html"), path.join(root, "runtime/web/linked.html"));
  const upgraded = await buildComponentRelease({ root, output: second, target, version: "0.0.58",
    commit: "b".repeat(40), reuseFrom: cache, buildInputs });
  const oldComponent = older.components.find(component => component.id === id);
  expect(upgraded.components.find(component => component.id === id)).toEqual(oldComponent);
  const electron = older.components.find(component => component.id === "electron-runtime");
  expect(upgraded.components.find(component => component.id === electron.id)).toEqual(electron);
  expect((await stat(path.join(cache, electron.archive))).size).toBe(electron.archive_bytes);
  const application = older.components.find(component => component.id === "application");
  expect(upgraded.components.find(component => component.id === application.id)).toEqual(application);
  expect((await stat(path.join(cache, application.archive))).size).toBe(application.archive_bytes);
  expect(upgraded.components.find(component => component.id === "workbench").archive)
    .not.toBe(older.components.find(component => component.id === "workbench").archive);
  const workbench = upgraded.components.find(component => component.id === "workbench");
  const installed = path.join(workspace, "installed");
  await extractComponent(path.join(second, workbench.archive), installed, workbench, target);
  expect(await readFile(path.join(installed, "runtime/web/linked.html"), "utf8")).toBe("前端独立更新");
  await expect(access(path.join(root, source))).rejects.toHaveProperty("code", "ENOENT");
  const { privateKey } = generateKeyPairSync("ed25519");
  const published = await publishComponentRelease({ source: second, destination: path.join(workspace, "signed"),
    privateKey: privateKey.export({ type: "pkcs8", format: "pem" }) });
  expect(published.manifest).not.toHaveProperty("build_inputs");
  const destination = path.join(workspace, "changed");
  const changedInputs = { [id]: sha256("updated wheel lock") };
  const next = { root, output: destination, target, version: "0.0.59", commit: "c".repeat(40), reuseFrom: cache };
  await expect(buildComponentRelease({ ...next, buildInputs: changedInputs })).rejects.toThrow(/组装结果缺少组件/);
  await write(`${source}/package.py`, "updated dependency");
  await write("runtime/desktop/backyard.exe", "新版 Electron 二进制");
  const changed = await buildComponentRelease({ ...next, buildInputs: changedInputs });
  expect(changed.components.find(component => component.id === id).archive).not.toBe(oldComponent.archive);
  expect(changed.components.find(component => component.id === electron.id).archive).not.toBe(electron.archive);
  await rm(path.join(root, source), { recursive: true });
  const corrupt = path.join(cache, oldComponent.archive);
  const bytes = await readFile(corrupt);
  bytes[bytes.length - 1] ^= 1;
  await writeFile(corrupt, bytes);
  await expect(buildComponentRelease({ ...next, output: path.join(workspace, "corrupt"), buildInputs }))
    .rejects.toThrow(/组件归档大小或 SHA-256 不匹配/);
});

test.skipIf(process.platform === "win32")("Linux 使用归档的准确体积，复用时可以省略展开目录", async () => {
  const workspace = path.resolve("out/tests/packaging/runtime/component-release/workspace", randomUUID());
  const root = path.join(workspace, "stage");
  const output = path.join(workspace, "components");
  const source = "python/lib/python3.12/site-packages";
  const target = "linux-x64";
  const version = "0.0.57";
  const commit = "a".repeat(40);
  const buildInputs = {
    "python-dependencies": sha256("wheel lock"), chromium: sha256("browser revision"),
    workbench: sha256("workbench sources and release identity"),
  };
  for (const [file, contents] of [
    [`${source}/package.py`, "module"], ["python/bin/python3.12", "Python"], ["node/bin/node", "Node"],
    ["chromium/chromium-1273/chrome", "browser"], ["web/index.html", "Web"],
    ["runtime-manifest.json", '{"chromium_executable":"chromium/chromium-1273/chrome"}'],
    ["THIRD_PARTY_LICENSES.json", '{"node_runtime":{"version":"22.17.0","abi":"127"}}'],
  ]) {
    const filePath = path.join(root, file);
    await mkdir(path.dirname(filePath), { recursive: true });
    await writeFile(filePath, contents);
  }
  await symlink("package.py", path.join(root, source, "alias.py"));
  const args = { root, output, target, version, commit, buildInputs };
  const cold = await buildComponentRelease(args);
  expect(cold.build_sizes).toEqual({ "python-dependencies": 12, chromium: 7, workbench: 3 });
  await rm(path.join(root, source), { recursive: true });
  await rm(path.join(root, "chromium"), { recursive: true });
  await rm(path.join(root, "web"), { recursive: true });
  const warm = await buildComponentRelease({ ...args, version: "0.0.58" });
  expect(warm.build_sizes).toEqual(cold.build_sizes);
  expect(warm.components.find(component => component.id === "python-dependencies").content_bytes).toBe(6);
  expect(warm.components.find(component => component.id === "workbench"))
    .toEqual(cold.components.find(component => component.id === "workbench"));
  await expect(access(path.join(root, source))).rejects.toHaveProperty("code", "ENOENT");
});

test.each([
  ["workbench", "runtime/web/index.html", "new UI"],
  ["node", "runtime/node/node.exe", "Node"],
  ["chromium", "runtime/chromium/chromium-1273/chrome-win64/chrome.exe", "Chromium"],
  ["desktop-app", "runtime/desktop/resources/app.asar", "Backyard app"],
  ["electron-runtime", "runtime/desktop/backyard.exe", "Electron"],
])("Windows 增量渠道只传输变更的 %s 组件及执行器", async (updatedRuntime, runtimeEntry, previousContents) => {
  const workspace = path.resolve("out/tests/packaging/runtime/component-release/workspace", randomUUID());
  const root = path.join(workspace, "staging");
  const previous = path.join(workspace, "previous");
  const output = path.join(workspace, "current");
  const target = "windows-x64";
  const previousCommit = "a".repeat(40);
  const commit = "b".repeat(40);
  const manifestPath = path.join(previous, "manifest.unsigned.json");
  for (const [entry, content] of [
    ["Backyard.exe", "launcher"], ["runtime/python/python.exe", "Python"], ["runtime/python/Lib/site-packages/package.py", "Dependency"],
    ["runtime/node/node.exe", "Node"], ["runtime/chromium/chromium-1273/chrome-win64/chrome.exe", "Chromium"],
    ["runtime/runtime-manifest.json", JSON.stringify({ chromium_executable: "chromium\\chromium-1273\\chrome-win64\\chrome.exe" })],
    ["runtime/THIRD_PARTY_LICENSES.json", JSON.stringify({ node_runtime: { version: "22.17.0", abi: "127" } })],
    ["runtime/web/index.html", "old UI"], ["runtime/desktop/backyard.exe", "Electron"],
    ["runtime/desktop/resources/app.asar", "Backyard app"],
    ["runtime/desktop/resources/runtime.pak", "Electron resource"],
  ]) {
    const file = path.join(root, entry);
    await mkdir(path.dirname(file), { recursive: true });
    await writeFile(file, content);
  }
  const older = await buildComponentRelease({ root, output: previous, target, version: "0.0.57", commit: previousCommit });
  const original = older.components.find(({ id }) => id === updatedRuntime);
  const reference = path.join(workspace, "serial-reference.tar.gz");
  const { stats } = await inspectComponent(root, original.paths, target);
  await createTar({
    cwd: root, file: reference, portable: true, noMtime: true, noDirRecurse: true, strict: true,
    gzip: { level: 6 }, statCache: stats,
  }, [...stats.keys()].map(entry => path.relative(root, entry).split(path.sep).join("/")));
  expect(await readFile(path.join(previous, original.archive))).toEqual(await readFile(reference));
  for (const component of older.components) {
    // 相同 tar 正文使用不同的 gzip 级别。重新压缩会生成不同的归档，不能冒充复用。
    const canonical = await readFile(path.join(previous, component.archive));
    const archive = gzipSync(gunzipSync(canonical), { level: 0 });
    const digest = sha256(archive);
    expect(digest).not.toBe(component.archive_sha256);
    Object.assign(component, { archive: componentObject(digest), archive_sha256: digest, archive_bytes: archive.length });
    await writeFile(path.join(previous, component.archive), archive);
  }
  const olderManifest = JSON.stringify(older);
  await writeFile(manifestPath, olderManifest);
  await writeFile(path.join(root, "runtime/web/index.html"), "new UI");

  const newer = await buildComponentRelease({ root, output, target, version: "0.0.58", commit, reuseFrom: previous });
  expect({ version: newer.version, commit: newer.commit }).toEqual({ version: "0.0.58", commit });
  expect(await readFile(manifestPath, "utf8")).toBe(olderManifest);
  for (const component of newer.components) {
    const before = older.components.find(({ id }) => id === component.id);
    if (component.id === "workbench") {
      expect(component.content_sha256).not.toBe(before.content_sha256);
      expect(component.archive).not.toBe(before.archive);
      const installed = path.join(workspace, "installed");
      await extractComponent(path.join(output, component.archive), installed, component, target);
      expect(await readFile(path.join(installed, "runtime/web/index.html"), "utf8")).toBe("new UI");
    } else {
      expect(component).toEqual(before);
      const oldArchive = path.join(previous, before.archive);
      const newArchive = path.join(output, component.archive);
      expect(await readFile(newArchive)).toEqual(await readFile(oldArchive));
      expect((await stat(newArchive, { bigint: true })).ino).toBe((await stat(oldArchive, { bigint: true })).ino);
    }
  }

  // 来源版本相同、实际文件发生变化时必须重新归档；冻结元数据仍来自本次组装。
  const rebuiltContents = `${previousContents}，同版本重新构建`;
  await writeFile(path.join(root, runtimeEntry), rebuiltContents);
  const rebuildOutput = path.join(workspace, "rebuild");
  const rebuilt = await buildComponentRelease({
    root, output: rebuildOutput, target, version: "0.0.60", commit: "c".repeat(40), reuseFrom: output,
  });
  expect(rebuilt.runtime_assets).toEqual({ node: { version: "22.17.0", abi: "127" }, chromium: { revision: "1273" } });
  for (const component of rebuilt.components) {
    const before = newer.components.find(({ id }) => id === component.id);
    if (component.id === updatedRuntime) expect(component.archive).not.toBe(before.archive);
    else expect(component).toEqual(before);
  }
  const { privateKey } = generateKeyPairSync("ed25519");
  // 只验签及下载准备，执行器在这个隔离测试中不运行。
  const executor = Buffer.from("installer fixture");
  const executorDigest = sha256(executor);
  const executorObject = windowsExecutorObject(executorDigest);
  await mkdir(path.join(rebuildOutput, "executors"));
  await writeFile(path.join(rebuildOutput, executorObject), executor);
  rebuilt.executor = {
    id: "windows-executor", archive: executorObject, archive_sha256: executorDigest, archive_bytes: executor.length,
  };
  await writeFile(path.join(rebuildOutput, "manifest.unsigned.json"), JSON.stringify(rebuilt));
  const source = path.join(workspace, "signed");
  const published = await publishComponentRelease({
    source: rebuildOutput, destination: source, privateKey: privateKey.export({ format: "pem", type: "pkcs8" }),
    channel: { name: "test", sequence: 2, expiresAt: new Date(Date.now() + 60_000).toISOString() },
  });
  const signed = await readFile(path.join(source, published.object));
  expect(readSignedObject(signed, published.publicKey, published.digest).document.runtime_assets).toEqual(rebuilt.runtime_assets);

  await writeFile(path.join(root, runtimeEntry), previousContents);
  await verifyLocalChannel({ source, published, root, newer, rebuilt, workspace,
    updatedRuntime, runtimeEntry, previousContents, rebuiltContents });
  const node = older.components.find(({ id }) => id === "node");
  const badArchive = path.join(previous, node.archive);
  const corrupt = await readFile(badArchive);
  corrupt[0] ^= 1;
  await rm(badArchive);
  await writeFile(badArchive, corrupt);
  const failed = path.join(workspace, "failed");
  await expect(buildComponentRelease({
    root, output: failed, target, version: "0.0.58", commit, reuseFrom: previous,
  })).rejects.toThrow("组件归档大小或 SHA-256 不匹配: node");
  await expect(access(path.join(failed, node.archive))).rejects.toHaveProperty("code", "ENOENT");
  await expect(access(path.join(failed, "manifest.unsigned.json"))).rejects.toHaveProperty("code", "ENOENT");
}, 30_000);

async function verifyLocalChannel({ source, published, root, newer, rebuilt, workspace,
  updatedRuntime, runtimeEntry, previousContents, rebuiltContents }) {
  const paths = new Set(["channels/test.json", published.object, ...rebuilt.components.map(item => item.archive), rebuilt.executor.archive]);
  const requests = [];
  const server = Bun.serve({
    hostname: "127.0.0.1", port: 0,
    fetch(request) {
      const key = new URL(request.url).pathname.replace(/^\/(?:mirror\/)?/, "");
      requests.push(key);
      return paths.has(key)
        ? new Response(Bun.file(path.join(source, key)), { headers: { Connection: "close" } })
        : new Response(null, { status: 404 });
    },
  });
  try {
    const trustFile = path.join(root, "runtime/.backyard-update-trust.json");
    const record = path.join(root, "runtime/.backyard-components.ini");
    const installation = [
      "[installation]", "target=windows-x64", "protocol=1", `version=${newer.version}`, `commit=${newer.commit}`,
      `generation={${randomUUID()}}`, "[sha256-v1]",
      ...newer.components.map(component => `${component.id}=${component.content_sha256}`),
    ].join("\n");
    await writeFile(record, installation.replace("protocol=1", "protocol=2"));
    async function trust(public_key) {
      await writeFile(trustFile, JSON.stringify({
        // 既有安装曾把镜像写进信任文件，当前地址选择不应读取这个字段。
        protocol: 1, base_url: server.url.href, channel: "test", public_key,
      }));
    }
    await trust(published.publicKey);
    await expect(checkWindowsUpdate(root)).resolves.toEqual({ status: "offline-required" });
    expect(requests).toEqual([]);
    await writeFile(record, installation);
    const wrong = generateKeyPairSync("ed25519").publicKey.export({ format: "pem", type: "spki" });
    await trust(wrong);
    await expect(checkWindowsUpdate(root, { source: server.url })).rejects.toThrow("发行签名无效");
    expect(requests).toEqual(["channels/test.json"]);
    await trust(published.publicKey);
    const plan = await checkWindowsUpdate(root, { source: server.url });
    expect(plan).toMatchObject({ status: "available", installed: { version: newer.version }, manifest: { version: rebuilt.version } });
    expect(plan.required.map(({ id }) => id)).toEqual([updatedRuntime]);
    if (updatedRuntime === "desktop-app") {
      const splitRecord = await readFile(record, "utf8");
      const { digest } = await inspectComponent(root, ["runtime/desktop"], "windows-x64");
      const legacyRecord = splitRecord.split("\n")
        .filter(line => !line.startsWith("desktop-app=") && !line.startsWith("electron-runtime="));
      await writeFile(record, [...legacyRecord, `desktop=${digest}`].join("\n"));
      const firstSplit = await checkWindowsUpdate(root, { source: server.url });
      expect(firstSplit.required.map(({ id }) => id).sort()).toEqual(["desktop-app", "electron-runtime"]);
      await writeFile(record, splitRecord);
    }
    const changed = plan.required[0];
    const archive = path.join(source, changed.archive);
    const original = await readFile(archive);
    const broken = Buffer.from(original);
    broken[0] ^= 1;
    const cache = path.join(workspace, "download-cache");
    try {
      await writeFile(archive, broken);
      await expect(stageWindowsUpdate(plan, cache)).rejects.toThrow("SHA-256");
    } finally {
      await writeFile(archive, original);
    }
    const executorFile = path.join(source, plan.manifest.executor.archive);
    const executor = await readFile(executorFile);
    await writeFile(executorFile, Buffer.alloc(executor.length));
    try {
      await expect(stageWindowsUpdate(plan, cache)).rejects.toThrow("SHA-256");
    } finally {
      await writeFile(executorFile, executor);
    }
    const oldPlan = path.join(cache, (plan.index.digest === "a".repeat(64) ? "b" : "a").repeat(64));
    await mkdir(oldPlan);
    const localInstaller = path.join(cache, "saved-installer.exe");
    await writeFile(localInstaller, "offline installer");
    const progress = [];
    const staged = await stageWindowsUpdate(plan, cache, { onProgress: sample => progress.push(sample) });
    const transfer = { received: 0, planned: plan.manifest.executor.archive_bytes, reused: changed.archive_bytes };
    expect(progress[0]).toEqual(transfer);
    expect(progress.at(-1)).toEqual({ ...transfer, received: transfer.planned });
    expect(staged.received).toBe(transfer.planned);
    expect(await readdir(cache)).not.toContain(path.basename(oldPlan));
    expect(await readFile(localInstaller, "utf8")).toBe("offline installer");
    const extracted = path.join(workspace, "extracted-update");
    const protectedCopy = path.join(workspace, "installer-archive.tar.gz");
    const cached = path.join(cache, plan.index.digest, `${changed.archive_sha256}.tar.gz`);
    await writeFile(cached, broken);
    await expect(writeVerifiedComponentArchive(createReadStream(cached), protectedCopy, changed)).rejects.toThrow("SHA-256");
    await rm(protectedCopy);
    await writeFile(cached, original);
    await writeVerifiedComponentArchive(createReadStream(cached), protectedCopy, changed);
    await extractComponent(protectedCopy, extracted, changed, plan.manifest.target);
    expect(await readFile(path.join(extracted, runtimeEntry), "utf8")).toBe(rebuiltContents);
    expect(await readFile(path.join(root, runtimeEntry), "utf8")).toBe(previousContents);
    expect(requests.filter(file => file.startsWith("components/"))).toEqual([changed.archive, changed.archive]);

    if (updatedRuntime === 'workbench' && process.platform === 'linux') {
      const backyardHome = path.join(workspace, 'prepare-home');
      const prepareCache = path.join(backyardHome, 'installations', 'windows-update');
      const node = path.join(root, 'runtime', 'node', 'prepare-node');
      const systemRoot = path.join(workspace, 'system');
      const powershell = path.join(systemRoot, 'System32', 'WindowsPowerShell', 'v1.0', 'powershell.exe');
      const python = path.join(root, 'runtime', 'python', 'python.exe');
      const previousPython = await readFile(python);
      const application = path.join(root, 'runtime', 'application');
      await mkdir(application, { recursive: true });
      await mkdir(path.dirname(powershell), { recursive: true });
      await writeFile(powershell, '#!/bin/sh\nprintf "%s" "$BACKYARD_TEST_REGISTRATION"\n', { mode: 0o700 });
      await writeFile(path.join(root, 'runtime', '.backyard-install-home'), backyardHome, 'utf16le');
      await copyFile(Bun.which('node'), node);
      const entry = path.resolve('packaging/installers/windows-apply-update.mjs');
      const execute = promisify(execFile);
      const env = { ...process.env, SystemRoot: systemRoot,
        BACKYARD_TEST_REGISTRATION: JSON.stringify({ location: root, version: newer.version }) };
      try {
        await rm(python);
        await writeFile(python, '#!/bin/sh\necho "来源版本未知" >&2\nexit 1\n', { mode: 0o700 });
        const rejected = await stageWindowsUpdate(plan, prepareCache);
        const rejectedRoot = path.join(root, '.backyard-updates', rejected.id);
        await expect(execute(node, [entry, rejected.descriptor, '--prepare'], { env })).rejects.toThrow();
        expect(await readFile(path.join(rejectedRoot, 'error.txt'), 'utf8')).toContain('来源版本未知');
        await expect(access(path.join(rejectedRoot, 'receipt-plan.json'))).rejects.toHaveProperty('code', 'ENOENT');

        await writeFile(python, '#!/bin/sh\necho \'{"read_only":true,"upgrade_required":false}\'\n');
        const prepared = await stageWindowsUpdate(plan, prepareCache);
        const runRoot = path.join(root, '.backyard-updates', prepared.id);
        await execute(node, [entry, prepared.descriptor, '--prepare'], { env });
        await expect(access(rejectedRoot)).rejects.toHaveProperty('code', 'ENOENT');
        expect(JSON.parse(await readFile(path.join(runRoot, 'receipt-plan.json'), 'utf8')))
          .toMatchObject({ id: prepared.id, backyardHome, to: rebuilt.version });
        expect(await readFile(path.join(runRoot, 'payload', runtimeEntry), 'utf8')).toBe(rebuiltContents);
        expect(await readFile(path.join(root, runtimeEntry), 'utf8')).toBe(previousContents);
        await expect(access(path.join(runRoot, 'transaction.ini'))).rejects.toHaveProperty('code', 'ENOENT');
        await expect(execute(node, [entry, prepared.descriptor, '--restart'], { env })).rejects.toThrow();
        expect(await readFile(path.join(runRoot, 'error.txt'), 'utf8')).toContain('无法启动更新安装器');
        await expect(access(path.join(runRoot, 'transaction.ini'))).rejects.toHaveProperty('code', 'ENOENT');
      } finally {
        await rm(node);
        await rm(python);
        await writeFile(python, previousPython);
      }
    }

    const tooltips = [];
    const prompts = [];
    const actions = [];
    const preparing = Promise.withResolvers();
    const allowPreparation = Promise.withResolvers();
    let rejectPreparation = false;
    const legacy = installedUpdates({
      installRoot: root, backyardHome: path.join(workspace, "desktop-home"), userInstall: false,
      getWindow: () => null, tray: { isDestroyed: () => true }, dialog: {},
    });
    const beforeLegacyCheck = requests.length;
    await legacy.check();
    await legacy.download();
    expect(legacy.state).toMatchObject({ phase: "idle", error: expect.stringContaining("当前用户的安装登记") });
    expect(requests).toHaveLength(beforeLegacyCheck);
    const updates = installedUpdates({
      installRoot: root, backyardHome: path.join(workspace, "desktop-home"), userInstall: true,
      getWindow: () => null,
      tray: { isDestroyed: () => false, setToolTip: message => tooltips.push(message) },
      dialog: { showMessageBox: async prompt => { prompts.push(prompt); return { response: 1 }; } },
      executeInstaller: async (executable, [command, descriptor, mode]) => {
        expect(executable).toBe(path.join(root, 'Backyard.exe'));
        expect(command).toBe('--request-component-update');
        expect(JSON.parse(await readFile(descriptor, 'utf8')).manifest).toBeTruthy();
        actions.push(mode);
        if (mode === '--prepare' && !rejectPreparation) {
          preparing.resolve();
          await allowPreparation.promise;
          return { stdout: '', stderr: '' };
        }
        const runRoot = path.join(root, '.backyard-updates', path.basename(descriptor).slice(5, -5));
        await mkdir(runRoot, { recursive: true });
        await writeFile(path.join(runRoot, 'error.txt'),
          mode === '--prepare' ? '只读升级预检失败' : '准备后原安装已变化');
        throw new Error('原生引导程序拒绝切换');
      },
    });
    const mainStates = [];
    const auxiliaryStates = [];
    expect(await updates.readSource()).toEqual({ defaultUrl: DEFAULT_COMPONENT_ORIGIN, sourceUrl: null });
    expect(await updates.setSource(server.url.href)).toEqual({ defaultUrl: DEFAULT_COMPONENT_ORIGIN, sourceUrl: server.url.href });
    const disposeMain = updates.observe(state => mainStates.push(state));
    const disposeAuxiliary = updates.observe(state => auxiliaryStates.push(state));
    await trust(wrong);
    await updates.check();
    expect(updates.state).toMatchObject({ phase: "idle", error: expect.stringContaining("发行签名无效"), backgroundError: false });
    await updates.check(true);
    expect(updates.state).toMatchObject({ phase: "idle", error: expect.stringContaining("发行签名无效"), backgroundError: true });
    await trust(published.publicKey);
    await writeFile(record, installation.replace(`version=${newer.version}`, "version=0.0.61"));
    const beforeOlderChannel = requests.length;
    expect(await updates.check(true)).toBe(true);
    expect(await updates.check()).toBe(true);
    expect(updates.state).toEqual({ phase: "idle" });
    expect(mainStates.slice(-4)).toEqual([
      { phase: "checking" }, { phase: "idle" }, { phase: "checking" }, { phase: "idle" },
    ]);
    expect(prompts).toHaveLength(0);
    expect(requests.slice(beforeOlderChannel)).toEqual(["channels/test.json", "channels/test.json"]);
    await expect(validateWindowsUpdate(await readWindowsComponentInstallation(root), plan.indexBytes, plan.manifestBytes))
      .rejects.toThrow("拒绝从 0.0.61 降级到 0.0.60");
    await writeFile(record, installation);
    await updates.check();
    expect(updates.state).toMatchObject({ phase: "available", release: { bytes: plan.bytes } });
    const interrupted = updates.download();
    updates.cancel();
    await interrupted;
    expect(updates.state.phase).toBe("available");
    const preparingDownload = updates.download();
    await preparing.promise;
    expect(updates.state.phase).toBe('preparing');
    expect(await updates.restart()).toBe(false);
    expect(prompts).toHaveLength(0);
    expect(actions).toEqual(['--prepare']);
    allowPreparation.resolve();
    await preparingDownload;
    expect(updates.state.phase).toBe("ready");
    expect(tooltips.at(-1)).toBe("Backyard · 更新已准备好");
    expect(prompts).toHaveLength(0);
    updates.menu.click();
    expect(prompts[0]).toMatchObject({ message: `Backyard ${rebuilt.version} 更新已准备好`, buttons: ['立即重启', '稍后'] });
    const progressStates = mainStates.filter(state => state.phase === "downloading" && state.progress);
    const bytes = changed.archive_bytes + plan.manifest.executor.archive_bytes;
    expect(progressStates.at(-1)?.progress).toEqual({ received: bytes, planned: bytes, reused: 0 });
    expect(tooltips).toContain(`Backyard ${rebuilt.version} 下载中（100%）`);
    const beforeRefresh = requests.length;
    await updates.check(true);
    expect(updates.state.phase).toBe("ready");
    expect(requests.slice(beforeRefresh)).toEqual(["channels/test.json", published.object]);
    await trust(wrong);
    await updates.check(true);
    expect(updates.state).toMatchObject({ phase: "ready", error: expect.stringContaining("发行签名无效") });
    await trust(published.publicKey);
    const registration = await readFile(record, "utf8");
    await writeFile(record, registration.replace(/generation=.+/, `generation={${randomUUID()}}`));
    await updates.check(true);
    expect(updates.state.phase).toBe("available");
    await updates.download();
    await updates.restart();
    expect(actions).toEqual(['--prepare', '--prepare', '--restart']);
    expect(updates.state).toEqual({ phase: 'idle', error: '准备后原安装已变化' });
    const accepted = { sequence: plan.index.sequence, digest: plan.index.digest };
    await mkdir(path.join(root, ".backyard-updates"), { recursive: true });
    const acceptedFile = path.join(root, ".backyard-updates", "accepted.json");
    await writeFile(acceptedFile, JSON.stringify(accepted));
    expect(await updates.setSource(new URL("mirror", server.url).href))
      .toEqual({ defaultUrl: DEFAULT_COMPONENT_ORIGIN, sourceUrl: new URL("mirror/", server.url).href });
    expect(updates.state.phase).toBe("idle");
    await updates.check();
    const pending = updates.download();
    await expect(updates.setSource(null)).rejects.toThrow("更新操作正在执行");
    await pending;
    expect(updates.state.phase).toBe("ready");
    expect(JSON.parse(await readFile(acceptedFile, "utf8"))).toEqual(accepted);
    rejectPreparation = true;
    await updates.setSource(server.url.href);
    await updates.check(true);
    await updates.download(true);
    expect(updates.state).toMatchObject({ phase: 'idle', error: expect.stringContaining('只读升级预检失败'), backgroundError: true });
    await writeFile(trustFile, JSON.stringify({ protocol: 1, edition: "insiders", channel: "insiders",
      base_url: server.url.href, public_key: published.publicKey }));
    expect(await updates.setSource(null)).toEqual({ defaultUrl: null, sourceUrl: null });
    const beforeDefault = requests.length;
    const download = spyOn(https, "get").mockImplementation(() => { throw new Error("隔离测试停止外部请求"); });
    try {
      await updates.check();
      expect(updates.state).toMatchObject({ phase: "idle", error: expect.stringContaining("Insiders 镜像或 GitHub 预发行地址") });
      await updates.check(true);
      expect(updates.state).toEqual({ phase: "idle" });
      expect(download).not.toHaveBeenCalled();
      await updates.setSource("https://github.com/example/backyard/releases/download/v0.1.2-insiders/");
      await updates.check();
      expect(download).toHaveBeenCalledTimes(1);
      expect(download.mock.calls[0][0].href).toBe(
        "https://github.com/example/backyard/releases/download/v0.1.2-insiders/channels--insiders.json");
      expect(requests).toHaveLength(beforeDefault);
    } finally {
      download.mockRestore();
    }
    expect(JSON.parse(await readFile(acceptedFile, "utf8"))).toEqual(accepted);
    expect(auxiliaryStates).toEqual(mainStates);
    disposeAuxiliary();
    disposeMain();
    await rm(trustFile);
    await rm(record);
  } finally {
    server.stop(true);
  }
}
