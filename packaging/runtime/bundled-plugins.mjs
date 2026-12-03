import { mkdirSync, readFileSync, writeFileSync } from "node:fs";
import path from "node:path";
import { applyEdits, modify, parse } from "jsonc-parser";
import { packDeveloperTools } from "../../scripts/plugins/pack-developer-tools.mjs";
import { packMcpStdio } from "../../scripts/plugins/pack-mcp-stdio.mjs";
import { packAlpineLake } from "../../scripts/plugins/pack-alpine-lake.mjs";
import { BOXTEAM_VERSION } from "./versions.mjs";

export async function stageBundledPlugins(applicationRoot, options) {
  const bundled = [];
  mkdirSync(path.join(applicationRoot, "resources/plugins"), { recursive: true });
  for (const [name, pack] of [
    ["developer-tools", packDeveloperTools], ["mcp-stdio", packMcpStdio], ["alpine-lake", packAlpineLake],
  ]) {
    const directory = `resources/plugins/${name}`;
    const manifest = parse(readFileSync(path.join(options.projectRoot, "plugins", name, "plugin.jsonc"), "utf8"));
    // 内置制品随产品 SDK 构建，发行版本属于包身份，不能覆盖旧 Home 中的同名版本。
    const separator = manifest.version.includes("+") ? "." : "+";
    const packageVersion = `${manifest.version}${separator}boxteam.${BOXTEAM_VERSION}`;
    const archive = `application/${directory}.zip`;
    await pack({ ...options, output: path.join(applicationRoot, `${directory}.zip`), packageVersion });
    if (name !== "mcp-stdio") bundled.push({ package_id: manifest.package_id, package_version: packageVersion, archive });
  }
  const configPath = path.join(applicationRoot, "configs/gateway_inline.jsonc");
  let config = readFileSync(configPath, "utf8");
  const prefix = ["settings", "gateway", "plugins", "workspace_defaults", "entries"];
  const entries = parse(config).settings.gateway.plugins.workspace_defaults.entries;
  for (const [index, entry] of entries.entries()) {
    const plugin = bundled.find((item) => item.package_id === entry.package_id);
    if (plugin) config = applyEdits(config, modify(config, [...prefix, index, "package_version"], plugin.package_version, {}));
  }
  writeFileSync(configPath, config);
  return bundled;
}
