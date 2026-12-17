import { expect, test } from "bun:test";
import { generateKeyPairSync, randomUUID } from "node:crypto";
import { createReadStream } from "node:fs";
import { access, mkdir, readdir, readFile, rm, writeFile } from "node:fs/promises";
import { once } from "node:events";
import { createServer } from "node:http";
import path from "node:path";
import { gunzipSync, gzipSync } from "node:zlib";
import { extractComponent, writeVerifiedComponentArchive } from "../../packages/launcher/src/configuration/component-files.mjs";
import { componentChannelObject, componentObject, readComponentChannel, readSignedObject, sha256, windowsExecutorObject } from "../../packages/launcher/src/configuration/component-manifest.mjs";
import { cleanRuntimeInstallations, discoverNpmUpdate, enabledNpmRelease, enableNpmRelease, prepareRuntimeGeneration } from "../../packages/launcher/src/configuration/component-installation.mjs";
import { scheduleComponentUpdate } from "../../packages/launcher/src/configuration/component-update-schedule.mjs";
import { checkWindowsUpdate, stageWindowsUpdate } from "../../packages/launcher/src/configuration/windows-component-plan.mjs";
import { installedUpdates } from "../../src/clients/electron/main/installed-updates.mjs";
import { stageComponentNpmPackage } from "./component-npm.mjs";
import { buildComponentRelease, publishComponentRelease } from "./component-release.mjs";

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

test("Linux npm 平台包携带独立的签名渠道和固定清单", async () => {
  const workspace = path.resolve("out/tests/packaging/runtime/component-release/workspace", randomUUID());
  const root = path.join(workspace, "staging");
  const source = path.join(workspace, "unsigned");
  const destination = path.join(workspace, "signed");
  const target = "linux-x64";
  const channel = { name: "test", sequence: 1, expiresAt: new Date(Date.now() + 60_000).toISOString(), sources: ["a".repeat(40)] };
  const { privateKey } = generateKeyPairSync("ed25519");
  for (const item of ["python/bin/python3.12", "python/lib/python3.12/site-packages/package.py",
    "chromium/chromium-1273/chrome", "node/bin/node", "web/index.html"]) {
    const file = path.join(root, item);
    await mkdir(path.dirname(file), { recursive: true });
    await writeFile(file, item);
  }
  await writeFile(path.join(root, "runtime-manifest.json"), JSON.stringify({ chromium_executable: "chromium/chromium-1273/chrome" }));
  await writeFile(path.join(root, "THIRD_PARTY_LICENSES.json"), JSON.stringify({ node_runtime: { version: "22.17.0", abi: "127" } }));
  const originalSource = path.join(workspace, "original");
  const key = privateKey.export({ format: "pem", type: "pkcs8" });
  await buildComponentRelease({ root, output: originalSource, target, version: "0.0.57", commit: channel.sources[0] });
  const original = await publishComponentRelease({ source: originalSource, destination, privateKey: key });
  await writeFile(path.join(root, "web/index.html"), "新版工作台");
  await buildComponentRelease({ root, output: source, target, version: "0.0.58", commit: "b".repeat(40) });
  const published = await publishComponentRelease({ source, destination, channel, privateKey: key });
  const directory = path.join(workspace, "npm-stage");
  const requests = [];
  const server = createServer(async (request, response) => {
    requests.push(request.url);
    try {
      response.end(await readFile(path.join(destination, request.url.slice(1))));
    } catch (error) {
      response.writeHead(error.code === "ENOENT" ? 404 : 500).end();
    }
  }).listen(0, "127.0.0.1");
  try {
    await once(server, "listening");
    const baseUrl = `http://127.0.0.1:${server.address().port}/`;
    const packageRoot = await stageComponentNpmPackage({ projectRoot: process.cwd(), directory, signed: original,
      baseUrl, channel: channel.name });
    const descriptor = JSON.parse(await readFile(path.join(packageRoot, "component-release.json"), "utf8"));
    expect(descriptor).toEqual({ target, channel: channel.name, base_url: baseUrl, version: "0.0.57",
      manifest_sha256: original.digest, public_key: published.publicKey });
    const indexPath = componentChannelObject(target, descriptor.channel);
    const indexBytes = await readFile(path.join(destination, indexPath));
    const options = { target, channel: descriptor.channel, publicKey: descriptor.public_key };
    const index = readComponentChannel(indexBytes, options);
    expect(index).toMatchObject({ manifest: published.object, sequence: 1, sources: channel.sources });
    expect(await readFile(path.join(destination, componentChannelObject(target, channel.name, 1)))).toEqual(indexBytes);
    expect(() => readComponentChannel(indexBytes, { ...options, target: "windows-x64" })).toThrow("渠道不适用");
    expect(() => readComponentChannel(indexBytes, { ...options, accepted: { sequence: 2 } })).toThrow("渠道序号已被替代");
    await expect(access(path.join(destination, componentChannelObject("windows-x64", channel.name)))).rejects.toHaveProperty("code", "ENOENT");

    const boxteamHome = path.join(workspace, "home");
    const entry = path.join(packageRoot, "package.json");
    const older = await prepareRuntimeGeneration({ boxteamHome, release: descriptor });
    expect(requests).not.toContain("/" + indexPath);
    const update = await discoverNpmUpdate({ boxteamHome, entry, release: descriptor, current: descriptor });
    expect(update.release.version).toBe("0.0.58");
    const reused = [];
    const newer = await prepareRuntimeGeneration({ boxteamHome, release: update.release, onComponent: event => reused.push(event) });
    expect(reused.filter(event => !event.reused).map(event => event.id)).toEqual(["workbench"]);
    expect(await enabledNpmRelease(boxteamHome, entry, descriptor)).toBeNull();
    await update.assertCurrent();
    await enableNpmRelease(boxteamHome, entry, descriptor, update.release);
    await cleanRuntimeInstallations(boxteamHome);
    const enabled = await enabledNpmRelease(boxteamHome, entry, descriptor);
    expect(enabled.manifest_sha256).toBe(published.digest);
    expect(await readFile(path.join(newer, "web/index.html"), "utf8")).toBe("新版工作台");
    await expect(access(older)).rejects.toHaveProperty("code", "ENOENT");
    await expect(discoverNpmUpdate({ boxteamHome, entry, release: descriptor, current: enabled })).resolves.toBeNull();
  } finally {
    server.closeAllConnections();
    await new Promise(resolve => server.close(resolve));
  }
});

