import { createHash } from "node:crypto";
import { existsSync, mkdirSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import path from "node:path";
import { pathToFileURL } from "node:url";
import { buildDeveloperToolsDirectory as assemble, developerToolsRuntimeFiles } from "../../plugins/developer-tools/assemble.mjs";
import { archivePluginDirectory, pluginDirectoryDigest } from "./artifact-directory.mjs";
import { buildPluginSdk } from "./build-sdk.mjs";

function parseArguments(args) {
  const values = new Map();
  for (let index = 0; index < args.length; index += 2) {
    const key = args[index], value = args[index + 1];
    if (!key?.startsWith("--") || !value || values.has(key)) throw new Error("插件打包参数必须是唯一的 --key value 对");
    values.set(key, value);
  }
  for (const key of ["--out", "--target-json", "--bun", "--node", "--node-gyp", "--python"]) {
    if (!values.has(key)) throw new Error(`developer-tools 打包缺少 ${key}`);
  }
  const output = path.resolve(values.get("--out"));
  if (!output.toLowerCase().endsWith(".zip")) throw new Error("--out 必须指向 .zip 文件");
  return { output, receiptPath: values.get("--receipt"), target: JSON.parse(values.get("--target-json")),
    bunExecutable: path.resolve(values.get("--bun")), nodeExecutable: path.resolve(values.get("--node")),
    nodeGypEntrypoint: path.resolve(values.get("--node-gyp")), pythonExecutable: path.resolve(values.get("--python")) };
}

export function developerToolsSourceDigest(projectRoot) {
  const packageRoot = path.join(projectRoot, "plugins/developer-tools");
  const files = ["assemble.mjs", "plugin.jsonc", "package.json", "bun.lock", ...developerToolsRuntimeFiles(packageRoot)];
  const hash = createHash("sha256");
  for (const file of files) {
    const content = readFileSync(path.join(packageRoot, file));
    hash.update(JSON.stringify([file, content.length])).update(content);
  }
  hash.update(readFileSync(path.join(projectRoot, "scripts/plugins/prepare-bun-dependencies.mjs")));
  return hash.digest("hex");
}

export function verifyInstalledDeveloperTools(projectRoot, installed, nodeExecutable, bunExecutable) {
  const { archive_sha256, source_sha256, payload_sha256, sdk_sha256 } = JSON.parse(
    readFileSync(path.join(path.dirname(installed), `.${path.basename(installed)}.build-receipt.json`), "utf8"),
  );
  const recorded = JSON.parse(readFileSync(path.join(installed, ".boxteam-plugin.json"), "utf8"));
  if (source_sha256 !== developerToolsSourceDigest(projectRoot) ||
      archive_sha256 !== recorded.digest ||
      payload_sha256 !== pluginDirectoryDigest(installed, [".boxteam-plugin.json"])) {
    throw new Error(`开发工具包的源码或安装制品与构建回执不符: ${installed}`);
  }
  const sdk = buildPluginSdk({ projectRoot, language: "node", nodeExecutable, bunExecutable });
  if (sdk_sha256 !== sdk.digest) throw new Error(`开发工具包未使用当前 Node SDK: ${installed}`);
}

export function buildDeveloperToolsDirectory(options) {
  const { projectRoot, bunExecutable, nodeExecutable } = options;
  const sdk = options.sdk ?? buildPluginSdk({ projectRoot, language: "node", bunExecutable, nodeExecutable });
  return assemble({
    ...options, sdk,
    bunPreparer: path.join(projectRoot, "scripts/plugins/prepare-bun-dependencies.mjs"),
    packageRoot: path.join(projectRoot, "plugins/developer-tools"),
    cacheRoot: path.join(projectRoot, "out/plugin-dependencies/developer-tools"),
  });
}

export async function packDeveloperTools(options) {
  const { output } = options;
  if (!path.isAbsolute(output) || !output.endsWith(".zip") || existsSync(output)) throw new Error(`插件包输出必须是未使用的 ZIP 绝对路径: ${output}`);
  mkdirSync(path.dirname(output), { recursive: true });
  const stage = mkdtempSync(path.join(path.dirname(output), ".developer-tools-zip-"));
  try {
    const { projectRoot, target, nodeExecutable, bunExecutable, receiptPath } = options;
    const sdk = options.sdk ?? buildPluginSdk({ projectRoot, language: "node", nodeExecutable, bunExecutable });
    const sourceDigest = receiptPath ? developerToolsSourceDigest(projectRoot) : null;
    const directory = await buildDeveloperToolsDirectory({ ...options, sdk, output: path.join(stage, "package") });
    const identity = await archivePluginDirectory(directory, output, { bundled: options.bundled });
    if (receiptPath) {
      if (developerToolsSourceDigest(projectRoot) !== sourceDigest) throw new Error("开发工具源码在装配期间发生变化");
      writeFileSync(receiptPath, JSON.stringify({
        source_sha256: sourceDigest,
        sdk_sha256: sdk.digest, target,
        payload_sha256: pluginDirectoryDigest(directory),
        archive_sha256: createHash("sha256").update(readFileSync(output)).digest("hex"),
      }) + "\n", { flag: "wx" });
    }
    return identity;
  } finally { rmSync(stage, { recursive: true, force: true }); }
}

if (process.argv[1] && import.meta.url === pathToFileURL(path.resolve(process.argv[1])).href) {
  const args = process.argv.slice(2);
  if (args[0] === "--verify-installed") {
    const [, installed, nodeExecutable] = args;
    verifyInstalledDeveloperTools(process.cwd(), installed, nodeExecutable, process.execPath);
    process.exit(0);
  }
  const options = parseArguments(args);
  await packDeveloperTools({ projectRoot: process.cwd(), ...options });
  console.log(`插件 ZIP 已生成: ${options.output}`);
}
