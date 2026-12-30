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
  // 首装、预检、升级提交消费相同的包内默认层。显式编辑的插件列表（包括空列表）优先。
  const defaultsPath = path.join(applicationRoot, "configs/gateway.jsonc");
  const defaults = readFileSync(defaultsPath, "utf8");
  if (parse(defaults).settings?.gateway?.plugins?.workspace_defaults === undefined) {
    const follow = entries.map(entry => bundled.some(plugin => plugin.package_id === entry.package_id)
      ? { ...entry, package_version: "@bundled" } : entry);
    writeFileSync(defaultsPath, applyEdits(defaults, modify(defaults, prefix, follow, {
      formattingOptions: { insertSpaces: true, tabSize: 2 },
    })));
  }
  return { bundled, optional };
}
