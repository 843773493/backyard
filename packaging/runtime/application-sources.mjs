import { cpSync, mkdirSync, readFileSync, writeFileSync } from "node:fs";
import path from "node:path";
import { buildPluginSdk } from "../../scripts/plugins/build-sdk.mjs";
import { buildBrowserWindowClient } from "../../scripts/build-browser-window-client.mjs";

import { buildRipgrep } from "../../scripts/build-ripgrep.mjs";
import { brandingDirectory, brandingIcons } from "../../resources/branding/branding.mjs";

const PYTHON_CACHE_DIRECTORY_PATH = `${path.sep}__pycache__${path.sep}`;

export function copyApplicationSources(projectRoot, applicationRoot, { nativeBrowserWindow = false, edition } = {}) {
  buildRipgrep({ projectRoot, outputRoot: applicationRoot });
  if (nativeBrowserWindow) buildBrowserWindowClient({ projectRoot, outputRoot: applicationRoot });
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
    path.join(projectRoot, "packages/process-runtime/bindings/python/backyard_process_runtime.py"),
    path.join(applicationRoot, "backyard_process_runtime.py"),
  );
  const nodeProcessBinding = "packages/process-runtime/bindings/node/process-runtime.mjs";
  mkdirSync(path.dirname(path.join(applicationRoot, nodeProcessBinding)), { recursive: true });
  cpSync(path.join(projectRoot, nodeProcessBinding), path.join(applicationRoot, nodeProcessBinding));
  cpSync(
    path.join(projectRoot, "configs"),
    path.join(applicationRoot, "configs"),
    {
      ...copyOptions,
      filter(source) {
        return copyOptions.filter(source)
          && !/(?:_dev|_local)\.jsonc$/.test(source)
          && !path.basename(source).startsWith(".env")
          && source !== path.join(projectRoot, "configs", "tests");
      },
    },
  );
  cpSync(
    path.join(projectRoot, "resources"),
    path.join(applicationRoot, "resources"),
    {
      ...copyOptions,
      filter(source) {
        return copyOptions.filter(source) && source !== path.join(projectRoot, "resources", "branding");
      },
    },
  );
  const icons = brandingDirectory(projectRoot, edition);
  const stagedBranding = path.join(applicationRoot, "resources", "branding");
  mkdirSync(stagedBranding, { recursive: true });
  for (const name of brandingIcons) cpSync(path.join(icons, name), path.join(stagedBranding, name));
  cpSync(
    path.join(projectRoot, "src", "shared"),
    path.join(applicationRoot, "src", "shared"),
    copyOptions,
  );
  const attach = "src/clients/shared/web-ui/attach";
  cpSync(path.join(projectRoot, attach), path.join(applicationRoot, attach), {
    ...copyOptions,
    filter(source) {
      return copyOptions.filter(source) && !source.endsWith(".test.js") && path.basename(source) !== "AGENTS.md";
    },
  });
  cpSync(
    path.join(projectRoot, "pyproject.toml"),
    path.join(applicationRoot, "pyproject.toml"),
  );
  cpSync(path.join(projectRoot, "LICENSE"), path.join(applicationRoot, "LICENSE"));
  // 只交付 attach 页面实际引用的静态文件，不把前端开发依赖树带进运行时。
  for (const relative of [
    // 启动预检早于插件安装，只运行本次发行自带的检查点 owner。
    "plugins/developer-tools/src/browser/server/browserStateStore.js",
    "plugins/developer-tools/src/browser/server/migrations/v1_json_to_v2_bcp.js",
    "packages/ui/src/action-button/button.css",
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
  manifest.dependencies["@backyard/plugin-sdk"] = `file:${relative}`;
  writeFileSync(path.join(applicationRoot, "package.json"), JSON.stringify(manifest, null, 2) + "\n");
}
