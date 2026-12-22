import { createHash } from "node:crypto";
import { execFileSync } from "node:child_process";
import { chmodSync, existsSync, readFileSync, statSync } from "node:fs";
import path from "node:path";

import { runChecked, runCheckedWithInput, shellQuote } from "./process.mjs";

function secureWindowsIdentityFile(target, identityFile) {
  const encodedPath = Buffer.from(identityFile, "utf8").toString("base64");
  const script = [
    "$ErrorActionPreference = 'Stop'",
    "try {",
    `  $identityPath = [Text.Encoding]::UTF8.GetString([Convert]::FromBase64String('${encodedPath}'))`,
    "  $currentSid = [Security.Principal.WindowsIdentity]::GetCurrent().User",
    "  $acl = Get-Acl -LiteralPath $identityPath",
    "  $acl.SetAccessRuleProtection($true, $false)",
    "  foreach ($rule in @($acl.Access)) { [void]$acl.RemoveAccessRuleSpecific($rule) }",
    "  $fullControl = [Security.AccessControl.FileSystemRights]::FullControl",
    "  $allow = [Security.AccessControl.AccessControlType]::Allow",
    "  $rule = [Security.AccessControl.FileSystemAccessRule]::new($currentSid, $fullControl, $allow)",
    "  [void]$acl.AddAccessRule($rule)",
    "  Set-Acl -LiteralPath $identityPath -AclObject $acl",
    "  $verified = Get-Acl -LiteralPath $identityPath",
    "  $rules = @($verified.GetAccessRules($true, $true, [Security.Principal.SecurityIdentifier]))",
    "  if (-not $verified.AreAccessRulesProtected -or $rules.Count -ne 1 -or",
    "      $rules[0].IdentityReference.Value -ne $currentSid.Value -or",
    "      $rules[0].AccessControlType -ne $allow -or",
    "      $rules[0].FileSystemRights -ne $fullControl) {",
    "    throw 'SSH identity ACL 收紧后复核失败'",
    "  }",
    "} catch {",
    "  [Console]::Error.WriteLine($_.ToString())",
    "  exit 1",
    "}",
  ].join("\n");
  const encodedScript = Buffer.from(script, "utf16le").toString("base64");

  try {
    execFileSync(
      "powershell.exe",
      ["-NoLogo", "-NoProfile", "-NonInteractive", "-EncodedCommand", encodedScript],
      { encoding: "utf8", timeout: 10_000, windowsHide: true },
    );
  } catch (error) {
    const details = error?.stderr?.toString().trim() || error?.message || String(error);
    throw new Error(
      `目标 ${target.id} 的 SSH identity ACL 无法限制为当前用户: path=${identityFile}; ${details}`,
      { cause: error },
    );
  }
}

function secureIdentityFile(target) {
  const identityFile = target.ssh.identityFile;
  if (!existsSync(identityFile)) {
    throw new Error(`目标 ${target.id} 的 SSH identity 不存在: ${identityFile}`);
  }
  const initial = statSync(identityFile);
  if (!initial.isFile()) {
    throw new Error(`目标 ${target.id} 的 SSH identity 不是普通文件: ${identityFile}`);
  }
  if (process.platform === "win32") {
    secureWindowsIdentityFile(target, identityFile);
    return identityFile;
  }

  const initialMode = initial.mode & 0o777;
  let securedMode = initialMode;
  if ((initialMode & 0o077) !== 0) {
    chmodSync(identityFile, initialMode & 0o700);
    securedMode = statSync(identityFile).mode & 0o777;
  }
  if ((securedMode & 0o077) !== 0) {
    throw new Error(
      `目标 ${target.id} 的 SSH identity 权限无法收紧: ` +
        `path=${identityFile}, mode=${securedMode.toString(8).padStart(3, "0")}`,
    );
  }
  if ((securedMode & 0o400) === 0) {
    throw new Error(
      `目标 ${target.id} 的 SSH identity 当前用户不可读: ` +
        `path=${identityFile}, mode=${securedMode.toString(8).padStart(3, "0")}`,
    );
  }
  return identityFile;
}

