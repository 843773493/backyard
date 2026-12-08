import { parseArgs } from "node:util";
import path from "node:path";
import { artifactDirectory, repositoryContext, requireManaged, withPoolLock } from "./worktree/repository.mjs";
import { copyLocalConfiguration, loadWorktreeSettings, setupWorktree } from "./worktree/configuration.mjs";
import { archiveWorktree, createWorktree, inventory } from "./worktree/lifecycle.mjs";
import { readSyncFiles, synchronize } from "./worktree/synchronization.mjs";

export async function main(args = process.argv.slice(2), cwd = process.cwd()) {
  const { values, positionals } = parseArgs({ args, allowPositionals: true, options: {
    "no-setup": { type: "boolean" }, scopes: { type: "string" }, "checked-references": { type: "boolean" },
    ref: { type: "string" }, "files-from": { type: "string" },
  } });
  const [command, ...rest] = positionals;
  if (!command || command === "help") return { usage: [
    "create dev|release <base-ref> [--no-setup] [--scopes=python,root,web,workbench]",
    "create experiment <base-ref> <task> [--no-setup]", "setup <dev|path> [--scopes=...]",
    "sync <dev|release|path> --ref <ref>", "sync <dev|path> <file...>", "sync <dev|path> --files-from <json-file>",
    "list", "artifact <task>", "archive <dev|release|path> <task> --checked-references",
  ] };
  const options = { create: ["no-setup", "scopes"], setup: ["scopes"], sync: ["ref", "files-from"],
    archive: ["checked-references"], list: [], artifact: [] };
  if (!Object.hasOwn(options, command)) throw new Error(`未知 worktree 命令: ${command}`);
  for (const option of Object.keys(values)) {
    if (!options[command].includes(option)) throw new Error(`${command} 不接受选项 --${option}`);
  }
  if (command === "sync" && [values.ref !== undefined, values["files-from"] !== undefined, rest.length > 1].filter(Boolean).length > 1) {
    throw new Error("sync 的 --ref、--files-from 和文件参数不能混用");
  }
  const context = repositoryContext(cwd);
  if (command === "list") { if (rest.length) throw new Error("list 不接受路径"); return inventory(context); }
  if (command === "artifact") { if (rest.length !== 1) throw new Error("artifact 需要任务名"); return { artifacts: artifactDirectory(context, rest[0]) }; }
  return withPoolLock(context, () => {
    let settings, scopes;
    if (command === "create" || command === "setup") {
      settings = loadWorktreeSettings(context.root);
      scopes = values.scopes === undefined ? settings.setup_scopes : values.scopes.split(",").filter(Boolean);
      if (scopes.some((scope) => !["python", "root", "web", "workbench"].includes(scope))) throw new Error("未知依赖范围");
    }
    if (command === "create") {
      const [role, ref, name] = rest;
      if (!ref || rest.length !== (role === "experiment" ? 3 : 2)) throw new Error("create 需要角色、明确 base-ref，实验还需要任务名");
      return createWorktree(context, role, ref, name, settings, { setup: !values["no-setup"], scopes });
    }
    const { target, metadata } = requireManaged(context, rest[0]);
    if (metadata.archived) throw new Error("归档 worktree 不接受开发操作");
    if (command === "sync") {
      const files = values["files-from"] === undefined ? rest.slice(1) : readSyncFiles(path.resolve(cwd, values["files-from"]));
      return synchronize(context, target, metadata, files, { ref: values.ref });
    }
    if (command === "setup") {
      if (rest.length !== 1) throw new Error("setup 只接受一个目标");
      const copied = metadata.role === "release" ? [] : copyLocalConfiguration(context, target, settings);
      setupWorktree(target, scopes, undefined, { frozen: metadata.role === "release" });
      return { target, copied, scopes };
    }
    if (rest.length !== 2 || !values["checked-references"]) throw new Error("归档前核对运行进程、脏状态及其它 Agent 引用，然后传入 --checked-references");
    return archiveWorktree(context, target, metadata, rest[1]);
  });
}

if (import.meta.main) {
  try { process.stdout.write(`${JSON.stringify(await main())}\n`); }
  catch (error) { console.error(error.stack); process.exitCode = 1; }
}
