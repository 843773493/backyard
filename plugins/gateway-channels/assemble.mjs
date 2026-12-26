import { createHash } from "node:crypto";
import {
  cpSync,
  existsSync,
  mkdirSync,
  mkdtempSync,
  readFileSync,
  renameSync,
  rmSync,
  writeFileSync,
} from "node:fs";
import path from "node:path";
import { parseArgs } from "node:util";
import { pathToFileURL } from "node:url";

export const GATEWAY_CHANNEL_FILES = Object.freeze([
  "LICENSE",
  "plugin.jsonc",
  "package.json",
  "bun.lock",
  "src/entry.mjs",
  "src/accounts.mjs",
  "src/flows.mjs",
  "src/shared.mjs",
  "src/platforms/qq.mjs",
  "src/platforms/feishu.mjs",
  "skills/channel-communication/SKILL.md",
]);

function validateTarget(target, nodeExecutable) {
  const hostOs = { linux: "linux", win32: "windows", darwin: "macos" }[process.platform];
  const hostArchitecture = { x64: "x64", arm64: "arm64" }[process.arch];
  if (target?.os !== hostOs || target?.architecture !== hostArchitecture
      || typeof target.system_baseline !== "string" || !target.system_baseline) {
    throw new Error("Gateway 通道插件必须在匹配目标 OS、架构与系统基线的构建主机准备完整依赖");
  }
  const result = Bun.spawnSync([nodeExecutable, "-p",
    "JSON.stringify({version:process.versions.node,abi:process.versions.modules})"], {
    stdout: "pipe", stderr: "pipe",
  });
  if (result.exitCode !== 0) throw new Error("Gateway 通道插件目标 Node 无法执行");
  const runtime = JSON.parse(result.stdout.toString("utf8"));
  if (target.node?.version !== runtime.version || target.node?.abi !== runtime.abi) {
    throw new Error(`Gateway 通道插件 Node 目标不匹配: target=${target.node?.version}/${target.node?.abi}, `
      + `actual=${runtime.version}/${runtime.abi}`);
  }
}

export async function buildGatewayChannelsDirectory(options) {
  const { packageRoot = import.meta.dirname, cacheRoot, output, target, bunExecutable, nodeExecutable, sdk } = options;
  const { validateBunLock, prepareBunDependencies, runBuildTool } = await import(pathToFileURL(options.bunPreparer).href);
  validateBunLock(packageRoot);
  validateTarget(target, nodeExecutable);
  if (!path.isAbsolute(output) || existsSync(output)) {
    throw new Error(`Gateway 通道插件目录必须是未使用的绝对路径: ${output}`);
  }
  const input = createHash("sha256").update(JSON.stringify({
    target, sdk: sdk.digest, bunExecutable, nodeExecutable,
  }));
  input.update(runBuildTool(bunExecutable, ["--version"], packageRoot, process.env));
  input.update(runBuildTool(nodeExecutable, ["--version"], packageRoot, process.env));
  for (const relative of ["package.json", "bun.lock"]) {
    input.update(relative).update(readFileSync(path.join(packageRoot, relative)));
  }
  input.update(readFileSync(import.meta.path)).update(readFileSync(options.bunPreparer));
  const cache = path.join(cacheRoot, input.digest("hex"));
  mkdirSync(path.dirname(cache), { recursive: true });
  if (!existsSync(cache)) {
    const temporary = mkdtempSync(path.join(path.dirname(cache), ".prepare-"));
    try {
      const { packageRoot: prepared } = prepareBunDependencies({ sourceRoot: packageRoot, stage: temporary, bunExecutable, sdk });
      renameSync(prepared, cache);
    } finally {
      rmSync(temporary, { recursive: true, force: true });
    }
  }

  mkdirSync(path.dirname(output), { recursive: true });
  const stage = mkdtempSync(path.join(path.dirname(output), ".gateway-channels-"));
  const directory = path.join(stage, "package");
  try {
    cpSync(cache, directory, { recursive: true });
    for (const relative of GATEWAY_CHANNEL_FILES) {
      if (["plugin.jsonc", "package.json", "bun.lock"].includes(relative)) continue;
      mkdirSync(path.dirname(path.join(directory, relative)), { recursive: true });
      cpSync(path.join(packageRoot, relative), path.join(directory, relative));
    }
    const manifest = Bun.JSONC.parse(readFileSync(
      path.join(packageRoot, "plugin.jsonc"), "utf8"));
    manifest.version = options.packageVersion ?? manifest.version;
    manifest.target = { os: target.os, architecture: target.architecture, system_baseline: target.system_baseline, node: target.node };
    writeFileSync(path.join(directory, "plugin.jsonc"), JSON.stringify(manifest, null, 2) + "\n");
    renameSync(directory, output);
    return output;
  } finally {
    rmSync(stage, { recursive: true, force: true });
  }
}

if (import.meta.main) {
  const { values } = parseArgs({ options: Object.fromEntries(
    ["out", "target-json", "sdk", "cache", "bun", "node", "bun-preparer"].map(name => [name, { type: "string" }]),
  ) });
  for (const name of ["out", "target-json", "sdk", "cache", "bun", "node", "bun-preparer"]) {
    if (!values[name]) throw new Error(`Gateway 通道插件装配缺少 --${name}`);
  }
  const archive = path.resolve(values.sdk);
  await buildGatewayChannelsDirectory({
    output: path.resolve(values.out),
    cacheRoot: path.resolve(values.cache),
    target: JSON.parse(values["target-json"]),
    bunPreparer: path.resolve(values["bun-preparer"]),
    bunExecutable: path.resolve(values.bun),
    nodeExecutable: path.resolve(values.node),
    sdk: {
      archive,
      digest: createHash("sha256").update(readFileSync(archive)).digest("hex"),
    },
  });
}