function sshPathOption(name, value) {
  // OpenSSH 没有字面 ${...} 的转义语法，禁止静默改读环境变量展开后的路径。
  if (value.includes("${")) throw new Error(`${name} 路径不支持 OpenSSH 环境变量语法: ${value}`);
  // TODO: 在原生 Windows OpenSSH 上验证路径转义。
  const escaped = value.replaceAll("\\", "\\\\").replaceAll('"', '\\"').replaceAll("%", "%%");
  return `${name}="${escaped}"`;
}

function sshOptions(target) {
  const identityFile = secureIdentityFile(target);
  return [
    "-o",
    sshPathOption("IdentityFile", identityFile),
    "-p",
    String(target.ssh.port),
    "-o",
    "BatchMode=yes",
    "-o",
    "ConnectTimeout=10",
    "-o",
    "StrictHostKeyChecking=yes",
    "-o",
    sshPathOption("UserKnownHostsFile", target.ssh.knownHostsFile),
  ];
}

export function sshDestination(target) {
  return `${target.ssh.user}@${target.ssh.host}`;
}

function scpRemotePath(target, remotePath) {
  const host = target.ssh.host.includes(":") && !target.ssh.host.startsWith("[")
    ? `[${target.ssh.host}]` : target.ssh.host;
  return `${target.ssh.user}@${host}:${remotePath}`;
}

export function sshCommand(target, remoteCommand) {
  const command = ["ssh", ...sshOptions(target), sshDestination(target)];
  if (remoteCommand !== undefined) command.push(remoteCommand);
  return command;
}

export function scpCommand(target, localPath, remotePath) {
  const options = sshOptions(target);
  const portIndex = options.indexOf("-p");
  options[portIndex] = "-P";
  return ["scp", ...options, localPath, scpRemotePath(target, remotePath)];
}

export function scpDownloadCommand(target, remotePath, localPath) {
  const options = sshOptions(target);
  const portIndex = options.indexOf("-p");
  options[portIndex] = "-P";
  return ["scp", ...options, scpRemotePath(target, remotePath), localPath];
}

export async function runTargetAction({
  target,
  projectRoot,
  action,
  args = [],
}) {
  if (target.platform === "linux") {
    const scriptPath = path.join(
      projectRoot,
      "tools",
      "cross-platform-development-targets",
      "linux",
      "manage-target.sh",
    );
    const remoteCommand = ["sh", "-s", "--", action, ...args]
      .map(shellQuote)
      .join(" ");
    return runCheckedWithInput(
      sshCommand(target, remoteCommand),
      readFileSync(scriptPath, "utf8"),
      { cwd: projectRoot, label: `目标 ${target.id} Linux 动作 ${action}` },
    );
  }

  const scriptPath = path.join(
    projectRoot,
    "tools",
    "cross-platform-development-targets",
    "windows",
    "Manage-Target.ps1",
  );
  const encodedArguments = Buffer.from(JSON.stringify([action, ...args]), "utf8").toString(
    "base64",
  );
  const input = `$env:BACKYARD_TARGET_ARGUMENTS_BASE64='${encodedArguments}'\n${readFileSync(
    scriptPath,
    "utf8",
  )}`;
  // 整体解析脚本；PowerShell 5.1 的逐行 stdin 模式可能吞掉解析失败并以 0 退出。
  const bootstrap = [
    "$ErrorActionPreference='Stop'",
    "[Console]::InputEncoding=[Text.UTF8Encoding]::new($false)",
    "[Console]::OutputEncoding=[Text.UTF8Encoding]::new($false)",
    "try { $script=[Text.Encoding]::UTF8.GetString([Convert]::FromBase64String([Console]::ReadLine())); & ([scriptblock]::Create($script)); exit 0 } catch { [Console]::Error.WriteLine($_.ToString()); exit 1 }",
  ].join("; ");
  const encodedBootstrap = Buffer.from(bootstrap, "utf16le").toString("base64");
  return runCheckedWithInput(
    sshCommand(target, `powershell.exe -NoLogo -NoProfile -NonInteractive -EncodedCommand ${encodedBootstrap}`),
    `${Buffer.from(input, "utf8").toString("base64")}\n`,
    { cwd: projectRoot, label: `目标 ${target.id} Windows 动作 ${action}` },
  );
}

