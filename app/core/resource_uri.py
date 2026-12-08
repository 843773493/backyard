"""资源 URI 的纯 grammar 与构造：boxteam:// 的唯一实现。

规范 URI 只表达逻辑 scope/kind/name，不携带 revision、物理路径、endpoint
或 credential。结构与身份段遵守严格 ASCII profile；文件 child 按原规则
解码一次，更改的来源层级复用同一文件 grammar。URI 是安全展示/引用层，不是
identity、capability、dedupe 或幂等 key。
"""

from __future__ import annotations

import re
import string
from collections.abc import Sequence
from dataclasses import dataclass
from functools import lru_cache
from typing import Final, Literal
from urllib.parse import quote, unquote

from app.core.identifier import validate_session_id

_SCHEME: Final = "boxteam://"
_SCOPE_KEYWORDS: Final = frozenset({"workspace", "user", "gateway", "inline"})
# 语法 kind 闭集（parse_resource_uri 侧）；与 values.py 的描述符闭集 _DESCRIPTOR_KINDS 是两个
# 独立闭集，不可混用。「config」承载配置来源文件本身，「session」承载会话上下文资源
# （工作区集合根、Session 定位和 Thread 定位）。
_RESOURCE_KINDS: Final = frozenset({"agent-spec", "skills", "config", "session", "workspace", "folder", "files", "attachments", "changes"})
_NAME_CHARSET: Final = frozenset(string.ascii_letters + string.digits + "_-")
_INVALID_PERCENT_ESCAPE: Final = re.compile(r"%(?![0-9A-Fa-f]{2})")
_CONTROL_CHAR: Final = re.compile(r"[\x00-\x1f\x7f-\x9f]")
_DIRECTORY_ID: Final = re.compile(r"[0-9a-f]{12}7[0-9a-f]{3}[89ab][0-9a-f]{15}")
_GATEWAY_ID: Final = re.compile(r"gateway_[0-9a-f]{32}")
# 产物末段保留原 owner 的业务 profile；工具结果的固定 .txt 不代表开放文件 child。
_SESSION_ARTIFACT_ID_PATTERNS: Final = {
    "attachments": re.compile(r"att_[0-9a-f]{32}"),
    "tool-results": re.compile(r"tool_[0-9a-f]{24}\.txt"),
}

_GRAMMAR_REASON_CODES: Final = frozenset(
    {
        "empty_uri",
        "unknown_scheme",
        "scheme_case_error",
        "userinfo_rejected",
        "query_rejected",
        "fragment_rejected",
        "backslash_rejected",
        "control_char_rejected",
        "invalid_percent_encoding",
        "invalid_path_encoding",
        "non_ascii_rejected",
        "empty_segment",
        "dot_segment",
        "invalid_character",
        "case_error",
        "unknown_scope",
        "unknown_resource_kind",
        "malformed_path",
    }
)


class ResourceUriGrammarError(ValueError):
    """URI grammar 拒绝；公开说明仅含规则，原输入不得写入异常文本。"""

    def __init__(self, reason_code: str, message: str) -> None:
        if reason_code not in _GRAMMAR_REASON_CODES:
            raise ValueError(f"未知 ResourceUriGrammarError reason_code: {reason_code}")
        super().__init__(message)
        self.reason_code = reason_code


@dataclass(frozen=True, slots=True)
class ParsedResourceUri:
    """一次严格解析后的逻辑地址；不含任何 locator/credential 语义。

    `scope_id` 对 workspace/gateway/inline/user 分别是对应 identity（user 为单用户
    本地程序约定值 `local`）；`logical_name` 对 skills 是 skill name，对 agent-spec
    是固定 `root/AGENTS.md`。
    """

    scope: str
    scope_id: str
    kind: str
    logical_name: str
    display_uri: str
    gateway_authority: str | None
    # resources/{kind}/ 之后的身份与解码后的文件 segment；skills 的 logical_name
    # 只取包名，文件名逐字保留。changes 尾部保存原 Session、范围及规范源文件 URI。
    # config/session 的 logical_name 即身份尾段逐段拼接。
    tail_segments: tuple[str, ...]
    session_artifact_kind: Literal["attachments", "tool-results"] | None = None

    @property
    def attachment_id(self) -> str | None:
        """目录引用和旧历史引用共用附件身份分类，不在消费者复制模板。"""
        if self.kind == "attachments":
            return self.tail_segments[0]
        if self.session_artifact_kind == "attachments":
            return self.tail_segments[2]
        return None


