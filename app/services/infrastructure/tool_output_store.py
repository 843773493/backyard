from __future__ import annotations

import asyncio
import hashlib
import json
import os
import uuid
from collections.abc import Iterator, Mapping
from contextlib import closing
from dataclasses import asdict, dataclass
from itertools import islice
from pathlib import Path

import regex
from langchain_core.messages import ToolMessage

from app.abstractions.resource_file_content import ResourceFileContent
from app.core.execution_admission_context import current_execution_admission
from app.core.execution_identity import get_current_gateway_id
from app.core.failures import mark_public_failure
from app.core.filesystem import native_io_path
from app.core.model_delta_context import current_model_tool_invocation
from app.core.path_utils import get_session_path_resolver
from app.core.resource_uri import parse_session_artifact_uri, session_artifact_uri
from app.core.workspace_identity import read_workspace_id
from app.domain.itemized.execution_admission import ExecutionAdmission
from app.services.infrastructure.rollout_context.operations.history_schedule import (
    OutputPublication,
    RolloutHistorySchedule,
    history_schedule_path,
)

DEFAULT_MAX_OUTPUT_LINES = 2_000
DEFAULT_MAX_OUTPUT_BYTES = 50 * 1024
_OUTPUT_COMPARISON_CHUNK_BYTES = 64 * 1024
TOOL_OUTPUT_ARTIFACT_KEY = "tool_output"
# 与 str.splitlines() 的边界一致，从两端取样时不扫描中间行。
_LINE_BREAK_PATTERN = regex.compile(r"\r\n|[\n\r\v\f\x1c-\x1e\x85\u2028\u2029]")
_REVERSE_LINE_BREAK_PATTERN = regex.compile(_LINE_BREAK_PATTERN.pattern, regex.REVERSE)


@dataclass(frozen=True, slots=True)
class ToolOutputReference:
    """完整工具输出在工作区内的稳定引用。"""

    type: str
    path: str
    read_path: str
    tool_name: str
    tool_call_id: str
    byte_count: int
    line_count: int
    content_sha256: str
    truncated: bool

    def to_dict(self) -> dict[str, object]:
        return asdict(self)


@dataclass(frozen=True, slots=True)
class HistoricalToolOutput:
    """Canonical Item 指向的完整输出及其冻结制品坐标。"""

    uri: str
    byte_count: int
    sha256: str

    def __post_init__(self) -> None:
        if type(self.byte_count) is not int or self.byte_count < 0:
            raise ValueError("工具结果输出引用缺少有效字节量")
        if not isinstance(self.sha256, str) or not regex.fullmatch("[0-9a-f]{64}", self.sha256):
            raise ValueError("工具结果输出引用缺少有效内容摘要")
        if not isinstance(self.uri, str):
            raise TypeError("工具结果输出引用缺少资源 URI")

    @classmethod
    def from_payload(cls, payload: object) -> HistoricalToolOutput | None:
        artifact = payload.get("artifact") if isinstance(payload, Mapping) else None
        reference = artifact.get(TOOL_OUTPUT_ARTIFACT_KEY) if isinstance(artifact, Mapping) else None
        if reference is None:
            return None
        if not isinstance(reference, Mapping):
            raise TypeError("canonical 工具结果的完整输出引用格式无效")
        uri, byte_count, digest = reference["read_path"], reference["byte_count"], reference["content_sha256"]
        return cls(uri, byte_count, digest)

    @property
    def frozen_path(self) -> Path:
        if self.uri.startswith("program-details:"):
            key = self.uri.removeprefix("program-details:")
            if not regex.fullmatch("[0-9a-f]{64}", key):
                raise ValueError("编排明细键无效")
            return Path("program-details") / key
        return Path("tool-results") / f"{self.sha256}.txt"

    def local_filename(self, workspace_id: str, session_id: str) -> str | None:
        if self.uri.startswith("program-details:"):
            return None
        parsed = parse_session_artifact_uri(self.uri, local_gateway_id=get_current_gateway_id())
        if parsed.session_artifact_kind != "tool-results":
            raise ValueError("工具结果输出引用必须指向工具产物")
        if parsed.gateway_authority is None and parsed.scope_id == workspace_id and parsed.tail_segments[0] == session_id:
            return parsed.tail_segments[2]
        return None


