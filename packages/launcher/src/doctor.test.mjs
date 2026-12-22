import { describe, expect, test } from "bun:test";
import { execFileSync } from "node:child_process";
import path from "node:path";

const doctorModule = new URL("./doctor.mjs", import.meta.url).href;
const node = Bun.which("node");
if (!node) throw new Error("Launcher 诊断测试需要目标 Node");

function runDoctor(runtime, home) {
  // 发行入口在 Node 中执行；子进程流语义也由同一运行时交付。
  const script = `
    import { buildDoctorReport } from ${JSON.stringify(doctorModule)};
    const [runtime, backyardHome] = process.argv.slice(1);
    const report = await buildDoctorReport({ runtime: JSON.parse(runtime), backyardHome });
    process.stdout.write(JSON.stringify(report));
  `;
  return JSON.parse(execFileSync(node, ["--input-type=module", "-e", script, JSON.stringify(runtime), home], {
    encoding: "utf8", timeout: 5000, stdio: ["ignore", "pipe", "pipe"],
  }));
}

function doctorRuntime(nodeExecutable) {
  return {
    distribution: "npm",
    version: "test-version",
    manifestPath: path.resolve("runtime-manifest-fixture/runtime-manifest.json"),
    runtimeRoot: path.resolve("runtime-manifest-fixture"),
    applicationRoot: process.cwd(),
    pythonExecutable: path.resolve("runtime-manifest-fixture/python"),
    node: { source: "bundled", executable: nodeExecutable },
    nodeExecutable,
    webAssets: null,
    chromiumExecutable: null,
  };
}

describe("doctor Node 诊断", () => {
  test("执行 manifest 解析出的 Node --version", () => {
    const report = runDoctor(
      doctorRuntime(node), path.resolve("out/tests/packages/launcher/src/doctor/workspace/home"),
    );

    expect(report.node.version).toBe(
      execFileSync(node, ["--version"], { encoding: "utf8" }).trim(),
    );
    expect(report.node.executable).toBe(node);
  });

  test("manifest Node 无法运行时明确失败，不回报 Launcher 版本", () => {
    const missingNode = path.resolve("out/tests/packages/launcher/src/doctor/workspace/missing-node");

    expect(() => runDoctor(
      doctorRuntime(missingNode), path.resolve("out/tests/packages/launcher/src/doctor/workspace/missing-home"),
    )).toThrow(missingNode);
  });
});
