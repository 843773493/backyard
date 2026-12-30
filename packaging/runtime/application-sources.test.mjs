import { expect, test } from "bun:test";
import { randomUUID } from "node:crypto";
import {
  mkdirSync,
  readdirSync,
  readFileSync,
  writeFileSync,
} from "node:fs";
import path from "node:path";

import { copyApplicationSources } from "./application-sources.mjs";
import { productEdition } from "../../packages/launcher/src/configuration/product-edition.mjs";

const runId = randomUUID();
const outputRoot = path.resolve("out/tests/packaging/runtime/application-sources");
for (const kind of ["workspace", "artifacts"]) {
  mkdirSync(path.join(outputRoot, kind), { recursive: true });
  mkdirSync(path.join(outputRoot, kind, runId));
}

function createScenarioDirectories(scenario) {
  const directories = Object.fromEntries(["workspace", "artifacts"].map((kind) => {
    const directory = path.join(outputRoot, kind, runId, scenario);
    mkdirSync(directory);
    return [kind, directory];
  }));
  return directories;
}

function snapshotFileTree(root) {
  const files = [];
  function visit(directory) {
    for (const entry of readdirSync(directory, { withFileTypes: true })) {
      const absolutePath = path.join(directory, entry.name);
      if (entry.isDirectory()) {
        visit(absolutePath);
      } else {
        files.push({
          // 文件系统使用宿主路径，快照键统一为 /，避免 Windows 与固定清单不一致。
          path: path.relative(root, absolutePath).split(path.sep).join("/"),
          contents: readFileSync(absolutePath).toString("base64"),
        });
      }
    }
  }
  visit(root);
  return files.sort((left, right) => left.path.localeCompare(right.path));
}

