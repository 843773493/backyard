import { cpSync, mkdirSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import os from "node:os";
import path from "node:path";

export function runBuildTool(executable, args, cwd, env) {
  const result = Bun.spawnSync([executable, ...args], { cwd, env, stdout: "pipe", stderr: "pipe" });
  if (result.exitCode !== 0) {
    throw new Error(`插件构建阶段失败: ${path.basename(executable)} ${args[0]} exit=${result.exitCode}:\n`
      + result.stdout.toString("utf8") + result.stderr.toString("utf8"));
  }
  return result.stdout.toString("utf8");
}

export function validateBunLock(root) {
  const manifest = JSON.parse(readFileSync(path.join(root, "package.json"), "utf8"));
  const lock = Bun.JSONC.parse(readFileSync(path.join(root, "bun.lock"), "utf8"));
  if (lock.lockfileVersion !== 1 || Object.keys(lock.workspaces ?? {}).length !== 1
      || JSON.stringify(manifest.dependencies) !== JSON.stringify(lock.workspaces?.[""]?.dependencies)
      || JSON.stringify(manifest.patchedDependencies ?? {}) !== JSON.stringify(lock.patchedDependencies ?? {})) {
    throw new Error("插件 package.json 与 Bun 文本锁根依赖不一致");
  }
}

export function prepareBunDependencies({ sourceRoot, stage, bunExecutable, sdk }) {
  const packageRoot = path.join(stage, "package");
  mkdirSync(packageRoot);
  cpSync(path.join(sourceRoot, "bun.lock"), path.join(packageRoot, "bun.lock"));
  const sdkPath = `vendor/sdk/${sdk.digest}/${path.basename(sdk.archive)}`;
  mkdirSync(path.dirname(path.join(packageRoot, sdkPath)), { recursive: true });
  cpSync(sdk.archive, path.join(packageRoot, sdkPath));
  const manifest = JSON.parse(readFileSync(path.join(sourceRoot, "package.json"), "utf8"));
  for (const patch of Object.values(manifest.patchedDependencies ?? {})) {
    mkdirSync(path.dirname(path.join(packageRoot, patch)), { recursive: true });
    cpSync(path.join(sourceRoot, patch), path.join(packageRoot, patch));
  }
  manifest.dependencies["@backyard/plugin-sdk"] = `file:${sdkPath}`;
  writeFileSync(path.join(packageRoot, "package.json"), JSON.stringify(manifest, null, 2) + "\n");

  const credentialHome = path.join(stage, "home");
  mkdirSync(credentialHome);
  const environment = Object.fromEntries(Object.entries(process.env).filter(([key]) =>
    !/^(NPM_|UV_|PIP_|PYTHON|BUN_|NODE_AUTH_TOKEN$|GITHUB_TOKEN$|GH_TOKEN$)/i.test(key)));
  environment.HOME = credentialHome;
  environment.USERPROFILE = credentialHome;
  environment.XDG_CONFIG_HOME = credentialHome;
  environment.BUN_INSTALL_CACHE_DIR = process.env.BUN_INSTALL_CACHE_DIR
    ?? path.join(os.homedir(), ".bun/install/cache");
  runBuildTool(bunExecutable, ["--no-env-file", "install", "--lockfile-only", "--ignore-scripts"], packageRoot, environment);
  runBuildTool(bunExecutable, ["--no-env-file", "install", "--production", "--frozen-lockfile", "--ignore-scripts"],
    packageRoot, environment);
  rmSync(path.join(packageRoot, "node_modules/.bin"), { recursive: true, force: true });
  return { packageRoot, environment };
}
