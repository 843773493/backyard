"""目标机器上的 Git 工作树、比较及具名本地操作。"""
from __future__ import annotations

import os
import re
import shutil
import stat
import subprocess
import time
from dataclasses import dataclass, replace
from pathlib import Path
from tempfile import TemporaryDirectory, TemporaryFile
from typing import overload
from uuid import uuid4

from backyard_plugin_sdk.failures import redact_failure_text
from backyard_process_runtime import (
    ProcessExitUnconfirmedError,
    process_supervisor_path,
    spawn_owned_process,
)

from app.core.exceptions import ForbiddenError
from app.core.filesystem import native_io_path
from app.core.hashing import sha256_hex
from app.core.resource_uri import file_uri_child
from app.schemas.internal_v2.workspace import (
    WorkspaceGitCommitMode,
    WorkspaceGitCommitOptions,
    WorkspaceGitComparison,
    WorkspaceGitComparisonDTO,
    WorkspaceGitConflictChoice,
    WorkspaceGitConflictOption,
    WorkspaceGitCreateWorktree,
    WorkspaceGitMergeDTO,
    WorkspaceGitSelectedRef,
    WorkspaceGitSelectionDTO,
    WorkspaceGitSelectionRequest,
    WorkspaceGitStashEntry,
    WorkspaceGitStashRequest,
)

_STATUS_BYTES = 4 * 1024 * 1024
_TEXT_BYTES = 256 * 1024
_CONFLICT_MARKERS = re.compile(rb"^<{7}\s|^={7}\r?$|^>{7}\s", re.MULTILINE)


class GitComparisonUnavailable(ValueError):
    """条目存在，但不能提供正确的文本比较。"""


class GitComparisonChanged(ValueError):
    """原工作树或原比较组已失效。"""


class GitCommandFailed(RuntimeError):
    """Git 已返回失败，不将用户配置的 hook 或 Git 诊断伪装成成功。"""


class GitCommandOutcomeUnknown(RuntimeError):
    """写入超时；不能据此断言真实工作树没有变更。"""


class GitBranchNotMerged(GitCommandFailed):
    """Git 拒绝普通删除，只有明确确认才能强制删除。"""


class GitWorktreeContainsChanges(GitCommandFailed):
    """Git 拒绝删除含未提交内容的工作树。"""


class GitUnsafeRepository(GitCommandFailed):
    def __init__(self, root: Path) -> None:
        super().__init__(f"Git 拒绝打开所有权不匹配的仓库：{root}")
        self.root = root
        marker = native_io_path(root / ".git").lstat()
        self.repository_id = sha256_hex(os.fsencode(root) + f"\0{marker.st_dev}:{marker.st_ino}:{marker.st_uid}".encode())

    def trust(self, cwd: Path) -> None:
        value = self.root.as_posix()
        if value.endswith("/*"):
            raise GitCommandFailed("仓库路径会被 Git 解释为信任通配符")
        _git(cwd, "config", "--global", "--add", "safe.directory", value, write=True)


@dataclass(frozen=True, slots=True)
class GitFileStatus:
    staged: str = ""
    unstaged: str = ""
    untracked: bool = False
    conflicted: bool = False
    original: str | None = None
    conflict_revision: str | None = None


@dataclass(frozen=True, slots=True)
class GitWorktreeStatus:
    branch: str | None
    commit: str | None
    upstream: str | None
    ahead: int
    behind: int
    changes: dict[str, GitFileStatus]


