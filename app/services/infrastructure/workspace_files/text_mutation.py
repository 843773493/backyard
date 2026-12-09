"""工作区文本修改的唯一执行链；补丁与精确编辑匹配执行时的当前内容。"""
from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path, PureWindowsPath

from app.core.exceptions import ForbiddenError
from app.core.failures import file_access_error_detail, mark_public_failure
from app.core.hashing import sha256_hex
from app.core.path_utils import is_resource_uri_input, resolve_native_file_path
from app.core.resource_uri import ResourceUriGrammarError, parse_resource_uri
from app.core.trace_middleware import get_current_gateway_id
from app.services.infrastructure.resource_platform.virtual_resources.resolver import (
    ResourceUriResolveError,
)
from app.services.infrastructure.workspace_files.mutation_lock import (
    workspace_file_mutation_lock,
)
from app.services.infrastructure.workspace_files.paths import WorkspaceFilePaths
from app.services.infrastructure.workspace_files.text_journal import (
    update_text_mutation_journal,
    write_text_mutation_journal,
)
from app.services.infrastructure.workspace_files.text_publication import (
    FilePreimage,
    WorkspaceFileConflictError,
    delete_file_content,
    read_file_preimage,
    write_file_content,
)

_MAX_FILE_BYTES = 33554432


class TextMutationOutputLimitError(ValueError):
    pass


@dataclass(frozen=True, slots=True)
class TextEdit:
    source: str
    operation: str
    prepare: Callable[[FilePreimage | None], bytes | None]
    destination: str | None = None

    @property
    def names(self) -> tuple[str, ...]:
        return (self.source,) if self.destination is None else (self.destination, self.source)


@dataclass(frozen=True, slots=True)
class TextTarget:
    uri: str
    path: Path


@dataclass(frozen=True, slots=True)
class TextPublication:
    target: TextTarget
    before: FilePreimage | None
    content: bytes | None
    operation: str
    mode: int | None = None

    def before_record(self) -> dict[str, object]:
        return {"uri": self.target.uri, "before_exists": self.before is not None,
                "before_content": _journal_text(None if self.before is None else self.before.content)}

    def wire_bytes(self) -> int:
        return len(json.dumps([self.before_record(), _journal_text(self.content)], ensure_ascii=False).encode("utf-8")) + 4096


def resolve_text_target(paths: WorkspaceFilePaths, target: str) -> tuple[Path, str]:
    if is_resource_uri_input(target):
        parsed = parse_resource_uri(target, local_gateway_id=get_current_gateway_id())
        if parsed.gateway_authority is not None:
            raise ResourceUriResolveError("capability_denied", "本机条件发布入口不接受另一个 Gateway 的目标")
        if parsed.scope != "workspace" or parsed.kind not in {"files", "attachments"}:
            raise ResourceUriResolveError("capability_denied", "该资源没有工作区文本写入能力")
        if parsed.scope_id != paths.workspace_id:
            raise ResourceUriResolveError("unknown_resource", "不是本次固定工作区目标")
    try:
        path, uri = paths.resolve(target, reject_symlink=True, allow_external=False)
    except ForbiddenError as error:
        raise ResourceUriResolveError("capability_denied", "文本目标越出工作区写入能力") from error
    return path, uri


