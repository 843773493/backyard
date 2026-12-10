from __future__ import annotations

import re
from secrets import token_hex
from typing import Any

DEFAULT_EXEC_YIELD_TIME_MS = 10_000
DEFAULT_WRITE_STDIN_YIELD_TIME_MS = 250
MIN_YIELD_TIME_MS = 250
MAX_YIELD_TIME_MS = 30_000
MIN_EMPTY_POLL_YIELD_TIME_MS = 5_000
MAX_EMPTY_POLL_YIELD_TIME_MS = 300_000
DEFAULT_MAX_OUTPUT_TOKENS = 2_000
APPROX_BYTES_PER_TOKEN = 4
PORT_IN_USE_MARKERS = ("Address already in use", "EADDRINUSE", "Errno 98")

# 工具回执是纯文本。只投影控制序列，不改 attach／历史回放所用的原始 PTY 数据。
_TERMINAL_CONTROL = re.compile(
    r"\x1b\][^\x07\x1b\r\n]*(?:\x07|\x1b\\|(?=[\x1b\r\n]|\Z))"  # OSC 标题等
    r"|\x1b\[[0-?]*[ -/]*(?:[@-~]|(?=[\x1b\r\n]|\Z))"  # CSI 光标、颜色等
    r"|\x1b[ -/]*[0-~]"
    r"|[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]"
)


def _plain_terminal_text(output: str) -> str:
    return _TERMINAL_CONTROL.sub("", output).replace("\r\n", "\n").replace("\r", "\n")


def extract_command_output(
    *,
    buffer: str,
    start_marker: str,
    done_marker: str,
) -> tuple[str, int | None]:
    normalized_output = _plain_terminal_text(buffer)
    done_matches = list(
        re.finditer(
            rf"{re.escape(done_marker)}:(\d+)",
            normalized_output,
        )
    )
    if not done_matches:
        start_matches = list(
            re.finditer(
                re.escape(start_marker),
                normalized_output,
            )
        )
        if start_matches:
            return normalized_output[start_matches[-1].end() :].strip(), None
        return normalized_output, None

    done_match = done_matches[-1]
    start_matches = list(
        re.finditer(
            re.escape(start_marker),
            normalized_output[: done_match.start()],
        )
    )
    if start_matches:
        output = normalized_output[start_matches[-1].end() : done_match.start()]
    else:
        output = normalized_output[: done_match.start()]
    return output.strip(), int(done_match.group(1))


def contains_command_completion_marker(output_window: str, done_marker: str) -> bool:
    """在当前增量及其前缀重叠区中检查命令完成标记。"""
    return re.search(rf"{re.escape(done_marker)}:(\d+)", output_window) is not None


def clean_terminal_delta(output: str, terminal: dict[str, Any]) -> str:
    normalized = _plain_terminal_text(output)
    for marker_field in ("last_command_start_marker", "last_command_done_marker"):
        marker = terminal.get(marker_field)
        if not isinstance(marker, str) or not marker:
            continue
        normalized = re.sub(
            rf"^{re.escape(marker)}(?::\d+)?\s*$",
            "",
            normalized,
            flags=re.MULTILINE,
        )
    return normalized.strip()


def truncate_output(
    output: str,
    max_output_tokens: int | None,
) -> tuple[str, int]:
    encoded = output.encode("utf-8")
    original_token_count = (
        len(encoded) + APPROX_BYTES_PER_TOKEN - 1
    ) // APPROX_BYTES_PER_TOKEN
    resolved_limit = max_output_tokens or DEFAULT_MAX_OUTPUT_TOKENS
    if original_token_count <= resolved_limit:
        return output, original_token_count

    marker = "\n... 输出过长，仅显示首尾 ...\n"
    max_bytes = resolved_limit * APPROX_BYTES_PER_TOKEN
    marker_bytes = marker.encode("utf-8")
    if len(marker_bytes) >= max_bytes:
        return encoded[:max_bytes].decode("utf-8", errors="ignore"), original_token_count
    content_bytes = max_bytes - len(marker_bytes)
    head_bytes = content_bytes // 2
    tail_bytes = content_bytes - head_bytes
    head = encoded[:head_bytes].decode("utf-8", errors="ignore") if head_bytes else ""
    tail = encoded[-tail_bytes:].decode("utf-8", errors="ignore") if tail_bytes else ""
    return f"{head}{marker}{tail}", original_token_count


def effective_yield_time_ms(yield_time_ms: int, *, empty_poll: bool = False) -> int:
    if empty_poll:
        return min(
            max(yield_time_ms, MIN_EMPTY_POLL_YIELD_TIME_MS),
            MAX_EMPTY_POLL_YIELD_TIME_MS,
        )
    return min(max(yield_time_ms, MIN_YIELD_TIME_MS), MAX_YIELD_TIME_MS)


def classify_terminal_environment_issue(
    output: str,
    exit_code: int | None,
) -> dict[str, Any] | None:
    if exit_code != 1 or not any(marker in output for marker in PORT_IN_USE_MARKERS):
        return None
    return {
        "code": "port_in_use",
        "retryable": True,
        "message": "命令尝试绑定已占用端口；请先复用现有服务，或选择明确空闲端口。",
        "recovery": "reuse_existing_service_or_choose_free_port",
    }


def tool_output(
    *,
    terminal_id: str,
    terminal: dict[str, object],
    wall_time_seconds: float,
    output: str,
    max_output_tokens: int | None,
    exit_code: int | None = None,
) -> dict[str, Any]:
    truncated_output, original_token_count = truncate_output(
        output,
        max_output_tokens,
    )
    result: dict[str, Any] = {
        "chunk_id": token_hex(3),
        "terminal_id": terminal_id,
        "wall_time_seconds": wall_time_seconds,
        "original_token_count": original_token_count,
        "output": truncated_output,
    }
    if exit_code is not None:
        result["exit_code"] = exit_code
        result["status"] = "success" if exit_code == 0 else "error"
        if (issue := classify_terminal_environment_issue(output, exit_code)) is not None:
            result["environment_issue"] = issue
    elif terminal.get("status") == "running" and terminal.get("last_command_status") in {None, "running"}:
        result["session_id"] = terminal_id
        result["status"] = "interactive" if terminal.get("last_command") is None else "running"
        if not output:
            result["hint"] = ("暂无新增输出，交互 Shell 仍活动。" if result["status"] == "interactive" else
                              "暂无新增输出，原命令仍在运行。")
    else:
        result["status"] = "error"
        result["terminal_status"] = terminal["status"]
        result["release_reason"] = terminal.get("release_reason")
        result["error"] = "未取得命令退出码，不能确认执行结果。"
    return result


__all__ = [
    "DEFAULT_EXEC_YIELD_TIME_MS",
    "DEFAULT_MAX_OUTPUT_TOKENS",
    "DEFAULT_WRITE_STDIN_YIELD_TIME_MS",
    "clean_terminal_delta",
    "contains_command_completion_marker",
    "effective_yield_time_ms",
    "extract_command_output",
    "tool_output",
    "truncate_output",
]
