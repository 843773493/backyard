"""一个 Workspace owner 共享 Git 状态和原生变化观察；无订阅不留缓存。"""
from __future__ import annotations

import asyncio
import os
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable
from contextlib import AsyncExitStack, aclosing
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath, PureWindowsPath
from tempfile import TemporaryDirectory
from typing import Literal
from uuid import uuid4
from weakref import WeakValueDictionary

from app.core.exceptions import ForbiddenError
from app.core.execution_identity import get_current_gateway_id
from app.core.failures import failure_detail, report_failure
from app.core.filesystem import native_io_path
from app.core.resource_uri import file_uri_child, parse_resource_uri
from app.core.shielded_cleanup import run_sync_shielded
from app.schemas.internal_v2.workspace import (
    WorkspaceGitAutoFetch,
    WorkspaceGitBlameDTO,
    WorkspaceGitBranchesDTO,
    WorkspaceGitChangeDTO,
    WorkspaceGitCloneRequest,
    WorkspaceGitCommitMode,
    WorkspaceGitComparison,
    WorkspaceGitComparisonDTO,
    WorkspaceGitConflictOptions,
    WorkspaceGitHeadDTO,
    WorkspaceGitHistoryAncestorDTO,
    WorkspaceGitHistoryChangesDTO,
    WorkspaceGitHistoryPageDTO,
    WorkspaceGitHistoryRefsDTO,
    WorkspaceGitLocalActionDTO,
    WorkspaceGitLocalActionRequest,
    WorkspaceGitNetworkDTO,
    WorkspaceGitNetworkOptionsDTO,
    WorkspaceGitNetworkPhase,
    WorkspaceGitNetworkRequest,
    WorkspaceGitNetworkStartedDTO,
    WorkspaceGitParentDTO,
    WorkspaceGitRemoteTagsDTO,
    WorkspaceGitRepositoryDTO,
    WorkspaceGitSelectedRef,
    WorkspaceGitSelectionDTO,
    WorkspaceGitStashesDTO,
    WorkspaceGitStatusDTO,
    WorkspaceGitTimelineDTO,
    WorkspaceGitUnsafeRepositoryDTO,
    WorkspaceGitWorktree,
    WorkspaceGitWorktreesDTO,
)
from app.services.infrastructure.workspace_file_watch_service import (
    WorkspaceFileChangeBatch,
    WorkspaceFileWatchService,
)
from app.services.infrastructure.workspace_files import git_history
from app.services.infrastructure.workspace_files.git_changes import (
    GitBranchNotMerged,
    GitCommandFailed,
    GitCommandOutcomeUnknown,
    GitComparisonChanged,
    GitComparisonUnavailable,
    GitUnsafeRepository,
    GitWorktreeContainsChanges,
    WorkspaceGitRepository,
    _git,
)
from app.services.infrastructure.workspace_files.git_network import (
    GitNetworkCancelled,
    GitNetworkSelection,
    GitPullTagConflict,
    ahead_of_upstream,
    fetch_arguments,
    remote_push_tags,
    run_git_network_phase,
    upstream_may_have_rebased,
)
from app.services.infrastructure.workspace_files.git_watch import GitWatchPlan
from app.services.infrastructure.workspace_files.operations import (
    WorkspaceFileOperations,
)
from app.services.infrastructure.workspace_files.paths import WorkspaceFilePaths

_WatchState = Literal["starting", "ready", "failed"]
_NOTIFICATION_DELAY = 0.25


@dataclass(frozen=True, slots=True)
class _NetworkRun:
    repository_id: str | None
    task: asyncio.Task[WorkspaceGitNetworkDTO]
    cancel_file: Path


@dataclass(slots=True)
class _AutoFetchRun:
    clients: dict[object, tuple[WorkspaceGitAutoFetch, bool]] = field(default_factory=dict)
    changed: asyncio.Event = field(default_factory=asyncio.Event)


