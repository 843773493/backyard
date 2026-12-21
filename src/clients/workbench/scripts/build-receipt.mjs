import { createHash } from "node:crypto";
import { readFileSync, readdirSync } from "node:fs";
import path from "node:path";

const sourceRoots = [
  "package.json", "bun.lock", "LICENSE", "resources/branding/", "src/shared/",
  "src/clients/web/", "src/clients/shared/core/", "src/clients/shared/web-ui/",
  "src/clients/workbench/", "packages/ui/", "packages/launcher/src/configuration/product-edition.mjs",
  "sdk/node/package.json", "sdk/node/build.mjs", "sdk/node/src/",
];
const ignored = new Set(["AGENTS.md", "bun.lockb", "dist", "node_modules", "out", "tests", "upstream"]);

function hashFiles(root, entries, exclude) {
  const hash = createHash("sha256");
  function consume(relative) {
    const file = path.join(root, relative);
    const content = readFileSync(file);
    hash.update(JSON.stringify([relative, content.length])).update(content);
  }
  function walk(directory) {
    for (const entry of readdirSync(path.join(root, directory), { withFileTypes: true })
      .sort((left, right) => left.name < right.name ? -1 : left.name > right.name ? 1 : 0)) {
      if (exclude(entry.name)) continue;
      const relative = path.posix.join(directory, entry.name);
      if (entry.isDirectory()) walk(relative);
      else if (entry.isFile()) consume(relative);
    }
  }
  for (const entry of entries) {
    if (entry.endsWith("/")) walk(entry.slice(0, -1));
    else consume(entry);
  }
  return hash.digest("hex");
}

export function workbenchSourceDigest(root, withDesktop = false) {
  const roots = withDesktop ? [...sourceRoots, "src/clients/electron-web/"] : sourceRoots;
  return hashFiles(root, roots,
    name => ignored.has(name) || name.startsWith(".") || name.endsWith(".tsbuildinfo")
      || /\.test\.[cm]?[jt]sx?$/.test(name));
}

export function workbenchAssetsDigest(root) {
  return hashFiles(root, ["/"], name => name === "build-receipt.json");
}

if (import.meta.main) {
  const [root, assets] = process.argv.slice(2);
  const receipt = JSON.parse(readFileSync(path.join(assets, "build-receipt.json"), "utf8"));
  if (receipt.source_sha256 !== workbenchSourceDigest(root, receipt.with_desktop === true) || receipt.assets_sha256 !== workbenchAssetsDigest(assets)) {
    throw new Error(`Workbench 预构建制品与当前源码或原构建回执不符: ${assets}`);
  }
  console.log(JSON.stringify(receipt));
}