test.each([
  ["node", "runtime/node/node.exe", "Node"],
  ["chromium", "runtime/chromium/chromium-1273/chrome-win64/chrome.exe", "Chromium"],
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
    ["BoxTeam.exe", "launcher"], ["runtime/python/python.exe", "Python"], ["runtime/python/Lib/site-packages/package.py", "Dependency"],
    ["runtime/node/node.exe", "Node"], ["runtime/chromium/chromium-1273/chrome-win64/chrome.exe", "Chromium"],
    ["runtime/runtime-manifest.json", JSON.stringify({ chromium_executable: "chromium\\chromium-1273\\chrome-win64\\chrome.exe" })],
    ["runtime/THIRD_PARTY_LICENSES.json", JSON.stringify({ node_runtime: { version: "22.17.0", abi: "127" } })],
    ["runtime/web/index.html", "old UI"], ["runtime/desktop/boxteam.exe", "Electron"],
  ]) {
    const file = path.join(root, entry);
    await mkdir(path.dirname(file), { recursive: true });
    await writeFile(file, content);
  }
  const older = await buildComponentRelease({ root, output: previous, target, version: "0.0.57", commit: previousCommit });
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
      expect(await readFile(path.join(output, component.archive))).toEqual(await readFile(path.join(previous, before.archive)));
    }
  }

  // 来源版本相同、实际文件发生变化时必须重新归档；冻结元数据仍来自本次组装。
  const rebuiltContents = `${previousContents}，同版本重新构建`;
  await writeFile(path.join(root, runtimeEntry), rebuiltContents);
  const rebuildOutput = path.join(workspace, "rebuild");
  const rebuilt = await buildComponentRelease({
    root, output: rebuildOutput, target, version: "0.0.59", commit: "c".repeat(40), reuseFrom: output,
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
    channel: { name: "test", sequence: 2, expiresAt: new Date(Date.now() + 60_000).toISOString(), sources: [newer.commit] },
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
  await writeFile(badArchive, corrupt);
  const failed = path.join(workspace, "failed");
  await expect(buildComponentRelease({
    root, output: failed, target, version: "0.0.58", commit, reuseFrom: previous,
  })).rejects.toThrow("组件归档大小或 SHA-256 不匹配: node");
  await expect(access(path.join(failed, node.archive))).rejects.toHaveProperty("code", "ENOENT");
  await expect(access(path.join(failed, "manifest.unsigned.json"))).rejects.toHaveProperty("code", "ENOENT");
});

