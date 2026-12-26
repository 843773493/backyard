import { fromJson } from "@bufbuild/protobuf";
import { PluginWorkspacePathsSchema } from "@backyard/plugin-sdk/generated/backyard/gateway/v2/service_plugin_pb.js";
import { lstat, readFile, realpath } from "node:fs/promises";
import path from "node:path";
import type { PluginRuntimeIdentity } from "./runtime.js";

export function validateWorkspaceId(value: unknown): string {
  if (typeof value !== "string" || !/^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/.test(value)) {
    throw new TypeError("工作区必须显式提供标准 UUID workspace_id");
  }
  return value;
}

export interface WorkspacePaths {
  workspaceRoot: string;
  workspaceId: string;
  identityFile: string;
  stateDir: string;
}

// 工作区根允许合法映射。身份与状态必须直属获配的元数据目录，不能经链接换到其它位置。
export async function verifyWorkspacePaths(paths: WorkspacePaths): Promise<void> {
  const { workspaceRoot, workspaceId, identityFile, stateDir } = paths;
  validateWorkspaceId(workspaceId);
  if (![workspaceRoot, identityFile, stateDir].every(value => path.isAbsolute(value) && path.normalize(value) === value)) {
    throw new TypeError("工作区位置必须是规范绝对路径");
  }
  const directory = path.dirname(identityFile);
  if (path.dirname(directory) !== workspaceRoot || path.dirname(stateDir) !== directory || stateDir === identityFile) {
    throw new Error("工作区身份或私有目录超出获配范围");
  }
  const root = await realpath(workspaceRoot);
  if (await realpath(directory) !== path.join(root, path.basename(directory))
      || !(await lstat(identityFile)).isFile()) {
    throw new Error("工作区身份文件或元数据目录链接越界");
  }
  const state = await lstat(stateDir).catch((error: NodeJS.ErrnoException) => {
    if (error.code !== "ENOENT") throw error;
    return undefined;
  });
  if (state && !state.isDirectory()) throw new Error("工作区私有目录不是目录或链接越界");
  const identity = JSON.parse(await readFile(identityFile, "utf8"));
  if (validateWorkspaceId(identity.workspace_id) !== workspaceId) {
    throw new Error("工作区 UUID 与权威身份文件不一致");
  }
}

export async function pluginWorkspace(identity: PluginRuntimeIdentity): Promise<Readonly<WorkspacePaths>> {
  const raw = process.env.BACKYARD_PLUGIN_WORKSPACE;
  if (identity.instance_scope !== "workspace" || !raw) throw new Error("插件实例未获配工作区目录");
  const { instanceId, pluginId, workspaceId, workspaceRoot, identityFile, stateDir } =
    fromJson(PluginWorkspacePathsSchema, JSON.parse(raw));
  if (!instanceId || instanceId !== identity.instance_id || !pluginId || pluginId !== identity.plugin_id
      || workspaceId !== identity.workspace_id) {
    throw new Error("工作区目录与插件实例绑定不一致");
  }
  const paths = { workspaceRoot, workspaceId, identityFile, stateDir };
  await verifyWorkspacePaths(paths);
  return Object.freeze(paths);
}
