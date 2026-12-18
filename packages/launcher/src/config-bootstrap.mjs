import os from "node:os";
import path from "node:path";
import { resolveNodeExecutable } from "./configuration/runtime-manifest.mjs";
import { productEdition } from "./configuration/product-edition.mjs";
import { captureRuntimeCommand } from "./runtime-command.mjs";

export function defaultBoxteamHome(distribution, homeDirectory = os.homedir(), edition) {
  return path.join(
    homeDirectory,
    distribution === "source-development" ? ".boxteams-dev" : productEdition(edition).homeDirectory,
  );
}

export async function initializeUserConfiguration({
  runtime,
  environment,
  args = [],
  processRuntimeRoot = runtime.applicationRoot,
  captureCommand = captureRuntimeCommand,
}) {
  const boxteamHome =
    environment.BOXTEAM_HOME?.trim() ||
    defaultBoxteamHome(runtime.distribution, undefined, runtime.edition);
  const childEnvironment = {
    ...environment,
    BOXTEAM_HOME: boxteamHome,
    BOXTEAM_NODE_BIN: resolveNodeExecutable(runtime),
    BOXTEAM_RUNTIME_MANIFEST: runtime.manifestPath,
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
    runtime.pythonExecutable, "-m", "configs.boxteam", ...args,
    "--bundled-plugins", JSON.stringify(runtime.bundledPlugins),
  ];
  try {
    const { stdout } = await captureCommand(command, {
      cwd: runtime.applicationRoot, env: childEnvironment, processRuntimeRoot,
    });
    return { boxteamHome, environment: childEnvironment, output: stdout.trim() };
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