@dataclass(frozen=True, slots=True)
class WorkspaceGitRepository:
    root: Path
    git_dir: Path
    common_dir: Path
    repository_id: str
    filter_config: tuple[str, ...]
    has_remotes: bool

    @classmethod
    def open(cls, workspace: Path) -> WorkspaceGitRepository | None:
        try:
            code, data, diagnostic = _git(workspace, "rev-parse", "--show-toplevel",
                "--absolute-git-dir", "--path-format=absolute", "--git-common-dir", allowed=(128,))
        except FileNotFoundError as error:
            if error.filename != "git":
                raise
            raise RuntimeError("目标工作区找不到 Git 可执行文件") from error
        if code == 128:
            unsafe = re.search(rb"^fatal: detected dubious ownership in repository at '([^\n]+)'$", diagnostic, re.MULTILINE)
            if unsafe:
                root = Path(os.fsdecode(unsafe[1]))
                if root.is_absolute() and workspace.is_relative_to(candidate := root.resolve()):
                    raise GitUnsafeRepository(candidate)
            if b"must be run in a work tree" in diagnostic or (
                b"not a git repository" in diagnostic and not _has_git_marker(workspace)
            ):
                return None
            raise _git_error("rev-parse", code, diagnostic)
        root, local, common = os.fsdecode(data).removesuffix("\n").split("\n")
        identity = native_io_path(Path(local)).stat()
        repository_id = sha256_hex(os.fsencode(root) + b"\0" + os.fsencode(local)
                                   + f"\0{identity.st_dev}:{identity.st_ino}".encode("ascii"))
        config_names = os.fsdecode(_git(workspace, "config", "--null", "--name-only", "--get-regexp",
            r"^(filter\..*\.(clean|process|required)|remote\..+\..+)$", allowed=(1,))[1]).split("\0")
        drivers = sorted({name.rsplit(".", 1)[0] for name in config_names if name.startswith("filter.")})
        settings = tuple(arg for name in drivers for setting in
                         (f"{name}.clean=", f"{name}.process=", f"{name}.required=false") for arg in ("-c", setting))
        return cls(Path(root), Path(local), Path(common), repository_id, settings,
                   any(name.startswith("remote.") for name in config_names))

    def status(self, *paths: str, ignore_submodules: bool = False, similarity_threshold: int = 50) -> GitWorktreeStatus:
        args = ("--", *(":(literal)" + path for path in paths)) if paths else ()
        branch_args = ("--no-branch",) if paths else ("--branch", "--ahead-behind")
        presentation = []
        if ignore_submodules:
            presentation.append("--ignore-submodules")
        if similarity_threshold not in (0, 50):
            presentation.append(f"--find-renames={similarity_threshold}%")
        data = _git(self.root, "status", "--porcelain=v2", "-z", "--untracked-files=all",
                    *branch_args, *presentation, *args, config=self.filter_config)[1]
        try:
            fields = iter(data.decode("utf-8").split("\0")[:-1])
            headers: dict[str, str] = {}
            states: dict[str, GitFileStatus] = {}
            for row in fields:
                kind = row[0]
                if kind == "#":
                    _, key, value = row.split(" ", 2)
                    headers[key] = value
                    continue
                if kind not in {"1", "2", "u", "?"}:
                    raise RuntimeError(f"Git 状态返回未知记录类型：{kind}")
                if kind == "?":
                    name = row[2:]
                    staged = unstaged = ""
                else:
                    # v2 的路径字段可含空格，重命名的原路径单独占一条 NUL 记录。
                    parts = row.split(" ", {"1": 8, "2": 9, "u": 10}[kind])
                    name = parts[-1]
                    staged, unstaged = ("" if flag == "." else flag for flag in parts[1])
                original = next(fields) if kind == "2" else None
                # Git 用尾斜杠标记嵌套仓库的目录条目。
                if name.endswith("/"):
                    continue
                previous = states.get(name, GitFileStatus())
                revision = sha256_hex(" ".join(parts[1:10]).encode("ascii")) if kind == "u" else None
                states[name] = (
                    replace(previous, untracked=True)
                    if kind == "?" else GitFileStatus(staged, unstaged, previous.untracked, kind == "u", original, revision)
                )
            if paths:
                return GitWorktreeStatus(None, None, None, 0, 0, states)
            if "branch.head" not in headers or "branch.oid" not in headers:
                raise RuntimeError("Git 状态未返回分支头")
            head, commit = headers["branch.head"], headers["branch.oid"]
            ahead, behind = map(int, headers.get("branch.ab", "+0 -0").split())
            return GitWorktreeStatus(None if head == "(detached)" else head, None if commit == "(initial)" else commit,
                                     headers.get("branch.upstream"), ahead, -behind, states)
        except UnicodeDecodeError as error:
            raise RuntimeError("Git 状态包含工作台无法标识的非 UTF-8 文件名，未发布部分状态") from error

    @classmethod
    def initialize(cls, workspace: Path, branch: str) -> None:
        if cls.open(workspace) is not None:
            raise GitComparisonChanged("目标已经属于 Git 仓库，无法从无仓库入口初始化")
        _require_branch_name(workspace, branch)
        _git(workspace, "init", "--quiet", "--initial-branch=" + branch, write=True)

    def stage(self, paths: tuple[str, ...], *, update: bool = False) -> None:
        if not paths:
            raise ValueError("暂存操作没有指定文件")
        _git(self.root, "--literal-pathspecs", "add", "-u" if update else "-A",
             "--pathspec-from-file=-", "--pathspec-file-nul", stdin=_pathspec(paths), write=True)

    def conflict_options(self, paths: tuple[str, ...]) -> list[WorkspaceGitConflictOption]:
        _pathspec(paths)
        states = self._selected_changes(paths)
        options = []
        for path in paths:
            state = states.get(path)
            if not state or state.conflict_revision is None:
                raise GitComparisonChanged("暂存前 Git 冲突已变化，请刷新后重新选择")
            status = state.staged + state.unstaged
            needs_confirmation = self._contains_conflict_markers(path) if status in {"AA", "UU"} else status not in {"UD", "DU"}
            options.append(WorkspaceGitConflictOption(path=path, revision=state.conflict_revision,
                                                      status=status, needs_confirmation=needs_confirmation))
        return options

    def _contains_conflict_markers(self, relative: str) -> bool:
        path = self.root.joinpath(*relative.split("/"))
        if path.is_symlink() or not path.resolve().is_relative_to(self.root):
            # 特殊文件没有可检查的普通正文，仍要求明确确认。
            return True
        try:
            mode = native_io_path(path).stat().st_mode
        except FileNotFoundError:
            return False  # 用户已从工作树删除冲突文件。
        if not stat.S_ISREG(mode):
            return True
        with native_io_path(path).open("rb") as stream:
            start_of_line = True
            while chunk := stream.readline(64 * 1024):
                if start_of_line and _CONFLICT_MARKERS.match(chunk):
                    return True
                start_of_line = chunk.endswith(b"\n")
        return False

    def resolve_conflicts(self, choices: tuple[WorkspaceGitConflictChoice, ...]) -> None:
        paths = tuple(choice.path for choice in choices)
        if len(set(paths)) != len(paths):
            raise ValueError("同一个冲突文件只能暂存一次")
        options = self.conflict_options(paths)
        for choice, option in zip(choices, options, strict=True):
            if option.revision != choice.revision or (option.needs_confirmation and not choice.confirm_unresolved):
                raise GitComparisonChanged("暂存前 Git 冲突或文件内容已变化，请重新确认")
            if choice.delete and option.status not in {"UD", "DU"}:
                raise ValueError("只有修改／删除冲突可以选择删除文件")
        stage = tuple(choice.path for choice in choices if not choice.delete)
        for choice in choices:
            if choice.delete:
                _git(self.root, "--literal-pathspecs", "rm", "--", choice.path, write=True)
        if stage:
            self.stage(stage)

    def _selected_changes(self, paths: tuple[str, ...]) -> dict[str, GitFileStatus]:
        # 小范围操作只读明确条目；批量操作避免平台 argv 长度上限。
        return (self.status(*paths) if sum(len(os.fsencode(path)) + 14 for path in paths) < 8000 else self.status()).changes

    def unstage(self, paths: tuple[str, ...]) -> None:
        tree = self._head_tree()
        # unborn HEAD 没有树可恢复；仅从 index 移除，工作树不动。
        command = ("restore", "--staged") if tree else ("rm", "-r", "--cached", "--force", "--ignore-unmatch", "--quiet")
        if paths:
            _git(self.root, "--literal-pathspecs", *command, "--pathspec-from-file=-", "--pathspec-file-nul",
                 stdin=_pathspec(paths), write=True)
        else:
            _git(self.root, *command, "--", ".", write=True)

    def discard(self, tracked: tuple[str, ...], untracked: tuple[str, ...]) -> None:
        tracked_input = _pathspec(tracked)
        _pathspec(untracked)
        states = self._selected_changes(tracked + untracked)
        for path in tracked:
            state = states.get(path)
            if not state or not state.unstaged or state.conflicted:
                raise GitComparisonChanged("已跟踪文件的变更已变化，请重新确认丢弃")
        for path in untracked:
            state = states.get(path)
            if not state or not state.untracked or state.unstaged or state.conflicted:
                raise GitComparisonChanged("未跟踪文件的状态已变化，请重新确认删除")
        # 上游 clean 先处理未跟踪文件。按 argv 长度分批；Git 不会清理未列出的文件。
        batch: list[str] = []
        length = 0
        for path in untracked:
            size = len(os.fsencode(path)) + 3
            if batch and length + size > 8000:
                _git(self.root, "--literal-pathspecs", "clean", "-f", "-q", "--", *batch, write=True)
                batch, length = [], 0
            batch.append(path)
            length += size
        if batch:
            _git(self.root, "--literal-pathspecs", "clean", "-f", "-q", "--", *batch, write=True)
        if tracked:
            try:
                _git(self.root, "--literal-pathspecs", "restore", "--worktree",
                     "--pathspec-from-file=-", "--pathspec-file-nul", stdin=tracked_input, write=True)
            except GitCommandFailed as error:
                if untracked:
                    raise GitCommandFailed(f"已删除选中的未跟踪文件，但未完全恢复已跟踪文件：{error}") from error
                raise

    def _check_selection(self, relative: str, selection: WorkspaceGitSelectionRequest,
                         *, staged: bool) -> tuple[str, str]:
        _pathspec((relative,))
        base = self._index_record(relative)
        if base is None:
            raise GitComparisonChanged("暂存条目已变化，请刷新后重新选择")
        mode, blob = base
        index = self._blob(blob)
        index_revision = selection.modified_revision if staged else selection.base_revision
        if _revision(index) != index_revision:
            raise GitComparisonChanged("该文件的 index 已变化，请刷新差异后重新选择")
        if staged:
            if _revision(self._head(relative)) != selection.base_revision:
                raise GitComparisonChanged("该文件的 HEAD 已变化，请刷新差异后重新选择")
        elif _revision(self._disk(tuple(relative.split("/")), read=True)) != selection.modified_revision:
            raise GitComparisonChanged("工作树文件已变化，请刷新差异后重新选择")
        return mode, blob

    def move_file(self, source: str, destination: str) -> None:
        _pathspec((source, destination))
        if not self._index_record(source):
            raise GitComparisonChanged("原文件不在 Git index 中")
        if native_io_path(self.root / destination).is_dir():
            raise ValueError("Git 文件重命名必须指定文件，不能指定目录")
        _git(self.root, "mv", "--", source, destination, write=True)

    def remove_file(self, relative: str) -> None:
        _pathspec((relative,))
        if not self._index_record(relative) or self.status(relative).changes:
            raise GitComparisonChanged("Git 只能删除已经提交且没有未提交更改的文件")
        _git(self.root, "--literal-pathspecs", "rm", "--", relative, write=True)

    def verify_revert_selection(self, relative: str, selection: WorkspaceGitSelectionRequest) -> None:
        self._check_selection(relative, selection, staged=False)

    def write_selection(self, relative: str, selection: WorkspaceGitSelectionRequest,
                        *, staged: bool) -> WorkspaceGitSelectionDTO:
        base = self._check_selection(relative, selection, staged=staged)
        assert selection.content is not None
        data = selection.content.encode("utf-8")
        if len(data) > _TEXT_BYTES or b"\0" in data:
            raise GitComparisonUnavailable("选段生成的正文超过 Git 文本比较限制或含二进制数据")
        # 与上游 Git.stage 一样让 Git 应用该路径的转换，写其实际 index，不保存编辑缓冲。
        object_id = _git(self.root, "hash-object", "-w", "--stdin", "--path=" + relative, stdin=data, write=True)[1].decode("ascii").strip()
        content = self._blob(object_id)
        if self._index_record(relative) != base:
            raise GitComparisonChanged("该文件的 index 已变化，请刷新差异后重新选择")
        _git(self.root, "update-index", "--cacheinfo", f"{base[0]},{object_id},{relative}", write=True)
        return WorkspaceGitSelectionDTO(content=content, revision=_revision(content))

    def commit(self, message: str | None, *, mode: WorkspaceGitCommitMode = "index", options: WorkspaceGitCommitOptions | None = None,
               expected_head: str | None = None) -> None:
        amend = options is not None and options.amend
        if not amend and not (message and message.strip()):
            raise ValueError("请输入 Git 提交说明")
        if amend and not expected_head:
            raise ValueError("修正提交必须绑定已确认的 HEAD")
        if expected_head is not None:
            actual = self.head_commit()
            if (actual[0] if actual else "") != expected_head:
                raise GitComparisonChanged("Git HEAD 已变化，请重新确认提交")
        config = ("-c", "user.useConfigOnly=true") if options is None or options.require_user_config else ()
        arguments = ["commit", "--quiet"]
        if message and message.strip():
            arguments.append("--file=-")
        else:
            arguments.append("--no-edit")
        if options:
            arguments.extend(flag for enabled, flag in (
                (options.amend, "--amend"), (options.allow_empty, "--allow-empty"), (options.signoff, "--signoff"),
                (options.sign, "-S"), (options.no_verify, "--no-verify"), (options.editor_message, "--cleanup=strip"),
            ) if enabled)
        if mode == "tracked":
            arguments.append("--all")
        elif mode == "all":
            _git(self.root, "add", "-A", "--", ".", write=True)
        try:
            _git(self.root, *arguments, config=config, stdin=message.encode("utf-8") if message and message.strip() else None, write=True)
        except GitCommandFailed as error:
            if mode == "all":
                raise GitCommandFailed(f"已暂存，但没有提交：{error}") from error
            raise

    def commit_template(self, *, allowed_root: Path | None) -> str:
        code, data, _ = _git(self.root, "config", "--null", "--path", "--get", "commit.template", allowed=(1,))
        if code or data == b"\0":
            return ""
        target = (self.root / os.fsdecode(data.removesuffix(b"\0"))).resolve()
        if allowed_root is not None and not target.is_relative_to(allowed_root):
            raise ForbiddenError("Git 提交模板超出当前工作区的文件访问范围")
        path = native_io_path(target)
        try:
            if not stat.S_ISREG(path.stat().st_mode):
                raise GitComparisonUnavailable("Git 提交模板必须是普通文件")
            with path.open("rb") as stream:
                contents = stream.read(_TEXT_BYTES + 1)
        except FileNotFoundError:
            return ""  # 上游 Git 扩展将缺失的模板视为空模板。
        if len(contents) > _TEXT_BYTES:
            raise GitComparisonUnavailable("Git 提交模板超过文本大小上限")
        return _text(contents)

    def commit_patch(self, mode: WorkspaceGitCommitMode, *, expected_head: str, amend: bool) -> str:
        head = self.head_commit()
        if (head[0] if head else "") != expected_head:
            raise GitComparisonChanged("Git HEAD 已变化，请重新打开提交说明")
        baseline = head[0] if head else None
        if amend:
            if head is None:
                raise GitComparisonChanged("没有可修正的 Git 提交")
            baseline = head[1][0] if head[1] else _git(self.root, "hash-object", "-t", "tree", "--stdin", stdin=b"")[1].decode().strip()
        diff = ("diff", "--cached", "--no-ext-diff", "--no-textconv", *((baseline,) if baseline else ()), "--")
        if mode == "index":
            return _text(_git(self.root, *diff, limit=_TEXT_BYTES)[1])

        # 模拟 Git 将工作树写入 index，新增对象和 index 均只落在本次预览的临时目录。
        with TemporaryDirectory(prefix="backyard-git-commit-preview-") as directory:
            scratch = Path(directory)
            index = scratch / "index"
            source_index = native_io_path(self.git_dir / "index")
            if source_index.is_file():
                shutil.copyfile(source_index, index)
            objects = scratch / "objects"
            (objects / "info").mkdir(parents=True)
            (objects / "info" / "alternates").write_bytes(os.fsencode(self.common_dir / "objects") + b"\n")
            plumbing = {"GIT_INDEX_FILE": str(index), "GIT_OBJECT_DIRECTORY": str(objects)}
            _git(self.root, "add", "-A" if mode == "all" else "-u", "--", ".",
                 config=(*self.filter_config, "-c", "core.splitIndex=false"), plumbing=plumbing)
            return _text(_git(self.root, *diff, limit=_TEXT_BYTES, plumbing=plumbing)[1])

    def local_branches(self) -> tuple[str, ...]:
        data = _git(self.root, "for-each-ref", "--format=%(refname:lstrip=2)", "refs/heads/")[1]
        return tuple(data.decode("utf-8").splitlines())

    def current_branch(self) -> str | None:
        code, data, _ = _git(self.root, "symbolic-ref", "--quiet", "--short", "HEAD", allowed=(1,))
        return data.decode("utf-8").removesuffix("\n") if code == 0 else None

    def head_commit(self) -> tuple[str, tuple[str, ...], str] | None:
        if self._head_tree() is None:
            return None
        raw = _git(self.root, "-c", "i18n.logOutputEncoding=UTF-8", "show", "--no-patch",
                   "--format=%H%x00%P%x00%B", "HEAD", "--", limit=4 * _TEXT_BYTES)[1]
        identity, parents, message = raw.decode("utf-8").split("\0", 2)
        return identity, tuple(parents.split()), message.removesuffix("\n")

    def undo_commit(self, expected_head: str) -> None:
        head = self.head_commit()
        if head is None or head[0] != expected_head:
            raise GitComparisonChanged("Git HEAD 已变化，请重新确认撤销提交")
        if head[1]:
            # 与上游一致：已有父提交时只移动 HEAD，不恢复工作树，也不重建 index。
            _git(self.root, "reset", "--soft", head[1][0], write=True)
            return
        # 浅仓库的边界提交不等于首次提交，不能把缺少历史误判成可以删除分支。
        raw = _git(self.root, "cat-file", "commit", expected_head)[1]
        if any(line.startswith(b"parent ") for line in raw.split(b"\n\n", 1)[0].splitlines()):
            raise GitCommandFailed("浅仓库缺少父提交，不能按首次提交撤销")
        _git(self.root, "update-ref", "-d", "HEAD", expected_head, write=True)
        try:
            self.unstage(())
        except GitCommandFailed as error:
            raise GitCommandFailed(f"已撤销首次提交，但未取消暂存：{error}") from error

    def rebasing(self) -> bool:
        return any(native_io_path(self.git_dir / name).is_dir() for name in ("rebase-merge", "rebase-apply"))

    def merging(self) -> bool:
        return native_io_path(self.git_dir / "MERGE_HEAD").is_file()

    def cherry_picking(self) -> bool:
        return native_io_path(self.git_dir / "CHERRY_PICK_HEAD").is_file()

    def _resolve_commit(self, commit_id: str) -> str:
        code, revision, _ = _git(self.root, "rev-parse", "--verify", "--quiet", "--end-of-options",
                                 commit_id + "^{commit}", allowed=(1, 128))
        if code:
            raise ValueError("Git 提交不存在或缩写不唯一")
        return revision.decode("ascii").strip()

    def cherry_pick(self, commit_id: str) -> None:
        _git(self.root, "cherry-pick", "--", self._resolve_commit(commit_id), write=True)

    def integrate(self, operation: str, ref: WorkspaceGitSelectedRef) -> None:
        self._verify_reference(ref.id, ref.revision)
        if operation == "merge":
            _git(self.root, "merge", "--no-edit", "--", ref.id, write=True)
        else:
            _git(self.root, "rebase", "--", ref.revision, write=True)

    def resume_integration(self, operation: str, *, abort: bool) -> None:
        if not {"merge": self.merging, "rebase": self.rebasing, "cherry-pick": self.cherry_picking}[operation]():
            raise GitComparisonChanged("原 Git 操作已结束，请刷新仓库")
        _git(self.root, "-c", "core.editor=true", operation, "--abort" if abort else "--continue", write=True)

    def create_branch(self, branch: str, ref: WorkspaceGitSelectedRef | None = None, *, commit_id: str | None = None) -> None:
        _require_branch_name(self.root, branch)
        if ref is not None:
            self._verify_reference(ref.id, ref.revision)
            commit_id = ref.revision
        elif commit_id is not None:
            commit_id = commit_id.lower()
            if self._resolve_commit(commit_id) != commit_id:
                raise GitComparisonChanged("原 Git 提交对象已不可用")
        _git(self.root, "switch", "--quiet", "--no-track", "--create", branch,
             *((commit_id,) if commit_id else ()), write=True)

    def checkout_upstream(self, ref: WorkspaceGitSelectedRef) -> tuple[str, str] | None:
        self._verify_reference(ref.id, ref.revision)
        _, data, _ = _git(self.root, "for-each-ref", "--format=%(upstream:remotename)%00%(upstream:remoteref)", ref.id)
        remote, source = data.decode("utf-8").strip().split("\0", 1)
        return (remote, source) if remote and source.startswith("refs/heads/") else None

    def checkout(self, ref: WorkspaceGitSelectedRef | None, *, detached: bool = False, commit_id: str | None = None) -> None:
        if ref is not None:
            self._verify_reference(ref.id, ref.revision)
        if ref is None:
            assert commit_id is not None and detached
            args = ("--detach", "--", self._resolve_commit(commit_id))
        elif detached or ref.id.startswith("refs/tags/"):
            args = ("--detach", "--", ref.revision)
        elif ref.id.startswith("refs/remotes/"):
            _, candidates, _ = _git(self.root, "for-each-ref", "--format=%(refname:lstrip=2)%00%(upstream)", "refs/heads")
            tracking = next((name for name, upstream in (row.split("\0") for row in candidates.decode("utf-8").splitlines())
                             if upstream == ref.id), None)
            args = ("--no-guess", "--", tracking) if tracking else ("--track", "--", ref.id)
        else:
            args = ("--no-guess", "--", ref.id.removeprefix("refs/heads/"))
        _git(self.root, "switch", "--quiet", *args, write=True)

    def rename_branch(self, branch: str) -> None:
        _require_branch_name(self.root, branch)
        _git(self.root, "branch", "--move", "--", branch, write=True)

    def create_tag(self, name: str, message: str | None, ref: WorkspaceGitSelectedRef | None, commit_id: str | None) -> None:
        if _git(self.root, "check-ref-format", f"refs/tags/{name}", allowed=(1,))[0]:
            raise ValueError("Git 标签名称无效")
        if ref is not None:
            self._verify_reference(ref.id, ref.revision)
            revision = ref.revision
        else:
            assert commit_id is not None
            revision = self._resolve_commit(commit_id)
        options = ("--annotate", "--message", message) if message else ()
        _git(self.root, "tag", *options, "--", name, revision, write=True)

    def delete_tag(self, ref: WorkspaceGitSelectedRef) -> None:
        if _git(self.root, "check-ref-format", ref.id, allowed=(1,))[0]:
            raise ValueError("请选择完整的 Git 标签引用")
        # 使用原标签对象而非剥离后的提交；替换注解但提交不变时也不能误删。
        _git(self.root, "update-ref", "-d", ref.id, ref.revision, write=True)

    def stashes(self) -> list[WorkspaceGitStashEntry]:
        _, output, _ = _git(self.root, "-c", "i18n.logOutputEncoding=UTF-8",
            "stash", "list", "-z", "--format=%H%x00%P%x00%gs%x00%ct")
        if not output:
            return []
        fields = iter(output.decode("utf-8").removesuffix("\0").split("\0"))
        stashes = []
        for index, (revision, parents, subject, timestamp) in enumerate(zip(fields, fields, fields, fields, strict=True)):
            detail = re.fullmatch(r"(WIP on|On) ([^:]+): (.*)", subject)
            branch, description = None, subject
            if detail:
                mode, branch, description = detail.groups()
                if mode == "WIP on":
                    description = f"WIP ({description})"
            stashes.append(WorkspaceGitStashEntry(index=index, revision=revision, parents=parents.split(),
                description=description, branch=branch, timestamp=int(timestamp) * 1000))
        return stashes

    def stash(self, request: WorkspaceGitStashRequest, message: str | None) -> None:
        mode = request.mode
        if mode in {"push", "push_staged", "push_untracked"}:
            flags = {"push": (), "push_staged": ("--staged",), "push_untracked": ("--include-untracked",)}[mode]
            args = ("push", *flags, *(("--message", message) if message else ()))
        elif mode == "clear":
            if [entry.revision for entry in self.stashes()] != request.confirmed_revisions:
                raise GitComparisonChanged("储藏条目已变化，请重新确认")
            args = ("clear",)
        else:
            reference = f"stash@{{{request.index}}}"
            code, result, _ = _git(self.root, "rev-parse", "--verify", "--quiet", "--end-of-options", reference,
                allowed=(1, 128))
            if code or result.decode("ascii").strip() != request.revision:
                raise GitComparisonChanged("储藏条目已变化，请重新选择")
            args = (mode, reference)
        _git(self.root, "stash", *args, write=True)

    def delete_branch(self, ref: WorkspaceGitSelectedRef, *, force: bool) -> None:
        self._verify_reference(ref.id, ref.revision)
        # 普通删除保留 Git 自身的合并与 linked worktree 判定。
        branch = ref.id.removeprefix("refs/heads/")
        try:
            _git(self.root, "branch", "-D" if force else "-d", "--", branch, write=True)
        except GitCommandFailed as error:
            if not force and re.search(r"branch '.+' is not fully merged", str(error)):
                raise GitBranchNotMerged(str(error)) from error
            raise

    def _verify_reference(self, reference: str, expected_commit: str) -> None:
        if reference != "HEAD":
            code, _, _ = _git(self.root, "check-ref-format", reference, allowed=(1,))
            if code:
                raise ValueError("请选择完整的 Git 引用名")
        code, value, _ = _git(self.root, "rev-parse", "--verify", "--quiet", "--end-of-options", reference + "^{commit}", allowed=(1,))
        if code or value.decode("ascii").strip() != expected_commit:
            raise GitComparisonChanged("已选 Git 引用变化，请重新选择引用")

    def create_worktree(self, destination: Path, request: WorkspaceGitCreateWorktree) -> WorkspaceGitRepository:
        reference = request.reference
        self._verify_reference(reference, request.expected_commit)
        args = []
        if request.new_branch is not None:
            _require_branch_name(self.root, request.new_branch)
            args.extend(("-b", request.new_branch))
        elif not reference.startswith("refs/heads/"):
            args.append("--detach")
        commitish = reference.removeprefix("refs/heads/") if not args else request.expected_commit
        _git(self.root, "worktree", "add", *args, "--", str(destination), commitish, write=True)
        created = self.open(destination)
        if created is None or created.root != destination or created.common_dir != self.common_dir:
            raise GitCommandOutcomeUnknown("Git 已返回，但未核实新工作树的最终身份")
        return created

    def setup_worktree(self, destination: Path, request: WorkspaceGitCreateWorktree) -> str | None:
        include = [pattern for pattern in request.include_files if "\n" not in pattern and "\r" not in pattern]
        symlinks = [pattern for pattern in request.symlink_folders if "\n" not in pattern and "\r" not in pattern]
        if not include and not symlinks:
            return None

        def list_paths(*args: str) -> set[Path]:
            _, output, _ = _git(self.root, "ls-files", "--others", "--ignored", "-z", *args)
            return {Path(os.fsdecode(item)) for item in output.split(b"\0") if item}

        errors = []
        try:
            with TemporaryDirectory(prefix="backyard-git-worktree-") as temp:
                patterns = Path(temp) / "patterns"
                ignored = list_paths("--exclude-standard")
                linked = set()
                if symlinks:
                    patterns.write_text("\n".join(symlinks) + "\n", encoding="utf-8")
                    matched = ignored & list_paths(f"--exclude-from={patterns}")
                    directories = list_paths("--exclude-standard", "--directory")
                    candidates = {parent for path in matched for parent in path.parents if parent != Path(".")
                                  and any(ancestor in directories for ancestor in (parent, *parent.parents))}
                    if candidates:
                        _git(Path(temp), "init", "--quiet")
                        stdin = b"".join(os.fsencode(path.as_posix()) + b"/\0" for path in sorted(candidates))
                        matched_dirs = candidates
                        for root, config in ((self.root, ()), (Path(temp), ("-c", f"core.excludesFile={patterns}"))):
                            _, output, _ = _git(root, "check-ignore", "--no-index", "-z", "--stdin",
                                                config=config, stdin=stdin, allowed=(1,))
                            matched_dirs &= {Path(os.fsdecode(item)) for item in output.split(b"\0") if item}
                        for path in sorted(matched_dirs):
                            if any(parent in matched_dirs for parent in path.parents):
                                continue
                            source, target = self.root / path, destination / path
                            if destination.is_relative_to(source) or os.path.lexists(native_io_path(target)):
                                continue
                            try:
                                if not target.parent.resolve().is_relative_to(destination):
                                    raise OSError(f"目标父目录不在新工作树内：{path}")
                                native_io_path(target.parent).mkdir(parents=True, exist_ok=True)
                                native_io_path(target).symlink_to(source, target_is_directory=True)
                                linked.add(path)
                            except OSError as error:
                                errors.append(str(error))
                if include:
                    patterns.write_text("\n".join(include) + "\n", encoding="utf-8")
                    for path in sorted(ignored & list_paths(f"--exclude-from={patterns}")):
                        source, target = self.root / path, destination / path
                        if any(parent in linked for parent in path.parents) or os.path.lexists(native_io_path(target)):
                            continue
                        if not source.is_symlink() and not source.is_file():
                            continue
                        # 新分支可能以文件占据源所在目录，也可能在该目录包含符号链接。
                        if any(os.path.lexists(native_io_path(destination / parent)) and
                            (not native_io_path(destination / parent).is_dir() or native_io_path(destination / parent).is_symlink())
                            for parent in path.parents):
                            continue
                        try:
                            native_io_path(target.parent).mkdir(parents=True, exist_ok=True)
                            shutil.copy2(native_io_path(source), native_io_path(target), follow_symlinks=False)
                        except OSError as error:
                            errors.append(str(error))
        except (RuntimeError, OSError) as error:
            errors.append(str(error))
        if errors:
            return redact_failure_text(f"工作树已创建，部分配置的目录链接或文件复制失败：{'；'.join(errors[:3])}")[:4096]
        return None

    def worktree_roots(self) -> tuple[Path, ...]:
        raw = _git(self.root, "worktree", "list", "--porcelain", "-z")[1]
        return tuple(Path(os.fsdecode(field[9:])) for field in raw.split(b"\0") if field.startswith(b"worktree "))

    def submodule_roots(self) -> tuple[Path, ...]:
        manifest = native_io_path(self.root / ".gitmodules")
        if manifest.is_symlink() or not manifest.is_file():
            return ()
        _, data, _ = _git(self.root, "config", "--file", ".gitmodules", "--null", "--get-regexp",
                          r"^submodule\..+\.path$", allowed=(1,))
        return tuple(self.root / os.fsdecode(entry.partition(b"\n")[2]) for entry in data.split(b"\0") if entry)

    def worktree_migration_needed(self, source: WorkspaceGitRepository) -> bool:
        if self.git_dir != self.common_dir or source.git_dir == source.common_dir or source.common_dir != self.common_dir:
            raise ValueError("只能将关联工作树的变更迁移到主仓库")
        changes = source.status().changes
        if not changes:
            return False
        if any(entry.conflicted for entry in changes.values()):
            raise GitComparisonChanged("请先解决源工作树中的冲突")
        paths = set(changes) | {entry.original for entry in changes.values() if entry.original is not None}
        destination = self.status().changes
        if any(entry.conflicted for entry in destination.values()):
            raise GitComparisonChanged("请先解决主工作树中的冲突")
        overlapping = sorted(path for path, entry in destination.items()
                             if path in paths and (entry.unstaged or entry.untracked))
        if overlapping:
            files = "\n".join(overlapping[:5])
            if len(overlapping) > 5:
                files += f"\n另有 {len(overlapping) - 5} 个文件"
            raise GitComparisonChanged(f"这些文件的原有修改会被覆盖，请先暂存、提交或储藏后再迁移：\n{files}")
        return True

    def migrate_worktree(self, source: WorkspaceGitRepository) -> bool:
        # 沿上游以 Git stash 搬运 index、工作树和未跟踪内容。失败时恢复源的原暂存状态。
        message = f"migration:{uuid4().hex}"
        _git(source.root, "stash", "push", "--include-untracked", "--message", message, write=True)
        backup = next((entry for entry in self.stashes() if entry.description == message), None)
        if backup is None:
            raise GitCommandOutcomeUnknown("未核实工作树迁移储藏，刷新后查看原工作树和储藏列表")
        conflict = False
        try:
            _git(self.root, "stash", "apply", backup.revision, write=True)
        except GitCommandOutcomeUnknown as error:
            raise GitCommandOutcomeUnknown(f"迁移结果未知，源工作树内容仍可从储藏 {backup.revision} 恢复") from error
        except GitCommandFailed as error:
            try:
                _git(source.root, "stash", "apply", "--index", backup.revision, write=True)
            except (GitCommandFailed, GitCommandOutcomeUnknown) as recovery:
                raise GitCommandFailed(f"{error}；恢复源工作树失败，储藏 {backup.revision} 已保留：{recovery}") from recovery
            conflict = any(entry.conflicted for entry in self.status().changes.values())
            if not conflict:
                raise GitCommandFailed(f"{error}；已恢复源工作树，储藏 {backup.revision} 已保留以供核对") from error
        current = next((entry for entry in self.stashes() if entry.revision == backup.revision), None)
        if current is not None:
            try:
                self.stash(WorkspaceGitStashRequest(mode="drop", index=current.index, revision=current.revision), None)
            except (GitComparisonChanged, GitCommandFailed, GitCommandOutcomeUnknown) as error:
                raise GitCommandOutcomeUnknown(
                    f"迁移已执行，无法确认迁移储藏 {backup.revision} 的清理结果：{error}") from error
        return conflict

    def delete_worktree(self, target: WorkspaceGitRepository, *, force: bool) -> None:
        if self.git_dir != self.common_dir or target.git_dir == target.common_dir or target.common_dir != self.common_dir:
            raise ValueError("只能从主仓库删除与它关联的工作树")
        try:
            _git(self.root, "worktree", "remove", *(("--force",) if force else ()), "--", str(target.root), write=True)
        except GitCommandFailed as error:
            if not force and "contains modified or untracked files" in str(error):
                raise GitWorktreeContainsChanges(str(error)) from error
            raise

    def compare(self, workspace_id: str, *, uri: str, parts: tuple[str, ...],
                comparison: WorkspaceGitComparison, original: str | None = None,
                original_only: bool = False, similarity_threshold: int = 50) -> WorkspaceGitComparisonDTO:
        relative = "/".join(parts)
        if comparison == "baseline":
            head, index = self.file_baselines(relative, head_path=original, index_only=original_only)
            return WorkspaceGitComparisonDTO(workspace_id=workspace_id, repository_id=self.repository_id,
                path=uri, comparison=comparison, original=head, modified=index, original_repository_path=original,
                original_revision=_revision(head), modified_revision=_revision(index))
        state = self.status(relative, *((original,) if original is not None else ()),
                            similarity_threshold=similarity_threshold).changes.get(relative)
        if state is None or state.original != original:
            raise GitComparisonChanged("该文件已没有所选 Git 差异，请刷新后重新选择")
        if comparison == "conflict" and state.conflicted:
            return WorkspaceGitComparisonDTO(workspace_id=workspace_id, repository_id=self.repository_id,
                path=uri, comparison=comparison, original_repository_path=original, merge=self._merge(relative))
        if state.conflicted:
            raise GitComparisonUnavailable("冲突文件没有可用的双栏文本比较")
        if comparison == "conflict" or not {"staged": state.staged, "unstaged": state.unstaged, "untracked": state.untracked}.get(comparison):
            raise GitComparisonChanged("该文件已不在所选比较组，请刷新后重新选择")
        if original_only and (comparison == "staged" or (comparison == "unstaged" and state.unstaged == "D")):
            raise GitComparisonChanged("所选比较没有可编辑的工作树文件，请刷新后重新选择")

        if comparison == "staged":
            left = self._head(original if state.staged in {"R", "C"} and original is not None else relative)
            if (left is None) != (state.staged == "A"):
                raise GitComparisonChanged("HEAD 条目已变化，请刷新后重新选择")
            right = None if state.staged == "D" else self._index(relative)
        elif comparison == "unstaged":
            left = self._index(original if state.unstaged in {"R", "C"} and original is not None else relative)
            right = None if state.unstaged == "D" else self._disk(parts, read=not original_only)
        else:
            left, right = None, self._disk(parts, read=not original_only)
        return WorkspaceGitComparisonDTO(workspace_id=workspace_id, repository_id=self.repository_id,
            path=uri, comparison=comparison, original=left, modified=right, original_repository_path=original,
            original_revision=_revision(left) if comparison in {"staged", "unstaged"} else None,
            modified_revision=_revision(right) if comparison == "staged" else None)

    def file_baselines(self, relative: str, *, head_path: str | None = None,
                       index_only: bool = False) -> tuple[str | None, str | None]:
        entry = self._index_record(relative)
        index = self._blob(entry[1]) if entry else None
        head = None if index_only else self._head(head_path or relative)
        return head, index

    def _head_tree(self) -> str | None:
        # 先固定 HEAD 身份，与缺失对象或读取故障区别开；初次提交前才允许空侧。
        code, data, _ = _git(self.root, "rev-parse", "--verify", "--quiet", "HEAD^{tree}", allowed=(1,))
        if code == 1:
            code, branch, error = _git(self.root, "symbolic-ref", "--quiet", "HEAD", allowed=(1,))
            if code == 0:
                name = branch.decode("utf-8").removesuffix("\n")
                code, _, error = _git(self.root, "show-ref", "--verify", "--quiet", name, allowed=(1,))
                if code == 1:
                    return None
            raise _git_error("HEAD", code, error)
        return data.decode("ascii").strip()

    def _head(self, relative: str) -> str | None:
        if (tree := self._head_tree()) is None:
            return None
        records = _git(self.root, "--literal-pathspecs", "ls-tree", "-z", tree, "--", relative)[1]
        entry = self._blob_record(records, relative, kind_index=False)
        return self._blob(entry[1]) if entry else None

    def _index(self, relative: str) -> str:
        entry = self._index_record(relative)
        if entry is None:
            raise GitComparisonChanged("暂存条目已变化，请刷新后重新选择")
        return self._blob(entry[1])

    def _index_record(self, relative: str) -> tuple[str, str] | None:
        records = _git(self.root, "ls-files", "--stage", "-z", "--", ":(literal)" + relative)[1]
        return self._blob_record(records, relative, kind_index=True)

    def _merge(self, relative: str) -> WorkspaceGitMergeDTO:
        # Git index 的 1/2/3 阶段是该路径真正的 base/ours/theirs，不按分支名称猜。
        records = _git(self.root, "ls-files", "--unmerged", "-z", "--", ":(literal)" + relative)[1]
        blobs: dict[str, str] = {}
        for record in records.split(b"\0")[:-1]:
            metadata, path = record.split(b"\t", 1)
            if path != relative.encode("utf-8"):
                continue
            mode, blob, stage = metadata.decode("ascii").split()
            if mode not in {"100644", "100755"}:
                raise GitComparisonUnavailable("该冲突涉及符号链接、子模块或特殊条目，无法使用文本合并编辑器")
            blobs[stage] = blob
        if "2" not in blobs or "3" not in blobs:
            raise GitComparisonUnavailable("该冲突缺少一个合并输入，请使用目标仓库的文件操作解决删除冲突")
        return WorkspaceGitMergeDTO(base=self._blob(blobs["1"]) if "1" in blobs else None,
            current=self._blob(blobs["2"]), incoming=self._blob(blobs["3"]))

    def merge_preview(self, relative: str, *, diff3: bool) -> str:
        merge = self._merge(relative)
        with TemporaryDirectory(prefix="backyard-git-merge-") as directory:
            inputs = [Path(directory) / label for label in ("Current", "Base", "Incoming")]
            for path, contents in zip(inputs, (merge.current, merge.base or "", merge.incoming), strict=True):
                path.write_bytes(contents.encode("utf-8"))
            # Git 的正退出码表示生成了相应数量的冲突，仍有可用的合并正文。
            _, output, _ = _git(self.root, "merge-file", "-p", "--diff3" if diff3 else "--no-diff3",
                "-L", "Current", "-L", "Base", "-L", "Incoming", *(str(path) for path in inputs),
                allowed=tuple(range(1, 128)), limit=_TEXT_BYTES)
        return _text(output)

    @staticmethod
    def _blob_record(records: bytes, relative: str, *, kind_index: bool) -> tuple[str, str] | None:
        for raw in records.rstrip(b"\0").split(b"\0") if records else ():
            meta, name = raw.split(b"\t", 1)
            if name != relative.encode("utf-8"):
                continue
            first, second, third = meta.decode("ascii").split()
            if kind_index and third != "0":
                raise GitComparisonUnavailable("冲突文件没有可用的双栏文本比较")
            if first not in {"100644", "100755"}:
                raise GitComparisonUnavailable("不支持比较符号链接、子模块或特殊条目")
            return first, second if kind_index else third
        return None

    def _blob(self, blob: str) -> str:
        size = int(_git(self.root, "cat-file", "-s", blob)[1])
        if size > _TEXT_BYTES:
            raise GitComparisonUnavailable("文件超过文本比较大小上限")
        return _text(_git(self.root, "cat-file", "blob", blob, limit=_TEXT_BYTES)[1])

    def _disk(self, parts: tuple[str, ...], *, read: bool) -> str | None:
        target = self.root
        for part in parts:
            target = target / part
            if native_io_path(target).is_symlink():
                raise GitComparisonUnavailable("不支持比较符号链接、子模块或特殊条目")
        if not target.resolve().is_relative_to(self.root):
            raise GitComparisonUnavailable("文件超出此工作区")
        path = native_io_path(target)
        try:
            metadata = path.stat()
            if not stat.S_ISREG(metadata.st_mode):
                raise GitComparisonUnavailable("不支持比较符号链接、子模块或特殊条目")
            if metadata.st_size > _TEXT_BYTES:
                raise GitComparisonUnavailable("文件超过文本比较大小上限")
            if not read:
                return None  # 可编辑侧由文件 owner 读取并建立保存基线。
            with path.open("rb") as stream:
                data = stream.read(_TEXT_BYTES + 1)
        except FileNotFoundError as error:
            raise GitComparisonChanged("磁盘文件已变化，请刷新后重新选择") from error
        return _text(data)


