import { expect, test } from "bun:test";
import { randomUUID } from "node:crypto";
import { existsSync, mkdirSync, readFileSync, writeFileSync } from "node:fs";
import path from "node:path";
import { build } from "esbuild";

const python = path.resolve(".venv/bin/python");
const output = path.resolve("out/tests/packaging/installers/windows-apply-update");

test.skipIf(process.platform === "win32" || !existsSync(python))(
  "在线更新预检允许受支持的升级，停写后复核并拒绝未知来源",
  async () => {
    const runId = randomUUID();
    const workspace = path.join(output, "workspace", runId);
    const artifacts = path.join(output, "artifacts", runId);
    const root = path.join(workspace, "BoxTeam");
    const boxteamHome = path.join(workspace, "Home");
    const updates = path.join(root, ".boxteam-updates");
    const id = randomUUID();
    const runRoot = path.join(updates, id);
    const incoming = path.join(root, ".boxteam-incoming", "runtime");
    const installed = path.join(root, "runtime");
    const application = path.join(incoming, "application");
    const active = path.join(updates, "active.json");
    const source = path.join(boxteamHome, "source.json");
    const worker = path.join(workspace, "update-worker.mjs");
    const from = "{" + randomUUID() + "}";
    function write(file, body, mode) {
      mkdirSync(path.dirname(file), { recursive: true });
      writeFileSync(file, body, { mode });
    }
    write(path.join(runRoot, "receipt-plan.json"), JSON.stringify({
      id, boxteamHome, from, sourceVersion: "1.2.3", to: "1.2.4",
      sequence: 2, indexDigest: "a".repeat(64), expiresAt: Date.now() + 60_000,
    }));
    write(path.join(installed, ".boxteam-components.ini"),
      `[installation]\ntarget=windows-x64\nprotocol=1\nversion=1.2.3\ncommit=${"a".repeat(40)}\ngeneration=${from}\n`);
    write(path.join(installed, ".boxteam-update-trust.json"), JSON.stringify({
      channel: "test", protocol: 1, public_key: "unused", base_url: "https://example.test/",
    }));
    write(path.join(boxteamHome, "state", "launcher.lock"), JSON.stringify({
      pid: 123, version: "1.2.3", manifest_path: path.join(installed, "runtime-manifest.json"),
    }));
    write(path.join(installed, "python", "Lib", "site-packages", "preview_owner.py"),
      'raise RuntimeError("误用了旧依赖")\n');
    write(path.join(incoming, "python", "Lib", "site-packages", "preview_owner.py"),
      'component = "candidate"\n');
    write(path.join(incoming, "runtime-manifest.json"), 'candidate-runtime');
    write(path.join(installed, "python", "python.exe"), '#!/bin/sh\nexit 98\n', 0o700);
    write(path.join(incoming, "python", "python.exe"), '#!/bin/sh\nexec "$BOXTEAM_TEST_PYTHON" "$@"\n', 0o700);
    write(path.join(application, "configs", "cli.py"), `
import json
import os
from pathlib import Path
import sys
from preview_owner import component

def main():
    assert component == "candidate"
    assert sys.argv[1:] == ["migrate", "--preview", "--project-root", str(Path.cwd())]
    manifest = Path(os.environ["BOXTEAM_RUNTIME_MANIFEST"])
    assert manifest == Path.cwd().parent / "runtime-manifest.json" and manifest.read_text() == "candidate-runtime"
    source = json.loads((Path(os.environ["BOXTEAM_HOME"]) / "source.json").read_text())
    if source == "unknown":
        raise ValueError("来源版本未知，保留原件")
    print(json.dumps({"read_only": True, "upgrade_required": source == "old"}))
`);
    await build({ entryPoints: ["packaging/installers/windows-apply-update.mjs"], outfile: worker,
      bundle: true, platform: "node", format: "esm", target: "node22",
      banner: { js: "import { createRequire as createNativeRequire } from 'node:module'; const require = createNativeRequire(import.meta.url);" } });

    function run(label, phase) {
      const cmd = [process.execPath, worker, "--worker", phase, root, runRoot];
      const result = Bun.spawnSync(cmd, { env: { ...process.env, BOXTEAM_TEST_PYTHON: python }, timeout: 15_000 });
      const stdout = result.stdout.toString();
      const stderr = result.stderr.toString();
      write(path.join(artifacts, label + ".json"), JSON.stringify({ cmd, exitCode: result.exitCode, stdout, stderr }));
      return { status: result.exitCode, stdout, stderr };
    }
    write(source, '"unknown"');
    const rejected = run("unknown-before-stop", "accept");
    expect(rejected.status).not.toBe(0);
    expect(rejected.stderr).toContain("来源版本未知");
    expect(existsSync(active)).toBe(false);
    expect(existsSync(path.join(updates, "accepted.json"))).toBe(false);
    expect(readFileSync(source, "utf8")).toBe('"unknown"');

    write(source, '"old"');
    expect(run("supported-before-stop", "accept").status).toBe(0);
    expect(JSON.parse(readFileSync(active, "utf8")).id).toBe(id);
    expect(run("migration-after-stop", "before-trial")).toEqual({ status: 0, stdout: "migration", stderr: "" });
    expect(readFileSync(source, "utf8")).toBe('"old"');

    write(source, '"current"');
    expect(run("compatible-after-stop", "before-trial")).toEqual({ status: 0, stdout: "compatible", stderr: "" });
    write(source, '"unknown"');
    expect(run("unknown-after-stop", "before-trial").status).not.toBe(0);
    expect(JSON.parse(readFileSync(active, "utf8")).id).toBe(id);
  },
  80_000,
);