def _reject_identity_escape(segment: str) -> None:
    if "%" in segment:
        raise ResourceUriGrammarError(
            "invalid_percent_encoding", "URI 结构或身份段不得使用百分号编码"
        )


def _validate_dynamic_segment(segment: str, *, field: str) -> None:
    _reject_identity_escape(segment)
    if not segment:
        raise ResourceUriGrammarError("empty_segment", f"URI {field} 不得为空")
    if segment in (".", ".."):
        raise ResourceUriGrammarError(
            "dot_segment", f"URI {field} 不得是 '.' 或 '..'"
        )
    if not _NAME_CHARSET.issuperset(segment):
        raise ResourceUriGrammarError(
            "invalid_character", f"URI {field} 含未登记字符"
        )


def _encode_file_segment(segment: str) -> str:
    if not segment:
        raise ResourceUriGrammarError("empty_segment", "URI 文件段不得为空")
    if segment in (".", ".."):
        raise ResourceUriGrammarError("dot_segment", "URI 文件段不得是 '.' 或 '..'")
    if "/" in segment:
        raise ResourceUriGrammarError("invalid_character", "URI 文件段不得包含分隔符")
    if "\\" in segment:
        raise ResourceUriGrammarError("backslash_rejected", "URI 文件段不得包含反斜杠")
    # 原生文件名可含换行；公开 URI 只允许百分号编码，整条 URI 仍拒绝裸控制字符。
    if _CONTROL_CHAR.search(segment.replace("\n", "").replace("\r", "")):
        raise ResourceUriGrammarError("control_char_rejected", "URI 文件段含控制字符")
    try:
        return quote(segment, safe="", encoding="utf-8", errors="strict")
    except UnicodeEncodeError as error:
        raise ResourceUriGrammarError(
            "invalid_path_encoding", "URI 文件段无法编码为 UTF-8"
        ) from error


def _decode_file_segment(segment: str) -> str:
    if _INVALID_PERCENT_ESCAPE.search(segment):
        raise ResourceUriGrammarError(
            "invalid_percent_encoding", "URI 文件段含非法百分号编码"
        )
    try:
        return unquote(segment, encoding="utf-8", errors="strict")
    except UnicodeDecodeError as error:
        raise ResourceUriGrammarError(
            "invalid_path_encoding", "URI 文件段不是有效 UTF-8"
        ) from error


def _parse_scope(segment: str) -> str:
    _reject_identity_escape(segment)
    if segment in _SCOPE_KEYWORDS:
        return segment
    if segment.lower() in _SCOPE_KEYWORDS:
        raise ResourceUriGrammarError(
            "case_error", "URI scope 大小写错误，必须全小写"
        )
    raise ResourceUriGrammarError("unknown_scope", "URI scope 未登记")


def _parse_kind(segment: str) -> str:
    _reject_identity_escape(segment)
    if segment in _RESOURCE_KINDS:
        return segment
    if segment.lower() in _RESOURCE_KINDS:
        raise ResourceUriGrammarError(
            "case_error", "URI 资源 kind 大小写错误"
        )
    raise ResourceUriGrammarError(
        "unknown_resource_kind", "URI 资源 kind 未登记"
    )


def _expect_fixed_segment(segment: str, expected: str) -> None:
    _reject_identity_escape(segment)
    if segment == expected:
        return
    if segment.lower() == expected.lower():
        raise ResourceUriGrammarError(
            "case_error", f"URI 固定 segment 大小写错误，期望 {expected!r}"
        )
    raise ResourceUriGrammarError(
        "malformed_path", f"URI 固定 segment 不匹配，期望 {expected!r}"
    )