class WorkspaceGit:
    def __init__(self, paths: WorkspaceFilePaths) -> None:
        self.paths = paths
        self._subscribers = 0
        self._generation = 0
        self._status_epoch = uuid4().hex
        self._full_status_generation = 0
        self._repository_status_generations: dict[str, int] = {}
        self._refs_revision = 0
        self._repository_refs: dict[str, int] = {}
        self._refresh_revision = 0
        self._changed = asyncio.Event()
        self._notify_timer: asyncio.TimerHandle | None = None
        self._configured: dict[Path, tuple[str, ...]] = {}
        self._configure = asyncio.Event()
        self._watch_state: dict[Path, tuple[_WatchState, str | None]] = {}
        self._watch_tasks: dict[Path, asyncio.Task[None]] = {}
        self._watch_owner: asyncio.Task[None] | None = None
        self._file_commits: asyncio.Task[None] | None = None
        self._watcher: WorkspaceFileWatchService | None = None
        self._file_operations: WorkspaceFileOperations | None = None
        self._reads = asyncio.Lock()
        self._writes: WeakValueDictionary[str, asyncio.Lock] = WeakValueDictionary()
        self._snapshots: dict[tuple[WorkspaceGitRepository, bool, int], WorkspaceGitRepositoryDTO] = {}
        self._layouts: dict[
            tuple[int, tuple[str, ...], tuple[str, ...], int, int, frozenset[str], str | None, tuple[str, ...]],
            tuple[tuple[WorkspaceGitRepository, ...], tuple[tuple[Path, str], ...]],
        ] = {}
        self._known_repositories: dict[str, Path] = {}
        self._network_runs: dict[str, _NetworkRun] = {}
        self._auto_fetch: dict[str, _AutoFetchRun] = {}

    def _publish_change(self) -> None:
        self._notify_timer = None
        self._changed.set()
        self._changed = asyncio.Event()

    def _schedule_change(self) -> None:
        if self._subscribers and self._notify_timer is None:
            self._notify_timer = asyncio.get_running_loop().call_later(_NOTIFICATION_DELAY, self._publish_change)

    def _require_full_status(self) -> None:
        self._generation += 1
        self._full_status_generation = self._generation
        self._repository_status_generations.clear()

    def _invalidate(self, *, repository_ids: Iterable[str] = (), layout: bool = False,
                    refs: bool = False, all_repositories: bool = False) -> None:
        ids = frozenset(repository_ids)
        if not (ids or layout or all_repositories):
            return
        if layout or all_repositories:
            self._require_full_status()
        else:
            self._generation += 1
            self._repository_status_generations.update(dict.fromkeys(ids, self._generation))
        if all_repositories:
            self._snapshots.clear()
        elif ids:
            for key in tuple(self._snapshots):
                if key[0].repository_id in ids:
                    del self._snapshots[key]
        if refs:
            self._refs_revision += 1
            self._repository_refs.update(dict.fromkeys(ids, self._refs_revision))
        if layout:
            self._layouts.clear()
        self._schedule_change()

    def _invalidate_repository(self, repo: WorkspaceGitRepository, *, refs: bool = False, layout: bool = False) -> None:
        ids = {repo.repository_id}
        if refs:
            ids.update(key[0].repository_id for key in self._snapshots if key[0].common_dir == repo.common_dir)
        self._invalidate(repository_ids=ids, refs=refs, layout=layout)

    def files_changed(self, paths: Iterable[Path], *, directory_operation: bool = False) -> None:
        affected: set[str] = set()
        for path in paths:
            roots = [(root, identity) for identity, root in self._known_repositories.items() if path.is_relative_to(root)]
            if roots:
                root, _ = max(roots, key=lambda item: len(item[0].parts))
                affected.update(identity for candidate, identity in roots if candidate == root)
        self._invalidate(repository_ids=affected, layout=directory_operation)

    async def _observe_file_commits(self, owner: WorkspaceFileOperations) -> None:
        async with aclosing(owner.directory_changes.subscribe()) as commits:
            await anext(commits)
            async for _, changes in commits:
                if changes is None:
                    self._invalidate(layout=True, all_repositories=True)
                else:
                    paths = await run_sync_shielded(
                        lambda changes=changes: tuple(owner.paths.native(key.path, materialize=False) for key, _, _ in changes),
                    )
                    self.files_changed(paths, directory_operation=True)

    def _parent_can_open(self) -> bool:
        return self.paths.allow_external and self.paths.bindings is not None

    def _write_lock(self, repository_id: str | None) -> asyncio.Lock:
        return self._writes.setdefault(repository_id or "", asyncio.Lock())

    def _repository(self, repository_id: str, root_hint: Path | None = None) -> WorkspaceGitRepository:
        try:
            main = WorkspaceGitRepository.open(self.paths.workspace)
        except GitUnsafeRepository:
            main = None  # 仍可访问范围内所有权正常的嵌套仓库。
        if main is not None and main.repository_id == repository_id and (
            main.root == self.paths.workspace or self._parent_can_open()
        ):
            return main
        root = root_hint or self._known_repositories.get(repository_id)
        if root is not None and root.is_relative_to(self.paths.workspace) and native_io_path(root).is_dir():
            repo = WorkspaceGitRepository.open(root)
            if repo is not None and repo.root == root and repo.repository_id == repository_id:
                return repo
        raise GitComparisonChanged("原 Git 工作树已不可用，请刷新后重新选择")

    async def branches(self, repository_id: str) -> WorkspaceGitBranchesDTO:
        def read() -> WorkspaceGitBranchesDTO:
            repo = self._repository(repository_id)
            return WorkspaceGitBranchesDTO(workspace_id=self.paths.workspace_id, repository_id=repo.repository_id,
                                           names=list(repo.local_branches()), current=repo.current_branch())
        return await run_sync_shielded(read)

    async def head(self, repository_id: str, *, include_template: bool = False) -> WorkspaceGitHeadDTO:
        def read() -> WorkspaceGitHeadDTO:
            repo = self._repository(repository_id)
            branch = repo.current_branch()
            commit = repo.head_commit()
            return WorkspaceGitHeadDTO(workspace_id=self.paths.workspace_id, repository_id=repository_id,
                branch=branch, commit=commit[0] if commit else None, parents=list(commit[1]) if commit else [],
                message=commit[2] if commit else None,
                commit_template=repo.commit_template(allowed_root=None if self.paths.allow_external else self.paths.workspace)
                if include_template else None)
        return await run_sync_shielded(read)

    async def commit_patch(self, repository_id: str, mode: WorkspaceGitCommitMode, *, expected_head: str, amend: bool) -> str:
        def read() -> str:
            return self._repository(repository_id).commit_patch(mode, expected_head=expected_head, amend=amend)
        return await run_sync_shielded(read)

    async def trust_repository(self, repository_id: str, root_uri: str) -> None:
        def write() -> None:
            parsed = parse_resource_uri(root_uri, local_gateway_id=get_current_gateway_id())
            if parsed.kind != "files":
                raise ForbiddenError("Git 仓库必须使用目标工作区的文件资源")
            root, canonical = self.paths.resolve(root_uri)
            workspace = self.paths.workspace
            if root_uri != canonical or not (
                root.is_relative_to(workspace) or self._parent_can_open() and workspace.is_relative_to(root)
            ):
                raise ForbiddenError("Git 仓库超出当前工作区的访问范围")
            try:
                WorkspaceGitRepository.open(root)
            except GitUnsafeRepository as error:
                if error.root == root and error.repository_id == repository_id:
                    error.trust(workspace)
                    return
            raise GitComparisonChanged("原 Git 仓库的所有权状态已变化，请刷新后重新选择")

        async with self._write_lock(repository_id):
            await run_sync_shielded(write)
            self._invalidate(layout=True)

    async def stashes(self, repository_id: str) -> WorkspaceGitStashesDTO:
        def read() -> WorkspaceGitStashesDTO:
            repo = self._repository(repository_id)
            return WorkspaceGitStashesDTO(workspace_id=self.paths.workspace_id, repository_id=repository_id,
                                          stashes=repo.stashes(), branch=repo.current_branch())
        return await run_sync_shielded(read)

    async def worktrees(self, repository_id: str) -> WorkspaceGitWorktreesDTO:
        def read() -> list[tuple[Path, WorkspaceGitWorktree]]:
            repo = self._repository(repository_id)
            workspace = self.paths.workspace
            can_open_parent = self._parent_can_open()
            results = []
            for root in repo.worktree_roots():
                if not root.is_relative_to(workspace) and not (can_open_parent and workspace.is_relative_to(root)):
                    continue
                if not native_io_path(root).is_dir():
                    continue
                worktree = WorkspaceGitRepository.open(root)
                if worktree is None or worktree.root != root or worktree.common_dir != repo.common_dir:
                    continue
                main = worktree.git_dir == worktree.common_dir
                head = worktree.head_commit()
                results.append((root, WorkspaceGitWorktree(
                    repository_id=worktree.repository_id, name=root.name if main else worktree.git_dir.name,
                    native_root=str(root), root_uri=self.paths.reference(root), main=main, branch=worktree.current_branch(),
                    commit=head[0] if head else None, subject=head[2].partition("\n")[0] if head else None,
                )))
            return results

        worktrees = await run_sync_shielded(read)
        self._known_repositories.update((item.repository_id, root) for root, item in worktrees
                                        if root.is_relative_to(self.paths.workspace))
        return WorkspaceGitWorktreesDTO(workspace_id=self.paths.workspace_id, repository_id=repository_id,
                                        worktrees=[item for _, item in worktrees])

    async def local_action(self, request: WorkspaceGitLocalActionRequest) -> WorkspaceGitLocalActionDTO:
        if request.action == "inspect_conflicts":
            repository_id = request.repository_id
            assert repository_id is not None

            def inspect() -> WorkspaceGitLocalActionDTO:
                repo = self._repository(repository_id)
                entries = repo.conflict_options(tuple(request.repository_paths))
                return WorkspaceGitLocalActionDTO(workspace_id=self.paths.workspace_id, repository_id=repo.repository_id,
                    action=request.action, outcome="succeeded", conflict_options=WorkspaceGitConflictOptions(entries=entries))

            return await run_sync_shielded(inspect)

        did_migrate = False
        changed_repo: WorkspaceGitRepository | None = None
        checkout_ref = request.ref
        detail = None

        def migrate() -> WorkspaceGitLocalActionDTO:
            nonlocal did_migrate
            assert request.repository_id is not None and request.worktree_repository_id is not None
            repo = self._repository(request.repository_id)
            source = self._repository(request.worktree_repository_id)
            if (repo.current_branch() or "") != request.expected_branch:
                raise GitComparisonChanged("Git 分支已变化，请重新确认操作")
            outcome = "succeeded"
            if repo.worktree_migration_needed(source):
                if request.action == "inspect_worktree_migration":
                    outcome = "confirmation_required"
                else:
                    did_migrate = True
                    if repo.migrate_worktree(source):
                        outcome = "conflicts"
            return WorkspaceGitLocalActionDTO(workspace_id=self.paths.workspace_id, repository_id=repo.repository_id,
                                               action=request.action, outcome=outcome)

        def checked_repository() -> WorkspaceGitRepository:
            assert request.repository_id is not None
            repo = self._repository(request.repository_id)
            if request.expected_branch is not None and (repo.current_branch() or "") != request.expected_branch:
                raise GitComparisonChanged("Git 分支已变化，请重新确认操作")
            return repo

        def write() -> tuple[str, WorkspaceGitSelectionDTO | None, WorkspaceGitRepository | None]:
            nonlocal detail, changed_repo
            if request.action == "initialize":
                assert request.branch is not None
                WorkspaceGitRepository.initialize(self.paths.workspace, request.branch)
                repo = WorkspaceGitRepository.open(self.paths.workspace)
                if repo is None or repo.root != self.paths.workspace:
                    raise GitCommandOutcomeUnknown("Git 初始化已返回，但未核实目标仓库的最终身份")
                return repo.repository_id, None, None
            repo = checked_repository()
            if request.action != "verify_revert_selection":
                changed_repo = repo
            paths = tuple(request.repository_paths)
            match request.action:
                case "stage":
                    repo.stage(paths, update=request.update)
                case "resolve_conflicts":
                    assert request.conflict_resolution is not None
                    repo.resolve_conflicts(tuple(request.conflict_resolution.choices))
                case "unstage":
                    repo.unstage(paths)
                case "move_file":
                    repo.move_file(*paths)
                case "remove_file":
                    repo.remove_file(paths[0])
                case "discard":
                    repo.discard(paths, tuple(request.discard_untracked.paths) if request.discard_untracked else ())
                case "stage_selection" | "unstage_selection":
                    assert request.selection is not None
                    return repo.repository_id, repo.write_selection(paths[0], request.selection,
                        staged=request.action == "unstage_selection"), None
                case "verify_revert_selection":
                    assert request.selection is not None
                    repo.verify_revert_selection(paths[0], request.selection)
                case "commit":
                    if repo.rebasing():
                        raise GitComparisonChanged("Git 正在变基，请使用继续变基")
                    repo.commit(request.message, mode=request.commit_mode, options=request.commit_options,
                                expected_head=request.expected_head)
                case "merge" | "rebase":
                    assert request.ref is not None
                    repo.integrate(request.action, request.ref)
                case "merge_abort" | "merge_continue" | "rebase_abort" | "rebase_continue":
                    operation, step = request.action.split("_")
                    repo.resume_integration(operation, abort=step == "abort")
                case "cherry_pick":
                    assert request.commit_id is not None
                    repo.cherry_pick(request.commit_id)
                case "cherry_pick_abort":
                    repo.resume_integration("cherry-pick", abort=True)
                case "undo_commit":
                    assert request.expected_head is not None
                    repo.undo_commit(request.expected_head)
                case "create_branch":
                    assert request.branch is not None
                    repo.create_branch(request.branch, request.ref, commit_id=request.commit_id)
                case "checkout":
                    repo.checkout(checkout_ref, detached=request.detached, commit_id=request.commit_id)
                case "rename_branch":
                    assert request.branch is not None
                    repo.rename_branch(request.branch)
                case "delete_branch" | "force_delete_branch":
                    assert request.ref is not None
                    repo.delete_branch(request.ref, force=request.action == "force_delete_branch")
                case "create_tag":
                    assert request.tag is not None
                    repo.create_tag(request.tag, request.message, request.ref, request.commit_id)
                case "delete_tag":
                    assert request.ref is not None
                    repo.delete_tag(request.ref)
                case "stash":
                    assert request.stash is not None
                    repo.stash(request.stash, request.message)
                case "create_worktree":
                    assert request.worktree is not None
                    destination = self._creation_path(request.worktree.destination)
                    if destination == self.paths.workspace:
                        raise ValueError("不能以浏览工作区的根覆盖已有工作区")
                    created = repo.create_worktree(destination, request.worktree)
                    detail = repo.setup_worktree(created.root, request.worktree)
                    return repo.repository_id, None, created
                case "delete_worktree" | "force_delete_worktree":
                    assert request.worktree_repository_id is not None
                    worktree = self._repository(request.worktree_repository_id)
                    if self.paths.workspace.is_relative_to(worktree.root) or repo.root.is_relative_to(worktree.root):
                        raise ValueError("不能删除当前工作区或主仓库所在的工作树")
                    repo.delete_worktree(worktree, force=request.action == "force_delete_worktree")
            return repo.repository_id, None, None

        owners = {request.repository_id or ""}
        if request.worktree_repository_id:
            owners.add(request.worktree_repository_id)
        async with AsyncExitStack() as writes:
            for owner in sorted(owners):
                await writes.enter_async_context(self._write_lock(owner))
            try:
                if request.action in {"inspect_worktree_migration", "migrate_worktree"}:
                    return await run_sync_shielded(migrate)
                if request.pull_before_checkout:
                    assert checkout_ref is not None
                    repo = await run_sync_shielded(checked_repository)
                    ref = checkout_ref
                    upstream = await run_sync_shielded(repo.checkout_upstream, ref)
                    if upstream:
                        remote, source = upstream
                        try:
                            await run_git_network_phase(repo.root, "fetch", "--", remote, f"{source}:{ref.id}")
                        except GitCommandFailed as error:
                            detail = str(error)
                        else:
                            _, revision, _ = await run_sync_shielded(_git, repo.root, "rev-parse", "--verify", ref.id)
                            checkout_ref = WorkspaceGitSelectedRef(id=ref.id, revision=revision.decode("ascii").strip())
                repository_id, selection, created = await run_sync_shielded(write)
                if created:
                    self._known_repositories[created.repository_id] = created.root
                if request.worktree_repository_id:
                    self._known_repositories.pop(request.worktree_repository_id, None)
                return WorkspaceGitLocalActionDTO(workspace_id=self.paths.workspace_id, repository_id=repository_id,
                    action=request.action, outcome="succeeded", selection=selection, detail=detail,
                    created_root_uri=self.paths.reference(created.root) if created else None)
            except (GitBranchNotMerged, GitWorktreeContainsChanges):
                return WorkspaceGitLocalActionDTO(workspace_id=self.paths.workspace_id,
                    repository_id=request.repository_id, action=request.action, outcome="confirmation_required")
            except GitCommandOutcomeUnknown as error:
                return WorkspaceGitLocalActionDTO(workspace_id=self.paths.workspace_id,
                    repository_id=request.repository_id, action=request.action, outcome="unknown", detail=str(error))
            finally:
                if did_migrate:
                    self._invalidate(repository_ids=owners, refs=True)
                if changed_repo is not None:
                    self._invalidate_repository(
                        changed_repo,
                        refs=request.action not in {"stage", "unstage", "stage_selection", "unstage_selection",
                                                    "resolve_conflicts", "discard", "move_file", "remove_file"},
                        layout=request.action in {"create_worktree", "delete_worktree", "force_delete_worktree"},
                    )
                elif request.action == "initialize":
                    self._invalidate(layout=True)

    def _network_target(self, repository_id: str) -> tuple[WorkspaceGitRepository, GitNetworkSelection]:
        repo = self._repository(repository_id)
        return repo, GitNetworkSelection.from_repository(repo)

    async def network_options(self, repository_id: str) -> WorkspaceGitNetworkOptionsDTO:
        _, selection = await run_sync_shielded(self._network_target, repository_id)
        return WorkspaceGitNetworkOptionsDTO(
            workspace_id=self.paths.workspace_id, repository_id=repository_id, branch=selection.branch,
            upstream_remote=selection.upstream_remote, upstream_ref=selection.upstream_ref, remote_revisions=selection.remotes,
        )

    async def remote_tags(self, repository_id: str, remote: str, revision: str) -> WorkspaceGitRemoteTagsDTO:
        def resolve() -> tuple[Path, list[str]]:
            repo, selection = self._network_target(repository_id)
            selection.validate("delete_remote_tag", GitNetworkSelection(None, None, None, {remote: revision}), remote)
            _, urls, _ = _git(repo.root, "remote", "get-url", "--push", "--all", "--", remote)
            return repo.root, urls.decode("utf-8").splitlines()

        root, destinations = await run_sync_shielded(resolve)
        tags = await remote_push_tags(root, destinations)
        return WorkspaceGitRemoteTagsDTO(workspace_id=self.paths.workspace_id, repository_id=repository_id, remote=remote,
                                         tags=tags)

    def start_network_action(self, request: WorkspaceGitNetworkRequest) -> WorkspaceGitNetworkStartedDTO:
        return self._start_network_run(request.repository_id, lambda cancel: self._run_network_action(request, cancel))

    def start_clone(self, request: WorkspaceGitCloneRequest) -> WorkspaceGitNetworkStartedDTO:
        return self._start_network_run(None, lambda cancel: self._clone(request, cancel))

    def _start_network_run(
        self, repository_id: str | None, execute: Callable[[Path], Awaitable[WorkspaceGitNetworkDTO]],
    ) -> WorkspaceGitNetworkStartedDTO:
        if any(run.repository_id == repository_id and not run.task.done() for run in self._network_runs.values()):
            raise GitComparisonChanged("目标仓库已有 Git 网络操作，请等待实际执行结束")
        if len(self._network_runs) >= 16:
            completed = next((operation for operation, run in self._network_runs.items() if run.task.done()), None)
            if completed is None:
                raise GitComparisonChanged("目标工作区 Git 网络操作过多，请等待已有操作实际结束")
            self._network_runs.pop(completed)
        operation_id = uuid4().hex
        temporary = TemporaryDirectory(prefix="backyard-git-")
        cancel_file = Path(temporary.name) / "stop"

        async def run() -> WorkspaceGitNetworkDTO:
            with temporary:
                try:
                    return await execute(cancel_file)
                finally:
                    if repository_id is not None:
                        self._invalidate(repository_ids=(repository_id,), refs=True, layout=True)

        task = asyncio.create_task(run(), name=f"workspace-git-network-{operation_id}")
        # 没有 HTTP 等待方时也完整执行；记住同一原任务供短期读回，而不是重放。
        task.add_done_callback(self._report_network_task_failure)
        self._network_runs[operation_id] = _NetworkRun(repository_id, task, cancel_file)
        return WorkspaceGitNetworkStartedDTO(workspace_id=self.paths.workspace_id, repository_id=repository_id,
                                             operation_id=operation_id)

    @staticmethod
    def _report_network_task_failure(task: asyncio.Task[WorkspaceGitNetworkDTO] | asyncio.Task[None]) -> None:
        if not task.cancelled() and (failure := task.exception()) is not None:
            report_failure(failure, detail=failure_detail(failure, stage="workspace-git-network", label="Git 网络操作失败"))

    async def wait_for_network_result(self, operation_id: str) -> WorkspaceGitNetworkDTO:
        return await asyncio.shield(self._network_runs[operation_id].task)

    async def cancel_network_and_wait(self, operation_id: str) -> WorkspaceGitNetworkDTO:
        run = self._network_runs[operation_id]
        if not run.task.done():
            run.cancel_file.touch()
        return await asyncio.shield(run.task)

    async def autofetch_events(self, preferences: list[WorkspaceGitAutoFetch], *, focused: bool
                               ) -> AsyncIterator[WorkspaceFileChangeBatch]:
        client = object()
        runs = []
        for config in {item.repository_id: item for item in preferences}.values():
            run = self._auto_fetch.get(config.repository_id)
            if run is None:
                self._auto_fetch[config.repository_id] = run = _AutoFetchRun()
                task = asyncio.create_task(self._run_autofetch(config.repository_id, run), name="workspace-git-autofetch")
                task.add_done_callback(self._report_network_task_failure)
            run.clients[client] = config, focused
            run.changed.set()
            runs.append(run)
        try:
            yield WorkspaceFileChangeBatch(ready=True)
            await asyncio.Future()
        finally:
            for run in runs:
                del run.clients[client]
                run.changed.set()

    async def _run_autofetch(self, repository_id: str, run: _AutoFetchRun) -> None:
        now = asyncio.get_running_loop().time
        last_attempt, idle_until = float("-inf"), 0.0
        paused = False
        try:
            while True:
                run.changed.clear()
                focused = [config for config, active in run.clients.values() if active]
                if focused and not paused:
                    delay = last_attempt + min(config.period_seconds for config in focused) - now()
                    if delay <= 0:
                        # 与显式写入复用同一临界区；等待结束后重新核对客户仍有焦点。
                        async with self._write_lock(repository_id):
                            focused = [config for config, active in run.clients.values() if active]
                            if not focused:
                                continue
                            try:
                                repo, selection = await run_sync_shielded(self._network_target, repository_id)
                                active_configs = [config for config, active in run.clients.values() if active]
                                if selection.remotes and active_configs:
                                    flags = fetch_arguments(all_remotes=any(config.mode == "all" for config in active_configs),
                                                            prune=any(config.prune for config in active_configs))
                                    with TemporaryDirectory(prefix="backyard-git-") as temporary:
                                        try:
                                            await run_git_network_phase(repo.root, "fetch", *flags, cancel_file=Path(temporary) / "stop")
                                        finally:
                                            self._invalidate_repository(repo, refs=True)
                            except (OSError, ValueError, RuntimeError) as error:
                                # 上游认证失败后停止；执行结果未知也不能自动重试。
                                paused = isinstance(error, (GitComparisonChanged, GitCommandOutcomeUnknown)) or (
                                    isinstance(error, GitCommandFailed) and "authentication failed" in str(error).lower()
                                )
                                report_failure(error, detail=failure_detail(error, stage="workspace-git-autofetch", label="自动 Git Fetch 失败"))
                            last_attempt = now()
                            idle_until = last_attempt + min(config.period_seconds for config in focused)
                        continue
                elif not run.clients:
                    # 短暂断线或焦点交接不能重启仍处于同一冷却期的网络操作。
                    delay = idle_until - now()
                    if delay <= 0:
                        return
                else:
                    await run.changed.wait()
                    continue
                try:
                    await asyncio.wait_for(run.changed.wait(), delay)
                except TimeoutError:
                    pass
        finally:
            self._auto_fetch.pop(repository_id)

    def _creation_path(self, value: str) -> Path:
        path, uri = self.paths.resolve(value, for_write=True)
        if (uri != self.paths.workspace_uri and not uri.startswith(self.paths.workspace_uri + "/")
                or not path.is_relative_to(self.paths.workspace)
                or ".git" in (part.casefold() for part in path.relative_to(self.paths.workspace).parts)):
            raise ValueError("Git 创建目标必须是所选工作区内的目录，不能位于 Git 管理目录")
        return path

    def _clone_destination(self, request: WorkspaceGitCloneRequest) -> tuple[Path, str]:
        parent = self._creation_path(request.parent)
        if not native_io_path(parent).is_dir():
            raise ValueError("所选 Git 克隆目录已不存在")
        folder = request.folder
        if (folder.casefold() == ".git" or "/" in folder or "\\" in folder or ":" in folder
                or (os.name == "nt" and (PureWindowsPath(folder).is_reserved() or folder.endswith((".", " "))))):
            raise ValueError("Git 克隆目录名无效")
        # 固定内置 Git 的重名策略；不把已有目录视为本次成功创建的仓库。
        for name in (folder, *(f"{folder}-{index}" for index in range(1, 20))):
            file_uri_child(request.parent, name)
            if not os.path.lexists(native_io_path(parent / name)):
                return parent, name
        raise ValueError("Git 克隆目标的目录名已被占用")

    async def _clone(self, request: WorkspaceGitCloneRequest, cancel_file: Path) -> WorkspaceGitNetworkDTO:
        async with self._write_lock(None):
            result = WorkspaceGitNetworkDTO(workspace_id=self.paths.workspace_id, action="clone", outcome="failed", completed=[])
            try:
                parent, name = await run_sync_shielded(self._clone_destination, request)
                options = ("--recurse-submodules",) if request.recursive else ()
                await run_git_network_phase(parent, "clone", "--no-local", *options, "--", request.source,
                                            str(parent / name), cancel_file=cancel_file)
                repository = await run_sync_shielded(WorkspaceGitRepository.open, parent / name)
                if repository is None or repository.root != parent / name:
                    raise GitCommandOutcomeUnknown("Git 克隆已返回，但未核实目标仓库的最终身份")
                self._known_repositories[repository.repository_id] = repository.root
                return result.model_copy(update={"outcome": "succeeded", "completed": ["clone"],
                    "repository_id": repository.repository_id, "root_uri": self.paths.reference(repository.root)})
            except GitNetworkCancelled as error:
                return result.model_copy(update={"outcome": "cancelled", "detail": str(error)})
            except (GitCommandFailed, ValueError, ForbiddenError) as error:
                return result.model_copy(update={"detail": str(error)})
            except (RuntimeError, OSError) as error:
                return result.model_copy(update={"outcome": "unknown", "detail": report_failure(
                    error, detail=failure_detail(error, stage="workspace-git-clone", label="Git 克隆未确认最终结果"),
                )})
            finally:
                self._invalidate(layout=True)

    async def _run_network_action(self, request: WorkspaceGitNetworkRequest, cancel_file: Path) -> WorkspaceGitNetworkDTO:
        async with self._write_lock(request.repository_id):
            repo, selection = await run_sync_shielded(self._network_target, request.repository_id)
            remote = request.remote
            expected = GitNetworkSelection(request.expected_branch, request.expected_upstream_remote,
                request.expected_upstream_ref,
                {remote: request.expected_remote_revision} if remote and request.expected_remote_revision else {},
            )
            if remote is None:
                if not selection.remotes:
                    raise GitComparisonChanged("所选 Git 工作树已无可用 remote，请重新选择")
                destination = None
            else:
                destination = selection.validate(request.action, expected, remote,
                    destination=request.destination_ref, tags_only=request.tags == "all")
            selected_ref = request.remote_tag.id if request.remote_tag is not None else request.destination_ref
            if selected_ref is not None and await run_sync_shielded(
                lambda: _git(repo.root, "check-ref-format", selected_ref, allowed=(1,))[0],
            ):
                raise ValueError("Git 网络操作的目标引用名无效")
            completed: list[WorkspaceGitNetworkPhase] = []
            conflicting_tags: list[WorkspaceGitSelectedRef] = []
            outcome, detail = "succeeded", None
            try:
                if request.action in {"add_remote", "remove_remote"}:
                    if cancel_file.exists():
                        raise GitNetworkCancelled("Git remote 操作尚未开始，已取消")
                    assert remote is not None
                    remote_args = ("add", "--", remote, request.remote_source) if request.remote_source else ("remove", "--", remote)
                    await run_sync_shielded(lambda: _git(repo.root, "remote", *remote_args, write=True))
                    completed.append(request.action)
                if request.action in {"fetch", "add_remote"}:
                    args = fetch_arguments(remote=remote, ref=request.destination_ref, all_remotes=request.fetch_all, prune=request.prune)
                    await run_git_network_phase(repo.root, "fetch", *args, cancel_file=cancel_file)
                    completed.append("fetch")
                if request.action in {"pull", "sync"}:
                    assert remote is not None and destination is not None
                    if request.fetch_before_pull:
                        args = fetch_arguments(all_remotes=True, prune=request.prune)
                        await run_git_network_phase(repo.root, "fetch", *args, cancel_file=cancel_file)
                        completed.append("fetch")
                        repo, current = await run_sync_shielded(self._network_target, request.repository_id)
                        current.validate(request.action, selection, remote, destination=request.destination_ref)
                    if selection.upstream_ref and not request.skip_rebase_warning and await run_sync_shielded(upstream_may_have_rebased, repo):
                        return WorkspaceGitNetworkDTO(workspace_id=self.paths.workspace_id, repository_id=request.repository_id,
                            action=request.action, outcome="failed", completed=completed, rebase_warning=True,
                            detail="Git upstream 可能已变基，需要确认后继续拉取")
                    flags = tuple(flag for enabled, flag in ((request.rebase, "--rebase"), (request.pull_tags, "--tags"),
                                                            (request.auto_stash, "--autostash")) if enabled)
                    try:
                        await run_git_network_phase(repo.root, "pull", *flags, "--", remote, destination, cancel_file=cancel_file)
                    except GitPullTagConflict as error:
                        tags = await run_sync_shielded(error.local_tags, repo.root)
                        confirmed = {tag.id: tag.revision for tag in request.confirmed_conflicting_tags}
                        if not request.replace_conflicting_tags and any(confirmed.get(tag.id) != tag.revision for tag in tags):
                            conflicting_tags = tags
                            raise
                        repo, current = await run_sync_shielded(self._network_target, request.repository_id)
                        current.validate(request.action, selection, remote, destination=request.destination_ref)
                        await run_git_network_phase(repo.root, "fetch", "--no-tags", "--force", "--", remote,
                            *(f"{tag.id}:{tag.id}" for tag in tags), cancel_file=cancel_file)
                        if "fetch" not in completed:
                            completed.append("fetch")
                        repo, current = await run_sync_shielded(self._network_target, request.repository_id)
                        current.validate(request.action, selection, remote, destination=request.destination_ref)
                        await run_git_network_phase(repo.root, "pull", *flags, "--", remote, destination, cancel_file=cancel_file)
                    completed.append("pull")
                if request.action in {"delete_remote_branch", "delete_remote_tag"}:
                    revision = request.remote_tag.revision if request.remote_tag is not None else request.expected_destination_commit
                    assert remote is not None and selected_ref is not None and revision is not None
                    await run_git_network_phase(repo.root, "push", "--no-follow-tags",
                        f"--force-with-lease={selected_ref}:{revision}",
                        "--delete", "--", remote, selected_ref, cancel_file=cancel_file)
                    completed.append("push")
                will_push = request.action in {"publish", "push"}
                if request.action == "sync":
                    repo, actual = await run_sync_shielded(self._network_target, request.repository_id)
                    assert remote is not None
                    actual.validate("sync", selection, remote)
                    will_push = await run_sync_shielded(ahead_of_upstream, repo)
                if will_push:
                    assert remote is not None
                    flags = ("--set-upstream",) if request.action == "publish" else {
                        None: (), "force": ("--force",), "lease": ("--force-with-lease",),
                        "lease_if_includes": ("--force-with-lease", "--force-if-includes"),
                    }[request.force_mode]
                    if request.tags == "all":
                        args = ("--tags", "--", remote)
                    else:
                        assert selection.branch is not None and destination is not None
                        follow = ("--follow-tags",) if request.tags == "follow" else ()
                        args = (*follow, "--", remote, f"refs/heads/{selection.branch}:{destination}")
                    await run_git_network_phase(repo.root, "push", *flags, *args, cancel_file=cancel_file)
                    completed.append("push")
            except GitNetworkCancelled as error:
                outcome, detail = "cancelled", str(error)
            except GitCommandOutcomeUnknown as error:
                outcome, detail = "unknown", str(error)
            except (GitCommandFailed, GitComparisonChanged) as error:
                outcome, detail = "failed", str(error)
            except (OSError, RuntimeError) as error:
                outcome, detail = "unknown", report_failure(
                    error, detail=failure_detail(error, stage="workspace-git-network", label="Git 网络操作未确认最终结果"),
                )
            return WorkspaceGitNetworkDTO(workspace_id=self.paths.workspace_id, repository_id=request.repository_id,
                action=request.action, outcome=outcome, completed=completed, detail=detail, conflicting_tags=conflicting_tags)

    def _discover(self, depth: int, ignored: tuple[str, ...], explicit: tuple[str, ...],
                  submodules: int, worktrees: int, closed: frozenset[str],
                  opened_parent: str | None, ignored_repositories: tuple[str, ...],
                  ) -> tuple[tuple[WorkspaceGitRepository, ...], tuple[tuple[Path, str], ...]]:
        workspace = self.paths.workspace
        unsafe: dict[Path, str] = {}
        ignored_roots = {Path(os.path.normpath(workspace / value)) for value in ignored_repositories if value}

        def discover(path: Path) -> WorkspaceGitRepository | None:
            try:
                repo = WorkspaceGitRepository.open(path)
                return repo if repo is not None and repo.root not in ignored_roots else None
            except GitUnsafeRepository as error:
                if error.root not in ignored_roots:
                    unsafe[error.root] = error.repository_id
                return None

        main = discover(workspace)
        found = [main] if main else []
        directories: set[Path] = set()
        if depth != 0:
            ignore = {os.path.normcase(name) for name in (*ignored, ".git")}
            remaining = [(workspace, 0)]
            while remaining:
                root, level = remaining.pop()
                if level:
                    directories.add(root)
                if depth == -1 or level < depth:
                    with os.scandir(native_io_path(root)) as children:
                        remaining.extend((root / item.name, level + 1) for item in children
                                         if os.path.normcase(item.name) not in ignore and item.is_dir(follow_symlinks=False))
        for value in explicit:
            path = PureWindowsPath(value) if os.name == "nt" else PurePosixPath(value)
            if path.anchor or ".." in path.parts or ".git" in (part.casefold() for part in path.parts):
                continue
            directory = workspace.joinpath(*path.parts).resolve()
            if not directory.is_relative_to(workspace) or not native_io_path(directory).is_dir():
                continue
            while directory != workspace:
                if os.path.lexists(native_io_path(directory / ".git")):
                    directories.add(directory)
                    break
                directory = directory.parent
        for directory in sorted(directories):
            # rev-parse 核实目录和 gitfile；无标记的扫描目录不会重复打开其父工作树。
            if os.path.lexists(native_io_path(directory / ".git")):
                repo = discover(directory)
                if repo is not None and repo.root == directory:
                    found.append(repo)
        seen = {repo.root for repo in found}
        for repo in found:
            if repo.repository_id in closed or (not repo.root.is_relative_to(workspace)
                and (opened_parent != repo.repository_id or not self._parent_can_open())
            ):
                continue
            module_roots = repo.submodule_roots()[:submodules] if submodules else ()
            linked_roots = ()
            if worktrees and repo.git_dir == repo.common_dir:
                linked_roots = tuple(root for root in repo.worktree_roots() if root != repo.root)[:worktrees]
            for candidate in (*module_roots, *linked_roots):
                root = candidate.resolve()
                if root in seen or not root.is_relative_to(workspace):
                    continue
                if not os.path.lexists(native_io_path(root / ".git")):
                    continue
                child = discover(root)
                if child is None or child.root != root:
                    continue
                if candidate in linked_roots and child.common_dir != repo.common_dir:
                    continue
                seen.add(root)
                found.append(child)
        return tuple(found), tuple(unsafe.items())

    def _read_repository(self, repo: WorkspaceGitRepository, ignore_submodules: bool, similarity_threshold: int) -> WorkspaceGitRepositoryDTO:
        workspace = self.paths.workspace
        root_uri = self.paths.reference(repo.root)
        changes = []
        snapshot = repo.status(ignore_submodules=ignore_submodules, similarity_threshold=similarity_threshold)
        for path, state in snapshot.changes.items():
            parts = path.split("/")
            file = repo.root.joinpath(*parts)
            workspace_path = (file_uri_child(self.paths.workspace_uri, *file.relative_to(workspace).parts)
                              if file.is_relative_to(workspace) else None)
            changes.append(WorkspaceGitChangeDTO(path=file_uri_child(root_uri, *parts), repository_path=path,
                workspace_path=workspace_path, original_repository_path=state.original, staged=state.staged,
                unstaged=state.unstaged, untracked=state.untracked, conflicted=state.conflicted))
        return WorkspaceGitRepositoryDTO(root_uri=root_uri, repository_id=repo.repository_id,
            name=repo.root.name, changes=changes, rebasing=repo.rebasing(), merging=repo.merging(),
            cherry_picking=repo.cherry_picking(), branch=snapshot.branch,
            commit=snapshot.commit, upstream=snapshot.upstream, ahead=snapshot.ahead, behind=snapshot.behind,
            has_remotes=repo.has_remotes,
            refs_revision=self._repository_refs.get(repo.repository_id, self._refresh_revision), linked_worktree=repo.git_dir != repo.common_dir)

    async def status(self, *, refresh: bool = False, parent_repository_id: str | None = None,
                     scan_depth: int = 1, ignored_folders: tuple[str, ...] = (),
                     scan_paths: tuple[str, ...] = (), submodule_limit: int = 10, worktree_limit: int = 0,
                     closed_repository_ids: frozenset[str] = frozenset(), ignored_repositories: tuple[str, ...] = (),
                     ignore_submodules: bool = False, similarity_threshold: int = 50, status_limit: int = 10000,
                     since: str | None = None) -> WorkspaceGitStatusDTO:
        settings = (scan_depth, ignored_folders, scan_paths, submodule_limit, worktree_limit, closed_repository_ids,
                    parent_repository_id, ignored_repositories)
        # 并发显式刷新共享一个已开始的权威读取。
        requested_refresh = self._refresh_revision
        async with self._reads:
            if refresh and requested_refresh == self._refresh_revision:
                self._require_full_status()
                self._layouts.clear()
                self._snapshots.clear()
                self._refs_revision += 1
                self._refresh_revision = self._refs_revision
                self._repository_refs.clear()
            for _ in range(3):
                generation = self._generation
                layout = self._layouts.get(settings)
                epoch, _, prior = (since or "").partition(":")
                revision = int(prior) if epoch == self._status_epoch and prior.isascii() and prior.isdecimal() else -1
                partial = not refresh and layout is not None and self._full_status_generation <= revision <= generation
                if layout is None:
                    layout = await run_sync_shielded(self._discover, *settings)
                discovered, unsafe = layout
                parent_repo = next((repo for repo in discovered if self.paths.workspace != repo.root
                                    and self.paths.workspace.is_relative_to(repo.root)), None)
                parent = WorkspaceGitParentDTO(repository_id=parent_repo.repository_id, native_root=str(parent_repo.root),
                                               can_open=self._parent_can_open()) if parent_repo else None
                unsafe_candidates: list[WorkspaceGitUnsafeRepositoryDTO] = []
                unsafe_parent = False
                for root, identity in unsafe:
                    is_parent = self.paths.workspace != root and self.paths.workspace.is_relative_to(root)
                    unsafe_parent |= is_parent
                    if root.is_relative_to(self.paths.workspace) or is_parent and self._parent_can_open():
                        uri = await run_sync_shielded(self.paths.reference, root) if is_parent else self.paths.reference(root)
                        unsafe_candidates.append(WorkspaceGitUnsafeRepositoryDTO(repository_id=identity, native_root=str(root), root_uri=uri))
                    elif is_parent:
                        parent = WorkspaceGitParentDTO(repository_id=identity, native_root=str(root), can_open=False)
                if parent_repository_id is not None and (
                    parent is None or parent_repository_id != parent.repository_id or not parent.can_open
                ) and not unsafe_parent:
                    raise GitComparisonChanged("原 Git 父仓库已变化或不在目标的访问范围内")
                repositories = [repo for repo in discovered if repo.repository_id not in closed_repository_ids
                                and (repo != parent_repo or parent_repository_id is not None)]
                if partial:
                    repositories = [repo for repo in repositories
                                    if self._repository_status_generations.get(repo.repository_id, 0) > revision]
                keys = [(repo, ignore_submodules, similarity_threshold or 50) for repo in repositories]
                snapshots = {key: self._snapshots[key] for key in keys if key in self._snapshots}
                missing = [key for key in keys if key not in snapshots]
                if missing:
                    results = await run_sync_shielded(lambda targets: [self._read_repository(*key) for key in targets], missing)
                    snapshots.update(zip(missing, results, strict=True))
                if generation != self._generation:
                    continue
                if self._subscribers:
                    self._snapshots.update(snapshots)
                    if len(self._layouts) >= 16:
                        self._layouts.clear()
                    self._layouts[settings] = layout
                if not partial:
                    current = {repo.repository_id: repo.root for repo in repositories}
                    roots = set(current.values())
                    known = {identity: root for identity, root in self._known_repositories.items()
                             if root not in roots and native_io_path(root / ".git").exists()}
                    self._known_repositories = known | current
                for key in keys:
                    if status_limit and len(snapshots[key].changes) > status_limit:
                        raise GitComparisonUnavailable(
                            f"Git 仓库 {snapshots[key].name} 的变更超过 git.statusLimit（{status_limit}）；"
                            "提高该设置后刷新以读取完整仓库状态"
                        )
                return WorkspaceGitStatusDTO(workspace_id=self.paths.workspace_id, parent=parent,
                    repositories=[self._with_watch_state(key[0], snapshots[key]) for key in keys], unsafe_repositories=unsafe_candidates,
                    status_cursor=f"{self._status_epoch}:{generation}", partial=partial)
            raise RuntimeError("Git 状态持续变化，未发布过期快照，请重试")

    def _comparison_target(self, repository_id: str, path: str,
                           repository_root: str | None) -> tuple[WorkspaceGitRepository, str, tuple[str, ...]]:
        gateway_id = get_current_gateway_id()
        parsed = parse_resource_uri(path, local_gateway_id=gateway_id)
        if parsed.kind != "files" or parsed.gateway_authority is not None or len(parsed.tail_segments) < 2:
            raise ValueError("Git 比较必须指定原仓库的规范文件 URI")
        root_hint = None
        if repository_root and repository_root.startswith(self.paths.workspace_uri + "/"):
            root_hint = self.paths.native(repository_root)
        repo = self._repository(repository_id, root_hint)
        root_uri = self.paths.reference(repo.root)
        if (repository_root and repository_root != root_uri) or not parsed.display_uri.startswith(root_uri + "/"):
            raise ValueError("Git 比较的文件 URI 不属于原仓库根")
        root_parts = parse_resource_uri(root_uri, local_gateway_id=gateway_id).tail_segments
        parts = parsed.tail_segments[len(root_parts):]
        if any(part.casefold() == ".git" for part in parts):
            raise ValueError("Git 管理目录不是可比较文件")
        return repo, parsed.display_uri, parts

    async def compare(self, repository_id: str, path: str, comparison: WorkspaceGitComparison,
                      original_repository_path: str | None = None, *,
                      original_only: bool = False, repository_root: str | None = None,
                      similarity_threshold: int = 50) -> WorkspaceGitComparisonDTO:
        def read() -> tuple[WorkspaceGitComparisonDTO, Path]:
            repo, uri, parts = self._comparison_target(repository_id, path, repository_root)
            if original_repository_path is not None:
                original_parts = original_repository_path.split("/")
                if any(part.casefold() == ".git" for part in original_parts):
                    raise ValueError("Git 管理目录不是可比较文件")
                root_uri = uri.rsplit("/", len(parts))[0]
                file_uri_child(root_uri, *original_parts)
            return repo.compare(self.paths.workspace_id, uri=uri, parts=parts, comparison=comparison,
                                original=original_repository_path, original_only=original_only,
                                similarity_threshold=similarity_threshold), repo.root

        comparison_result, root = await run_sync_shielded(read)
        if root != self.paths.workspace and root.is_relative_to(self.paths.workspace):
            self._known_repositories[repository_id] = root
        return comparison_result

    async def merge_preview(self, repository_id: str, path: str, repository_root: str, *, diff3: bool) -> str:
        def read() -> str:
            repo, _, parts = self._comparison_target(repository_id, path, repository_root)
            return repo.merge_preview("/".join(parts), diff3=diff3)
        return await run_sync_shielded(read)

    async def history_refs(self, repository_id: str, *, details: bool = False,
                           sort: git_history.GitRefSort = "alphabetically", include_branch_base: bool = False) -> WorkspaceGitHistoryRefsDTO:
        def read() -> WorkspaceGitHistoryRefsDTO:
            head, upstream, base, refs = git_history.history_refs(self._repository(repository_id), details=details,
                sort=sort, include_branch_base=include_branch_base)
            return WorkspaceGitHistoryRefsDTO(workspace_id=self.paths.workspace_id, repository_id=repository_id,
                                              head=head, upstream=upstream, base=base, refs=refs)
        return await run_sync_shielded(read)

    async def history_page(self, repository_id: str, *, revisions: tuple[str, ...], skip: int, limit: int,
                           search: str, exact: str | None) -> WorkspaceGitHistoryPageDTO:
        def read() -> WorkspaceGitHistoryPageDTO:
            commits = git_history.history_page(self._repository(repository_id), revisions=revisions,
                                               skip=skip, limit=limit, query=search, exact=exact)
            return WorkspaceGitHistoryPageDTO(workspace_id=self.paths.workspace_id, repository_id=repository_id, commits=commits)
        return await run_sync_shielded(read)

    async def history_timeline(self, repository_id: str, *, repository_root: str, path: str | None,
                               cursor: str | None, cursor_path: str | None, limit: int, skip: int = 0) -> WorkspaceGitTimelineDTO:
        def read() -> WorkspaceGitTimelineDTO:
            target = path if path != repository_root else None
            if target:
                repo, _, parts = self._comparison_target(repository_id, target, repository_root)
            else:
                repo, parts = self._repository(repository_id), ()
                if self.paths.reference(repo.root) != repository_root:
                    raise GitComparisonChanged("Git 时间线的仓库根已变化")
            follow = bool(parts) and not native_io_path(repo.root.joinpath(*parts)).is_dir()
            if cursor_path:
                if not cursor or not follow:
                    raise ValueError("Git 文件时间线游标与原资源不匹配")
                _, _, parts = self._comparison_target(repository_id, cursor_path, repository_root)
            if not cursor:
                _, head, _ = _git(repo.root, "rev-parse", "--verify", "--quiet", "HEAD^{commit}", allowed=(1,))
                start = head.decode("ascii").strip()
            else:
                start = cursor
            entries = git_history.timeline(repo, repository_root, "/".join(parts),
                start=start, skip=skip, limit=limit + 1, follow=follow) if start else []
            next_entry = entries.pop() if len(entries) > limit else None
            return WorkspaceGitTimelineDTO(workspace_id=self.paths.workspace_id, repository_id=repository_id,
                entries=entries, next_commit=next_entry.commit.id if next_entry else None,
                next_path=next_entry.path if next_entry else None)
        return await run_sync_shielded(read)

    async def file_blame(self, repository_id: str, path: str, repository_root: str, commit: str | None,
                         *, ignore_whitespace: bool) -> WorkspaceGitBlameDTO:
        def read() -> WorkspaceGitBlameDTO:
            repo, uri, parts = self._comparison_target(repository_id, path, repository_root)
            relative = "/".join(parts)
            if commit is None:
                index_record = repo._index_record(relative)
                index = repo._blob(index_record[1]) if index_record else None
                _, head, _ = _git(repo.root, "rev-parse", "--verify", "--quiet", "HEAD^{commit}", allowed=(1,))
                revision = head.decode("ascii").strip()
            else:
                index, revision = None, commit
            committed = git_history.history_text(repo, revision, relative) if revision else None
            ranges = (git_history.blame(repo, revision, relative, ignore_whitespace=ignore_whitespace)
                      if committed else [])
            return WorkspaceGitBlameDTO(workspace_id=self.paths.workspace_id, repository_id=repository_id,
                path=uri, committed=committed, index=index, ranges=ranges)
        return await run_sync_shielded(read)

    async def history_changes(self, repository_id: str, commit: str, base_commit: str | None, *,
                              similarity_threshold: int = 50) -> WorkspaceGitHistoryChangesDTO:
        def read() -> WorkspaceGitHistoryChangesDTO:
            repo = self._repository(repository_id)
            base, changes = git_history.history_changes(repo, self.paths.reference(repo.root), commit, base_commit,
                                                        similarity_threshold=similarity_threshold)
            return WorkspaceGitHistoryChangesDTO(workspace_id=self.paths.workspace_id, repository_id=repository_id,
                                                 commit=commit, base_commit=base, changes=changes)
        return await run_sync_shielded(read)

    async def history_ancestor(self, repository_id: str, left: str, right: str) -> WorkspaceGitHistoryAncestorDTO:
        def read() -> WorkspaceGitHistoryAncestorDTO:
            commit = git_history.history_ancestor(self._repository(repository_id), left, right)
            return WorkspaceGitHistoryAncestorDTO(workspace_id=self.paths.workspace_id, repository_id=repository_id, commit=commit)
        return await run_sync_shielded(read)

    async def history_file(self, repository_id: str, path: str, *, repository_root: str, commit: str,
                           base_commit: str | None, original_repository_path: str | None) -> WorkspaceGitComparisonDTO:
        def read() -> WorkspaceGitComparisonDTO:
            repo, uri, parts = self._comparison_target(repository_id, path, repository_root)
            relative = "/".join(parts)
            if not base_commit and git_history.first_parent(repo, commit):
                raise GitComparisonChanged("Git 历史比较缺少已固定的父提交")
            original = git_history.history_text(repo, base_commit, original_repository_path or relative) if base_commit else None
            modified = git_history.history_text(repo, commit, relative)
            if original is None and modified is None:
                raise GitComparisonChanged("原 Git 提交不包含此文件路径")
            return WorkspaceGitComparisonDTO(workspace_id=self.paths.workspace_id, repository_id=repository_id,
                path=uri, comparison="history", original=original, modified=modified,
                original_repository_path=original_repository_path, commit=commit, base_commit=base_commit)
        return await run_sync_shielded(read)

    async def events(self) -> AsyncIterator[WorkspaceFileChangeBatch]:
        was_idle = self._subscribers == 0
        self._subscribers += 1
        if was_idle:
            # 休眠时没有 Git 订阅，下一位观察者先丢弃旧投影并重新读真实状态。
            self._invalidate(layout=True, all_repositories=True)
            self._configure.set()
        try:
            ready = True
            while True:
                changed = self._changed
                yield WorkspaceFileChangeBatch(ready=ready)
                ready = False
                await changed.wait()
        finally:
            self._subscribers -= 1
            if not self._subscribers:
                self._snapshots.clear()
                self._layouts.clear()
                self._configure.set()

    def start(self, watcher: WorkspaceFileWatchService, files: WorkspaceFileOperations) -> None:
        if self._watch_owner is not None and not self._watch_owner.done():
            raise RuntimeError("Workspace Git 观察 owner 已启动")
        self._watcher = watcher
        self._file_operations = files
        self._watch_owner = asyncio.create_task(self._reconcile_watchers(watcher), name="workspace-git-watches")
        self._watch_owner.add_done_callback(self._report_observer_failure)

    @staticmethod
    def _report_observer_failure(task: asyncio.Task[None]) -> None:
        if not task.cancelled() and (failure := task.exception()) is not None:
            report_failure(failure, detail=failure_detail(failure, stage="workspace-git-observer", label="Git 变化交接失败"))

    async def stop(self) -> None:
        tasks = [task for task in (self._watch_owner, self._file_commits) if task is not None]
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        if self._notify_timer is not None:
            self._notify_timer.cancel()
            self._notify_timer = None

    def configure_watches(self, worktrees: Iterable[str]) -> None:
        selected: dict[Path, list[str]] = {}
        for value in worktrees:
            path = Path(os.path.abspath(self.paths.workspace / Path(value).expanduser()))
            selected.setdefault(path, []).append(value)
        desired = {path: tuple(values) for path, values in selected.items()}
        if desired != self._configured:
            self._configured = desired
            self._configure.set()
            self._require_full_status()
            self._schedule_change()

    def _with_watch_state(self, repo: WorkspaceGitRepository, snapshot: WorkspaceGitRepositoryDTO) -> WorkspaceGitRepositoryDTO:
        entries = self._configured.get(repo.root)
        if entries:
            state, error = self._watch_state.get(repo.root, ("starting", None))
        else:
            state, error = ("stopping" if repo.root in self._watch_tasks else "disabled"), None
        return snapshot.model_copy(update={"watch_native_root": str(repo.root), "watch_configuration_entries": list(entries or ()),
                                           "watch_state": state, "watch_error": error})

    def _resolve_watch_repository(self, root: Path) -> WorkspaceGitRepository:
        workspace = self.paths.workspace
        if not root.is_relative_to(workspace) and not (workspace.is_relative_to(root) and self._parent_can_open()):
            raise ForbiddenError(f"工作树超出工作区的 Git 访问范围：{root}")
        repo = WorkspaceGitRepository.open(root)
        if repo is None or repo.root != root:
            raise GitComparisonChanged(f"实时刷新目标不是真实 Git 工作树：{root}")
        return repo

    async def _reconcile_watchers(self, watcher: WorkspaceFileWatchService) -> None:
        try:
            while True:
                await self._configure.wait()
                self._configure.clear()
                desired = self._configured if self._subscribers else {}
                for root in self._watch_tasks.keys() - desired.keys():
                    task = self._watch_tasks[root]
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)
                    self._watch_tasks.pop(root)
                    self._watch_state.pop(root, None)
                for root in desired.keys() - self._watch_tasks.keys():
                    self._watch_tasks[root] = asyncio.create_task(self._watch_repository(root, watcher),
                                                                  name=f"workspace-git-watch:{root}")
                if self._subscribers and self._file_commits is None and self._file_operations is not None:
                    self._file_commits = asyncio.create_task(
                        self._observe_file_commits(self._file_operations), name="workspace-git-file-commits",
                    )
                    self._file_commits.add_done_callback(self._report_observer_failure)
                elif not self._subscribers and self._file_commits is not None:
                    task, self._file_commits = self._file_commits, None
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)
                self._require_full_status()
                self._schedule_change()
        finally:
            tasks = tuple(self._watch_tasks.values())
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            self._watch_tasks.clear()
            self._watch_state.clear()
            if self._file_commits is not None:
                task, self._file_commits = self._file_commits, None
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)

    async def _watch_repository(self, root: Path, watcher: WorkspaceFileWatchService) -> None:
        self._watch_state[root] = ("starting", None)
        try:
            repo = await run_sync_shielded(self._resolve_watch_repository, root)
            plan = await run_sync_shielded(GitWatchPlan.build, repo)
            while True:
                async with aclosing(watcher.watch_git_plan(plan.roots)) as source:
                    await anext(source)  # 第一个回执来自真实底层注册。
                    latest_repo = await run_sync_shielded(self._resolve_watch_repository, root)
                    latest = await run_sync_shielded(GitWatchPlan.build, latest_repo)
                    if latest.directories != plan.directories:
                        plan = latest
                        continue
                    plan = latest
                    self._watch_state[root] = ("ready", None)
                    self._invalidate_repository(plan.repo, refs=True)
                    async for batch in source:
                        if batch.overflow:
                            changed, refs, rebuild = True, True, True
                        else:
                            changed, refs, rebuild = await run_sync_shielded(
                                plan.classify, tuple((change.kind, Path(change.path)) for change in batch.changes),
                            )
                        if rebuild:
                            latest_repo = await run_sync_shielded(self._resolve_watch_repository, root)
                            latest = await run_sync_shielded(GitWatchPlan.build, latest_repo)
                            if latest.directories != plan.directories or any(change.kind == "delete" and Path(change.path) in plan.directories
                                                               for change in batch.changes):
                                plan = latest
                                self._invalidate_repository(plan.repo, refs=refs, layout=True)
                                break
                            plan = latest
                        if changed:
                            self._invalidate_repository(plan.repo, refs=refs, layout=rebuild)
                    else:
                        raise RuntimeError("Git 文件监听提前停止")
        except (OSError, RuntimeError, ValueError, ForbiddenError, StopAsyncIteration) as error:
            detail = report_failure(error, detail=failure_detail(error, stage="workspace-git-watch", label=f"Git 实时刷新失败：{root}"))
            self._watch_state[root] = ("failed", detail)
            self._require_full_status()
            self._schedule_change()
