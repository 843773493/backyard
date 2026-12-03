import { cpSync, mkdirSync, readFileSync, writeFileSync } from "node:fs";
import path from "node:path";
import { buildPluginSdk } from "../../scripts/plugins/build-sdk.mjs";

import { buildRipgrep } from "../../scripts/build-ripgrep.mjs";

const PYTHON_CACHE_DIRECTORY_PATH = `${path.sep}__pycache__${path.sep}`;

export function copyApplicationSources(projectRoot, applicationRoot) {
  buildRipgrep({ projectRoot, outputRoot: applicationRoot });
  const copyOptions = {
    recursive: true,
    verbatimSymlinks: true,
    filter(source) {
      const relative = path.relative(projectRoot, source);
      const paddedRelative = `${path.sep}${relative}${path.sep}`;
      return (
        !paddedRelative.includes(PYTHON_CACHE_DIRECTORY_PATH) &&
        !paddedRelative.includes(`${path.sep}node_modules${path.sep}`) &&
        !paddedRelative.includes(`${path.sep}.venv${path.sep}`) &&
        !relative.endsWith(".pyc")
      );
    },
  };
  cpSync(
    path.join(projectRoot, "app"),
    path.join(applicationRoot, "app"),
    copyOptions,
  );
  cpSync(
    path.join(projectRoot, "configs"),
    path.join(applicationRoot, "configs"),
    copyOptions,
  );
  cpSync(
    path.join(projectRoot, "resources"),
    path.join(applicationRoot, "resources"),
    copyOptions,
  );
  cpSync(
    path.join(projectRoot, "src", "shared"),
    path.join(applicationRoot, "src", "shared"),
    copyOptions,
  );
  for (const service of ["terminal", "browser"]) {
    cpSync(
      path.join(projectRoot, "src", "workspace-services", service, "client"),
      path.join(applicationRoot, "src", "workspace-services", service, "client"),
      copyOptions,
    );
    cpSync(
      path.join(projectRoot, "src", "workspace-services", service, "protocol"),
      path.join(applicationRoot, "src", "workspace-services", service, "protocol"),
      copyOptions,
    );
  }
  cpSync(
    path.join(projectRoot, "src", "workspace-services", "terminal", "shared"),
    path.join(applicationRoot, "src", "workspace-services", "terminal", "shared"),
    copyOptions,
  );
  cpSync(
    path.join(projectRoot, "pyproject.toml"),
    path.join(applicationRoot, "pyproject.toml"),
  );
  cpSync(path.join(projectRoot, "LICENSE"), path.join(applicationRoot, "LICENSE"));
  // 只交付 attach 页面实际引用的静态文件，不把前端开发依赖树带进运行时。
  for (const relative of [
    "node_modules/@xterm/xterm/LICENSE",
    "node_modules/@xterm/xterm/css/xterm.css",
    "node_modules/@xterm/xterm/lib/xterm.js",
    "node_modules/@xterm/addon-fit/LICENSE",
    "node_modules/@xterm/addon-fit/lib/addon-fit.js",
    "node_modules/@xterm/addon-search/LICENSE",
    "node_modules/@xterm/addon-search/lib/addon-search.js",
    "node_modules/@xterm/addon-unicode11/LICENSE",
    "node_modules/@xterm/addon-unicode11/lib/addon-unicode11.js",
    "src/clients/web/node_modules/@vscode/codicons/LICENSE",
    "src/clients/web/node_modules/@vscode/codicons/LICENSE-CODE",
    "src/clients/web/node_modules/@vscode/codicons/dist/codicon.css",
    "src/clients/web/node_modules/@vscode/codicons/dist/codicon.ttf",
  ]) {
    mkdirSync(path.dirname(path.join(applicationRoot, relative)), { recursive: true });
    cpSync(path.join(projectRoot, relative), path.join(applicationRoot, relative));
  }
}

export function writeApplicationNodeManifest(projectRoot, applicationRoot, { nodeExecutable } = {}) {
  const sdk = buildPluginSdk({ projectRoot, language: "node", nodeExecutable });
  const relative = `vendor/sdk/${sdk.digest}/${path.basename(sdk.archive)}`;
  mkdirSync(path.dirname(path.join(applicationRoot, relative)), { recursive: true });
  cpSync(sdk.archive, path.join(applicationRoot, relative));
  const manifest = JSON.parse(readFileSync(path.join(projectRoot, "packaging/runtime/node-package.json"), "utf8"));
  manifest.dependencies["@boxteam/plugin-sdk"] = `file:${relative}`;
  writeFileSync(path.join(applicationRoot, "package.json"), JSON.stringify(manifest, null, 2) + "\n");
}
