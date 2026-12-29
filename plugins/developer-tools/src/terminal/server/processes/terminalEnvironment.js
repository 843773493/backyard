import { createRuntimeLogger } from "@backyard/plugin-sdk/logging";
import { stat } from "node:fs/promises";
import path from "node:path";

const logger = createRuntimeLogger("terminal", "terminal.terminalSession")
  .withContext({ workspace_id: process.env.BACKYARD_WORKSPACE_ID });

export function recordTerminalFailure(error, ...diagnostics) {
  try {
    logger.error(...diagnostics);
  } catch (diagnosticError) {
    return new AggregateError([error, diagnosticError], error.message, { cause: error });
  }
  return error;
}

// 终端工作目录唯一解析入口：把持久记录里的工作区内相对路径（或调用方传入的
// 相对/绝对路径）还原为本次调用栈内的绝对路径。绝对路径 MUST NOT 落盘。
export async function resolveTerminalCwd(workspaceRoot, cwdRelative) {
  const rawCwd = typeof cwdRelative === "string" && cwdRelative.trim() !== ""
    ? cwdRelative.trim()
    : ".";
  const resolved = path.resolve(workspaceRoot, rawCwd);
  let directoryStat;
  try {
    directoryStat = await stat(resolved);
  } catch (error) {
    const cause = recordTerminalFailure(error, "[terminal-session] 终端工作目录检查失败", { cwd: resolved }, error);
    const message = new Set(["ENOENT", "ENOTDIR"]).has(error.code)
      ? "终端工作目录不存在或不是目录"
      : "终端工作目录检查失败";
    throw new Error(message, { cause });
  }
  if (!directoryStat.isDirectory()) {
    throw recordTerminalFailure(new Error("终端工作目录不存在或不是目录"),
      "[terminal-session] 终端工作目录不是目录", { cwd: resolved });
  }
  return resolved;
}

export function resolveShell() {
  if (process.platform === "win32") {
    return process.env.COMSPEC || "cmd.exe";
  }
  return process.env.SHELL || "/bin/bash";
}

export function shellArgs() {
  if (process.platform === "win32") {
    return [];
  }
  return ["-i"];
}

// 命令正文只保存在 last_command，启动参数不再落盘。
export function managedShellLaunch({ shell, command, login, tty }) {
  const executable = shell ?? resolveShell();
  if (typeof executable !== "string" || !executable.trim() || executable.includes("\0")
      || typeof command !== "string" || !command.trim() || command.includes("\0")
      || typeof login !== "boolean" || typeof tty !== "boolean") {
    throw new TypeError("受管命令或 Shell 参数无效");
  }
  if (process.platform !== "win32") {
    const script = login ? 'export PATH="$BACKYARD_TERMINAL_TOOLS_DIR:$PATH"; ' + command : command;
    return { executable, argv: [executable, login ? "-lc" : "-c", script], tty };
  }
  const name = path.win32.basename(executable).toLowerCase();
  if (executable.includes('"')) throw new TypeError("Windows Shell 路径不能包含引号");
  if (name === "cmd" || name === "cmd.exe") {
    if (tty) {
      // ConPTY 中 CMD 的 type 在进程启动时缓存代码页。先切换，再启动执行正文的 CMD。
      // 仅在外层延迟展开整条命令行，让引号、%变量% 和重定向只由内层解析一次。
      return {
        executable, tty, windowsVerbatimArguments: true,
        argv: [`"${executable}"`, "/d", "/v:on", "/s", "/c", '"chcp 65001 >nul && !BACKYARD_CMD_LINE!"'],
        env: { BACKYARD_CMD_LINE: `"${executable}" /d /v:off /s /c "set "BACKYARD_CMD_LINE=" & ${command}"` },
      };
    }
    // /s /c 只剥去首尾引号。内部引号和重定向由 CMD 解析，不能套用 CRT 转义。
    return {
      executable, tty, windowsVerbatimArguments: true,
      argv: [`"${executable}"`, "/d", "/s", "/c", `"chcp 65001 >nul & ${command}"`],
    };
  }
  if (!["powershell", "powershell.exe", "pwsh", "pwsh.exe"].includes(name)) {
    throw new TypeError("Windows 终端仅支持 cmd、powershell 和 pwsh");
  }
  // 在原脚本内读取 $?，跨过 ScriptBlock 调用边界会丢失最后一条 cmdlet 的失败。
  const payload = Buffer.from(command + "\nif ($?) { exit 0 }; if ($LASTEXITCODE) { exit $LASTEXITCODE }; exit 1", "utf8").toString("base64");
  const script = "[Console]::InputEncoding = [Console]::OutputEncoding = [Text.UTF8Encoding]::new($false); "
    + "$global:LASTEXITCODE = 0; "
    + `& ([scriptblock]::Create([Text.Encoding]::UTF8.GetString([Convert]::FromBase64String('${payload}')))); `
    + "if (-not $? -and -not $LASTEXITCODE) { exit 1 }; exit $LASTEXITCODE";
  return { executable, tty, argv: [executable, "-NoLogo", "-NoProfile", "-Command", script] };
}

export function terminalToolsDirectory() {
  const root = process.env.BACKYARD_PROJECT_ROOT;
  if (!root || !path.isAbsolute(root)) throw new Error("终端插件缺少本机产品运行时根目录");
  return path.join(root, "out", "native", "ripgrep");
}

export function terminalPtyEnvironment() {
  const toolsDirectory = terminalToolsDirectory();
  const env = { ...process.env, BACKYARD_TERMINAL_TOOLS_DIR: toolsDirectory, TERM: "xterm-256color" };
  const pathKey = process.platform === "win32"
    ? Object.keys(env).find(key => key.toUpperCase() === "PATH") ?? "Path"
    : "PATH";
  env[pathKey] = [toolsDirectory, env[pathKey]].filter(Boolean).join(path.delimiter);
  return env;
}
