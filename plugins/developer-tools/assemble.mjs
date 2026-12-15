import { cpSync, existsSync, mkdtempSync, mkdirSync, readFileSync, readdirSync, renameSync, rmSync, writeFileSync } from "node:fs";
import path from "node:path";
import { createHash } from "node:crypto";

import { parseArgs } from "node:util";
import { pathToFileURL } from "node:url";

export function developerToolsRuntimeFiles(packageRoot) {
  const walk = directory => readdirSync(path.join(packageRoot, directory), { withFileTypes: true })
    .flatMap(entry => {
      const relative = `${directory}/${entry.name}`;
      if (entry.isDirectory()) return walk(relative);
      if (entry.name === "AGENTS.md") return [];
      if (!entry.isFile()) throw new Error(`不支持的开发工具包源码类型: ${relative}`);
      return [relative];
    });
  return ["LICENSE", ...["src", "skills"].flatMap(walk)].sort();
}

export function developerToolsDependencyFiles(packageRoot) {
  const manifest = JSON.parse(readFileSync(path.join(packageRoot, "package.json"), "utf8"));
  return ["package.json", "bun.lock", ...Object.values(manifest.patchedDependencies ?? {})];
}

function verifyTargetNode(target, nodeExecutable) {
  if (!target || target.os !== ({ linux: "linux", win32: "windows", darwin: "macos" }[process.platform]) ||
      target.architecture !== ({ x64: "x64", arm64: "arm64" }[process.arch])) {
    throw new Error("开发工具插件需要匹配的当前构建平台与体系结构");
  }
  const probe = Bun.spawnSync([nodeExecutable, "-p", "JSON.stringify({version:process.versions.node,abi:process.versions.modules})"], { stdout: "pipe", stderr: "pipe" });
  if (probe.exitCode !== 0) throw new Error(`无法执行开发工具的目标 Node: ${probe.stderr.toString("utf8")}`);
  const runtime = JSON.parse(probe.stdout.toString("utf8"));
  if (runtime.version !== target.node?.version || runtime.abi !== String(target.node?.abi)) {
    throw new Error(`目标 Node 与插件 manifest 不匹配: ${runtime.version}/${runtime.abi}`);
  }
}

async function publishDirectory(source, destination) {
  if (process.platform === "win32") {
    // Windows 的文件扫描可能短暂占用安装目录。
    for (const delay of [100, 300, 1000, 3000, 5000]) {
      try {
        return renameSync(source, destination);
      } catch (error) {
        if (error.code !== "EPERM" && error.code !== "EBUSY") throw error;
        await Bun.sleep(delay);
      }
    }
  }
  renameSync(source, destination);
}

export async function buildDeveloperToolsDirectory(options) {
  const { packageRoot = import.meta.dirname, cacheRoot, output, target, bunExecutable, nodeExecutable, sdk } = options;
  if (!path.isAbsolute(output) || existsSync(output)) throw new Error(`插件目录必须是未使用的绝对路径: ${output}`);
  const { validateBunLock, prepareBunDependencies, runBuildTool } = await import(pathToFileURL(options.bunPreparer).href);
  validateBunLock(packageRoot);
  verifyTargetNode(target, nodeExecutable);
  // 依赖缓存只由声明、锁、SDK 归档与目标构建工具决定，业务源码变化不重装依赖。
  const hash = createHash("sha256").update(JSON.stringify({ target, sdk: sdk.digest, bunExecutable }));
  hash.update(runBuildTool(bunExecutable, ["--version"], packageRoot, process.env));
  for (const relative of developerToolsDependencyFiles(packageRoot)) {
    hash.update(readFileSync(path.join(packageRoot, relative)));
  }
  hash.update(readFileSync(import.meta.path)).update(readFileSync(options.bunPreparer));
  const cache = path.join(cacheRoot, hash.digest("hex"));
  mkdirSync(path.dirname(cache), { recursive: true });
  if (!existsSync(cache)) {
    const temporary = mkdtempSync(path.join(path.dirname(cache), ".prepare-"));
    try {
      const { packageRoot: prepared } = prepareBunDependencies({ sourceRoot: packageRoot, stage: temporary, bunExecutable, sdk });
      await publishDirectory(prepared, cache);
    } finally { rmSync(temporary, { recursive: true, force: true }); }
  }
  mkdirSync(path.dirname(output), { recursive: true });
  const stage = mkdtempSync(path.join(path.dirname(output), ".developer-tools-"));
  const directory = path.join(stage, "package");
  try {
    cpSync(cache, directory, { recursive: true });
    for (const relative of developerToolsRuntimeFiles(packageRoot)) {
      mkdirSync(path.dirname(path.join(directory, relative)), { recursive: true });
      cpSync(path.join(packageRoot, relative), path.join(directory, relative));
    }
    const manifest = Bun.JSONC.parse(readFileSync(path.join(packageRoot, "plugin.jsonc"), "utf8"));
    manifest.version = options.packageVersion ?? manifest.version;
    manifest.target = { os: target.os, architecture: target.architecture, system_baseline: target.system_baseline, node: target.node };
    writeFileSync(path.join(directory, "plugin.jsonc"), JSON.stringify(manifest, null, 2) + "\n");
    await publishDirectory(directory, output);
    return output;
  } finally { rmSync(stage, { recursive: true, force: true }); }
}

if (import.meta.main) {
  const names = ["out", "cache", "target-json", "sdk", "bun", "node", "bun-preparer"];
  const { values } = parseArgs({ options: Object.fromEntries(names.map(name => [name, { type: "string" }])) });
  for (const name of names) if (!values[name]) throw new Error(`developer-tools 装配缺少 --${name}`);
  const archive = path.resolve(values.sdk);
  await buildDeveloperToolsDirectory({
    output: path.resolve(values.out), cacheRoot: path.resolve(values.cache),
    target: JSON.parse(values["target-json"]),
    bunExecutable: path.resolve(values.bun), nodeExecutable: path.resolve(values.node),
    bunPreparer: path.resolve(values["bun-preparer"]),
    sdk: { archive, digest: createHash("sha256").update(readFileSync(archive)).digest("hex") },
  });
}
