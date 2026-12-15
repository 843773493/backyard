from __future__ import annotations

import hashlib
import json
import logging
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Literal

from commentjson.commentjson import parser as jsonc_parser
from lark import Tree
from lark.exceptions import UnexpectedCharacters
from pydantic import AfterValidator, PlainSerializer

from app.core.failures import report_failure
from app.core.resource_uri import parse_resource_uri

logger = logging.getLogger(__name__)

ConfigSourceLayer = Literal[
    "inline",
    "user",
    "user_local",
    "workspace",
    "runtime_override",
    "source",
]
# 配置来源的存在性闭集：present 表示来源实际存在，absent 表示已探测但不含内容。
ConfigSourcePresence = Literal["present", "absent"]


def validate_config_source_uri(uri: str | None) -> str | None:
    """来源与 schema 复用唯一 URI grammar；不可寻址来源保留显式 None。"""
    if uri is None:
        return None
    try:
        parsed = parse_resource_uri(uri)
        if parsed.kind != "config":
            raise ValueError("配置来源引用必须指向 config 资源")
    except ValueError as error:
        # 普通错误只含 grammar 规则；非法原值仅留在具名原始诊断入口。
        report_failure(error, detail=f"配置来源 URI 合同错误: uri={uri!r}", diagnostic_logger=logger)
        raise
    return uri


ConfigSourceURI = Annotated[
    str | None,
    AfterValidator(validate_config_source_uri),
    PlainSerializer(validate_config_source_uri),
]


@dataclass(frozen=True, slots=True)
class ConfigSource:
    """描述一个配置层及其在最终配置中的优先级。"""

    # 来源位置以 URI 表达；不可寻址的来源（如 runtime_override）为 None。
    # 真实路径永不在此
    # 持久化或对外，只在读取该来源内容的调用栈内出现。
    uri: str | None
    layer: ConfigSourceLayer
    precedence: int
    loaded: bool
    source_key: str | None = None
    presence: ConfigSourcePresence = "present"
    layer_revision: int | None = None
    layer_digest: str | None = None
    source_generation: int | None = None

    def __post_init__(self) -> None:
        validate_config_source_uri(self.uri)


@dataclass(frozen=True, slots=True)
class StableConfigFile:
    """描述一次前后字节一致的 JSONC 文件读取。"""

    path: Path
    presence: ConfigSourcePresence
    raw_bytes: bytes | None
    digest: str | None
    stat_signature: tuple[int, int, int, int] | None = None


def _config_file_stat_signature(stat_result: os.stat_result) -> tuple[int, int, int, int]:
    """提取用于 TOCTOU 检查的最小文件身份签名。"""

    return (
        int(stat_result.st_dev),
        int(stat_result.st_ino),
        int(stat_result.st_size),
        int(stat_result.st_mtime_ns),
    )


def read_stable_config_file(path: Path, *, attempts: int = 3) -> StableConfigFile:
    """读取稳定文件快照；文件在读取期间变化时直接报错。"""

    if attempts < 1:
        raise ValueError("稳定配置文件读取次数必须大于 0")

    operation = "resolve"
    try:
        resolved_path = path.expanduser().resolve()
        for _ in range(attempts):
            operation = "stat_before"
            try:
                before = resolved_path.stat()
            except FileNotFoundError:
                return StableConfigFile(
                    path=resolved_path,
                    presence="absent",
                    raw_bytes=None,
                    digest=None,
                    stat_signature=None,
                )
            operation = "read"
            raw_bytes = resolved_path.read_bytes()
            operation = "stat_after"
            try:
                after = resolved_path.stat()
            except FileNotFoundError:
                continue
            if (
                before.st_dev == after.st_dev
                and before.st_ino == after.st_ino
                and before.st_size == after.st_size
                and before.st_mtime_ns == after.st_mtime_ns
            ):
                return StableConfigFile(
                    path=resolved_path,
                    presence="present",
                    raw_bytes=raw_bytes,
                    digest=hashlib.sha256(raw_bytes).hexdigest(),
                    stat_signature=_config_file_stat_signature(after),
                )
    except OSError as error:
        # strerror 自身也可能包含位置；普通状态只发布错误事实，诊断保留原文。
        detail = f"配置文件读取失败: operation={operation}, error={type(error).__name__}, errno={error.errno}"
        if (winerror := getattr(error, "winerror", None)) is not None:
            detail += f", winerror={winerror}"
        report_failure(error, detail=f"配置来源文件读取失败: operation={operation} path={path}", diagnostic_logger=logger)
        raise type(error)(error.errno, detail) from error

    raise RuntimeError("配置文件在读取期间持续变化，无法建立稳定快照")


