import { lstat, readFile, rm } from "node:fs/promises";
import os from "node:os";
import { writeInstallationFile } from "./configuration/installation-selection.mjs";
import path from "node:path";
import { resolveNodeExecutable } from "./configuration/runtime-manifest.mjs";
import { productEdition } from "./configuration/product-edition.mjs";
import { captureRuntimeCommand } from "./runtime-command.mjs";

export function defaultBackyardHome(distribution, homeDirectory = os.homedir(), edition) {
  return path.join(
    homeDirectory,
    distribution === "source-development" ? ".backyard-dev" : productEdition(edition).homeDirectory,
  );
}

export async function initializeUserConfiguration({
  runtime,
  environment,
  args = [],
  processRuntimeRoot = runtime.applicationRoot,
  captureCommand = captureRuntimeCommand,
}) {
  const backyardHome =
    environment.BACKYARD_HOME?.trim() ||
    defaultBackyardHome(runtime.distribution, undefined, runtime.edition);
  const childEnvironment = {
    ...environment,
    BACKYARD_HOME: backyardHome,
    BACKYARD_NODE_BIN: resolveNodeExecutable(runtime),
    BACKYARD_RUNTIME_MANIFEST: runtime.manifestPath,
    ...(runtime.distribution !== "source-development" ? { PYTHONDONTWRITEBYTECODE: "1" } : {}),
    // stdout JSON 与下方解码共用UTF-8，不依赖目标终端的默认代码页。
    PYTHONIOENCODING: "utf-8",
    PYTHONPATH: [
      runtime.applicationRoot,
      environment.PYTHONPATH,
    ]
      .filter(Boolean)
      .join(path.delimiter),
  };
  const command = [
    runtime.pythonExecutable, "-m", "configs.backyard", ...args,
    "--bundled-plugins", JSON.stringify(runtime.bundledPlugins),
  ];
  try {
    const { stdout } = await captureCommand(command, {
      cwd: runtime.applicationRoot, env: childEnvironment, processRuntimeRoot,
    });
    return { backyardHome, environment: childEnvironment, output: stdout.trim() };
  } catch (error) {
    if (typeof error.code === "number" || error.signal) {
      throw new Error(
        `用户配置初始化失败: exit=${String(error.code ?? error.signal)}\n${error.stderr.trim()}`,
      );
    }
    throw new Error(
      `启动内置 Python 配置初始化失败: ${runtime.pythonExecutable}: ${error.message}`,
      { cause: error },
    );
  }
}

// 必须由候选运行时读取安装绑定的 Home。普通启动另行加锁、复核和提交。
export async function verifyUpgrade(runtime, home, environment = process.env, captureCommand) {
  const { output } = await initializeUserConfiguration({
    runtime, environment: { ...environment, BACKYARD_HOME: home },
    args: ["migrate", "--preview", "--package-defaults"], captureCommand,
  });
  const result = JSON.parse(output);
  const upgrades = result?.upgrades;
  if (result?.action !== "migrate" || result.read_only !== true ||
      !upgrades || typeof upgrades !== "object" || Array.isArray(upgrades) ||
      result.upgrade_required !== (Object.keys(upgrades).length > 0)) {
    throw new Error("候选版本未返回有效的只读迁移预检结果，保留原安装");
  }
  if (upgrades.recovery) {
    throw new Error("上次数据迁移尚未结算，请先用原安装完成恢复，再重试更新");
  }
}

// 仅在候选已通过试启动、旧实例已停写的提交窗口调用。保留原始字节，不解析旧层。
export async function commitPackageDefaults(runtime, home, select) {
  const directory = path.join(home, "config");
  const inspect = file => lstat(file).catch(error => {
    if (error.code !== "ENOENT") throw error;
    return null;
  });
  const root = await inspect(directory);
  if (root && !root.isDirectory()) throw new Error(`配置目录不是独立目录：${directory}`);
  const files = await Promise.all(["gateway.jsonc", "workspace.jsonc"].map(async name => {
    const file = path.join(directory, name);
    const stat = await inspect(file);
    if (stat && !stat.isFile()) throw new Error(`拒绝覆盖非普通配置文件：${file}`);
    const content = await readFile(path.join(runtime.applicationRoot, "configs", name));
    return { file, content, original: stat ? await readFile(file) : null };
  }));
  const written = [];
  try {
    for (const entry of files) {
      if (entry.original?.equals(entry.content)) continue;
      await writeInstallationFile(entry.file, entry.content);
      written.push(entry);
    }
    return await select();
  } catch (error) {
    const failures = [error];
    for (const { file, original } of written.reverse()) {
      try {
        if (original === null) await rm(file);
        else await writeInstallationFile(file, original);
      } catch (failure) { failures.push(failure); }
    }
    if (failures.length > 1) throw new AggregateError(failures, "安装提交及默认配置还原失败", { cause: error });
    throw error;
  }
}
