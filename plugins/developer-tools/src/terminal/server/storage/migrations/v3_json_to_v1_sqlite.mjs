import path from "node:path";
import { parseArgs } from "node:util";
import { TerminalStateStore } from "../../terminalStateStore.js";
import { verifyWorkspacePaths } from "@backyard/plugin-sdk/workspace";

const { values } = parseArgs({ options: {
  workspace: { type: "string" }, "workspace-id": { type: "string" }, preview: { type: "boolean" },
} });
if (!values.workspace || !values["workspace-id"] || !path.isAbsolute(values.workspace)) {
  throw new Error(`用法：node "${process.argv[1]}" --workspace <绝对工作区路径> --workspace-id <UUID> [--preview]；实际导入前先停止该工作区的终端服务`);
}
// 该离线命令仅针对固定的 schema 3 原件，运行实例的目录另由宿主按绑定交付。
const workspaceId = values["workspace-id"];
const stateDir = path.join(values.workspace, ".bkyd", "terminal-manager");
await verifyWorkspacePaths({ workspaceRoot: values.workspace, workspaceId, stateDir,
  identityFile: path.join(values.workspace, ".bkyd", "workspace-identity.json") });
const store = new TerminalStateStore({ stateDir, workspaceId });
try {
  const result = await store.request("import", { preview: values.preview });
  process.stdout.write(`${JSON.stringify({ workspace_id: workspaceId, ...result, database: store.stateFile })}\n`);
} finally {
  await store.close();
}
