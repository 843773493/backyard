import { describe, expect, test } from "bun:test";
import path from "node:path";

import {
  defaultBackyardHome,
  initializeUserConfiguration,
  verifyUpgrade,
} from "./config-bootstrap.mjs";

const fixtureRoot = path.resolve(
  "out/tests/packages/launcher/src/config-bootstrap/workspace/配置 用户目录",
);
const fixtureUserHome = path.join(fixtureRoot, "home");
const fixtureBackyardHome = path.join(fixtureRoot, "backyards");
const fixtureApplicationRoot = path.join(fixtureRoot, "application");
const fixturePythonExecutable = path.join(fixtureRoot, "runtime", "python");
const fixtureSourceRoot = path.join(fixtureRoot, "source");
const fixtureSourcePython = path.join(fixtureSourceRoot, ".venv", "bin", "python");

describe("config bootstrap", () => {
  test("候选使用自身 Python 预检安装 Home，允许可迁移的数据，阻止部分预检和无效回执", async () => {
    const runtime = {
      distribution: "standalone", pythonExecutable: fixturePythonExecutable,
      applicationRoot: fixtureApplicationRoot, node: { source: "bundled", executable: "/target/node" },
      bundledPlugins: [],
    };
    const preview = (report) => verifyUpgrade(runtime, fixtureBackyardHome, {}, async (command, options) => {
      expect(command).toEqual([fixturePythonExecutable, "-m", "configs.backyard", "migrate", "--preview", "--package-defaults", "--bundled-plugins", "[]"]);
      expect(options.env.BACKYARD_HOME).toBe(fixtureBackyardHome);
      expect(options.cwd).toBe(fixtureApplicationRoot);
      return { stdout: JSON.stringify(report) };
    });
    const plan = { action: "migrate", read_only: true, upgrade_required: true, upgrades: { credentials: {} } };
    await preview(plan);
    await preview({ ...plan, upgrade_required: false, upgrades: {} });
    await expect(preview({ ...plan, upgrades: { recovery: {} } })).rejects.toThrow("尚未结算");
    await expect(preview({ ...plan, read_only: false })).rejects.toThrow("预检结果");
    await expect(preview({ ...plan, upgrades: {} })).rejects.toThrow("预检结果");
    await expect(verifyUpgrade(runtime, fixtureBackyardHome, {}, async () => {
      throw Object.assign(new Error("failed"), { code: 1, stderr: "凭据用途冲突" });
    })).rejects.toThrow("凭据用途冲突");
  });

  test("开发与正式发行使用隔离 home", () => {
    expect(defaultBackyardHome("source-development", fixtureUserHome)).toBe(
      path.join(fixtureUserHome, ".backyard-dev"),
    );
    expect(defaultBackyardHome("npm", fixtureUserHome)).toBe(
      path.join(fixtureUserHome, ".backyard"),
    );
    expect(defaultBackyardHome("standalone", fixtureUserHome)).toBe(defaultBackyardHome("npm", fixtureUserHome));
  });

  test("使用 manifest Python 执行缺失初始化", async () => {
    const calls = [];
    const runtime = {
      distribution: "npm",
      pythonExecutable: fixturePythonExecutable, node: {source: "bundled", executable: "/target/node"},
      bundledPlugins: [{package_id: "backyard.developer-tools", package_version: "0.1.0", archive: "/target/developer-tools.zip"}],
      applicationRoot: fixtureApplicationRoot,
    };
    const result = await initializeUserConfiguration({
      runtime,
      environment: {
        BACKYARD_HOME: fixtureBackyardHome,
        PYTHONIOENCODING: "ascii",
        BACKYARD_INSTALL_DEVELOPMENT_ASSETS: "1",
        BACKYARD_ENABLE_GATEWAY_E2E_WORKSPACE: "1",
      },
      async captureCommand([command, ...args], options) {
        calls.push({ command, args, options });
        return {
          stdout: '{"created":true}\n',
          stderr: "",
        };
      },
    });

    expect(calls[0].command).toBe(fixturePythonExecutable);
    expect(calls[0].args).toEqual(["-m", "configs.backyard", "--bundled-plugins", JSON.stringify(runtime.bundledPlugins)]);
    expect(calls[0].options.env.BACKYARD_NODE_BIN).toBe("/target/node");
    expect(calls[0].options.cwd).toBe(fixtureApplicationRoot);
    expect(calls[0].options.processRuntimeRoot).toBe(fixtureApplicationRoot);
    expect(calls[0].options.env.BACKYARD_HOME).toBe(fixtureBackyardHome);
    expect(calls[0].options.env.PYTHONIOENCODING).toBe("utf-8");
    expect(calls[0].options.env.BACKYARD_INSTALL_DEVELOPMENT_ASSETS).toBe("1");
    expect(calls[0].options.env.BACKYARD_ENABLE_GATEWAY_E2E_WORKSPACE).toBe("1");
    expect(result.output).toContain('"created":true');
  });

  test("源码开发与安装发行使用相同初始化命令", async () => {
    const calls = [];
    await initializeUserConfiguration({
      runtime: {
        distribution: "source-development",
        pythonExecutable: fixtureSourcePython, node: {source: "launcher", executable: null}, bundledPlugins: [],
        applicationRoot: fixtureSourceRoot,
      },
      environment: {
        BACKYARD_INSTALL_DEVELOPMENT_ASSETS: "1",
        BACKYARD_ENABLE_GATEWAY_E2E_WORKSPACE: "1",
      },
      async captureCommand([command, ...args], options) {
        calls.push({ command, args, options });
        return { stdout: "", stderr: "" };
      },
    });

    expect(calls[0].options.env.BACKYARD_INSTALL_DEVELOPMENT_ASSETS).toBe("1");
    expect(calls[0].options.env.BACKYARD_ENABLE_GATEWAY_E2E_WORKSPACE).toBe("1");
    expect(calls[0].args).toEqual(["-m", "configs.backyard", "--bundled-plugins", "[]"]);
  });

  test("内置 Python 初始化失败不会静默继续", async () => {
    await expect(initializeUserConfiguration({
      runtime: {
        distribution: "npm",
        pythonExecutable: fixturePythonExecutable, node: {source: "launcher", executable: null}, bundledPlugins: [],
        applicationRoot: fixtureApplicationRoot,
      },
      environment: {},
      async captureCommand() {
        throw Object.assign(new Error("命令失败"), { code: 2, stderr: "invalid config" });
      },
    })).rejects.toThrow("invalid config");
  });

  for (const code of ["ENOENT", "EACCES", "ETIMEDOUT"]) {
    test(`内置 Python 启动失败保留${code}原始原因`, async () => {
      const failure = Object.assign(new Error(`spawn ${code}`), {
        code, path: fixturePythonExecutable, syscall: "spawn",
      });
      let observed;
      try {
        await initializeUserConfiguration({
          runtime: {
            distribution: "npm",
            pythonExecutable: fixturePythonExecutable, node: {source: "launcher", executable: null}, bundledPlugins: [],
            applicationRoot: fixtureApplicationRoot,
          },
          environment: { BACKYARD_HOME: fixtureBackyardHome },
          async captureCommand() {
            throw failure;
          },
        });
      } catch (error) {
        observed = error;
      }
      expect(observed).toBeInstanceOf(Error);
      expect(observed.message).toBe(
        `启动内置 Python 配置初始化失败: ${fixturePythonExecutable}: ${failure.message}`,
      );
      expect(observed.cause).toBe(failure);
    });
  }

  test("显式 force 参数传给配置生成器", async () => {
    const calls = [];
    await initializeUserConfiguration({
      runtime: {
        distribution: "npm",
        pythonExecutable: fixturePythonExecutable, node: {source: "launcher", executable: null}, bundledPlugins: [],
        applicationRoot: fixtureSourceRoot,
      },
      environment: {},
      args: ["--force"],
      processRuntimeRoot: fixtureApplicationRoot,
      async captureCommand([command, ...args], options) {
        calls.push({ command, args, options });
        return { stdout: "", stderr: "" };
      },
    });

    expect(calls[0].options.cwd).toBe(fixtureSourceRoot);
    expect(calls[0].options.processRuntimeRoot).toBe(fixtureApplicationRoot);
    expect(calls[0].args).toEqual([
      "-m",
      "configs.backyard",
      "--force", "--bundled-plugins", "[]",
    ]);
  });
});
