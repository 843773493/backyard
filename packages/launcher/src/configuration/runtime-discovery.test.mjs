import { describe, expect, test } from "bun:test";
import path from "node:path";

import {
  discoverRuntimeManifestPath,
  runtimePackageName,
} from "./runtime-discovery.mjs";

const fixtureRoot = path.resolve(
  "out/tests/packages/launcher/src/configuration/runtime-discovery/workspace/项目 清单",
);
const explicitManifestPath = path.join(
  fixtureRoot,
  "backyard-ai",
  "runtime-manifest.json",
);
describe("runtime discovery", () => {
  test("使用显式运行时代清单", () => {
    const resolved = discoverRuntimeManifestPath({
      environment: {
        BACKYARD_RUNTIME_MANIFEST: explicitManifestPath,
      },
    });

    expect(resolved).toBe(explicitManifestPath);
  });

  test("Linux x64 选择组织平台包", () => {
    expect(runtimePackageName("linux", "x64")).toBe(
      "@backyard/runtime-linux-x64",
    );
  });

  test("Windows x64 选择组织平台包", () => {
    expect(runtimePackageName("win32", "x64")).toBe(
      "@backyard/runtime-windows-x64",
    );
  });

  test("缺少显式或已准备的运行时代时明确报错", () => {
    expect(() => discoverRuntimeManifestPath({ environment: {} })).toThrow("缺少 Backyard 运行时代清单");
  });
});
