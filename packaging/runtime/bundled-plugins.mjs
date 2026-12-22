import { mkdirSync, readFileSync, writeFileSync } from "node:fs";
import path from "node:path";
import { applyEdits, modify, parse } from "jsonc-parser";
import { packDeveloperTools } from "../../scripts/plugins/pack-developer-tools.mjs";
import { packMcpStdio } from "../../scripts/plugins/pack-mcp-stdio.mjs";
import { packAlpineLake } from "../../scripts/plugins/pack-alpine-lake.mjs";
import { packTeam } from "../../plugins/team/assemble.mjs";

export async function stageBundledPlugins(applicationRoot, options) {
  const bundled = [];
  mkdirSync(path.join(applicationRoot, "resources/plugins"), { recursive: true });
  for (const [name, pack] of [
    ["developer-tools", packDeveloperTools], ["mcp-stdio", packMcpStdio], ["alpine-lake", packAlpineLake], ["team", packTeam],
  ]) {
    const directory = `resources/plugins/${name}`;
    const archive = `application/${directory}.zip`;
    const identity = await pack({ ...options, output: path.join(applicationRoot, `${directory}.zip`), bundled: true });
    if (name !== "mcp-stdio") bundled.push({ ...identity, archive });
  }
  const configPath = path.join(applicationRoot, "configs/gateway_inline.jsonc");
  let config = readFileSync(configPath, "utf8");
  const prefix = ["settings", "gateway", "plugins", "workspace_defaults", "entries"];
  const entries = parse(config).settings.gateway.plugins.workspace_defaults.entries;
  for (const [index, entry] of entries.entries()) {
    const plugin = bundled.find((item) => item.package_id === entry.package_id);
    if (plugin && entry.package_version !== "@bundled") config = applyEdits(config, modify(config, [...prefix, index, "package_version"], plugin.package_version, {}));
  }
  writeFileSync(configPath, config);
  return bundled;
}
