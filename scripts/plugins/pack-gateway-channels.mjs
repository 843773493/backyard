import { existsSync, mkdirSync, mkdtempSync, rmSync } from "node:fs";
import path from "node:path";
import { pathToFileURL } from "node:url";
import { buildGatewayChannelsDirectory as assemble } from "../../plugins/gateway-channels/assemble.mjs";
import { archivePluginDirectory } from "./artifact-directory.mjs";
import { buildPluginSdk } from "./build-sdk.mjs";

function parseArguments(args) {
  const values = new Map();
  for (let index = 0; index < args.length; index += 2) {
    const key = args[index], value = args[index + 1];
    if (!key?.startsWith("--") || !value || values.has(key)) {
      throw new Error("Gateway 通道插件打包参数必须是唯一的 --key value 对");
    }
    values.set(key, value);
  }
  for (const key of ["--out", "--target-json", "--bun", "--node"]) {
    if (!values.has(key)) throw new Error(`Gateway 通道插件打包缺少 ${key}`);
  }
  const output = path.resolve(values.get("--out"));
  if (!output.toLowerCase().endsWith(".zip")) throw new Error("--out 必须指向 ZIP 文件");
  return {
    output,
    target: JSON.parse(values.get("--target-json")),
    bunExecutable: path.resolve(values.get("--bun")),
    nodeExecutable: path.resolve(values.get("--node")),
  };
}

export function buildGatewayChannelsDirectory(options) {
  const { projectRoot, bunExecutable, nodeExecutable } = options;
  const sdk = options.sdk ?? buildPluginSdk({ projectRoot, language: "node", bunExecutable, nodeExecutable });
  return assemble({
    ...options, sdk,
    bunPreparer: path.join(projectRoot, "scripts/plugins/prepare-bun-dependencies.mjs"),
    packageRoot: path.join(projectRoot, "plugins/gateway-channels"),
    cacheRoot: path.join(projectRoot, "out/plugin-dependencies/gateway-channels"),
  });
}

export async function packGatewayChannels(options) {
  const { output } = options;
  if (!path.isAbsolute(output) || !output.toLowerCase().endsWith(".zip") || existsSync(output)) {
    throw new Error(`Gateway 通道插件包输出必须是未使用的 ZIP 绝对路径: ${output}`);
  }
  mkdirSync(path.dirname(output), { recursive: true });
  const stage = mkdtempSync(path.join(path.dirname(output), ".gateway-channels-zip-"));
  try {
    const directory = await buildGatewayChannelsDirectory({ ...options, output: path.join(stage, "package") });
    return await archivePluginDirectory(directory, output, { bundled: options.bundled });
  } finally {
    rmSync(stage, { recursive: true, force: true });
  }
}

if (process.argv[1] && import.meta.url === pathToFileURL(path.resolve(process.argv[1])).href) {
  const options = parseArguments(process.argv.slice(2));
  await packGatewayChannels({ projectRoot: process.cwd(), ...options });
  console.log(`Gateway 通道插件 ZIP 已生成: ${options.output}`);
}