function gitSshCommand(target) {
  if (target.platform === "windows") {
    const settings = JSON.stringify({
      options: sshOptions(target),
      destination: sshDestination(target),
      repository: target.paths.repository.replaceAll("\\", "/"),
    });
    return [process.execPath, path.join(import.meta.dir, "windows-git-ssh.mjs"), settings]
      .map(shellQuote).join(" ");
  }
  return ["ssh", ...sshOptions(target)].map(shellQuote).join(" ");
}

export function pushSnapshot({ target, projectRoot, snapshot }) {
  // SCP 风格保留原生路径中的百分号与盘符；端口由 SSH 配置传递。
  const repository = target.platform === "windows"
    ? target.paths.repository.replaceAll("\\", "/") : target.paths.repository;
  const environment = {
    ...process.env,
    GIT_SSH_COMMAND: gitSshCommand(target),
    ...(target.platform === "windows" ? { GIT_SSH_VARIANT: "simple" } : {}),
  };
  return runChecked(
    ["git", "push", "--force", scpRemotePath(target, repository), `${snapshot.commit}:${snapshot.ref}`],
    {
      cwd: projectRoot,
      environment,
      label: `向目标 ${target.id} 推送快照`,
    },
  );
}

export function assertMatchingSha256(localHash, remoteHash, targetId) {
  if (remoteHash !== localHash) {
    throw new Error(
      `目标 ${targetId} 的 .env SHA-256 校验失败: local=${localHash}, remote=${remoteHash}`,
    );
  }
}

export async function synchronizeEnvironmentFile({ target, projectRoot }) {
  const sourcePath = path.join(projectRoot, ".env");
  if (!existsSync(sourcePath)) throw new Error(`宿主机 .env 不存在: ${sourcePath}`);
  const contents = readFileSync(sourcePath);
  const localHash = createHash("sha256").update(contents).digest("hex");
  const temporaryPath = `${target.paths.repository}/.env.uploading-${process.pid}-${Date.now()}`;
  try {
    runChecked(scpCommand(target, sourcePath, temporaryPath), {
      cwd: projectRoot,
      label: `向目标 ${target.id} 上传 .env 临时文件`,
    });
    const remoteHash = (
      await runTargetAction({
        target,
        projectRoot,
        action: "hash-file",
        args: [temporaryPath],
      })
    ).stdout.trim();
    assertMatchingSha256(localHash, remoteHash, target.id);
    await runTargetAction({
      target,
      projectRoot,
      action: "install-env",
      args: [temporaryPath, `${target.paths.repository}/.env`],
    });
  } catch (error) {
    try {
      await runTargetAction({
        target,
        projectRoot,
        action: "remove-upload",
        args: [temporaryPath],
      });
    } catch (cleanupError) {
      const primaryMessage = error instanceof Error ? error.message : String(error);
      const cleanupMessage =
        cleanupError instanceof Error ? cleanupError.message : String(cleanupError);
      throw new AggregateError(
        [error, cleanupError],
        `目标 ${target.id} 的 .env 临时文件清理失败：原操作错误=${primaryMessage}；清理错误=${cleanupMessage}`,
        { cause: error },
      );
    }
    throw error;
  }
  return { bytes: contents.byteLength, sha256: localHash };
}
