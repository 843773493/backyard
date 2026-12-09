"""工作区 Git 的只读现态与按文件的两侧文本。"""
from __future__ import annotations

import os
import stat
import subprocess
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryFile

from app.core.atomic_fs import native_io_path
from app.core.hashing import sha256_hex
from app.core.resource_uri import file_uri_child
from app.schemas.internal_v2.workspace import (
    WorkspaceGitChangeDTO,
    WorkspaceGitComparison,
    WorkspaceGitComparisonDTO,
    WorkspaceGitStatusDTO,
)

_STATUS_BYTES = 4 * 1024 * 1024
_TEXT_BYTES = 256 * 1024
_CONFLICTS = {"DD", "AU", "UD", "UA", "DU", "AA", "UU"}


class GitComparisonUnavailable(ValueError):
    """条目存在，但不能提供正确的文本比较。"""


class GitComparisonChanged(ValueError):
    """原工作树或原比较组已失效。"""


@dataclass(frozen=True, slots=True)
class WorkspaceGitRepository:
    workspace: Path
    root: Path
    git_dir: Path
    common_dir: Path
    prefix: str
    filter_config: tuple[str, ...]

    @property
    def repository_id(self) -> str:
        identity = native_io_path(self.git_dir).stat()
        return sha256_hex(os.fsencode(str(self.root)) + b"\0" + os.fsencode(str(self.git_dir))
                          + f"\0{identity.st_dev}:{identity.st_ino}".encode("ascii"))

    @classmethod
    def open(cls, workspace: Path) -> WorkspaceGitRepository | None:
        try:
            code, data, diagnostic = _git(workspace, "rev-parse", "--show-prefix", "--show-toplevel",
                "--absolute-git-dir", "--path-format=absolute", "--git-common-dir", allowed=(128,))
        except FileNotFoundError:
            if not _has_git_marker(workspace):
                return None
            raise RuntimeError("此工作区有 Git 仓库，但找不到 Git 可执行文件") from None
        if code == 128:
            if b"must be run in a work tree" in diagnostic or (
                b"not a git repository" in diagnostic and not _has_git_marker(workspace)
            ):
                return None
            raise _git_error("rev-parse", code, diagnostic)
        prefix, root, local, common = os.fsdecode(data).removesuffix("\n").split("\n")
        filters = _git(workspace, "config", "--null", "--name-only", "--get-regexp",
                       r"^filter\..*\.(clean|process|required)$", allowed=(1,))[1]
        drivers = sorted({name.rsplit(".", 1)[0] for name in os.fsdecode(filters).split("\0") if name})
        settings = tuple(arg for name in drivers for setting in
                         (f"{name}.clean=", f"{name}.process=", f"{name}.required=false") for arg in ("-c", setting))
        return cls(workspace, Path(root), Path(local), Path(common), prefix, settings)

    def status(self, scope: str = "") -> dict[str, tuple[str, str, bool, bool]]:
        data = _git(self.workspace, "status", "--porcelain=v1", "-z", "--untracked-files=all",
                    "--no-renames", "--ignore-submodules=dirty", "--", ":(literal)" + scope,
                    ":(exclude,literal).boxteam", config=self.filter_config)[1]
        states: dict[str, tuple[str, str, bool, bool]] = {}
        for row in data.split(b"\0"):
            if not row:
                continue
            code = row[:2].decode("ascii")
            try:
                name = row[3:].decode("utf-8")
            except UnicodeDecodeError as error:
                raise RuntimeError("Git 状态包含工作台无法标识的非 UTF-8 文件名，未发布部分状态") from error
            if not name.startswith(self.prefix):
                raise RuntimeError("Git 返回了超出工作区的文件")
            relative = name[len(self.prefix):]
            if code == "??":
                staged, unstaged, _, conflicted = states.get(relative, ("", "", False, False))
                states[relative] = (staged, unstaged, True, conflicted)
            else:
                _, _, untracked, _ = states.get(relative, ("", "", False, False))
                states[relative] = (code[0].strip(), code[1].strip(), untracked, code in _CONFLICTS)
        return states

    def changes(self, workspace_id: str, root_uri: str) -> WorkspaceGitStatusDTO:
        changes = [WorkspaceGitChangeDTO(path=file_uri_child(root_uri, *path.split("/")),
                    staged=staged, unstaged=unstaged, untracked=untracked, conflicted=conflicted)
                   for path, (staged, unstaged, untracked, conflicted) in self.status().items()]
        return WorkspaceGitStatusDTO(workspace_id=workspace_id, root_uri=root_uri, repository_id=self.repository_id, changes=changes)

    def compare(self, workspace_id: str, *, uri: str, parts: tuple[str, ...],
                comparison: WorkspaceGitComparison) -> WorkspaceGitComparisonDTO:
        relative = "/".join(parts)
        state = self.status(relative).get(relative)
        if state is None:
            raise GitComparisonChanged("该文件已没有所选 Git 差异，请刷新后重新选择")
        staged, unstaged, untracked, conflicted = state
        if conflicted:
            raise GitComparisonUnavailable("冲突文件没有可用的双栏文本比较")
        if comparison == "conflict" or not {"staged": staged, "unstaged": unstaged, "untracked": untracked}.get(comparison):
            raise GitComparisonChanged("该文件已不在所选比较组，请刷新后重新选择")

        if comparison == "staged":
            left = self._head(relative)
            if (left is None) != (staged == "A"):
                raise GitComparisonChanged("HEAD 条目已变化，请刷新后重新选择")
            right = None if staged == "D" else self._index(relative)
        elif comparison == "unstaged":
            left = self._index(relative)
            right = None if unstaged == "D" else self._disk(parts)
        else:
            left, right = None, self._disk(parts)
        return WorkspaceGitComparisonDTO(workspace_id=workspace_id, repository_id=self.repository_id,
            path=uri, comparison=comparison, original=left, modified=right)

    def _head(self, relative: str) -> str | None:
        top_relative = self.prefix + relative
        # 先固定 HEAD 身份，与缺失对象或读取故障区别开；初次提交前才允许空侧。
        code, data, _ = _git(self.workspace, "rev-parse", "--verify", "--quiet", "HEAD^{tree}", allowed=(1,))
        if code == 1:
            code, branch, error = _git(self.workspace, "symbolic-ref", "--quiet", "HEAD", allowed=(1,))
            if code == 0:
                name = branch.decode("utf-8").removesuffix("\n")
                code, _, error = _git(self.workspace, "show-ref", "--verify", "--quiet", name, allowed=(1,))
                if code == 1:
                    return None
            raise _git_error("HEAD", code, error)
        tree = data.decode("ascii").strip()
        records = _git(self.root, "--literal-pathspecs", "ls-tree", "-z", tree, "--", top_relative)[1]
        return self._record_text(records, top_relative, kind_index=False)

    def _index(self, relative: str) -> str:
        top_relative = self.prefix + relative
        records = _git(self.root, "ls-files", "--stage", "-z", "--", ":(literal)" + top_relative)[1]
        text = self._record_text(records, top_relative, kind_index=True)
        if text is None:
            raise GitComparisonChanged("暂存条目已变化，请刷新后重新选择")
        return text

    def _record_text(self, records: bytes, relative: str, *, kind_index: bool) -> str | None:
        for raw in records.rstrip(b"\0").split(b"\0") if records else ():
            meta, name = raw.split(b"\t", 1)
            if name != relative.encode("utf-8"):
                continue
            first, second, third = meta.decode("ascii").split()
            if kind_index and third != "0":
                raise GitComparisonUnavailable("冲突文件没有可用的双栏文本比较")
            if first not in {"100644", "100755"}:
                raise GitComparisonUnavailable("不支持比较符号链接、子模块或特殊条目")
            blob = second if kind_index else third
            size = int(_git(self.workspace, "cat-file", "-s", blob)[1])
            if size > _TEXT_BYTES:
                raise GitComparisonUnavailable("文件超过文本比较大小上限")
            return _text(_git(self.workspace, "cat-file", "blob", blob, limit=_TEXT_BYTES)[1])
        return None

    def _disk(self, parts: tuple[str, ...]) -> str:
        target = self.workspace
        for part in parts:
            target = target / part
            if native_io_path(target).is_symlink():
                raise GitComparisonUnavailable("不支持比较符号链接、子模块或特殊条目")
        if not target.resolve().is_relative_to(self.workspace):
            raise GitComparisonUnavailable("文件超出此工作区")
        path = native_io_path(target)
        try:
            if not stat.S_ISREG(path.stat().st_mode):
                raise GitComparisonUnavailable("不支持比较符号链接、子模块或特殊条目")
            with path.open("rb") as stream:
                data = stream.read(_TEXT_BYTES + 1)
        except FileNotFoundError as error:
            raise GitComparisonChanged("磁盘文件已变化，请刷新后重新选择") from error
        return _text(data)