test.each(["stable", "insiders"])("复制 %s 应用源码时仅交付所选品牌图标，并过滤 Python 字节码", (id) => {
  const directories = createScenarioDirectories(`source-integrity-${id}`);
  const projectRoot = path.join(directories.workspace, "源项目 space");
  const applicationRoot = path.join(directories.workspace, "应用 输出 space");
  const icons = ["icon.png", "favicon.png", "icon.ico", "icon.icns"];
  const files = [
    ["LICENSE", Buffer.from("Backyard MIT License")],
    ["app/agent.py", Buffer.from("Agent 中文正文\n")],
    ["packages/process-runtime/bindings/python/backyard_process_runtime.py", Buffer.from("# 用户侧进程绑定\n")],
    ["plugins/developer-tools/src/browser/server/browserStateStore.js", "// store"],
    ["plugins/developer-tools/src/browser/server/migrations/v1_json_to_v2_bcp.js", "// migration"],
    ["packages/process-runtime/bindings/node/process-runtime.mjs", Buffer.from("// Node 进程绑定\n")],
    ["app/nested/运行逻辑 文件.py", Buffer.from([0, 1, 254, 255])],
    ["app/nested/compiled.pyc", Buffer.from("ignored app bytecode")],
    ["app/nested/__pycache__/cached.pyc", Buffer.from("ignored app cache")],
    ["configs/工作区 config.jsonc", Buffer.from('{"enabled": true}\n')],
    [".env", Buffer.from("OPENAI_API_KEY=isolated-staging-test\n")],
    ["configs/workspace_inline.jsonc", readFileSync("configs/workspace_inline.jsonc")],
    ["configs/gateway.jsonc", Buffer.from("// 自定义发行 Gateway\n{}")],
    ["configs/workspace.jsonc", Buffer.from("// 自定义发行 Workspace\n{}")],
    ["configs/gateway_dev.jsonc", Buffer.from("开发专用")],
    ["configs/gateway_local.jsonc", Buffer.from("个人设置")],
    ["configs/workspace_dev.jsonc", readFileSync("configs/workspace_dev.jsonc")],
    ["configs/tests/workspace/default.jsonc", Buffer.from("测试模型配置")],
    ["configs/__pycache__/cached.pyc", Buffer.from("ignored config cache")],
    ["resources/模板目录/资源 文件.json", Buffer.from("资源 bytes")],
    ["resources/cache.pyc", Buffer.from("ignored resource bytecode")],
    ["resources/branding/icon-source.png", Buffer.from("原图")],
    ...icons.flatMap((name) => [
      [`resources/branding/${name}`, Buffer.from(`绿色 ${name}`)],
      [`resources/branding/insiders/${name}`, Buffer.from(`黄色 ${name}`)],
    ]),
    ["src/shared/realtime.js", Buffer.from("shared transport")],
    ["src/clients/shared/web-ui/attach/terminal/index.html", Buffer.from("terminal attach")],
    ["plugins/developer-tools/src/terminal/server/终端 server.js", Buffer.from("terminal")],
    ["plugins/developer-tools/src/terminal/server/__pycache__/cached.pyc", Buffer.from("ignored")],
    ["plugins/developer-tools/src/terminal/protocol/终端 protocol.proto", Buffer.from("terminal protocol")],
    ["plugins/developer-tools/src/terminal/shared/终端 shared.js", Buffer.from("terminal shared")],
    ["plugins/developer-tools/src/browser/server/browser server.js", Buffer.from("插件专属服务端")],
    ["src/clients/shared/web-ui/attach/browser/index.html", Buffer.from("browser attach")],
    ["src/clients/shared/web-ui/attach/browser/main.test.js", Buffer.from("attach test 不进入整包")],
    ["src/clients/shared/web-ui/attach/browser/main.js", Buffer.from("browser entry")],
    ["src/clients/shared/web-ui/attach/browser/browserInputEvents.js", Buffer.from("browser input")],
    ["plugins/developer-tools/src/browser/protocol/browser protocol.proto", Buffer.from("browser protocol")],
    ["plugins/developer-tools/src/protocol/shared protocol.proto", Buffer.from("shared protocol")],
    ["packages/ui/src/action-button/button.css", Buffer.from("attach action button")],
    ["node_modules/@xterm/xterm/css/xterm.css", Buffer.from("static asset 0")],
    ["node_modules/@xterm/xterm/lib/xterm.js", Buffer.from("static asset 1")],
    ["node_modules/@xterm/addon-fit/lib/addon-fit.js", Buffer.from("static asset 2")],
    ["node_modules/@xterm/addon-search/lib/addon-search.js", Buffer.from("static asset 3")],
    ["node_modules/@xterm/addon-unicode11/lib/addon-unicode11.js", Buffer.from("unicode11 addon")],
    ...["xterm", "addon-fit", "addon-search", "addon-unicode11"].map((name) =>
      [`node_modules/@xterm/${name}/LICENSE`, Buffer.from(`${name} license`)],
    ),
    ["src/clients/web/node_modules/@vscode/codicons/LICENSE", Buffer.from("codicon font license")],
    ["src/clients/web/node_modules/@vscode/codicons/LICENSE-CODE", Buffer.from("codicon code license")],
    ["src/clients/web/node_modules/@vscode/codicons/dist/codicon.css", Buffer.from("static asset 4")],
    ["src/clients/web/node_modules/@vscode/codicons/dist/codicon.ttf", Buffer.from("static asset 5")],
    ["pyproject.toml", Buffer.from("[project]\nname = 'fixture'\n")],
  ];
  mkdirSync(projectRoot, { recursive: true });
  for (const [relative, contents] of files) {
    const source = path.join(projectRoot, relative);
    mkdirSync(path.dirname(source), { recursive: true });
    writeFileSync(source, contents);
  }
  mkdirSync(applicationRoot, { recursive: true });
  const sourceBefore = snapshotFileTree(projectRoot);
  writeFileSync(path.join(directories.artifacts, "source-before.json"), `${JSON.stringify(sourceBefore, null, 2)}\n`, { flag: "wx" });

  copyApplicationSources(projectRoot, applicationRoot, { edition: productEdition(id) });

  const stagedFiles = snapshotFileTree(applicationRoot);
  const sourceAfter = snapshotFileTree(projectRoot);
  for (const [name, snapshot] of [["staged-files", stagedFiles], ["source-after", sourceAfter]]) {
    writeFileSync(path.join(directories.artifacts, `${name}.json`), `${JSON.stringify(snapshot, null, 2)}\n`, { flag: "wx" });
  }
  const expected = files
    .filter(([relative]) =>
      !relative.split("/").includes("__pycache__") && !relative.endsWith(".pyc") &&
      (!relative.startsWith("plugins/") || relative.endsWith("/browserStateStore.js") || relative.endsWith("/v1_json_to_v2_bcp.js")) && !relative.endsWith(".test.js") &&
      relative !== ".env" && !/(?:_dev|_local)\.jsonc$/.test(relative) && !relative.startsWith("configs/tests/") &&
      !relative.startsWith("resources/branding/"),
    )
    .concat(icons.map((name) => [`resources/branding/${name}`, Buffer.from(`${id === "insiders" ? "黄色" : "绿色"} ${name}`)]))
    .map(([relative, contents]) => ({
      path: relative === "packages/process-runtime/bindings/python/backyard_process_runtime.py"
        ? "backyard_process_runtime.py" : relative,
      contents: Buffer.from(contents).toString("base64"),
    }))
    .sort((left, right) => left.path.localeCompare(right.path));
  // ripgrep 由独立构建入口生成，不属于下面核对的源码复制清单。
  expect(stagedFiles.filter(({ path: relative }) => !relative.startsWith("out/native/ripgrep/"))).toEqual(expected);
  expect(sourceBefore).toEqual(sourceAfter);
  expect(
    stagedFiles.some(({ path: relative }) => relative.includes("__pycache__")),
  ).toBe(false);
});
