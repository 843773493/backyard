import { createHash } from "node:crypto";
import { cpSync, existsSync, readFileSync, renameSync, writeFileSync } from "node:fs";
import path from "node:path";
import { pathToFileURL } from "node:url";
import { parseArgs } from "node:util";

const skill = "skills/cua-driver/SKILL.md";
export const CUA_FILES = ["LICENSE", "bridge.py", "driver.py", "upstream.lock.json", skill];

function verify(bytes, expected, file) {
  const digest = createHash("sha256").update(bytes).digest("hex");
  if (digest !== expected) throw new Error(`Cua 制品摘要不符: ${file} expected=${expected} actual=${digest}`);
}

async function prepareDriver(directory, manifest, stage, { cacheRoot, target, pythonExecutable }) {
  const lock = JSON.parse(readFileSync(path.join(directory, "upstream.lock.json"), "utf8"));
  const platform = `${target.os}-${target.architecture}`;
  const pinned = lock.targets[platform];
  if (!pinned) throw new Error(`Cua 没有已锁定的目标制品: ${platform}`);
  const skillPath = path.join(directory, skill);
  const body = readFileSync(skillPath, "utf8").replaceAll("\r\n", "\n");
  verify(body, lock.skill.sha256, skill);
  writeFileSync(skillPath, body);

  const archive = path.join(cacheRoot, pinned.archive);
  if (existsSync(archive)) {
    verify(readFileSync(archive), pinned.sha256, archive);
  } else {
    const response = await fetch(`https://api.github.com/repos/trycua/cua/releases/assets/${pinned.asset_id}`, {
      headers: { Accept: "application/octet-stream" }, signal: AbortSignal.timeout(120_000),
    });
    if (!response.ok) throw new Error(`下载 ${pinned.archive} 失败: HTTP ${response.status}`);
    const bytes = await response.bytes();
    verify(bytes, pinned.sha256, pinned.archive);
    const temporary = archive + "." + process.pid;
    writeFileSync(temporary, bytes);
    renameSync(temporary, archive);
  }
  // 先核对归档摘要，再在临时目录展开。仅带入锁内列出的文件，不执行上游安装脚本。
  const extracted = path.join(stage, "cli");
  const unpack = target.os === "windows" ? ["zipfile", "-e"] : ["tarfile", "--filter", "data", "-e"];
  const result = Bun.spawnSync([pythonExecutable, "-I", "-m", ...unpack, archive, extracted]);
  if (result.exitCode !== 0) throw new Error(`解包 ${pinned.archive} 失败: ${result.stderr}`);
  const root = target.os === "linux" ? extracted : path.join(extracted, pinned.archive.replace(/\.(tar\.gz|zip)$/, ""));
  manifest.executables = [];
  for (const [name, sha256] of Object.entries(pinned.files)) {
    const source = path.join(root, name);
    verify(readFileSync(source), sha256, name);
    cpSync(source, path.join(directory, "bin", name));
    if (/^cua-(driver(-uia)?|cursor-theme)(\.exe)?$/.test(path.basename(name))) manifest.executables.push("bin/" + name);
  }
}

export async function buildCuaDriverDirectory(options) {
  const { packageRoot = import.meta.dirname, pythonPreparer } = options;
  const { assemblePythonDirectory } = await import(pathToFileURL(pythonPreparer).href);
  return assemblePythonDirectory({ ...options, packageRoot }, CUA_FILES, prepareDriver);
}

if (import.meta.main) {
  const { values } = parseArgs({ options: Object.fromEntries(
    ["out", "target-json", "sdk", "cache", "python", "uv", "sdk-version", "process-binding", "python-preparer"].map(name => [name, { type: "string" }]),
  ) });
  const archive = path.resolve(values.sdk);
  await buildCuaDriverDirectory({
    output: path.resolve(values.out),
    cacheRoot: path.resolve(values.cache),
    target: JSON.parse(values["target-json"]),
    pythonExecutable: path.resolve(values.python),
    uvExecutable: path.resolve(values.uv),
    pythonPreparer: path.resolve(values["python-preparer"]),
    processBinding: path.resolve(values["process-binding"]),
    sdk: {
      archive,
      digest: createHash("sha256").update(readFileSync(archive)).digest("hex"),
      version: values["sdk-version"],
    },
  });
}
