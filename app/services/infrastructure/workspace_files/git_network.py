"""目标 Git 网络动作；不持有仓库状态、连接或凭据。"""
from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from backyard_plugin_sdk.failures import redact_failure_text

from app.core.hashing import sha256_hex
from app.runtime.native_command import CommandOutputLimitError, run_native_command
from app.schemas.internal_v2.workspace import (
    WorkspaceGitNetworkAction,
    WorkspaceGitNetworkPhase,
    WorkspaceGitSelectedRef,
)
from app.services.infrastructure.workspace_files.git_changes import (
    GitCommandFailed,
    GitCommandOutcomeUnknown,
    GitComparisonChanged,
    WorkspaceGitRepository,
    _git,
    git_environment,
)


class GitNetworkCancelled(RuntimeError):
    """目标监督器已完成取消和关闭。"""


class GitPullTagConflict(GitCommandFailed):
    def __init__(self, diagnostic: str, names: tuple[str, ...]) -> None:
        super().__init__(diagnostic)
        self.names = names

    def local_tags(self, root: Path) -> list[WorkspaceGitSelectedRef]:
        refs = []
        for name in self.names:
            ref = f"refs/tags/{name}"
            if _git(root, "check-ref-format", ref, allowed=(1,))[0]:
                raise GitComparisonChanged("Git 返回了无效的冲突标签")
            code, revision, _ = _git(root, "rev-parse", "--verify", "--quiet", "--end-of-options", ref, allowed=(1,))
            if code:
                raise GitComparisonChanged("冲突标签已变化，请重新拉取")
            refs.append(WorkspaceGitSelectedRef(id=ref, revision=revision.decode("ascii").strip()))
        return refs


def fetch_arguments(*, remote: str | None = None, ref: str | None = None, all_remotes: bool, prune: bool) -> tuple[str, ...]:
    return (("--all",) if all_remotes else ()) + (("--prune",) if prune else ()) + (
        ("--", remote, *((ref,) if ref else ())) if remote else ()
    )


@dataclass(frozen=True, slots=True)
class GitNetworkSelection:
    branch: str | None
    upstream_remote: str | None
    upstream_ref: str | None
    remotes: dict[str, str]

    @classmethod
    def from_repository(cls, repository: WorkspaceGitRepository) -> GitNetworkSelection:
        branch = repository.current_branch()

        def setting(name: str) -> str | None:
            if branch is None:
                return None
            code, data, _ = _git(repository.root, "config", "--null", "--get", f"branch.{branch}.{name}", allowed=(1,))
            return data.removesuffix(b"\0").decode("utf-8") if code == 0 else None

        candidates: dict[str, list[bytes]] = {}
        for row in _git(repository.root, "remote", "--verbose")[1].splitlines():
            name, _, binding = row.partition(b"\t")
            candidates.setdefault(name.decode("utf-8"), []).append(binding)
        return cls(branch, setting("remote"), setting("merge"),
                   {name: sha256_hex(b"\0".join(entries)) for name, entries in candidates.items()})

    def validate(self, action: WorkspaceGitNetworkAction, expected: GitNetworkSelection, remote: str,
                 *, destination: str | None = None, tags_only: bool = False) -> str | None:
        if action not in {"fetch", "add_remote", "remove_remote", "delete_remote_branch", "delete_remote_tag"} and (self.branch, self.upstream_remote, self.upstream_ref) != (
            expected.branch, expected.upstream_remote, expected.upstream_ref,
        ):
            raise GitComparisonChanged("Git 分支或 upstream 已变化，请重新确认网络操作")
        if action == "add_remote":
            if remote in self.remotes:
                raise GitComparisonChanged("同名 Git remote 已存在")
            return None
        if remote != ".":
            if remote not in self.remotes or self.remotes[remote] != expected.remotes.get(remote):
                raise GitComparisonChanged("所选 Git remote 的配置已变化，请重新选择")
        elif action in {"publish", "delete_remote_tag"} or self.upstream_remote != ".":
            raise GitComparisonChanged("所选 Git remote 已不可用，请重新选择")
        if action in {"fetch", "remove_remote", "delete_remote_tag"} or tags_only:
            return None
        if action == "delete_remote_branch":
            if self.upstream_remote == remote and self.upstream_ref == destination:
                raise GitComparisonChanged("不能删除活动分支的远端跟踪分支")
            return destination
        if self.branch is None:
            raise ValueError("当前为分离 HEAD，请先切换到分支")
        if action == "publish":
            if self.upstream_remote is not None or self.upstream_ref is not None:
                raise GitComparisonChanged("当前分支已有 upstream，请重新选择操作")
            return f"refs/heads/{self.branch}"
        if destination is not None:
            return destination
        if self.upstream_ref is None or self.upstream_remote != remote:
            raise ValueError("当前分支未跟踪所选 remote，请先发布分支")
        if not self.upstream_ref.startswith("refs/heads/"):
            raise ValueError("当前 Git upstream 不是分支")
        return self.upstream_ref


