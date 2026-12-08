import { expect, test } from "bun:test";
import { randomUUID } from "node:crypto";
import { access, mkdir, readFile, writeFile } from "node:fs/promises";
import path from "node:path";
import { gunzipSync, gzipSync } from "node:zlib";
import { extractComponent } from "../../packages/launcher/src/configuration/component-files.mjs";
import { componentObject, sha256 } from "../../packages/launcher/src/configuration/component-manifest.mjs";
import { buildComponentRelease } from "./component-release.mjs";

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
    ["runtime/node/node.exe", "Node"], ["runtime/chromium/chrome.exe", "Chromium"],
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