def _validate_directory_root(scope: str, scope_id: str, kind: str, root: str) -> None:
    if kind == "skills":
        _validate_dynamic_segment(root, field="skill name")
    elif kind == "attachments":
        if scope != "workspace":
            raise ResourceUriGrammarError("malformed_path", "附件目录只属于 workspace scope")
        _validate_dynamic_segment(root, field="attachment id")
        if _SESSION_ARTIFACT_ID_PATTERNS["attachments"].fullmatch(root) is None:
            raise ResourceUriGrammarError("invalid_character", "附件目录必须使用稳定 attachment_id")
    elif scope == "workspace":
        _expect_fixed_segment(root, "root")
    elif scope == "gateway":
        _validate_dynamic_segment(root, field="directory id")
        if _GATEWAY_ID.fullmatch(scope_id) is None or _DIRECTORY_ID.fullmatch(root) is None:
            raise ResourceUriGrammarError("invalid_character", "Gateway files 根必须使用真实 Gateway ID 和 UUIDv7 directory_id")
    else:
        raise ResourceUriGrammarError("malformed_path", "files 只属于 workspace 或 gateway scope")


def _parsed(
    scope: str,
    scope_id: str,
    kind: str,
    tail_segments: Sequence[str],
    logical_name: str,
    display_uri: str,
    gateway_authority: str | None,
    session_artifact_kind: Literal["attachments", "tool-results"] | None = None,
) -> ParsedResourceUri:
    return ParsedResourceUri(
        scope=scope,
        scope_id=scope_id,
        kind=kind,
        logical_name=logical_name,
        display_uri=display_uri,
        gateway_authority=gateway_authority,
        tail_segments=tuple(tail_segments),
        session_artifact_kind=session_artifact_kind,
    )