async def run_git_network_phase(root: Path, phase: WorkspaceGitNetworkPhase | Literal["ls-remote"], *args: str,
                                cancel_file: Path | None = None) -> bytes:
    # file 只允许用户直接指定的源，不允许网络仓库借子模块读取目标机文件。
    clone_config = ("-c", "protocol.allow=never", "-c", "protocol.ext.allow=never", "-c", "protocol.file.allow=user",
                    *(arg for name in ("git", "http", "https", "ssh") for arg in ("-c", f"protocol.{name}.allow=always")))
    try:
        result = await run_native_command(
            ["git", *(clone_config if phase == "clone" else ()), phase, *args],
            workspace=root, stdin=b"", environment=git_environment(write=True),
            timeout_seconds=90, memory_limit_mb=4096, output_limit_bytes=4 * 1024 * 1024, cancel_file=cancel_file,
        )
    except (CommandOutputLimitError, TimeoutError) as error:
        raise GitCommandOutcomeUnknown(f"Git {phase} 未取得最终结果，请核对真实引用，不自动重试") from error
    stderr = result.stderr.decode("utf-8", errors="replace")
    diagnostic = redact_failure_text(stderr.strip())[:4096]
    if result.returncode == 130 and cancel_file is not None and cancel_file.exists():
        raise GitNetworkCancelled(f"已停止 Git {phase}；如传输已经开始，请核对实际引用")
    if result.returncode in {124, 125, 137}:
        raise GitCommandOutcomeUnknown(f"Git {phase} 未取得最终结果：{diagnostic}")
    if result.returncode != 0:
        detail = f"Git {phase} 失败（退出码 {result.returncode}）：{diagnostic}"
        if phase == "pull":
            # 固定 Code OSS 用 Git 的 clobber 行识别标签冲突。动作只接受完整同名引用。
            names = tuple(dict.fromkeys(match[1] for match in re.finditer(
                r"^ ! \[rejected\][ \t]+(\S+)[ \t]+->[ \t]+\1[ \t]+\(would clobber existing tag\)$",
                stderr, flags=re.MULTILINE,
            )))
            if names:
                raise GitPullTagConflict(detail, names)
        raise GitCommandFailed(detail)
    return result.stdout


async def remote_push_tags(root: Path, destinations: list[str]) -> list[WorkspaceGitSelectedRef]:
    tags: dict[str, str] | None = None
    for url in dict.fromkeys(destinations):
        output = await run_git_network_phase(root, "ls-remote", "--refs", "--tags", "--", url)
        refs = {name: revision for revision, name in (line.split("\t", 1) for line in output.decode("utf-8").splitlines())}
        if tags is not None and tags != refs:
            raise GitComparisonChanged("所选 Git remote 的推送地址拥有不同的标签，请选择可唯一确认标签的 remote")
        tags = refs
    return [WorkspaceGitSelectedRef(id=name, revision=revision) for name, revision in (tags or {}).items()]


def ahead_of_upstream(repository: WorkspaceGitRepository) -> bool:
    return int(_git(repository.root, "rev-list", "--count", "@{upstream}..HEAD")[1]) > 0


def upstream_may_have_rebased(repository: WorkspaceGitRepository) -> bool:
    # Git 标记两侧内容等价但提交不同的条目；固定上游只看首条。
    _, rows, _ = _git(repository.root, "log", "--oneline", "--cherry", "HEAD...@{upstream}", "--", allowed=(128,))
    return rows.startswith(b"=")