def _valid_sequences(calls: list[dict]) -> bool:
    last = -1
    for call in calls:
        if not isinstance(call, dict) or type(call.get("sequence")) is not int or not last < call["sequence"] < 100:
            return False
        last = call["sequence"]
    return True


def store_program_calls(
    root: Path, attempt: str, calls: list[dict], *,
    publication: tuple[Path, ExecutionAdmission] | None = None,
) -> dict:
    """在父 Item 的写锁内发布整份明细，独立于可直接打开的工具正文目录。"""
    ordered = sorted(calls, key=lambda call: call["sequence"])
    if not _valid_sequences(ordered):
        raise ValueError("编排明细序号重复或超过上限")
    text = json.dumps(ordered, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
    data = text.encode("utf-8")
    summary = {"version": 1, "count": len(ordered),
               "failed": sum(call["status"] != "success" for call in ordered)}
    dependencies = {}
    for call in ordered:
        if ref := call.get("result_ref"):
            output = HistoricalToolOutput.from_payload({"artifact": {"tool_output": ref}})
            dependencies[output.uri] = ref
    if dependencies:
        summary["outputs"] = list(dependencies.values())
    if len(data) <= DEFAULT_MAX_OUTPUT_BYTES and _line_count(text) <= DEFAULT_MAX_OUTPUT_LINES:
        return {**summary, "items": ordered}
    key = hashlib.sha256(attempt.encode()).hexdigest()
    path = native_io_path(root / "program-details" / key)
    digest = hashlib.sha256(data).hexdigest()
    _publish_output(path, data, f"program-details:{key}", digest, "detail", publication)
    return {**summary, "key": key, "byte_count": len(data), "sha256": digest}


def program_dependencies(payload: object) -> Iterator[HistoricalToolOutput]:
    if not isinstance(payload, Mapping):
        return
    artifact = payload.get("artifact")
    calls = artifact.get("calls") if isinstance(artifact, Mapping) else None
    if payload.get("name") != "run_code" or not isinstance(calls, Mapping) or calls.get("version") != 1:
        return
    if "key" in calls:
        yield HistoricalToolOutput("program-details:" + calls["key"], calls["byte_count"], calls["sha256"])
    for ref in calls.get("outputs", ()):
        yield HistoricalToolOutput.from_payload({"artifact": {"tool_output": ref}})


def read_program_calls(root: Path, calls: Mapping) -> list[dict]:
    if not isinstance(calls, Mapping) or calls.get("version") != 1:
        raise ValueError("无法识别编排明细版本")
    if "items" in calls:
        items = calls["items"]
    else:
        ref = HistoricalToolOutput("program-details:" + calls["key"], calls["byte_count"], calls["sha256"])
        # 受限程序中间数据为 8 MiB，另留序号、回执和转义开销。损坏的长度不能放大读取。
        if ref.byte_count > 16 * 1024**2:
            raise ValueError("编排明细超出读取上限")
        path = native_io_path(root / ref.frozen_path)
        if path.parent.is_symlink() or path.is_symlink():
            raise ValueError("编排明细不能使用符号链接")
        with path.open("rb") as stream:
            data = stream.read(ref.byte_count + 1)
        if len(data) != ref.byte_count or hashlib.sha256(data).hexdigest() != ref.sha256:
            raise ValueError("编排明细的长度或内容已变化")
        items = json.loads(data)
    if not isinstance(items, list) or len(items) != calls.get("count") or not _valid_sequences(items):
        raise ValueError("编排明细与父结果记录数量不一致")
    return items


class ToolOutputStore:
    """将过大的文本工具结果物化到会话目录，并返回有界预览。"""

    def __init__(
        self,
        *,
        workspace_root: Path,
        max_lines: int = DEFAULT_MAX_OUTPUT_LINES,
        max_bytes: int = DEFAULT_MAX_OUTPUT_BYTES,
    ) -> None:
        if max_lines < 8:
            raise ValueError("tool output max_lines 不能小于 8")
        if max_bytes < 1_024:
            raise ValueError("tool output max_bytes 不能小于 1024")
        self._workspace_root = workspace_root.resolve()
        self._path_resolver = get_session_path_resolver(
            self._workspace_root / ".bkyd" / "sessions"
        )
        self._max_lines = max_lines
        self._max_bytes = max_bytes

    async def alimit_message(
        self, *, session_id: str, tool_name: str, tool_call_id: str, message: ToolMessage,
    ) -> ToolMessage:
        # 每个字符至多产生一个换行、四个 UTF-8 字节。确定不会触盘的小结果直接走同一校验。
        text = message.content
        if isinstance(text, str) and len(text) < self._max_lines and len(text) * 4 <= self._max_bytes:
            return self.limit_message(
                session_id=session_id, tool_name=tool_name, tool_call_id=tool_call_id, message=message,
            )
        return await asyncio.to_thread(
            self.limit_message, session_id=session_id, tool_name=tool_name, tool_call_id=tool_call_id, message=message,
        )

    def limit_message(
        self,
        *,
        session_id: str,
        tool_name: str,
        tool_call_id: str,
        message: ToolMessage,
        model_call_id: str | None = None,
    ) -> ToolMessage:
        """消息超过行数或字节上限时保存完整正文，并返回有界预览。"""
        text = _text_content(message.content)
        if text is None:
            return message

        encoded = text.encode("utf-8")
        line_count = _line_count(text)
        if line_count <= self._max_lines and len(encoded) <= self._max_bytes:
            return message

        reference = self._materialize(
            session_id=session_id, tool_name=tool_name, tool_call_id=tool_call_id,
            encoded=encoded, line_count=line_count, output_key=tool_call_id,
            truncated=True, model_call_id=model_call_id,
        )
        resource_uri = reference.read_path
        marker = (
            f"... 工具输出过大，完整内容已保存到 {resource_uri} ...\n"
            "请先用 grep 搜索该路径，再用 read_file 按行分段读取。"
        )
        preview = _bounded_structured_preview(
            text,
            marker=marker,
            max_lines=self._max_lines,
            max_bytes=self._max_bytes,
        )
        artifact: dict[str, object] = {
            TOOL_OUTPUT_ARTIFACT_KEY: reference.to_dict(),
        }
        if message.artifact is not None:
            artifact["original_tool_artifact"] = message.artifact
        return message.model_copy(update={"content": preview, "artifact": artifact})

    @property
    def inline_byte_limit(self) -> int:
        """自带有界结构的工具在生成结果前使用相同的最终输出上限。"""
        return self._max_bytes

    def materialize(
        self, *, session_id: str, tool_name: str, tool_call_id: str,
        text: str, output_key: str,
    ) -> ToolOutputReference:
        """保存完整的不可变工具正文供普通资源读取，不生成截断预览。

        output_key 区分同一调用内的多个派生正文；同 key 的重放仍须逐字节一致。
        """
        return self._materialize(
            session_id=session_id, tool_name=tool_name, tool_call_id=tool_call_id,
            encoded=text.encode("utf-8"), line_count=_line_count(text),
            output_key=output_key, truncated=False,
        )

    def _materialize(
        self, *, session_id: str, tool_name: str, tool_call_id: str,
        encoded: bytes, line_count: int, output_key: str, truncated: bool, model_call_id: str | None = None,
    ) -> ToolOutputReference:
        admission = current_execution_admission()
        if admission is not None:
            if session_id != admission.session_id:
                raise ValueError("工具产物与执行 Session 不一致")
            invocation = current_model_tool_invocation()
            model_call_id = model_call_id or (invocation.model_call_id if invocation else None)
            output_key = json.dumps([admission.thread_id, admission.execution_id, model_call_id, output_key])
        output_path = self._output_path(
            session_id=session_id,
            output_key=output_key,
        )
        resource_uri = session_artifact_uri(
            read_workspace_id(self._workspace_root), session_id, "tool-results", output_path.name,
            gateway_authority=get_current_gateway_id(),
        )
        digest = hashlib.sha256(encoded).hexdigest()
        try:
            _publish_output(
                output_path, encoded, resource_uri, digest, "result" if truncated else "resource",
                (self._workspace_root / ".bkyd/sessions", admission) if admission else None,
            )
        except OSError as error:
            raise type(error)(
                error.errno,
                f"工具结果 write 失败: uri={resource_uri}, error={type(error).__name__}, errno={error.errno}",
            ) from error
        return ToolOutputReference(
            type="tool_output",
            path=resource_uri,
            read_path=resource_uri,
            tool_name=tool_name,
            tool_call_id=tool_call_id,
            byte_count=len(encoded),
            line_count=line_count,
            content_sha256=digest,
            truncated=truncated,
        )

    def _output_path(self, *, session_id: str, output_key: str) -> Path:
        session_root = self._path_resolver.resolve_session_node(session_id)
        output_dir = session_root / "tool-results"
        if output_dir.is_symlink():
            raise PermissionError("工具结果目录不能是符号链接")
        output_key_digest = hashlib.sha256(output_key.encode("utf-8")).hexdigest()[:24]
        return output_dir / f"tool_{output_key_digest}.txt"

    def read(self, session_id: str, uri: str, max_bytes: int) -> ResourceFileContent:
        parsed = parse_session_artifact_uri(uri, local_gateway_id=get_current_gateway_id())
        if (parsed.gateway_authority is not None or parsed.scope_id != read_workspace_id(self._workspace_root)
                or parsed.tail_segments[:2] != (session_id, "tool-results")):
            error = PermissionError("工具结果引用不属于当前工作区会话")
            raise mark_public_failure(error, str(error))
        return self._read_session_file(session_id, parsed.tail_segments[2], uri, max_bytes)

    def _read_session_file(self, session_id: str, filename: str, uri: str, max_bytes: int) -> ResourceFileContent:
        try:
            session_node = self._path_resolver.resolve_session_node(session_id)
        except KeyError as error:
            raise FileNotFoundError(f"工具结果所属会话不存在: session_id={session_id}") from error
        return self._read_path(session_node / "tool-results" / filename, uri, max_bytes)

    def read_historical(
        self, output: HistoricalToolOutput, *, session_id: str, rollout_root: Path,
        frozen_copy: bool = False,
    ) -> ResourceFileContent:
        """读取当前历史 owner 保存的原件或冻结内容。"""
        filename = None if frozen_copy else output.local_filename(read_workspace_id(self._workspace_root), session_id)
        if filename is not None:
            return self._read_session_file(session_id, filename, output.uri, output.byte_count)
        return self._read_path(rollout_root / output.frozen_path, output.uri, output.byte_count)

    @staticmethod
    def _read_path(path: Path, uri: str, max_bytes: int) -> ResourceFileContent:
        path = native_io_path(path)
        if path.parent.is_symlink() or path.is_symlink():
            error = PermissionError("工具结果及其目录不能是符号链接")
            raise mark_public_failure(error, str(error))
        try:
            with path.open("rb") as stream:
                data = stream.read(max_bytes + 1)
        except OSError as error:
            raise type(error)(
                error.errno,
                f"工具结果 read 失败: uri={uri}, error={type(error).__name__}, errno={error.errno}",
            ) from error
        return ResourceFileContent(data=data, content_type="text/plain")


def extract_tool_output_reference(message: object) -> dict[str, object] | None:
    """从 ToolMessage.artifact 中读取可公开的工具输出引用。"""

    artifact = getattr(message, "artifact", None)
    if not isinstance(artifact, Mapping):
        return None
    reference = artifact.get(TOOL_OUTPUT_ARTIFACT_KEY)
    if not isinstance(reference, Mapping):
        return None
    return {str(key): value for key, value in reference.items()}


def _text_content(content: str | list[str | dict[object, object]]) -> str | None:
    if isinstance(content, str):
        return content

    parts: list[str] = []
    for block in content:
        if isinstance(block, str):
            parts.append(block)
            continue
        if not isinstance(block, Mapping):
            return None
        block_type = block.get("type")
        text = block.get("text")
        if block_type not in {"text", "plain_text"} or not isinstance(text, str):
            return None
        parts.append(text)
    return "".join(parts)


def _line_count(text: str) -> int:
    return sum(1 for _ in _LINE_BREAK_PATTERN.finditer(text)) + 1


def _staging_path(path: Path, token: str) -> Path:
    if not regex.fullmatch("[a-f0-9]{32}", token):
        raise ValueError("工具输出暂存标识无效")
    return path.with_name(f".{path.name}.{token}.tmp")


def clean_output(output: OutputPublication, staging: str, session: Path, rollout: Path | None, *, keep: bool) -> None:
    """仅释放此发布身份登记过的同一份字节。Thread 私有副本随原删除事务移除。"""
    if output.kind == "detail":
        if rollout is None:
            return
        if not regex.fullmatch("[a-f0-9]{64}", output.filename):
            raise ValueError("编排明细发布键无效")
        path = rollout / "program-details" / output.filename
    else:
        if not regex.fullmatch(r"tool_[a-f0-9]{24}\.txt", output.filename):
            raise ValueError("工具输出发布键无效")
        path = session / "tool-results" / output.filename
    path = native_io_path(path)
    if path.parent.is_symlink() or path.is_symlink():
        raise PermissionError("工具输出回收拒绝符号链接")
    _staging_path(path, staging).unlink(missing_ok=True)
    if not keep and path.exists():
        with path.open("rb") as stream:
            if hashlib.file_digest(stream, "sha256").hexdigest() != output.sha256:
                raise ValueError("工具输出已变化，保留原件")
        path.unlink()


def _publish_output(
    path: Path, data: bytes, uri: str, digest: str, kind: str, publication: tuple[Path, ExecutionAdmission] | None,
) -> None:
    if path.is_symlink() or path.parent.is_symlink():
        raise PermissionError("工具输出发布拒绝符号链接")
    if publication is None:
        _write_exact_output(path, data, uri)
        return
    sessions, admission = publication
    output = OutputPublication(admission.execution_id, path.name, digest, uri, kind)
    with (
        closing(RolloutHistorySchedule(history_schedule_path(sessions))) as schedule,
        schedule.publication(admission.session_id, admission.thread_id, output, path) as staging,
    ):
        if staging is None:
            if not _file_matches_bytes(path, data):
                raise RuntimeError(f"未登记的工具输出与发布内容不一致: {uri}")
            return
        _write_exact_output(path, data, uri, staging=staging)


def _write_exact_output(path: Path, content: bytes, resource_uri: str, *, staging: str | None = None) -> None:
    temporary_path = _staging_path(path, staging or uuid.uuid4().hex)
    if staging is not None:
        temporary_path.unlink(missing_ok=True)
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        if not _file_matches_bytes(path, content):
            raise RuntimeError(f"同一 tool_call_id 对应的工具输出发生变化: {resource_uri}")
        return

    handle = temporary_path.open("xb")
    try:
        with handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        try:
            os.link(temporary_path, path)
        except FileExistsError:
            if not _file_matches_bytes(path, content):
                raise RuntimeError(f"同一 tool_call_id 对应的工具输出发生变化: {resource_uri}")
    finally:
        temporary_path.unlink(missing_ok=True)


def _file_matches_bytes(path: Path, expected: bytes) -> bool:
    if path.stat().st_size != len(expected):
        return False
    with path.open("rb") as stream:
        for offset in range(0, len(expected), _OUTPUT_COMPARISON_CHUNK_BYTES):
            actual_chunk = stream.read(_OUTPUT_COMPARISON_CHUNK_BYTES)
            expected_chunk = expected[offset : offset + _OUTPUT_COMPARISON_CHUNK_BYTES]
            if actual_chunk != expected_chunk:
                return False
        return stream.read(1) == b""


def _iter_source_lines(text: str, *, reverse: bool = False) -> Iterator[str]:
    """按 splitlines 的边界产出行，避免复制整份文本的行列表。"""
    if not text:
        return
    if reverse:
        end = len(text)
        for line_break in _REVERSE_LINE_BREAK_PATTERN.finditer(text):
            if line_break.end() != len(text):
                yield text[line_break.end():end]
            end = line_break.start()
        yield text[:end]
        return
    start = 0
    for line_break in _LINE_BREAK_PATTERN.finditer(text):
        yield text[start:line_break.start()]
        start = line_break.end()
    if start < len(text):
        yield text[start:]


def _preview_parts(
    text: str,
    *,
    max_lines: int,
    max_bytes: int,
) -> tuple[bytes, bytes]:
    """只抽取并编码一次首尾行，不随结构化预览的字节预算重复扫描正文。"""
    head_line_count = (max_lines + 1) // 2
    tail_line_count = max_lines // 2
    head_lines = islice(_iter_source_lines(text), head_line_count)
    tail_lines = list(islice(_iter_source_lines(text, reverse=True), tail_line_count))
    head = "\n".join(head_lines).encode("utf-8")[:max_bytes]
    tail = "\n".join(reversed(tail_lines)).encode("utf-8")
    return head, tail


def _format_preview(parts: tuple[bytes, bytes], marker: str, available_bytes: int) -> str:
    head, tail = parts
    head_text = head[:(available_bytes + 1) // 2].decode("utf-8", errors="ignore")
    tail_text = tail[-(available_bytes // 2):].decode("utf-8", errors="ignore")
    return f"{head_text.rstrip()}\n\n{marker}\n\n{tail_text.lstrip()}"


def _bounded_structured_preview(
    text: str,
    *,
    marker: str,
    max_lines: int,
    max_bytes: int,
) -> str:
    """截断工具输出，同时保持 JSON object 类型的工具结果仍可解析。"""

    try:
        payload = json.loads(text)
    except json.JSONDecodeError:
        payload = None
    structured = isinstance(payload, dict) and isinstance(payload.get("output"), str)
    marker_bytes = len(("\n\n" + marker + "\n\n").encode("utf-8"))
    if marker_bytes >= max_bytes:
        raise ValueError("结构化工具输出的元数据超过最大预览字节数" if structured else "工具输出 marker 超过最大预览字节数")
    parts = _preview_parts(
        payload["output"] if structured else text,
        max_lines=max_lines - marker.count("\n") - 4, max_bytes=max_bytes,
    )
    if not structured:
        return _format_preview(parts, marker, max_bytes - marker_bytes)
    lower_bound = marker_bytes + 1
    upper_bound = max_bytes
    best: str | None = None
    candidate_payload = dict(payload)
    while lower_bound <= upper_bound:
        preview_budget = (lower_bound + upper_bound) // 2
        candidate_payload["output"] = _format_preview(parts, marker, preview_budget - marker_bytes)
        candidate = json.dumps(candidate_payload, ensure_ascii=False)
        if len(candidate.encode("utf-8")) <= max_bytes:
            best = candidate
            lower_bound = preview_budget + 1
        else:
            upper_bound = preview_budget - 1

    if best is None:
        raise ValueError("结构化工具输出的元数据超过最大预览字节数")
    return best