def execute_text_mutation(*, paths: WorkspaceFilePaths, target: str, edits: list[TextEdit],
                          authorize: Callable[[str], None] | None = None, patch: bool = False,
                          explanation: str = "", max_journal_bytes: int | None = None) -> dict[str, object]:
    workspace = paths.workspace
    root, root_uri = resolve_text_target(paths, target)
    result: dict[str, object] | None = None
    read_limit = _MAX_FILE_BYTES if max_journal_bytes is None else min(_MAX_FILE_BYTES, max_journal_bytes)
    try:
        with paths.access(target, for_write=True), workspace_file_mutation_lock(workspace):
            if not root.is_dir():
                error = NotADirectoryError("文本修改目标必须是已存在的目录根")
                raise mark_public_failure(error, str(error))
            names = [name for edit in edits for name in edit.names]
            validate_text_paths(names, root)
            targets = _resolve_targets(names, root, root_uri, paths, authorize)

            # 多文件先整批匹配。执行时每个补丁段再读源文件并重新定位；精确编辑直接使用这次读取。
            planned = []
            remaining = max_journal_bytes
            for edit in edits:
                group = _prepare_edit(edit, targets, read_limit, executing=False)
                if remaining is not None:
                    remaining = _reserve(remaining, group)
                planned.append(group)
            if not any(step.content != (step.before.content if step.before is not None else None)
                       for group in planned for step in group):
                raise ValueError("文本修改校验失败: 工作区文件字节未发生变化")
            journal_id = write_text_mutation_journal(
                [step.before_record() for group in planned for step in group], workspace_root=workspace)
            publications, observations, failure = _publish_steps(
                edits, planned, targets, patch=patch, read_limit=read_limit, remaining=remaining)
            try:
                update_text_mutation_journal(journal_id, publications, observations=observations, workspace_root=workspace)
            except (OSError, RuntimeError, ValueError) as error:
                failure = error
            states = {item["state"] for item in publications}
            effect = ("unknown" if "unknown" in states else "completed" if states == {"published"} else
                      "partial" if "published" in states else "not_executed")
            result = {
                "status": "success" if failure is None else "error", "effect": effect,
                "explanation": explanation, "target": root_uri, "journal_id": journal_id,
                "files": publications, "retryable": False,
            }
            if failure is not None:
                result.update(code=_text_error_code(failure), error_type=type(failure).__name__,
                              error=file_access_error_detail(failure),
                              recovery="重新读取原目标，核实逐文件结果后再决定后续操作；禁止自动重放或恢复旧内容")
    except (OSError, RuntimeError) as error:
        if result is None:
            raise
        # 文件效果已有回执；释放锁的失败不能将它改报为“未执行”。
        result.update(status="error", lock_release_error=file_access_error_detail(error))
        result.setdefault("code", "execution_failed")
    return result


def _resolve_targets(names: list[str], root: Path, root_uri: str, paths: WorkspaceFilePaths,
                     authorize: Callable[[str], None] | None) -> dict[str, TextTarget]:
    targets = {}
    for name in names:
        path = _resolve_workspace_file(name, root)
        try:
            paths.require_access(path, root_uri=root_uri, for_write=True)
            uri = paths.reference(path, root_uri=root_uri)
        except ForbiddenError as error:
            raise ResourceUriResolveError("capability_denied", error.readable_message()) from error
        if authorize is not None:
            authorize(uri)
        targets[name] = TextTarget(uri, path)
    return targets


def _read_text(target: TextTarget, limit: int) -> FilePreimage | None:
    if not target.path.exists() and not target.path.is_symlink():
        return None
    image = read_file_preimage(target.path, reference=target.uri, max_bytes=limit)
    if b"\x00" in image.content:
        raise ValueError(f"补丁目标不是文本文件: {target.uri}")
    return image


def _prepare_edit(edit: TextEdit, targets: dict[str, TextTarget], limit: int, *, executing: bool) -> list[TextPublication]:
    source = targets[edit.source]
    if edit.operation == "add":
        if source.path.exists() or source.path.is_symlink():
            raise WorkspaceFileConflictError(f"新增目标不满足 expected_absent: {source.uri}")
        before = None
    else:
        before = _read_text(source, limit)
    content = edit.prepare(before)
    if content is not None and (len(content) > _MAX_FILE_BYTES or b"\x00" in content):
        raise ValueError(f"文本超过预算或包含二进制内容: {source.uri}")
    if edit.destination is None:
        return [TextPublication(source, before, content, edit.operation)]
    destination = targets[edit.destination]
    replaced = _read_text(destination, limit) if executing else None
    # 移动保留目的原件，但只在执行阶段读取它。
    if replaced is not None:
        replaced.content.decode("utf-8")
    return [TextPublication(destination, replaced, content, "move", mode=before.mode if before else None),
            TextPublication(source, before, None, "move")]


def _reserve(remaining: int, steps: list[TextPublication]) -> int:
    remaining -= sum(step.wire_bytes() for step in steps)
    if remaining < 0:
        raise TextMutationOutputLimitError("文本修改的原件、后件和回执超过本次传输预算，剩余修改尚未发布")
    return remaining


def _journal_text(content: bytes | None) -> str:
    return "" if content is None else content.decode("utf-8").replace("\r\n", "\n").replace("\r", "\n")


