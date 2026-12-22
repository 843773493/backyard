import { generateKeyPairSync, sign } from "node:crypto";
import { sha256 } from "../../packages/launcher/src/configuration/component-manifest.mjs";
import { execFileSync } from "node:child_process";
import { mkdirSync, readFileSync, writeFileSync } from "node:fs";
import path from "node:path";
import { randomUUID } from "node:crypto";

import { expect, test } from "bun:test";

import {
  runReleaseInstall,
  verifyInstalledRelease,
} from "./install-release.mjs";

const fixtureRunRoot = path.resolve(
  "out/tests/scripts/install/windows-npm-execution/workspace",
  randomUUID(),
);
const packageVersion = "1.2.3";

function createInstalledReleaseFixture(caseName) {
  const fixtureRoot = path.join(fixtureRunRoot, caseName, "发行安装 工作区");
  const globalRoot = path.join(fixtureRoot, "npm 全局目录", "node_modules");
  const launcherRoot = path.join(globalRoot, "backyard-ai");
  const runtimeRoot = path.join(globalRoot, "@backyard", "runtime-windows-x64");
  mkdirSync(path.join(launcherRoot, "bin"), { recursive: true });
  mkdirSync(runtimeRoot, { recursive: true });
  writeFileSync(
    path.join(launcherRoot, "package.json"),
    JSON.stringify({ name: "backyard-ai", version: packageVersion }),
  );
  writeFileSync(path.join(launcherRoot, "bin", "bkyd.mjs"), "");
  writeFileSync(
    path.join(runtimeRoot, "package.json"),
    JSON.stringify({ name: "@backyard/runtime-windows-x64", version: packageVersion }),
  );
  const digest = "a".repeat(64);
  const payload = Buffer.from(JSON.stringify({
    protocol: 1, product: "runtime", target: "windows-npm-x64", os: "win32", arch: "x64", abi: "msvc",
    version: packageVersion, commit: digest.slice(0, 40),
    components: [{ id: "node", layout: 1, paths: ["node"], content_sha256: digest, content_bytes: 1,
      archive: `components/${digest}.tar.gz`, archive_sha256: digest, archive_bytes: 1 }],
  }));
  const { publicKey, privateKey } = generateKeyPairSync("ed25519");
  const envelope = JSON.stringify({ payload: payload.toString("base64"), signature: sign(null, payload, privateKey).toString("base64") });
  writeFileSync(path.join(runtimeRoot, "manifest.signed.json"), envelope);
  writeFileSync(path.join(runtimeRoot, "component-release.json"), JSON.stringify({
    target: "windows-npm-x64", version: packageVersion, manifest_sha256: sha256(envelope),
    public_key: publicKey.export({ format: "pem", type: "spki" }),
  }));
  const componentRoot = path.join(globalRoot, "@backyard", "runtime-windows-x64-node");
  mkdirSync(componentRoot, { recursive: true });
  writeFileSync(path.join(componentRoot, "component.tar.gz"), "fake archive");
  writeFileSync(path.join(componentRoot, "package.json"), JSON.stringify({ exports: { "./component.tar.gz": "./component.tar.gz" } }));
  return { fixtureRoot, globalRoot };
}

function simulateWindowsNpmInvocation({ fixtureRoot, globalRoot }) {
  const launcherTarball = path.join(fixtureRoot, "backyard release.tgz");
  const runtimeTarball = path.join(fixtureRoot, "runtime & assets.tgz");
  writeFileSync(launcherTarball, "launcher");
  writeFileSync(runtimeTarball, "runtime");
  writeFileSync(path.join(fixtureRoot, "npm.cmd"), "@echo off\r\n");
  const source = `
    import childProcess from "node:child_process";
    import { syncBuiltinESMExports } from "node:module";
    const [
      moduleUrl,
      installRoot,
      workingDirectory,
      installPrefix,
      launcherTarball,
      runtimeTarball,
    ] = JSON.parse(process.argv[1]);
    // 原生锁依赖按宿主加载；这里只模拟 Windows 的命令解析。
    await import("@lickle/lock");
    Object.defineProperty(process, "platform", { value: "win32" });
    process.env.PATHEXT = ".cmd";
    const environment = { ...process.env, PATH: workingDirectory };
    const calls = [];
    childProcess.spawnSync = (command, args, options) => {
      calls.push({
        command,
        args,
        windowsVerbatimArguments: options.windowsVerbatimArguments,
      });
      return {
        status: 0,
        stdout: args.some((argument) => argument.includes("root"))
          ? installRoot
          : "",
        stderr: "",
      };
    };
    syncBuiltinESMExports();
    const { runReleaseInstall, verifyInstalledRelease } = await import(moduleUrl);
    runReleaseInstall({
      command: "npm",
      args: [
        "install",
        "--global",
        "--prefix",
        installPrefix,
        launcherTarball,
        runtimeTarball,
      ],
      cwd: workingDirectory,
      environment,
    });
    verifyInstalledRelease({
      command: {
        command: "npm",
        prefix: installPrefix,
        targetPlatform: "windows-x64",
        version: "${packageVersion}",
      },
      cwd: workingDirectory,
      environment,
    });
    console.log(JSON.stringify(calls));
  `;
  const output = execFileSync(
    process.execPath,
    [
      "--input-type=module",
      "--eval",
      source,
      JSON.stringify([
        new URL("./install-release.mjs", import.meta.url).href,
        globalRoot,
        fixtureRoot,
        path.join(fixtureRoot, "prefix with spaces & symbols"),
        launcherTarball,
        runtimeTarball,
      ]),
    ],
    { encoding: "utf8", timeout: 5000 },
  );
  return {
    calls: JSON.parse(output),
    installPrefix: path.join(fixtureRoot, "prefix with spaces & symbols"),
    launcherTarball,
    runtimeTarball,
  };
}

