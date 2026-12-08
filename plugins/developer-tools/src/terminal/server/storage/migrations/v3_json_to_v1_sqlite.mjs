import path from "node:path";
import { parseArgs } from "node:util";
import { TerminalStateStore } from "../../terminalStateStore.js";
import { validateWorkspaceId, verifyWorkspaceIdentity } from "../../workspaceIdentity.js";

const { values } = parseArgs({ options: {
  workspace: { type: "string" }, "workspace-id": { type: "string" }, preview: { type: "boolean" },
} });
if (!values.workspace || !values["workspace-id"] || !path.isAbsolute(values.workspace)) {
  throw new Error(`用法：node "${process.argv[1]}" --workspace <绝对工作区路径> --workspace-id <UUID> [--preview]；实际导入前先停止该工作区的终端服务`);
}
const workspaceId = validateWorkspaceId(values["workspace-id"]);
await verifyWorkspaceIdentity(values.workspace, workspaceId);
const store = new TerminalStateStore({ workspaceRoot: values.workspace, workspaceId });
try {
  const result = await store.request("import", { preview: values.preview });
  process.stdout.write(`${JSON.stringify({ workspace_id: workspaceId, ...result, database: store.stateFile })}\n`);
} finally {
  await store.close();
}