def parse_resource_uri(
    uri: str, *, local_gateway_id: str | None = None, _file_reference_only: bool = False,
) -> ParsedResourceUri:
    """严格解析 boxteam:// 资源 URI；任何拒绝都先于一切资源访问。"""
    if not isinstance(uri, str) or not uri:
        raise ResourceUriGrammarError("empty_uri", "URI 必须是非空字符串")
    if "\\" in uri:
        raise ResourceUriGrammarError("backslash_rejected", "URI 不得包含反斜杠")
    if "?" in uri:
        raise ResourceUriGrammarError("query_rejected", "URI 不得携带 query")
    if "#" in uri:
        raise ResourceUriGrammarError("fragment_rejected", "URI 不得携带 fragment")
    if _CONTROL_CHAR.search(uri):
        raise ResourceUriGrammarError("control_char_rejected", "URI 含控制字符")
    if not uri.isascii():
        raise ResourceUriGrammarError("non_ascii_rejected", "URI 必须是纯 ASCII")
    if " " in uri:
        raise ResourceUriGrammarError("invalid_character", "URI 空格必须在文件段编码为 %20")
    if not uri.startswith(_SCHEME):
        if uri.lower().startswith(_SCHEME):
            raise ResourceUriGrammarError(
                "scheme_case_error", "URI scheme 大小写错误，必须全小写"
            )
        raise ResourceUriGrammarError("unknown_scheme", f"URI 只接受 {_SCHEME} scheme")

    rest = uri[len(_SCHEME) :]
    if "@" in rest.split("/", 1)[0]:
        raise ResourceUriGrammarError("userinfo_rejected", "URI 不得携带 userinfo")

    segments = rest.split("/")
    if any(segment == "" for segment in segments):
        raise ResourceUriGrammarError("empty_segment", "URI 不得有空 segment")

    authority = None
    if len(segments) > 1 and segments[0].lower() not in _SCOPE_KEYWORDS and segments[1] in _SCOPE_KEYWORDS:
        authority = segments.pop(0)
        _validate_dynamic_segment(authority, field="gateway authority")
        if authority == local_gateway_id:
            authority = None
            uri = _SCHEME + "/".join(segments)
    scope = _parse_scope(segments[0])
    body = segments[1:]

    if scope == "workspace" and len(body) == 1:
        _validate_dynamic_segment(body[0], field="workspace id")
        return _parsed(scope, body[0], "workspace", (), body[0], uri, authority)

    if len(body) < 3:
        raise ResourceUriGrammarError(
            "malformed_path",
            f"资源 URI 必须是 boxteam://{scope}/{{id}}/resources/{{kind}}/...",
        )
    _validate_dynamic_segment(body[0], field="scope id")
    _expect_fixed_segment(body[1], "resources")
    kind = _parse_kind(body[2])
    tails = body[3:]
    if _file_reference_only and kind not in {"files", "attachments"}:
        raise ResourceUriGrammarError("malformed_path", "更改来源必须是普通文件或附件目录 child URI")

    if kind == "changes":
        if scope != "workspace" or len(tails) < 3:
            raise ResourceUriGrammarError("malformed_path", "更改 URI 必须包含 Workspace、Session、变更范围与一个文件引用")
        _validate_change_identity(tails[0], tails[1])
        file_uri = _change_file_reference(_SCHEME + "/".join(tails[2:]), authority or local_gateway_id)
        tails = [tails[0], tails[1], file_uri]
        body[3:] = [*tails[:2], file_uri.removeprefix(_SCHEME)]
        prefix = () if authority is None else (authority,)
        uri = _SCHEME + "/".join((*prefix, scope, *body))
        return _parsed(scope, body[0], kind, tails, "/".join(tails), uri, authority)

    if kind == "workspace":
        raise ResourceUriGrammarError("malformed_path", "Workspace 容器必须使用 boxteam://workspace/{id}")
    if kind == "folder":
        if scope != "workspace" or len(tails) != 1:
            raise ResourceUriGrammarError("malformed_path", "Folder 容器必须使用 Workspace 内的单个稳定 Folder ID")
        _validate_dynamic_segment(tails[0], field="folder id")
        return _parsed(scope, body[0], kind, tails, tails[0], uri, authority)

    if kind in {"skills", "files", "attachments"}:
        if not tails:
            raise ResourceUriGrammarError(
                "malformed_path",
                f"{kind} URI 必须携带已登记的目录根",
            )
        _validate_directory_root(scope, body[0], kind, tails[0])
        children = [_decode_file_segment(segment) for segment in tails[1:]]
        body[3:] = [tails[0], *(_encode_file_segment(child) for child in children)]
        prefix = () if authority is None else (authority,)
        uri = _SCHEME + "/".join((*prefix, scope, *body))
        tails = [tails[0], *children]
        return _parsed(scope, body[0], kind, tails, tails[0], uri, authority)

    if kind == "agent-spec":
        if len(tails) != 2:
            raise ResourceUriGrammarError(
                "malformed_path",
                f"agent-spec URI 必须是 boxteam://{scope}/{{id}}/resources/agent-spec/"
                "root/AGENTS.md",
            )
        _expect_fixed_segment(tails[0], "root")
        _expect_fixed_segment(tails[1], "AGENTS.md")
        return _parsed(scope, body[0], kind, tails, "root/AGENTS.md", uri, authority)

    if kind == "session" and len(tails) >= 2 and tails[1].lower() in _SESSION_ARTIFACT_ID_PATTERNS:
        # 所有段都是业务身份：先拒绝 escape，再校验结构与原 owner 的 ID profile。
        for tail in tails:
            _reject_identity_escape(tail)
        if scope != "workspace" or len(tails) != 3:
            raise ResourceUriGrammarError(
                "malformed_path", "Session 产物必须精确指向 Workspace 内的单个附件或工具结果",
            )
        artifact_kind = tails[1].lower()
        _expect_fixed_segment(tails[1], artifact_kind)
        _validate_dynamic_segment(tails[0], field="session id")
        try:
            validate_session_id(tails[0])
        except ValueError as error:
            raise ResourceUriGrammarError(
                "invalid_character", "Session 产物的 session_id 非法",
            ) from error
        if tails[2] in {".", ".."}:
            raise ResourceUriGrammarError("dot_segment", "Session 产物 ID 不得是点段")
        if _SESSION_ARTIFACT_ID_PATTERNS[artifact_kind].fullmatch(tails[2]) is None:
            raise ResourceUriGrammarError(
                "invalid_character", "Session 产物 ID 不符合原 owner profile",
            )
        return _parsed(
            scope, body[0], kind, tails, "/".join(tails), uri, authority,
            "attachments" if artifact_kind == "attachments" else "tool-results",
        )

    if kind == "session" and scope == "workspace" and len(tails) == 5 and tails[1] == "threads" and tails[3] == "items":
        for tail in tails[:4]:
            _validate_dynamic_segment(tail, field="Item owner")
        # canonical Item 的 ID 可含冒号等字符；只在本身份段编码，不扩大其它身份 grammar。
        item_id = _decode_file_segment(tails[4])
        if _encode_file_segment(item_id) != tails[4]:
            raise ResourceUriGrammarError("invalid_path_encoding", "Item ID 必须采用规范的单段编码")
        return _parsed(scope, body[0], kind, (*tails[:4], item_id), "/".join((*tails[:4], item_id)), uri, authority)

    # config 需要逻辑身份尾段；只有 workspace session 可以用空尾段表示集合根。
    if not tails and (
        kind == "config" or (kind == "session" and scope != "workspace")
    ):
        raise ResourceUriGrammarError(
            "malformed_path",
            f"{kind} URI 必须携带规范化尾段: boxteam://{scope}/{{id}}/resources/"
            f"{kind}/{{...canonical path segments}}",
        )
    for tail in tails:
        _validate_dynamic_segment(tail, field=f"{kind} path")
    return _parsed(scope, body[0], kind, tails, "/".join(tails), uri, authority)


