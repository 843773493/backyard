import { existsSync, mkdirSync, mkdtempSync, rmSync } from "node:fs";
import path from "node:path";
import { pathToFileURL } from "node:url";
import { buildMcpStdioDirectory as assemble } from "../../plugins/mcp-stdio/assemble.mjs";
import { archivePluginDirectory } from "./artifact-directory.mjs";
import { buildPluginSdk } from "./build-sdk.mjs";

function parseArguments(args) {
  const values = new Map();
  for (let index = 0; index < args.length; index += 2) {
    const key = args[index];
    const value = args[index + 1];
    if (!key?.startsWith("--") || !value || values.has(key)) throw new Error("MCP 插件打包参数必须是唯一的 --key value 对");
    values.set(key, value);
  }
  for (const key of ["--out", "--target-json", "--python", "--uv"]) {
    if (!values.has(key)) throw new Error(`MCP 插件打包缺少 ${key}`);
  }
  const output = path.resolve(values.get("--out"));
  if (!path.isAbsolute(output) || !output.toLowerCase().endsWith(".zip")) throw new Error("--out 必须是绝对 ZIP 路径");
  return {
    output,
    target: JSON.parse(values.get("--target-json")),
    pythonExecutable: path.resolve(values.get("--python")),
    uvExecutable: path.resolve(values.get("--uv")),
  };
}

export function buildMcpStdioDirectory(options) {
  const { projectRoot, uvExecutable } = options;
  const sdk = options.sdk ?? buildPluginSdk({ projectRoot, language: "python", uvExecutable });
  return assemble({
    ...options, sdk,
    packageRoot: path.join(projectRoot, "plugins/mcp-stdio"),
    cacheRoot: path.join(projectRoot, "out/plugin-dependencies/mcp-stdio"),
    pythonPreparer: path.join(projectRoot, "scripts/plugins/prepare-python-dependencies.mjs"),
    processBinding: path.join(projectRoot, "packages/process-runtime/bindings/python/backyard_process_runtime.py"),
  });
}

export async function packMcpStdio(options) {
  const { output } = options;
  if (!path.isAbsolute(output) || !output.endsWith(".zip") || existsSync(output)) throw new Error(`MCP 插件包输出必须是未使用的 ZIP 绝对路径: ${output}`);
  mkdirSync(path.dirname(output), { recursive: true });
  const stage = mkdtempSync(path.join(path.dirname(output), ".mcp-stdio-zip-"));
  try {
    const directory = await buildMcpStdioDirectory({ ...options, output: path.join(stage, "package") });
    return await archivePluginDirectory(directory, output, { bundled: options.bundled });
  } finally { rmSync(stage, { recursive: true, force: true }); }
}

if (process.argv[1] && import.meta.url === pathToFileURL(path.resolve(process.argv[1])).href) {
  const projectRoot = process.env.BACKYARD_PROJECT_ROOT ?? process.cwd();
  const options = parseArguments(process.argv.slice(2));
  await packMcpStdio({ projectRoot, ...options });
  console.log(`MCP stdio 插件 ZIP 已生成: ${options.output}`);
}