def _has_git_marker(workspace: Path) -> bool:
    ceilings = set(os.environ.get("GIT_CEILING_DIRECTORIES", "").split(os.pathsep))
    for folder in (workspace, *workspace.parents):
        if folder != workspace and str(folder) in ceilings:
            break
        if os.path.lexists(native_io_path(folder / ".git")):
            return True
    return False


def _text(data: bytes) -> str:
    if len(data) > _TEXT_BYTES:
        raise GitComparisonUnavailable("文件超过文本比较大小上限")
    if b"\0" in data:
        raise GitComparisonUnavailable("二进制文件不提供文本比较")
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError as error:
        raise GitComparisonUnavailable("此文件不是可比较的 UTF-8 文本") from error


def _require_branch_name(root: Path, name: str) -> None:
    if not name or name.startswith("-") or "\0" in name:
        raise ValueError("需要有效的 Git 本地分支名称")
    code, output, _ = _git(root, "check-ref-format", "--branch", name, allowed=(128,))
    if code or output != name.encode("utf-8") + b"\n":
        raise ValueError("需要有效的 Git 本地分支名称")


def _pathspec(paths: tuple[str, ...]) -> bytes:
    for path in paths:
        parts = path.split("/")
        if any(part.casefold() == ".git" for part in parts):
            raise ValueError("Git 管理目录不是可操作文件")
        # 复用原工作区路径段的约束，不接受绝对路径、父级跳转或 Git 通配表达式。
        file_uri_child("backyard://workspace/workspace/resources/files/root", *parts)
    return ("\0".join(paths) + "\0").encode("utf-8")


