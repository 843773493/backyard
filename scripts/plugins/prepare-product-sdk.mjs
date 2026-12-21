// 开发依赖准备只同步引用与生成资源，不改 SDK 自有版本，不构建 SDK 或导入产品模块。
import { existsSync, mkdirSync, readFileSync, writeFileSync } from "node:fs";
import path from "node:path";
import { pluginSdkVersion } from "./build-sdk.mjs";

const root = path.resolve(process.env.BACKYARD_PROJECT_ROOT ?? process.cwd());
const args = process.argv.slice(2);
const check = args.includes("--check");
for (const language of args.filter(argument => argument !== "--check")) {
  if (!["node", "python"].includes(language)) throw new Error(`未知 SDK 语言: ${language}`);
  let generated;
  if (language === "node") {
    const productManifest = path.join(root, "package.json");
    const product = JSON.parse(readFileSync(productManifest, "utf8"));
    product.workspaces = [...new Set([...(product.workspaces ?? []), "sdk/node"])];
    product.dependencies["@backyard/plugin-sdk"] = "workspace:*";
    generated = [[productManifest, JSON.stringify(product, null, 2) + "\n"]];
  } else {
    const sdkManifest = path.join(root, "sdk/python/pyproject.toml");
    const version = pluginSdkVersion(language, readFileSync(sdkManifest, "utf8"));
    const pythonManifest = path.join(root, "pyproject.toml");
    generated = [
      [pythonManifest, readFileSync(pythonManifest, "utf8")
        .replace(/"backyard-plugin-sdk==[^"\n]+"/, `"backyard-plugin-sdk==${version}"`)
        .replace(/^backyard-plugin-sdk = \{.*\}$/m, 'backyard-plugin-sdk = { path = "sdk/python", editable = true }')],
    ];
  }
  const resource = language === "node" ? "sdk/node/src/resources/logging" : "sdk/python/src/backyard_plugin_sdk/resources";
  generated.push([path.join(root, resource, "runtime-contract.json"),
    readFileSync(path.join(root, "resources/logging/runtime-contract.json"), "utf8")]);
  for (const [file, content] of generated) {
    if (existsSync(file) && readFileSync(file, "utf8").replaceAll("\r\n", "\n") === content.replaceAll("\r\n", "\n")) continue;
    if (check) throw new Error(`SDK 配置或生成资源过期: ${path.relative(root, file)}；先运行 prepare-product-sdk.mjs ${language}`);
    mkdirSync(path.dirname(file), { recursive: true });
    writeFileSync(file, content);
  }
}
