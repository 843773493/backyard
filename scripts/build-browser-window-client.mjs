import { createRequire } from "node:module";
import { cpSync, mkdirSync } from "node:fs";
import path from "node:path";
import { buildSync } from "esbuild";

const relative = "node_modules/.cache/backyard/browser-window";

export function buildBrowserWindowClient({ projectRoot = process.cwd(), outputRoot = projectRoot } = {}) {
  const require = createRequire(path.join(projectRoot, "package.json"));
  const entry = require.resolve("@novnc/novnc");
  const pkg = path.dirname(path.dirname(entry));
  const output = path.join(outputRoot, relative);
  mkdirSync(output, { recursive: true });
  buildSync({
    entryPoints: [entry],
    outfile: path.join(output, "rfb.js"),
    bundle: true, platform: "browser", format: "esm", minify: true,
  });
  cpSync(path.join(pkg, "docs"), path.join(output, "docs"), { recursive: true });
}

if (import.meta.main || path.resolve(process.argv[1] || "") === new URL(import.meta.url).pathname) {
  buildBrowserWindowClient();
}