test("Windows install 和 root 核验都经 cross-spawn 转义 cmd 参数", () => {
  const fixture = createInstalledReleaseFixture("simulated-windows");
  const { calls, installPrefix, launcherTarball, runtimeTarball } =
    simulateWindowsNpmInvocation(fixture);
  const escapeWindowsArgument = (value) =>
    value.replaceAll("&", "^&").replaceAll(" ", "^ ");

  expect(calls).toHaveLength(2);
  for (const call of calls) {
    expect(call.command.toLowerCase()).toMatch(/(?:^|\\)cmd\.exe$/);
    expect(call.args.slice(0, 3)).toEqual(["/d", "/s", "/c"]);
    expect(call.windowsVerbatimArguments).toBe(true);
  }
  expect(calls[0].args[3]).toContain('npm ^"install^"');
  expect(calls[0].args[3]).toContain(escapeWindowsArgument(installPrefix));
  expect(calls[0].args[3]).toContain(escapeWindowsArgument(launcherTarball));
  expect(calls[0].args[3]).toContain(escapeWindowsArgument(runtimeTarball));
  expect(calls[1].args[3]).toContain('npm ^"root^" ^"--global^"');
  expect(calls[1].args[3]).toContain(escapeWindowsArgument(installPrefix));
});

if (process.platform === "win32") {
  test("Windows 原生 npm.cmd shim 可完成安装与安装后目录核验", () => {
    const { fixtureRoot, globalRoot } = createInstalledReleaseFixture(
      "native-windows",
    );
    const installPrefix = path.join(fixtureRoot, "prefix with spaces & symbols");
    const markerPath = path.join(fixtureRoot, "npm-calls.txt");
    const commandPath = path.join(fixtureRoot, "npm.cmd");
    const launcherTarball = path.join(fixtureRoot, "backyard release.tgz");
    const runtimeTarball = path.join(fixtureRoot, "runtime & assets.tgz");
    writeFileSync(launcherTarball, "launcher");
    writeFileSync(runtimeTarball, "runtime");
    const environment = {
      ...process.env,
      PATH: `${fixtureRoot}${path.delimiter}${process.env.PATH ?? ""}`,
      BACKYARD_NPM_TEST_ROOT: globalRoot,
      BACKYARD_NPM_TEST_CALLS: markerPath,
    };
    writeFileSync(
      commandPath,
      [
        "@echo off",
        'if "%~1"=="root" (',
        '  >>"%BACKYARD_NPM_TEST_CALLS%" echo root:"%~4"',
        "  echo %BACKYARD_NPM_TEST_ROOT%",
        "  exit /b 0",
        ")",
        'if "%~1"=="install" (',
        '  >>"%BACKYARD_NPM_TEST_CALLS%" echo install:"%~4"',
        '  >>"%BACKYARD_NPM_TEST_CALLS%" echo launcher:"%~5"',
        '  >>"%BACKYARD_NPM_TEST_CALLS%" echo runtime:"%~6"',
        "  exit /b 0",
        ")",
        "exit /b 17",
        "",
      ].join("\r\n"),
    );

    runReleaseInstall({
      command: "npm",
      args: [
        "install",
        "--global",
        "--prefix",
        installPrefix,
        launcherTarball,
        runtimeTarball,
      ],
      cwd: fixtureRoot,
      environment,
    });
    verifyInstalledRelease({
      command: {
        command: "npm",
        prefix: installPrefix,
        targetPlatform: "windows-x64",
        version: packageVersion,
      },
      cwd: fixtureRoot,
      environment,
    });

    expect(readFileSync(markerPath, "utf8")).toBe(
      `install:"${installPrefix}"\r\n` +
        `launcher:"${launcherTarball}"\r\n` +
        `runtime:"${runtimeTarball}"\r\n` +
        `root:"${installPrefix}"\r\n`,
    );
  });
}
