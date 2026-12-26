import assert from "node:assert/strict";
import { randomUUID } from "node:crypto";
import { mkdir, readFile, readdir, symlink, writeFile } from "node:fs/promises";
import path from "node:path";
import { test } from "node:test";
import { fileURLToPath } from "node:url";
import { TestRunContext } from "../../../harness/js/run-context.mjs";
import { pluginWorkspace } from "@backyard/plugin-sdk/workspace";

test("插件目录随工作区与实例核实，拒绝跨代、身份错误和越界链接，不预建私有目录", async () => {
  const context = TestRunContext.fromTestFile(fileURLToPath(import.meta.url));
  const previous = process.env.BACKYARD_PLUGIN_WORKSPACE;
  async function prepare(plugin_id) {
    const workspace_id = randomUUID();
    const root = path.join(context.workspaceRoot, workspace_id);
    const metadata = path.join(root, ".bkyd");
    await mkdir(metadata, { recursive: true });
    const identity_file = path.join(metadata, "workspace-identity.json");
    await writeFile(identity_file, JSON.stringify({ workspace_id }));
    const identity = { workspace_id, instance_id: randomUUID(), plugin_id, instance_scope: "workspace" };
    const state_dir = path.join(metadata, plugin_id + "-manager");
    return { identity, paths: { workspace_id, instance_id: identity.instance_id, plugin_id, workspace_root: root, identity_file, state_dir } };
  }
  function open({ identity, paths }) {
    process.env.BACKYARD_PLUGIN_WORKSPACE = JSON.stringify(paths);
    return pluginWorkspace(identity);
  }
  try {
    const [a, b] = await Promise.all([prepare("terminal"), prepare("browser")]);
    const [first, second] = await Promise.all([open(a), open(b)]);
    assert.equal(first.stateDir, a.paths.state_dir);
    assert.equal(second.stateDir, b.paths.state_dir);
    assert.deepEqual(await readdir(path.dirname(first.stateDir)), ["workspace-identity.json"]);
    await assert.rejects(open({ ...a, identity: { ...a.identity, instance_scope: "gateway" } }), /未获配/);
    await assert.rejects(open({ ...a, identity: { ...a.identity, instance_id: randomUUID() } }), /绑定不一致/);
    await assert.rejects(open({ ...a, paths: { ...a.paths, state_dir: b.paths.state_dir } }), /超出/);
    await assert.rejects(open({ ...a, paths: { ...a.paths, state_dir: "" } }), /绝对路径/);
    await assert.rejects(open({ ...a, paths: { ...a.paths, workspace_root: b.paths.workspace_root,
      state_dir: b.paths.state_dir, identity_file: b.paths.identity_file } }), /权威身份文件不一致/);
    await symlink(second.workspaceRoot, first.stateDir, process.platform === "win32" ? "junction" : "dir");
    await assert.rejects(open(a), /链接越界/);
    assert.deepEqual(JSON.parse(await readFile(second.identityFile, "utf8")), { workspace_id: b.identity.workspace_id });
    assert.deepEqual(await readdir(second.workspaceRoot), [".bkyd"]);
  } finally {
    if (previous === undefined) delete process.env.BACKYARD_PLUGIN_WORKSPACE;
    else process.env.BACKYARD_PLUGIN_WORKSPACE = previous;
  }
});
