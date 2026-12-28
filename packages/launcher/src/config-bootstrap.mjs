import os from "node:os";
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
    args: ["migrate", "--preview"], captureCommand,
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
