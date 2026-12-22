import { constants } from "node:fs";
import { access, mkdir, open, readdir } from "node:fs/promises";
import path from "node:path";
import { loadPluginProcessRuntime } from "../../../processRuntime.js";
import { terminalToolsDirectory } from "./terminalEnvironment.js";

const SYSTEMCTL = "/usr/bin/systemctl";
const SYSTEMD_RUN = "/usr/bin/systemd-run";
const SHELL = "/bin/bash";
const SPLIT = "/usr/bin/split";
const CHUNK_BYTES = 128 * 1024;
const CHUNK_NAME = /^output\.[0-9]+$/;
const INVOCATION_ID = /^[0-9a-f]{32}$/;
// backyard.version:terminal.independent-execution
export const INDEPENDENT_COMMAND_RECORD_VERSION = 1;
const UNIT_PROPERTIES = [
  "LoadState", "Description", "InvocationID", "ActiveState", "SubState", "MainPID", "ExecMainPID",
  "ExecMainCode", "ExecMainStatus",
];

// 每完成一片才创建下一片，磁盘始终只保留可续读的两片。
const OUTPUT_FILTER = [
  'set -- "${FILE%/*}"/output.[0-9]*',
  'while [ "$#" -gt 1 ]; do /usr/bin/rm -- "$1" || exit; shift; done',
  'exec /usr/bin/cat > "$FILE"',
].join("\n");
const RUN_COMMAND = [
  'directory=$1; filter=$2; shift 2',
  `"$@" </dev/null 2>&1 | LC_ALL=C ${SPLIT} -d -b ${CHUNK_BYTES} --filter="$filter" - "$directory/output."`,
  'result=("${PIPESTATUS[@]}")',
  ': > "$directory/exited"',
  'if ((result[1])); then exit 125; fi',
  'exit "${result[0]}"',
].join("\n");

async function systemCommand(command, args) {
  const spawn = await loadPluginProcessRuntime();
  const process = await spawn([command, ...args], { stdin: "ignore", startupTimeout: 3000 });
  return (await process.capture({ timeout: 5000, maxBuffer: 8192 })).stdout;
}

export async function checkIndependentCommandSupport() {
  if (process.platform !== "linux") {
    throw Object.assign(new Error("目标平台尚无独立后台命令运行设施"), { code: "terminal_independent_platform_unsupported" });
  }
  try {
    await Promise.all([SYSTEMCTL, SYSTEMD_RUN, SHELL, SPLIT].map(file => access(file, constants.X_OK)));
    // ExitType=cgroup 及禁止系统管理器展开用户命令需要此版本的 systemd。
    const version = await systemCommand(SYSTEMCTL, ["--user", "show", "--property=Version", "--value"]);
    if (!(Number.parseInt(version, 10) >= 254)) throw new Error("需要 systemd 254 或更新版本");
  } catch (cause) {
    throw Object.assign(new Error("独立后台命令需要可用的 systemd 用户管理器和 GNU split", { cause }),
      { code: "terminal_independent_service_unavailable" });
  }
}

export class IndependentCommand {
  constructor({ stateDir, terminalId, ownership, invocationId = null }) {
    if (!/^term_[a-f0-9]{32}$/.test(terminalId) || !INVOCATION_ID.test(ownership)
        || invocationId !== null && !INVOCATION_ID.test(invocationId)) {
      throw new Error("独立后台命令记录的所有权无效");
    }
    this.directory = path.join(stateDir, terminalId);
    this.unit = `backyard-${terminalId}.service`;
    this.description = `Backyard Terminal ${ownership}`;
    this.ownership = ownership;
    this.invocationId = invocationId;
  }

  async prepare() {
    await mkdir(this.directory, { mode: 0o700 });
  }

  async start({ cwd, shell, login, command }) {
    await systemCommand(SYSTEMD_RUN, [
      "--user", "--quiet", "--no-ask-password", `--unit=${this.unit}`, `--description=${this.description}`,
      "--service-type=exec", "--expand-environment=no", `--working-directory=${cwd}`,
      `--setenv=BACKYARD_TERMINAL_TOOLS_DIR=${terminalToolsDirectory()}`,
      "--property=Restart=no", "--property=RemainAfterExit=yes", "--property=ExitType=cgroup",
      "--property=KillMode=control-group", "--property=TimeoutStopSec=2s",
      "--property=StandardInput=null", "--property=StandardOutput=null", "--property=StandardError=null",
      "--", SHELL, "-c", RUN_COMMAND, "backyard-terminal", this.directory, OUTPUT_FILTER,
      shell, login ? "-lc" : "-c", `export PATH="$BACKYARD_TERMINAL_TOOLS_DIR:$PATH"\n${command}`,
    ]);
  }

  async inspect() {
    const text = await systemCommand(SYSTEMCTL, [
      "--user", "show", ...UNIT_PROPERTIES.map(name => `--property=${name}`), this.unit,
    ]);
    const state = Object.fromEntries(text.trim().split("\n").map(line => line.split("=", 2)));
    if (state.LoadState === "not-found") return null;
    if (state.Description !== this.description || !INVOCATION_ID.test(state.InvocationID)
        || this.invocationId !== null && state.InvocationID !== this.invocationId) {
      throw new Error("独立后台命令原运行实例的身份变更或无法确认");
    }
    this.invocationId = state.InvocationID;
    const running = state.ActiveState === "activating" || state.ActiveState === "deactivating"
      || state.ActiveState === "active" && state.SubState !== "exited";
    return {
      running,
      pid: Number(state.MainPID) || Number(state.ExecMainPID) || null,
      exitCode: !running && state.ExecMainCode === "1" ? Number(state.ExecMainStatus) : null,
    };
  }

  async stop() {
    const state = await this.inspect();
    if (!state) {
      if (!this.invocationId) throw new Error("独立后台命令是否提交尚未核实");
      return null;
    }
    await systemCommand(SYSTEMCTL, ["--user", "--no-ask-password", "stop", this.unit]);
    if ((await this.inspect())?.running) throw new Error("原独立后台命令尚未确认退出");
    return state;
  }

  async read(cursor) {
    const entries = (await readdir(this.directory)).filter(file => CHUNK_NAME.test(file)).sort().slice(-2);
    const chunks = [];
    let next = cursor;
    for (const file of entries) {
      if (cursor && file < cursor.file) continue;
      const position = cursor?.file === file ? cursor.offset : 0;
      const handle = await open(path.join(this.directory, file), constants.O_RDONLY | constants.O_NOFOLLOW)
        .catch(error => { if (error.code === "ENOENT") return null; throw error; });
      if (!handle) continue;
      try {
        const bytes = Buffer.alloc(CHUNK_BYTES - position);
        const { bytesRead } = await handle.read(bytes, 0, bytes.length, position);
        if (bytesRead > 0) {
          chunks.push(bytes.subarray(0, bytesRead));
          next = { file, offset: position + bytesRead };
        }
      } finally {
        await handle.close();
      }
    }
    return {
      bytes: Buffer.concat(chunks), cursor: next,
      gap: cursor !== null && !entries.includes(cursor.file),
    };
  }
}