@overload
def _revision(text: str) -> str: ...


@overload
def _revision(text: str | None) -> str | None: ...


def _revision(text: str | None) -> str | None:
    return None if text is None else sha256_hex(text.encode("utf-8"))


def _git_error(operation: str, code: int, diagnostic: bytes) -> RuntimeError:
    error = RuntimeError(f"Git 读取失败：{operation}（退出码 {code}）")
    error.add_note(diagnostic.decode("utf-8", errors="replace").strip())
    return error


def _git(root: Path, *args: str, config: tuple[str, ...] = (), allowed: tuple[int, ...] = (),
         limit: int = _STATUS_BYTES, stdin: bytes | None = None, write: bool = False,
         plumbing: dict[str, str] | None = None) -> tuple[int, bytes, bytes]:
    read_options = () if write else ("--no-optional-locks", "-c", "core.fsmonitor=false", "-c", "submodule.recurse=false")
    argv = ("git", *read_options, *config, *args)
    env = git_environment(write=write)
    if plumbing is not None:
        env.update(plumbing)
    timeout = 60 if write else 8
    deadline = time.monotonic() + timeout
    with TemporaryFile() as output:
        try:
            process = spawn_owned_process(
                process_supervisor_path(Path.cwd()), argv, cwd=root, env=env,
                stdin=subprocess.DEVNULL if stdin is None else subprocess.PIPE,
                stdout=output, stderr=subprocess.PIPE, startup_timeout=min(timeout, 10),
            )
            code, _, diagnostic = process.capture(timeout=max(0, deadline - time.monotonic()), stdin=stdin)
        except (subprocess.TimeoutExpired, TimeoutError, ProcessExitUnconfirmedError) as error:
            if write:
                reason = "退出未确认" if isinstance(error, ProcessExitUnconfirmedError) else "超时"
                raise GitCommandOutcomeUnknown(f"Git 写入{reason}，结果未知；刷新后核对真实仓库，不自动重试") from error
            if isinstance(error, ProcessExitUnconfirmedError):
                raise
            raise RuntimeError(f"Git 读取超时：{args[0]}") from error
        if code and code not in allowed:
            if write:
                output.seek(0)
                reason = diagnostic.strip() or output.read(4096).strip()
                message = redact_failure_text(reason.decode("utf-8", errors="replace"))[:4096]
                raise GitCommandFailed(f"Git 操作失败（退出码 {code}）" + (f"：{message}" if message else ""))
            raise _git_error(args[0], code, diagnostic)
        output.seek(0)
        data = output.read(limit + 1)
    if len(data) > limit:
        raise RuntimeError(f"Git 结果超出读取预算，未发布部分结果：{args[0]}")
    return code, data, diagnostic


def git_environment(*, write: bool) -> dict[str, str]:
    # 不能继承把 Git 命令改投别处的 GIT_DIR、GIT_WORK_TREE、GIT_INDEX_FILE 等。
    # 目标进程自己的 ceiling 只缩小 Git 的父目录发现范围，不允许请求改写它。
    env = {key: value for key, value in os.environ.items()
           if not key.upper().startswith("GIT_") or key.upper() == "GIT_CEILING_DIRECTORIES"}
    env["LC_ALL"] = "C"
    if write:
        env["GIT_TERMINAL_PROMPT"] = "0"
    return env