def parse_session_thread_uri(
    uri: str, *, local_gateway_id: str | None = None,
) -> tuple[ParsedResourceUri, str, str | None]:
    """统一 Session/Thread 模板；Session 的 main 身份仍由 catalog 显式解析。"""
    parsed = parse_resource_uri(uri, local_gateway_id=local_gateway_id)
    if parsed.scope != "workspace" or parsed.kind != "session":
        raise ResourceUriGrammarError("malformed_path", "Session/Thread URI 必须属于 Workspace Session 资源")
    tails = parsed.tail_segments
    if len(tails) == 1:
        return parsed, tails[0], None
    if len(tails) == 3 and tails[1] == "threads":
        return parsed, tails[0], tails[2]
    raise ResourceUriGrammarError("malformed_path", "Session/Thread URI 必须精确指向 session_id 或 session_id/threads/thread_id")


def parse_thread_item_uri(uri: str, *, local_gateway_id: str | None = None) -> tuple[ParsedResourceUri, str, str, str]:
    """Item 地址固定到真实 Thread，不携带正文或展示序号。"""
    parsed = parse_resource_uri(uri, local_gateway_id=local_gateway_id)
    tails = parsed.tail_segments
    if parsed.scope != "workspace" or parsed.kind != "session" or len(tails) != 5 or tails[1] != "threads" or tails[3] != "items":
        raise ResourceUriGrammarError("malformed_path", "Item URI 必须精确指向 session_id/threads/thread_id/items/item_id")
    return parsed, tails[0], tails[2], tails[4]


def thread_resource_uri(
    workspace_id: str, session_id: str, thread_id: str, *, gateway_authority: str | None = None, item_id: str | None = None,
) -> str:
    return resource_display_uri(
        scope="workspace", scope_id=workspace_id, kind="session",
        tail_segments=(session_id, "threads", thread_id, *(("items", item_id) if item_id is not None else ())), gateway_authority=gateway_authority,
    )