def _has_git_marker(workspace: Path) -> bool:
    return any(os.path.lexists(native_io_path(folder / ".git"))
               for folder in (workspace, *workspace.parents))


def _text(data: bytes) -> str:
    if len(data) > _TEXT_BYTES:
        raise GitComparisonUnavailable("文件超过文本比较大小上限")
    if b"\0" in data:
        raise GitComparisonUnavailable("二进制文件不提供文本比较")
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError as error:
        raise GitComparisonUnavailable("此文件不是可比较的 UTF-8 文本") from error


def _git_error(operation: str, code: int, diagnostic: bytes) -> RuntimeError:
    error = RuntimeError(f"Git 读取失败：{operation}（退出码 {code}）")
    error.add_note(diagnostic.decode("utf-8", errors="replace").strip())
    return error


def _git(root: Path, *args: str, config: tuple[str, ...] = (), allowed: tuple[int, ...] = (),
         limit: int = _STATUS_BYTES) -> tuple[int, bytes, bytes]:
    argv = ("git", "--no-optional-locks", "-c", "core.fsmonitor=false",
            "-c", "submodule.recurse=false", *config, *args)
    # 不能继承把 Git 命令改投别处的 GIT_DIR、GIT_WORK_TREE、GIT_INDEX_FILE 等。
    env = {key: value for key, value in os.environ.items() if not key.upper().startswith("GIT_")}
    env["LC_ALL"] = "C"
    with TemporaryFile() as output:
        try:
            result = subprocess.run(argv, cwd=root, env=env, stdin=subprocess.DEVNULL,
                                    stdout=output, stderr=subprocess.PIPE, timeout=8, check=False)
        except subprocess.TimeoutExpired as error:
            raise RuntimeError(f"Git 读取超时：{args[0]}") from error
        if result.returncode and result.returncode not in allowed:
            raise _git_error(args[0], result.returncode, result.stderr)
        output.seek(0)
        data = output.read(limit + 1)
    if len(data) > limit:
        raise RuntimeError(f"Git 结果超出读取预算，未发布部分结果：{args[0]}")
    return result.returncode, data, result.stderr