async function verifyLocalChannel({ source, published, root, newer, rebuilt, workspace,
  updatedRuntime, runtimeEntry, previousContents, rebuiltContents }) {
  const paths = new Set(["channels/test.json", published.object, ...rebuilt.components.map(item => item.archive), rebuilt.executor.archive]);
  const requests = [];
  const server = Bun.serve({
    hostname: "127.0.0.1", port: 0,
    fetch(request) {
      const key = new URL(request.url).pathname.slice(1);
      requests.push(key);
      return paths.has(key)
        ? new Response(Bun.file(path.join(source, key)), { headers: { Connection: "close" } })
        : new Response(null, { status: 404 });
    },
  });
  try {
    const trustFile = path.join(root, "runtime/.boxteam-update-trust.json");
    const record = path.join(root, "runtime/.boxteam-components.ini");
    await writeFile(record, [
      "[installation]", "target=windows-x64", "protocol=1", `version=${newer.version}`, `commit=${newer.commit}`,
      `generation={${randomUUID()}}`, "[sha256-v1]",
      ...newer.components.map(component => `${component.id}=${component.content_sha256}`),
    ].join("\n"));
    async function trust(public_key) {
      await writeFile(trustFile, JSON.stringify({
        protocol: 1, base_url: server.url.href, channel: "test", public_key,
      }));
    }
    const wrong = generateKeyPairSync("ed25519").publicKey.export({ format: "pem", type: "spki" });
    await trust(wrong);
    await expect(checkWindowsUpdate(root)).rejects.toThrow("发行签名无效");
    expect(requests).toEqual(["channels/test.json"]);
    await trust(published.publicKey);
    const plan = await checkWindowsUpdate(root);
    expect(plan.required.map(({ id }) => id)).toEqual([updatedRuntime]);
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

    const tooltips = [];
    const updates = installedUpdates({
      installRoot: root, boxteamHome: path.join(workspace, "desktop-home"),
      tray: { isDestroyed: () => false, setToolTip: message => tooltips.push(message) },
      dialog: { showMessageBox: async () => ({ response: 1 }) },
    });
    const mainStates = [];
    const auxiliaryStates = [];
    const disposeMain = updates.observe(state => mainStates.push(state));
    const disposeAuxiliary = updates.observe(state => auxiliaryStates.push(state));
    await trust(wrong);
    await updates.check();
    expect(updates.state.error).toContain("发行签名无效");
    await trust(published.publicKey);
    await updates.check();
    expect(updates.state).toMatchObject({ phase: "available", release: { bytes: plan.bytes } });
    const interrupted = updates.download();
    updates.cancel();
    await interrupted;
    expect(updates.state.phase).toBe("available");
    await updates.download();
    expect(updates.state.phase).toBe("ready");
    const progressStates = mainStates.filter(state => state.phase === "downloading" && state.progress);
    const bytes = changed.archive_bytes + plan.manifest.executor.archive_bytes;
    expect(progressStates.at(-1)?.progress).toEqual({ received: bytes, planned: bytes, reused: 0 });
    expect(tooltips).toContain(`BoxTeam ${rebuilt.version} 下载中（100%）`);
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
    await updates.install();
    expect(updates.state.phase).toBe("ready");
    expect(auxiliaryStates).toEqual(mainStates);
    disposeAuxiliary();
    disposeMain();
    await rm(trustFile);
    await rm(record);
  } finally {
    server.stop(true);
  }
}
