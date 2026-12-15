import { expect, test } from "bun:test";
import { generateKeyPairSync, randomUUID } from "node:crypto";
import { access, mkdir, readFile, rm, writeFile } from "node:fs/promises";
import path from "node:path";
import { gunzipSync, gzipSync } from "node:zlib";
import { extractComponent } from "../../packages/launcher/src/configuration/component-files.mjs";
import { componentObject, readSignedObject, sha256, windowsExecutorObject } from "../../packages/launcher/src/configuration/component-manifest.mjs";
import { checkWindowsUpdate, stageWindowsUpdate } from "../../packages/launcher/src/configuration/windows-component-plan.mjs";
import { buildComponentRelease, publishComponentRelease } from "./component-release.mjs";

test("Windows 增量打包保留未变化组件的原归档字节、重压变化组件并拒绝损坏归档", async () => {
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
  await writeFile(path.join(root, "runtime/node/node.exe"), "rebuild of same Node");
  const rebuildOutput = path.join(workspace, "rebuild");
  const rebuilt = await buildComponentRelease({
    root, output: rebuildOutput, target, version: "0.0.59", commit: "c".repeat(40), reuseFrom: output,
  });
  expect(rebuilt.runtime_assets).toEqual({ node: { version: "22.17.0", abi: "127" }, chromium: { revision: "1273" } });
  expect(rebuilt.components.find(({ id }) => id === "node").archive).not.toBe(newer.components.find(({ id }) => id === "node").archive);
  expect(rebuilt.components.find(({ id }) => id === "chromium")).toEqual(newer.components.find(({ id }) => id === "chromium"));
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

  await writeFile(path.join(root, "runtime/node/node.exe"), "Node");
  await verifyLocalChannel({ source, published, root, newer, rebuilt, workspace });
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

async function verifyLocalChannel({ source, published, root, newer, rebuilt, workspace }) {
  const paths = new Set(["channels/test.json", published.object, ...rebuilt.components.map(item => item.archive), rebuilt.executor.archive]);
  const requests = [];
  const server = Bun.serve({
    hostname: "127.0.0.1", port: 0,
    fetch(request) {
      const key = new URL(request.url).pathname.slice(1);
      requests.push(key);
      return paths.has(key) ? new Response(Bun.file(path.join(source, key))) : new Response(null, { status: 404 });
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
    expect(plan.required.map(({ id }) => id)).toEqual(["node"]);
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
    const staged = await stageWindowsUpdate(plan, cache);
    expect(staged.received).toBe(plan.bytes);
    expect(await readFile(path.join(root, "runtime/node/node.exe"), "utf8")).toBe("Node");
    expect(requests.filter(file => file.startsWith("components/"))).toEqual([changed.archive, changed.archive]);
    await rm(trustFile);
    await rm(record);
  } finally {
    server.stop(true);
  }
}