def verify_stable_config_file(snapshot: StableConfigFile) -> None:
    """在持久化 source layer 前确认文件仍是已解析的那一版。"""

    current = read_stable_config_file(snapshot.path)
    if (
        current.presence != snapshot.presence
        or current.digest != snapshot.digest
        or current.stat_signature != snapshot.stat_signature
    ):
        raise RuntimeError("配置文件在解析后发生变化，拒绝提交 source layer")


def _jsonc_tree_text(tree: Tree) -> str:
    """沿原 JSONC 语法树直接输出 JSON，避免通用 Reconstructor 逐节点重新解析。"""
    kind, children = tree.data, tree.children
    if kind in {"string", "number"}:
        return str(children[0])
    if kind in {"true", "false", "null"}:
        return kind
    if kind == "pair":
        return ":".join(_jsonc_tree_text(child) for child in children)
    opening, closing = {"array": ("[", "]"), "object": ("{", "}")}[kind]
    return opening + ",".join(
        _jsonc_tree_text(child) for child in children if isinstance(child, Tree)
    ) + closing


def _reject_non_json_constant(value: str) -> None:
    raise ValueError(f"{value} 不是 JSON 数值")


def parse_stable_config_file(
    snapshot: StableConfigFile,
) -> dict[str, object] | None:
    """解析已经建立的稳定 JSONC 快照；absent 文件返回 None。"""

    if snapshot.presence == "absent":
        return None
    if snapshot.raw_bytes is None:
        raise RuntimeError("present 配置快照缺少文件内容")
    try:
        text = snapshot.raw_bytes.decode("utf-8")
    except UnicodeDecodeError as error:
        raise ValueError(
            f"配置 UTF-8 解码失败: byte_start={error.start}, byte_end={error.end}: {error.reason}"
        ) from error
    try:
        try:
            # 普通 JSON 是 JSONC 的子集。配置写入通常生成这一格式。
            parsed = json.loads(text, parse_constant=_reject_non_json_constant)
        except ValueError:
            try:
                tree = jsonc_parser.parse(text)
            except UnexpectedCharacters:
                raise ValueError("Unable to parse text", text)
            # 注释、尾逗号和语法诊断仍使用原 JSONC grammar。
            parsed = json.loads(_jsonc_tree_text(tree))
    except Exception as error:
        # commentjson 的解析异常没有共同基类，且正文可能包含整份配置或 token。
        # 此边界只发布类型和结构化位置；原始原因完整保留，不在响应层截断或脱敏。
        if isinstance(error, json.JSONDecodeError):
            position = f"normalized_json_line={error.lineno}, column={error.colno}"
        else:
            parser_error = error.__context__ if type(error) is ValueError else error
            line = getattr(parser_error, "line", None)
            column = getattr(parser_error, "column", None)
            position = (
                f"line={line}, column={column}"
                if isinstance(line, int) and isinstance(column, int)
                else "position=unavailable"
            )
        raise ValueError(
            f"配置 JSONC 解析失败: parser_error={type(error).__name__}, {position}"
        ) from error
    if not isinstance(parsed, dict):
        raise TypeError("配置文件根节点必须是对象")
    return parsed


def config_revision(config: dict[str, object]) -> str:
    """根据最终配置内容生成稳定修订号。"""

    canonical_json = json.dumps(
        config,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(canonical_json.encode("utf-8")).hexdigest()
