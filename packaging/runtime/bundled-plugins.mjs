import { sha256File } from "./runtime-release-assets.mjs";
import { mkdirSync, readFileSync, writeFileSync } from "node:fs";
import path from "node:path";
import { applyEdits, modify, parse } from "jsonc-parser";
import builds from "./bundled-plugin-builds.json" with { type: "json" };

export async function stageBundledPlugins(applicationRoot, options) {
  const bundled = [];
  const optional = [];
  mkdirSync(path.join(applicationRoot, "resources/plugins"), { recursive: true });
  for (const [name, build] of Object.entries(builds)) {
    const pack = (await import(build.module))[build.export];
    const directory = `resources/plugins/${name}`;
    const archive = `application/${directory}.zip`;
    const output = path.join(applicationRoot, `${directory}.zip`);
    const identity = await pack({ ...options, output, bundled: true });
    if (build.registration === "default") bundled.push({ ...identity, archive });
    if (build.registration === "optional") optional.push({ archive, digest: "sha256:" + await sha256File(output) });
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
  return { bundled, optional };
}
