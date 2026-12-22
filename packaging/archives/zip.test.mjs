import { expect, test } from "bun:test";
import { spawnSync } from "node:child_process";
import { randomUUID } from "node:crypto";
import {
  chmodSync, lstatSync, mkdirSync, readFileSync, symlinkSync, writeFileSync,
} from "node:fs";
import path from "node:path";

import { createZipArchive, extractZipArchive } from "./zip.mjs";

const outputRoot = path.resolve("out/tests/packaging/archives/zip");
const runId = randomUUID();

function scenario(name) {
  const directories = Object.fromEntries(["workspace", "artifacts"].map((kind) => {
    const directory = path.join(outputRoot, kind, runId, name);
    mkdirSync(directory, { recursive: true });
    return [kind, directory];
  }));
  return directories;
}

function python(artifacts, script, args) {
  const command = ["run", "--no-sync", "python", "-c", script, ...args];
  const result = spawnSync("uv", command, { encoding: "utf8", timeout: 15_000 });
  writeFileSync(path.join(artifacts, "stdout.raw"), result.stdout ?? "");
  writeFileSync(path.join(artifacts, "stderr.raw"), result.stderr ?? "");
  writeFileSync(path.join(artifacts, "result.json"), JSON.stringify({
    command: ["uv", ...command], cwd: process.cwd(), status: result.status,
    signal: result.signal, error: result.error?.message ?? null,
  }, null, 2));
  if (result.error) throw result.error;
  expect(result.status).toBe(0);
  return result.stdout.trim();
}

test("流式 ZIP 保留便携版顶层、空目录、二进制内容、权限和链接目标", async () => {
  const { workspace, artifacts } = scenario("roundtrip");
  const source = path.join(workspace, "backyard 便携版 & %");
  mkdirSync(path.join(source, "中文 目录", "空目录"), { recursive: true });
  const binary = Buffer.alloc(2 * 1024 * 1024);
  for (let index = 0; index < binary.length; index++) binary[index] = index % 251;
  writeFileSync(path.join(source, "node.exe"), binary);
  writeFileSync(path.join(source, "中文 目录", "文本.txt"), "中文内容\n");
  writeFileSync(path.join(source, "empty.txt"), "");
  chmodSync(path.join(source, "node.exe"), 0o755);
  if (process.platform !== "win32") {
    symlinkSync("node.exe", path.join(source, "linked.exe"));
    symlinkSync("中文 目录", path.join(source, "linked-dir"));
  }
  const archive = path.join(workspace, "release.zip");
  await createZipArchive(source, archive);
  // 用独立标准库核对 ZIP 格式及正文，避免写入库和解压库相互掩盖问题。
  const entries = JSON.parse(python(artifacts, `
import json,sys,zipfile
with zipfile.ZipFile(sys.argv[1]) as archive:
    assert archive.testzip() is None
    print(json.dumps({entry.filename: entry.external_attr >> 16 for entry in archive.infolist()}, ensure_ascii=False))
`, [archive]));
  const top = path.basename(source);
  expect(Object.keys(entries).sort()).toEqual([
    `${top}/`, `${top}/node.exe`, `${top}/empty.txt`, `${top}/中文 目录/`,
    `${top}/中文 目录/文本.txt`, `${top}/中文 目录/空目录/`,
    ...(process.platform === "win32" ? [] : [
      `${top}/linked.exe`, `${top}/linked-dir/`, `${top}/linked-dir/文本.txt`, `${top}/linked-dir/空目录/`,
    ]),
  ].sort());
  if (process.platform !== "win32") expect(entries[`${top}/node.exe`] & 0o777).toBe(0o755);
  const extracted = path.join(workspace, "解压 输出");
  await extractZipArchive(archive, { dir: extracted });
  const root = path.join(extracted, top);
  expect(readFileSync(path.join(root, "node.exe"))).toEqual(binary);
  expect(readFileSync(path.join(root, "中文 目录", "文本.txt"), "utf8")).toBe("中文内容\n");
  expect(lstatSync(path.join(root, "中文 目录", "空目录")).isDirectory()).toBe(true);
  if (process.platform !== "win32") {
    expect(lstatSync(path.join(root, "linked.exe")).isSymbolicLink()).toBe(false);
    expect(readFileSync(path.join(root, "linked.exe"))).toEqual(binary);
    expect(readFileSync(path.join(root, "linked-dir", "文本.txt"), "utf8")).toBe("中文内容\n");
  }
});

test("解压独立生成的含 ZIP64 文件头的 Node ZIP", async () => {
  const { workspace, artifacts } = scenario("independent-zip64");
  const archive = path.join(workspace, "node archive.zip");
  python(artifacts, `
import sys,zipfile
with zipfile.ZipFile(sys.argv[1], "w", zipfile.ZIP_DEFLATED) as archive:
    with archive.open("node-version/node.exe", "w", force_zip64=True) as stream:
        stream.write(bytes(range(256)))
    archive.writestr("node-version/中文 空格 & %.txt", "内容")
`, [archive]);
  const extracted = path.join(workspace, "extracted");
  await extractZipArchive(archive, { dir: extracted });
  expect(readFileSync(path.join(extracted, "node-version/node.exe"))).toEqual(Buffer.from(Array.from({ length: 256 }, (_, index) => index)));
  expect(readFileSync(path.join(extracted, "node-version/中文 空格 & %.txt"), "utf8")).toBe("内容");
});

test("缺失输入、不可写输出和损坏 ZIP 均明确失败", async () => {
  const { workspace } = scenario("failures");
  await expect(createZipArchive(path.join(workspace, "missing"), path.join(workspace, "missing.zip"))).rejects.toThrow();
  const source = path.join(workspace, "source");
  mkdirSync(source);
  writeFileSync(path.join(source, "file.txt"), "content");
  await expect(createZipArchive(source, workspace)).rejects.toThrow();
  const archive = path.join(workspace, "broken.zip");
  writeFileSync(archive, "not a zip");
  await expect(extractZipArchive(archive, { dir: path.join(workspace, "extracted") })).rejects.toThrow();
});