def resource_display_uri(
    *, scope: str, scope_id: str, kind: str, tail_segments: Sequence[str],
    gateway_authority: str | None = None,
) -> str:
    """按 kind 构造规范 display URI；URI 构造的唯一通用入口。

    scope/scope_id/kind 取自同一套闭集，文件 child 接收未编码文件名，逐段编码后
    立即走 `parse_resource_uri` 校验；构造与解析使用相同的身份和文件规则。
    """
    if scope not in _SCOPE_KEYWORDS:
        raise ResourceUriGrammarError("unknown_scope", "URI scope 未登记")
    if kind not in _RESOURCE_KINDS:
        raise ResourceUriGrammarError(
            "unknown_resource_kind", "URI 资源 kind 未登记"
        )
    _validate_dynamic_segment(scope_id, field="scope id")
    if gateway_authority is not None:
        _validate_dynamic_segment(gateway_authority, field="gateway authority")
    identity_segments = tail_segments[:2] if kind == "changes" else tail_segments
    if any("/" in segment for segment in identity_segments):
        raise ResourceUriGrammarError("invalid_character", "URI 构造的单个尾段不得包含分隔符")
    if kind == "changes":
        if scope != "workspace" or len(tail_segments) != 3:
            raise ResourceUriGrammarError("malformed_path", "更改 URI 必须包含 Workspace、Session、变更范围与一个文件引用")
        _validate_change_identity(tail_segments[0], tail_segments[1])
        file_uri = _change_file_reference(tail_segments[2], gateway_authority)
        tail_segments = (*tail_segments[:2], file_uri.removeprefix(_SCHEME))
    if kind in {"skills", "files", "attachments"} and tail_segments:
        _validate_directory_root(scope, scope_id, kind, tail_segments[0])
        tail_segments = (
            tail_segments[0], *(_encode_file_segment(segment) for segment in tail_segments[1:])
        )
    elif kind == "session" and len(tail_segments) == 5 and tail_segments[1] == "threads" and tail_segments[3] == "items":
        tail_segments = (*tail_segments[:4], _encode_file_segment(tail_segments[4]))
    prefix = () if gateway_authority is None else (gateway_authority,)
    if kind == "workspace":
        if scope != "workspace" or tail_segments:
            raise ResourceUriGrammarError("malformed_path", "Workspace 容器不接受尾段")
        uri = _SCHEME + "/".join((*prefix, scope, scope_id))
    else:
        uri = _SCHEME + "/".join((*prefix, scope, scope_id, "resources", kind, *tail_segments))
    return parse_resource_uri(uri).display_uri


def _validate_change_identity(session_id: str, selection: str) -> None:
    _validate_dynamic_segment(session_id, field="session id")
    _validate_dynamic_segment(selection, field="changeset")
    try:
        validate_session_id(session_id)
    except ValueError as error:
        raise ResourceUriGrammarError("invalid_character", "更改的 session_id 非法") from error
    if selection != "all" and re.fullmatch(
        r"(?:turn_[0-9a-f]{32}|turn-replay-[0-9a-f]{32})", selection,
    ) is None:
        raise ResourceUriGrammarError("invalid_character", "更改范围必须是 all 或原 turn_id")


def _change_file_reference(uri: str, gateway_id: str | None) -> str:
    # 只允许文件 child；递归解析在 kind 分支前拒绝其它类型，不接受嵌套更改引用。
    parsed = parse_resource_uri(uri, local_gateway_id=gateway_id, _file_reference_only=True)
    if len(parsed.tail_segments) < 2:
        raise ResourceUriGrammarError("malformed_path", "更改必须指向文件，不能使用目录根")
    return resource_display_uri(scope=parsed.scope, scope_id=parsed.scope_id, kind=parsed.kind,
                                tail_segments=parsed.tail_segments, gateway_authority=parsed.gateway_authority or gateway_id)


def change_resource_uri(
    workspace_id: str, session_id: str, changeset_id: str, file_uri: str,
    *, gateway_authority: str | None = None,
) -> str:
    """当前变更文件的逻辑地址；edit_id 与正文仍归原变更 owner，不写入 URI。"""
    if changeset_id != "all" and not changeset_id.startswith("turn:"):
        raise ResourceUriGrammarError("invalid_character", "changeset_id 必须是 all 或 turn:turn_id")
    selection = changeset_id.removeprefix("turn:") if changeset_id.startswith("turn:") else changeset_id
    return resource_display_uri(scope="workspace", scope_id=workspace_id, kind="changes",
                                tail_segments=(session_id, selection, file_uri), gateway_authority=gateway_authority)


def parse_change_resource_uri(
    uri: str, *, local_gateway_id: str | None = None,
) -> tuple[ParsedResourceUri, str, str, str]:
    """返回原 Session、changeset_id 和文件 URI，不解析文件系统或变更正文。"""
    parsed = parse_resource_uri(uri, local_gateway_id=local_gateway_id)
    if parsed.kind != "changes":
        raise ResourceUriGrammarError("malformed_path", "资源引用不是会话文件更改")
    session_id, selection, file_uri = parsed.tail_segments
    file = parse_resource_uri(file_uri, local_gateway_id=parsed.gateway_authority or local_gateway_id, _file_reference_only=True)
    return parsed, session_id, "all" if selection == "all" else "turn:" + selection, file.display_uri


