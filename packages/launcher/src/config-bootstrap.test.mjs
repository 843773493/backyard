import { describe, expect, test } from "bun:test";
import path from "node:path";

import {
  defaultBoxteamHome,
  initializeUserConfiguration,
} from "./config-bootstrap.mjs";

const fixtureRoot = path.resolve(
  "out/tests/packages/launcher/src/config-bootstrap/workspace/配置 用户目录",
);
const fixtureUserHome = path.join(fixtureRoot, "home");
const fixtureBoxteamHome = path.join(fixtureRoot, "boxteams");
const fixtureApplicationRoot = path.join(fixtureRoot, "application");
const fixturePythonExecutable = path.join(fixtureRoot, "runtime", "python");
const fixtureSourceRoot = path.join(fixtureRoot, "source");
const fixtureSourcePython = path.join(fixtureSourceRoot, ".venv", "bin", "python");

describe("config bootstrap", () => {
  test("开发与正式发行使用隔离 home", () => {
    expect(defaultBoxteamHome("source-development", fixtureUserHome)).toBe(
      path.join(fixtureUserHome, ".boxteams-dev"),
    );
    expect(defaultBoxteamHome("npm", fixtureUserHome)).toBe(
      path.join(fixtureUserHome, ".boxteams"),
    );
    expect(defaultBoxteamHome("standalone", fixtureUserHome)).toBe(defaultBoxteamHome("npm", fixtureUserHome));
  });

  test("使用 manifest Python 执行缺失初始化", async () => {
    const calls = [];
    const runtime = {
      distribution: "npm",
      pythonExecutable: fixturePythonExecutable, node: {source: "bundled", executable: "/target/node"},
      bundledPlugins: [{package_id: "boxteam.developer-tools", package_version: "0.1.0", archive: "/target/developer-tools.zip"}],
      applicationRoot: fixtureApplicationRoot,
    };
    const result = await initializeUserConfiguration({
      runtime,
      environment: {
        BOXTEAM_HOME: fixtureBoxteamHome,
        PYTHONIOENCODING: "ascii",
        BOXTEAM_INSTALL_DEVELOPMENT_ASSETS: "1",
        BOXTEAM_ENABLE_GATEWAY_E2E_WORKSPACE: "1",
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
    expect(calls[0].args).toEqual(["-m", "configs.boxteam", "--bundled-plugins", JSON.stringify(runtime.bundledPlugins)]);
    expect(calls[0].options.env.BOXTEAM_NODE_BIN).toBe("/target/node");
    expect(calls[0].options.cwd).toBe(fixtureApplicationRoot);
    expect(calls[0].options.processRuntimeRoot).toBe(fixtureApplicationRoot);
    expect(calls[0].options.env.BOXTEAM_HOME).toBe(fixtureBoxteamHome);
    expect(calls[0].options.env.PYTHONIOENCODING).toBe("utf-8");
    expect(calls[0].options.env.BOXTEAM_INSTALL_DEVELOPMENT_ASSETS).toBe("1");
    expect(calls[0].options.env.BOXTEAM_ENABLE_GATEWAY_E2E_WORKSPACE).toBe("1");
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
        BOXTEAM_INSTALL_DEVELOPMENT_ASSETS: "1",
        BOXTEAM_ENABLE_GATEWAY_E2E_WORKSPACE: "1",
      },
      async captureCommand([command, ...args], options) {
        calls.push({ command, args, options });
        return { stdout: "", stderr: "" };
      },
    });

    expect(calls[0].options.env.BOXTEAM_INSTALL_DEVELOPMENT_ASSETS).toBe("1");
    expect(calls[0].options.env.BOXTEAM_ENABLE_GATEWAY_E2E_WORKSPACE).toBe("1");
    expect(calls[0].args).toEqual(["-m", "configs.boxteam", "--bundled-plugins", "[]"]);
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
          environment: { BOXTEAM_HOME: fixtureBoxteamHome },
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
      "configs.boxteam",
      "--force", "--bundled-plugins", "[]",
    ]);
  });
});
