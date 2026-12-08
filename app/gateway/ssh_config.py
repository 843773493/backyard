from __future__ import annotations

import glob
import os
import re
import shlex
import subprocess
from dataclasses import dataclass
from pathlib import Path

from app.core.failures import report_failure


@dataclass(frozen=True, slots=True)
class UserSshHost:
    alias: str
    hostname: str
    port: int
    username: str


def _split_config_line(raw_line: str) -> list[str]:
    # OpenSSH 允许关键字后带等号；参数里的等号仍属于原值。
    raw_line = re.sub(r"^(\s*[A-Za-z][A-Za-z0-9]*)\s*=\s*", r"\1 ", raw_line)
    lexer = shlex.shlex(raw_line, posix=True)
    lexer.whitespace_split = True
    lexer.commenters = "#"
    if os.name == "nt":
        # Windows Include 路径中的反斜杠是路径分隔符，不作为 shell 转义符消费。
        lexer.escape = ""
    return list(lexer)


def _included_config_paths(raw_pattern: str) -> list[Path]:
    try:
        expanded = Path(raw_pattern).expanduser()
        if not expanded.is_absolute():
            expanded = Path.home() / ".ssh" / expanded
        return [Path(path).resolve() for path in sorted(glob.glob(str(expanded)))]
    except (OSError, RuntimeError) as error:
        raise _config_file_error(error, stage="include_expand", label="展开 SSH Include 失败") from error


def _config_file_error(
    error: OSError | UnicodeError | RuntimeError, *, stage: str, label: str,
) -> OSError | UnicodeError | RuntimeError:
    """原生位置只留诊断；同一出口保留读取与展开阶段、错误类别及原因。"""
    detail = f"{label}: stage={stage}, type={type(error).__name__}"
    if isinstance(error, OSError):
        detail += f", errno={error.errno}"
        if (winerror := getattr(error, "winerror", None)) is not None:
            detail += f", winerror={winerror}"
        detail = report_failure(error, detail=detail)
        if winerror is not None:
            return type(error)(error.errno, detail, None, winerror)
        return type(error)(error.errno, detail)
    detail = report_failure(error, detail=detail)
    return UnicodeError(detail) if isinstance(error, UnicodeError) else RuntimeError(detail)


def _collect_host_aliases(config_path: Path, visited: set[Path]) -> list[str]:
    try:
        resolved_path = config_path.expanduser().resolve()
        if resolved_path in visited or not resolved_path.is_file():
            return []
        visited.add(resolved_path)
        config_text = resolved_path.read_text(encoding="utf-8")
    except (OSError, UnicodeError, RuntimeError) as error:
        # 主文件与 Include 共用读取边界；原始位置和正文只留诊断。
        raise _config_file_error(error, stage="config_read", label="读取 SSH Host 配置失败") from error
    aliases: list[str] = []
    for raw_line in config_text.splitlines():
        config_tokens = _split_config_line(raw_line)
        if not config_tokens:
            continue
        keyword = config_tokens[0].lower()
        if keyword == "include":
            for pattern in config_tokens[1:]:
                for included_path in _included_config_paths(pattern):
                    aliases.extend(_collect_host_aliases(included_path, visited))
            continue
        if keyword != "host":
            continue
        for alias in config_tokens[1:]:
            if alias.startswith("!") or any(character in alias for character in "*?"):
                continue
            aliases.append(alias)
    return aliases


def _effective_ssh_options(alias: str) -> dict[str, list[str]]:
    ssh_config_result = subprocess.run(
        ["ssh", "-G", alias],
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    if ssh_config_result.returncode != 0:
        detail = (
            f"解析 SSH Host {alias} 失败: "
            f"stage=effective_config, returncode={ssh_config_result.returncode}"
        )
        error = RuntimeError(detail)
        error.add_note(f"stdout: {ssh_config_result.stdout}\nstderr: {ssh_config_result.stderr}")
        raise RuntimeError(report_failure(error, detail=detail)) from error
    options_by_name: dict[str, list[str]] = {}
    for option_line in ssh_config_result.stdout.splitlines():
        option_name, separator, option_value = option_line.partition(" ")
        if separator and option_value:
            options_by_name.setdefault(option_name.lower(), []).append(
                option_value.strip()
            )
    return options_by_name


def _resolve_effective_host(alias: str) -> UserSshHost:
    ssh_options = _effective_ssh_options(alias)
    hostname = (ssh_options.get("hostname") or [alias])[0]
    username_values = ssh_options.get("user")
    if not username_values or not username_values[0]:
        raise ValueError(f"SSH Host {alias} 无法解析 User")
    port_text = (ssh_options.get("port") or ["22"])[0]
    try:
        port = int(port_text)
    except ValueError as error:
        raise ValueError(f"SSH Host {alias} 的 Port 不是整数: {port_text}") from error
    if port < 1 or port > 65535:
        raise ValueError(f"SSH Host {alias} 的 Port 超出范围: {port}")
    return UserSshHost(
        alias=alias,
        hostname=hostname,
        port=port,
        username=username_values[0],
    )


def resolve_user_ssh_host(
    alias: str,
    config_path: Path | None = None,
) -> UserSshHost:
    normalized_alias = alias.strip()
    if not normalized_alias:
        raise ValueError("SSH Host 别名不能为空")
    configured_aliases = set(
        _collect_host_aliases(
            config_path or Path.home() / ".ssh" / "config",
            set(),
        )
    )
    if normalized_alias not in configured_aliases:
        raise ValueError(f"用户 SSH config 中不存在 Host: {normalized_alias}")
    return _resolve_effective_host(normalized_alias)


def list_user_ssh_hosts(config_path: Path | None = None) -> list[str]:
    """只枚举具体别名；选中后由 resolve_user_ssh_host 执行 OpenSSH 解析。"""
    aliases = _collect_host_aliases(
        config_path or Path.home() / ".ssh" / "config",
        set(),
    )
    return list(dict.fromkeys(aliases))