def file_uri_root(uri: str) -> str:
    parsed = parse_resource_uri(uri)
    if parsed.kind not in {"files", "attachments"}:
        raise ValueError("文件入口只接受 files 或 attachments 资源 URI")
    return resource_display_uri(scope=parsed.scope, scope_id=parsed.scope_id, kind=parsed.kind,
                                tail_segments=parsed.tail_segments[:1], gateway_authority=parsed.gateway_authority)


@lru_cache(maxsize=256)
def _parse_parent_resource_uri(uri: str) -> ParsedResourceUri:
    return parse_resource_uri(uri)


def file_uri_child(uri: str, *parts: str) -> str:
    parsed = (
        _parse_parent_resource_uri(uri)
        if isinstance(uri, str)
        else parse_resource_uri(uri)
    )
    if parsed.kind not in {"files", "attachments"}:
        raise ValueError("文件 child 必须属于 files 或 attachments 资源")
    if any("/" in part for part in parts):
        raise ResourceUriGrammarError("invalid_character", "URI 构造的单个尾段不得包含分隔符")
    # 父 URI 已规范化；只校验并编码新增文件段，不重复解析整条已知路径。
    return "/".join((parsed.display_uri, *(_encode_file_segment(part) for part in parts)))


def session_artifact_uri(
    workspace_id: str, session_id: str, artifact_kind: Literal["attachments", "tool-results"], artifact_id: str,
    *, gateway_authority: str | None = None,
) -> str:
    """产物保留原业务 ID，只经公共构造器登记单文件引用。"""
    return resource_display_uri(scope="workspace", scope_id=workspace_id, kind="session",
                                tail_segments=(session_id, artifact_kind, artifact_id), gateway_authority=gateway_authority)


def parse_session_artifact_uri(uri: str, *, local_gateway_id: str | None = None) -> ParsedResourceUri:
    """复用公共 grammar；领域对象或目录不能冒充会话产物。"""
    parsed = parse_resource_uri(uri, local_gateway_id=local_gateway_id)
    if parsed.session_artifact_kind is None:
        raise ResourceUriGrammarError("malformed_path", "资源引用必须精确指向一个会话产物")
    return parsed


def parse_attachment_uri(
    uri: str, *, local_gateway_id: str | None = None, require_file: bool = False,
) -> ParsedResourceUri:
    """附件目录/文件及已封存 Session 引用均由同一 grammar 严格解析。"""
    parsed = parse_resource_uri(uri, local_gateway_id=local_gateway_id)
    if parsed.attachment_id is None:
        raise ResourceUriGrammarError("malformed_path", "资源引用必须指向附件")
    if require_file and parsed.kind == "attachments" and len(parsed.tail_segments) == 1:
        raise ResourceUriGrammarError("malformed_path", "附件输入必须明确指向目录内文件")
    return parsed


def parse_message_attachment_uri(uri: str, *, local_gateway_id: str | None = None) -> ParsedResourceUri:
    """消息可引用普通文件或受管附件；可解析不代表获得对应 owner 的能力。"""
    parsed = parse_resource_uri(uri, local_gateway_id=local_gateway_id)
    if parsed.kind != "files":
        return parse_attachment_uri(uri, local_gateway_id=local_gateway_id, require_file=True)
    if len(parsed.tail_segments) == 1:
        raise ResourceUriGrammarError("malformed_path", "消息附件必须明确指向文件，不能使用目录根")
    return parsed


def workspace_agent_spec_display_uri(workspace_id: str) -> str:
    """构造并校验 workspace AGENTS 规范 display URI。"""
    return resource_display_uri(
        scope="workspace",
        scope_id=workspace_id,
        kind="agent-spec",
        tail_segments=("root", "AGENTS.md"),
    )


def skill_display_uri(*, scope: str, scope_id: str, skill_name: str) -> str:
    """构造并校验 workspace/Gateway/inline Skill 规范 display URI。"""
    _validate_dynamic_segment(skill_name, field="skill name")
    return resource_display_uri(
        scope=scope,
        scope_id=scope_id,
        kind="skills",
        tail_segments=(skill_name, "SKILL.md"),
    )
