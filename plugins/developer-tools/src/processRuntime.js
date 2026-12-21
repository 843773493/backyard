import { isAbsolute, join } from "node:path";
import { pathToFileURL } from "node:url";

export async function loadPluginProcessRuntime() {
  const root = process.env.BACKYARD_PROJECT_ROOT;
  if (!root || !isAbsolute(root)) throw new Error("开发工具插件缺少本机产品运行时根目录");
  const { processSupervisorPath, spawnOwnedProcess } = await import(
    pathToFileURL(join(root, "packages/process-runtime/bindings/node/process-runtime.mjs")).href
  );
  const supervisor = processSupervisorPath(root);
  return (command, options) => spawnOwnedProcess(supervisor, command, options);
}
