import { cpSync, mkdirSync, mkdtempSync, renameSync, rmSync } from "node:fs";
import path from "node:path";
import { parseArgs } from "node:util";
import { archivePluginDirectory } from "../../scripts/plugins/artifact-directory.mjs";

export const TEAM_FILES = [
  "plugin.jsonc", "entrypoint.py", "service.py", "board_manager.py", "rules.py",
  "messages.py", "store.py", "fanout_service.py", "settlement.py", "tools.py",
];

export function buildTeamDirectory(output) {
  if (!path.isAbsolute(output)) throw new Error("团队插件输出必须是绝对路径");
  mkdirSync(path.dirname(output), { recursive: true });
  const stage = mkdtempSync(path.join(path.dirname(output), ".team-"));
  try {
    for (const file of TEAM_FILES) cpSync(path.join(import.meta.dirname, file), path.join(stage, file));
    renameSync(stage, output);
    return output;
  } finally {
    rmSync(stage, { recursive: true, force: true });
  }
}

export async function packTeam({ output, bundled }) {
  mkdirSync(path.dirname(output), { recursive: true });
  const stage = mkdtempSync(path.join(path.dirname(output), ".team-zip-"));
  try {
    return await archivePluginDirectory(buildTeamDirectory(path.join(stage, "package")), output, { bundled });
  } finally {
    rmSync(stage, { recursive: true, force: true });
  }
}

if (import.meta.main) {
  const { values } = parseArgs({ options: { out: { type: "string" } } });
  buildTeamDirectory(values.out);
}