def _publish_steps(edits: list[TextEdit], planned: list[list[TextPublication]], targets: dict[str, TextTarget],
                   *, patch: bool, read_limit: int, remaining: int | None
                   ) -> tuple[list[dict[str, object]], dict[str, dict[str, object]], Exception | None]:
    publications = []
    observations = {}
    failure: Exception | None = None
    for edit, group in zip(edits, planned, strict=True):
        preparation_failed = False
        if failure is None and patch and edit.operation != "add":
            try:
                current = _prepare_edit(edit, targets, read_limit, executing=True)
                if remaining is not None:
                    remaining = _reserve(remaining + sum(step.wire_bytes() for step in group), current)
                group = current
            except (OSError, RuntimeError, ValueError) as error:
                failure, preparation_failed = error, True
        for index, step in enumerate(group):
            content, uri = step.content, step.target.uri
            version = "absent" if content is None else "sha256:" + sha256_hex(content)
            exists, content_hash = None, None
            if failure is None:
                try:
                    if content is None:
                        delete_file_content(step.target.path, reference=uri)
                    else:
                        write_file_content(step.target.path, content, reference=uri, exclusive=step.before is None,
                                           mode=step.before.mode if step.before is not None else step.mode)
                except (OSError, RuntimeError, ValueError) as error:
                    failure = error
                    # 与 Codex 一样，仅在删除失败时读回，判断失败是否留下了副作用。
                    state = "unknown" if content is None and not _delete_unchanged(step, read_limit) else "not_published"
                    observations[uri] = {"after_error": state}
                else:
                    state = "published"
                    exists, content_hash = content is not None, version if content is not None else None
                    observations[uri] = {**step.before_record(), "after_exists": exists, "after_content": _journal_text(content)}
            else:
                state = "not_published" if preparation_failed and index == 0 else "not_attempted"
                observations[uri] = {"after_error": state}
            publications.append({"path": uri, "operation": step.operation, "state": state,
                                 "intended_version": version, "exists": exists, "content_hash": content_hash})
    return publications, observations, failure


def _delete_unchanged(step: TextPublication, limit: int) -> bool:
    try:
        current = _read_text(step.target, limit)
    except (OSError, RuntimeError, ValueError):
        return False
    return current is not None and step.before is not None and current.content == step.before.content


def validate_text_paths(paths: list[str], workspace_root: Path) -> None:
    targets = [_resolve_workspace_file(path, workspace_root) for path in paths]
    if len(targets) != len(set(targets)):
        raise ValueError("补丁中的多个路径指向同一文件")
    target_set = set(targets)
    for target in targets:
        parent = target.parent
        while parent != workspace_root:
            if parent in target_set:
                raise ValueError("补丁文件目标不能互为祖先与后代")
            if parent.exists() and not parent.is_dir():
                raise ValueError("补丁文件的现有父路径必须是目录")
            parent = parent.parent


def _resolve_workspace_file(file_path: str, workspace_root: Path) -> Path:
    if "://" in file_path or Path(file_path).is_absolute() or PureWindowsPath(file_path).drive:
        raise ValueError("apply_patch 文件路径无效: 补丁内文件名必须相对固定根，禁止绝对路径和 URI")
    if not file_path or ".." in Path(file_path).parts or "\x00" in file_path:
        raise ValueError("文本文件相对路径无效: 文件名不能为空、包含空字符或上级目录段")
    try:
        path = resolve_native_file_path(workspace_root, file_path)
    except ForbiddenError as error:
        raise ValueError("文本文件路径越出固定根") from error
    if path == workspace_root or not path.is_relative_to(workspace_root):
        raise ValueError("apply_patch 文件路径无效: 文件必须位于固定根内且不能等于根目录")
    return path


def text_mutation_failure(error: Exception) -> dict[str, object]:
    if isinstance(error, (ResourceUriGrammarError, ResourceUriResolveError)):
        owner = "resource_uri_grammar" if isinstance(error, ResourceUriGrammarError) else "resource_uri_resolver"
        code = error.reason_code
    else:
        owner = "resource_file_operations"
        code = _text_error_code(error)
    return {"status": "error", "effect": "not_executed", "owner": owner, "code": code,
            "error_type": type(error).__name__, "error": file_access_error_detail(error), "retryable": False}


def _text_error_code(error: Exception) -> str:
    return ("output_limit_exceeded" if isinstance(error, TextMutationOutputLimitError) else
            "revision_conflict" if isinstance(error, WorkspaceFileConflictError) else
            "invalid_encoding" if isinstance(error, UnicodeError) else
            "invalid_patch" if isinstance(error, ValueError) else "execution_failed")
