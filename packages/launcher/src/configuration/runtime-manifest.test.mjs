import { describe, expect, test } from "bun:test";
import Ajv2020 from "ajv/dist/2020.js";
import { readFileSync } from "node:fs";
import path from "node:path";

import {
  resolveNodeExecutable,
  resolveRuntimeManifest,
  validateRuntimeManifest,
} from "./runtime-manifest.mjs";

const runtimeManifestPath = path.resolve(
  "runtime-manifest-fixture",
  "runtime-manifest.json",
);
const runtimeDirectory = path.dirname(runtimeManifestPath);

const baseManifest = {
  schema_version: 1,
  distribution: "source-development",
  version: "test-version",
  python_executable: "../../runtime/python",
  application_root: "../..",
  config_resources: {
    gateway_inline: "../../configs/gateway_inline.jsonc",
    gateway_schema: "../../configs/gateway_schema.jsonc",
    workspace_inline: "../../configs/workspace_inline.jsonc",
    workspace_schema: "../../configs/workspace_schema.jsonc",
  },
  skill_resources: "../../resources/skills",
  bundled_plugins: [{ package_id: "backyard.developer-tools", package_version: "0.1.0", archive: "plugins/developer-tools.zip" }],
  web_assets: null,
  chromium_executable: null,
  node: {
    source: "launcher",
    executable: null,
  },
};

describe("runtime manifest", () => {
  test("校验 development manifest", () => {
    const manifest = validateRuntimeManifest(baseManifest);

    expect(manifest.distribution).toBe("source-development");
    expect(manifest.node.source).toBe("launcher");
  });

  test("相对资源以 manifest 目录解析", () => {
    const manifest = resolveRuntimeManifest(runtimeManifestPath, baseManifest);

    expect(manifest.pythonExecutable).toBe(
      path.resolve(runtimeDirectory, "../../runtime/python"),
    );
    expect(manifest.applicationRoot).toBe(path.resolve(runtimeDirectory, "../.."));
    expect(manifest.skillResources).toBe(
      path.resolve(runtimeDirectory, "../../resources/skills"),
    );
    expect(manifest.bundledPlugins[0].archive).toBe(path.resolve(runtimeDirectory, "plugins/developer-tools.zip"));
  });

  test("目录交付显式解析，拒绝目录与 ZIP 同时声明", () => {
    const entry = { package_id: "backyard.developer-tools", package_version: "0.1.0", directory: "plugins/developer-tools" };
    const input = { ...baseManifest, bundled_plugins: [entry] };
    const manifest = resolveRuntimeManifest(runtimeManifestPath, input);
    expect(manifest.bundledPlugins[0]).toEqual({ ...entry, directory: path.resolve(runtimeDirectory, entry.directory) });
    expect(() => validateRuntimeManifest({ ...input, bundled_plugins: [{ ...entry, archive: "plugin.zip" }] })).toThrow();
    const validate = new Ajv2020().compile(JSON.parse(readFileSync(new URL("../../runtime-manifest.schema.json", import.meta.url), "utf8")));
    expect(validate(input)).toBe(true);
    expect(validate({ ...input, bundled_plugins: [{ ...entry, archive: "plugin.zip" }] })).toBe(false);
  });

  test("拒绝未知 schema", () => {
    expect(() =>
      validateRuntimeManifest({ ...baseManifest, schema_version: 2 }),
    ).toThrow("不支持的 runtime manifest");
  });

  test("内置插件清单必须完整，空清单可显式用于隔离测试", () => {
    expect(validateRuntimeManifest({...baseManifest, bundled_plugins: []}).bundledPlugins).toEqual([]);
    for (const bundled_plugins of [undefined, null, {}, [{package_id: "probe"}], [{package_id: "probe", package_version: "1.0.0", archive: ""}]]) {
      expect(() => validateRuntimeManifest({...baseManifest, bundled_plugins})).toThrow();
    }
  });

  test("拒绝未声明的配置资源域", () => {
    expect(() =>
      validateRuntimeManifest({
        ...baseManifest,
        config_resources: {
          ...baseManifest.config_resources,
          legacy_combined: "../../configs/backyard.jsonc",
        },
      }),
    ).toThrow("包含未知字段");
  });

  test("npm 与 standalone 必须使用 bundled Node，source-* 保留 launcher Node", () => {
    for (const distribution of ["npm", "standalone"]) {
      expect(() => resolveRuntimeManifest(runtimeManifestPath, {
        ...baseManifest,
        distribution,
      })).toThrow("必须使用包内 bundled Node");
      const manifest = resolveRuntimeManifest(runtimeManifestPath, {
        ...baseManifest,
        distribution,
        node: { source: "bundled", executable: "node-runtime" },
      });
      expect(resolveNodeExecutable(manifest)).toBe(
        path.resolve(runtimeDirectory, "node-runtime"),
      );
    }
    expect(validateRuntimeManifest(baseManifest).node.source).toBe("launcher");
    expect(validateRuntimeManifest({ ...baseManifest, distribution: "source-installed" }).node.source).toBe("launcher");
  });

  test("JSON Schema 与发行物 Node 来源保持一致", () => {
    const schema = JSON.parse(readFileSync(
      new URL("../../runtime-manifest.schema.json", import.meta.url),
      "utf8",
    ));
    const validate = new Ajv2020().compile(schema);
    for (const distribution of ["source-development", "source-installed"]) {
      expect(validate({ ...baseManifest, distribution })).toBe(true);
    }
    for (const distribution of ["npm", "standalone"]) {
      expect(validate({
        ...baseManifest,
        distribution,
        node: { source: "bundled", executable: "runtime/node" },
      })).toBe(true);
      for (const node of [
        { source: "launcher", executable: null },
        { source: "bundled", executable: null },
        { source: "bundled", executable: " " },
      ]) {
        expect(validate({ ...baseManifest, distribution, node })).toBe(false);
      }
    }
  });

  test("standalone 使用 manifest 声明的 bundled Node", () => {
    const manifest = resolveRuntimeManifest(runtimeManifestPath, {
      ...baseManifest,
      distribution: "standalone",
      node: {
        source: "bundled",
        executable: "node-runtime",
      },
    });

    expect(resolveNodeExecutable(manifest)).toBe(
      path.resolve(runtimeDirectory, "node-runtime"),
    );
  });

});

test("桌面入口由发行 manifest 解析并与 schema 保持一致", () => {
  const input = { ...baseManifest, desktop_executable: "desktop/backyard.exe" };
  const schema = JSON.parse(readFileSync(new URL("../../runtime-manifest.schema.json", import.meta.url), "utf8"));
  const validate = new Ajv2020().compile(schema);
  expect(validate(input)).toBe(true);
  expect(resolveRuntimeManifest(runtimeManifestPath, input).desktopExecutable).toBe(path.resolve(runtimeDirectory, "desktop/backyard.exe"));
  expect(validateRuntimeManifest(baseManifest).desktopExecutable).toBeNull();
  expect(validate({ ...input, desktop_executable: "" })).toBe(false);
  expect(() => validateRuntimeManifest({ ...input, desktop_executable: "" })).toThrow();
});
