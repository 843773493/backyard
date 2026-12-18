import asyncio
import hashlib
import json
import os
import shutil
import subprocess
import sys
import time
from contextlib import aclosing
from pathlib import Path
from unittest.mock import Mock

import pytest

from app.core.exceptions import ForbiddenError
from app.core.resource_uri import file_uri_child
from app.schemas.internal_v2.workspace import (
    WorkspaceGitAutoFetch,
    WorkspaceGitCloneRequest,
    WorkspaceGitCommitOptions,
    WorkspaceGitCreateWorktree,
    WorkspaceGitLocalActionRequest,
    WorkspaceGitNetworkRequest,
    WorkspaceGitSelectedRef,
    WorkspaceGitSelectionRequest,
    WorkspaceGitStashRequest,
)
from app.services.infrastructure.config_service import ConfigService
from app.services.infrastructure.workspace_file_watch_service import (
    WorkspaceFileWatchService,
)
from app.services.infrastructure.workspace_files import git_changes, git_workspace
from app.services.infrastructure.workspace_files.git_changes import (
    GitCommandFailed,
    GitComparisonChanged,
    GitComparisonUnavailable,
    WorkspaceGitRepository,
)
from app.services.infrastructure.workspace_files.git_workspace import WorkspaceGit
from app.services.infrastructure.workspace_files.paths import WorkspaceFilePaths
from app.services.infrastructure.workspace_service import WorkspaceService
from tests.harness.python.run_context import TestRunContext


@pytest.fixture
def workspace(request: pytest.FixtureRequest) -> Path:
    if shutil.which("git") is None:
        pytest.skip("需要 Git 验证当前工作树差异")
    run = TestRunContext.from_test_file(Path(request.node.path)).prepare()
    root = run.workspace_root / run.run_root.name / request.node.name
    root.mkdir(parents=True)
    return root


def git(workspace: Path, *args: str) -> str:
    return subprocess.run(
        ("git", "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
         "-c", "commit.gpgsign=false", *args), cwd=workspace, check=True, timeout=10, capture_output=True, text=True,
    ).stdout


def test_local_repository_operations_preserve_index_and_worktree_boundaries(workspace: Path) -> None:
    root = workspace / "repository"
    root.mkdir()
    # 正式 fixture 位于本项目 Git 仓库之下，无仓库初始化用独立测试工作树边界的原生 Git 入口。
    git(root, "init", "--initial-branch=main")
    repo = WorkspaceGitRepository.open(root)
    assert repo is not None
    unborn = repo.status()
    assert (unborn.branch, unborn.commit, unborn.upstream, unborn.ahead, unborn.behind) == ("main", None, None, 0, 0)
    assert not repo.has_remotes
    git(root, "config", "user.name", "Fixture")
    git(root, "config", "user.email", "fixture@example.invalid")
    git(root, "config", "commit.gpgsign", "false")
    keep, leave = root / "keep.txt", root / "leave.txt"
    keep.write_text("keep\n")
    leave.write_text("leave\n")
    repo.stage(("keep.txt", "leave.txt"))
    repo.unstage(("leave.txt",))
    assert leave.read_text() == "leave\n"
    assert repo.status().changes["leave.txt"].untracked
    repo.commit("index only")
    assert repo.local_branches() == ("main",)
    repo.create_branch("feature")
    assert repo.status().branch == "feature"
    keep.write_text("feature\n")
    repo.stage(("keep.txt",))
    repo.commit("feature")
    def checkout(branch: str) -> WorkspaceGitSelectedRef:
        ref = f"refs/heads/{branch}"
        return WorkspaceGitSelectedRef(id=ref, revision=git(root, "rev-parse", ref).strip())
    repo.checkout(checkout("main"))
    assert keep.read_text() == "keep\n"
    keep.write_text("conflict\n")
    with pytest.raises(GitCommandFailed, match="would be overwritten"):
        repo.checkout(checkout("feature"))
    assert keep.read_text() == "conflict\n" and leave.read_text() == "leave\n"
    with pytest.raises(ValueError):
        repo.create_branch("--detach")
    keep.unlink()
    repo.stage(("keep.txt",))
    assert repo.status().changes["keep.txt"].staged == "D"
    repo.unstage(())
    assert repo.status().changes["keep.txt"].unstaged == "D"
    assert not keep.exists()
    git(root, "switch", "--detach", "HEAD")
    detached = repo.status()
    assert detached.branch is None and detached.changes["keep.txt"].unstaged == "D"


def test_git_file_rename_and_delete_preserve_uncommitted_changes(workspace: Path) -> None:
    git(workspace, "init", "--initial-branch=main")
    source = workspace / "before.txt"
    source.write_text("base\n", encoding="utf-8")
    git(workspace, "add", "--", source.name)
    git(workspace, "commit", "-m", "base")
    repo = WorkspaceGitRepository.open(workspace)
    assert repo is not None
    source.write_text("edited\n", encoding="utf-8")
    with pytest.raises(GitComparisonChanged):
        repo.remove_file(source.name)
    repo.move_file(source.name, "renamed # test.txt")
    renamed = workspace / "renamed # test.txt"
    assert not source.exists()
    assert renamed.read_text(encoding="utf-8") == "edited\n"
    assert git(workspace, "show", f":{renamed.name}") == "base\n"
    with pytest.raises(GitComparisonChanged):
        repo.remove_file(renamed.name)
    git(workspace, "commit", "-m", "rename index")
    renamed.write_text("base\n", encoding="utf-8")
    repo.remove_file(renamed.name)
    assert not renamed.exists()
    assert git(workspace, "diff", "--cached", "--diff-filter=D", "--name-only").strip() == renamed.name


def test_commit_respects_require_git_user_config(workspace: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOME", str(workspace))
    monkeypatch.setenv("USERPROFILE", str(workspace))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(workspace / "xdg"))
    monkeypatch.setenv("EMAIL", "fallback@example.invalid")
    git(workspace, "init", "--initial-branch=main")
    git(workspace, "config", "user.name", "Fixture")
    (workspace / "file.txt").write_text("staged\n", encoding="utf-8")
    git(workspace, "add", "file.txt")
    repo = WorkspaceGitRepository.open(workspace)
    assert repo is not None
    with pytest.raises(GitCommandFailed, match="no email was given"):
        repo.commit("requires configured identity")
    assert repo.head_commit() is None
    assert git(workspace, "show", ":file.txt") == "staged\n"
    repo.commit("permit Git fallback", options=WorkspaceGitCommitOptions(require_user_config=False))
    assert subprocess.run(("git", "log", "-1", "--format=%ae"), cwd=workspace, check=True, timeout=10,
                          capture_output=True, text=True).stdout.strip() == "fallback@example.invalid"


@pytest.mark.asyncio
async def test_commit_editor_uses_target_template_and_frozen_head(workspace: Path) -> None:
    git(workspace, "init", "--initial-branch=main")
    git(workspace, "config", "user.name", "Fixture")
    git(workspace, "config", "user.email", "fixture@example.test")
    git(workspace, "config", "commit.template", ".git/message.txt")
    git(workspace, "config", "core.commentChar", ";")
    (workspace / ".git/message.txt").write_text("summary\n\n; comment\n", encoding="utf-8")
    (workspace / "fixture.txt").write_text("staged\n", encoding="utf-8")
    git(workspace, "add", "--", "fixture.txt")
    owner = WorkspaceGit(WorkspaceFilePaths(workspace=workspace, workspace_id="selected", bindings=None))
    repository_id = (await owner.status()).repositories[0].repository_id
    head = await owner.head(repository_id, include_template=True)
    assert head.commit is None
    assert head.commit_template == "summary\n\n; comment\n"
    assert (await owner.head(repository_id)).commit_template is None
    restricted = WorkspaceGit(WorkspaceFilePaths(workspace=workspace, workspace_id="selected", bindings=None,
                                                       allow_external=False))
    git(workspace, "config", "commit.template", str(workspace.parent / "outside-template"))
    with pytest.raises(ForbiddenError, match="提交模板"):
        await restricted.head(repository_id, include_template=True)
    git(workspace, "config", "commit.template", ".git/message.txt")
    request = WorkspaceGitLocalActionRequest(action="commit", repository_id=repository_id,
        expected_branch="main", expected_head="", message=head.commit_template,
        commit_options=WorkspaceGitCommitOptions(editor_message=True))
    git(workspace, "commit", "--allow-empty", "-m", "intervening commit")
    with pytest.raises(GitComparisonChanged, match="HEAD"):
        await owner.local_action(request)
    git(workspace, "config", "commit.template", ".git/missing.txt")
    head = await owner.head(repository_id, include_template=True)
    assert head.commit_template == ""
    request.expected_head = head.commit
    request.commit_options.allow_empty = True
    await owner.local_action(request)
    assert git(workspace, "log", "-1", "--format=%B").strip() == "summary"


@pytest.mark.asyncio
async def test_checkout_and_branch_from_freeze_reference_and_apply_native_tracking(workspace: Path) -> None:
    git(workspace, "init", "--initial-branch=main")
    git(workspace, "commit", "--allow-empty", "-m", "base")
    base = git(workspace, "rev-parse", "HEAD").strip()
    git(workspace, "commit", "--allow-empty", "-m", "main only")
    main = git(workspace, "rev-parse", "HEAD").strip()
    git(workspace, "remote", "add", "origin", workspace.as_uri())
    git(workspace, "update-ref", "refs/remotes/origin/review", base)
    git(workspace, "tag", "-am", "annotated release", "v1", base)
    owner = WorkspaceGit(WorkspaceFilePaths(workspace=workspace, workspace_id="selected", bindings=None))
    repository_id = (await owner.status()).repositories[0].repository_id
    selected_tag = WorkspaceGitSelectedRef(id="refs/tags/v1", revision=base)
    selected_remote = WorkspaceGitSelectedRef(id="refs/remotes/origin/review", revision=base)
    await owner.local_action(WorkspaceGitLocalActionRequest(
        action="create_branch", repository_id=repository_id, expected_branch="main", branch="from-history", commit_id=base))
    assert git(workspace, "rev-parse", "HEAD").strip() == base
    assert git(workspace, "rev-parse", "main").strip() == main
    git(workspace, "switch", "main")
    await owner.local_action(WorkspaceGitLocalActionRequest(
        action="create_branch", repository_id=repository_id, expected_branch="main", branch="fix-v1", ref=selected_tag))
    assert git(workspace, "branch", "--show-current").strip() == "fix-v1"
    assert git(workspace, "rev-parse", "HEAD").strip() == base
    checkout = WorkspaceGitLocalActionRequest(action="checkout", repository_id=repository_id,
        expected_branch="fix-v1", ref=selected_remote)
    git(workspace, "update-ref", selected_remote.id, main)
    with pytest.raises(GitComparisonChanged, match="引用变化"):
        await owner.local_action(checkout)
    assert git(workspace, "branch", "--show-current").strip() == "fix-v1"
    git(workspace, "update-ref", selected_remote.id, base)
    await owner.local_action(checkout)
    assert git(workspace, "branch", "--show-current").strip() == "review"
    assert git(workspace, "rev-parse", "--symbolic-full-name", "@{upstream}").strip() == selected_remote.id
    git(workspace, "branch", "-m", "locally-named")
    await owner.local_action(checkout.model_copy(update={"expected_branch": "locally-named", "detached": True}))
    assert not git(workspace, "branch", "--show-current").strip()
    assert git(workspace, "rev-parse", "HEAD").strip() == base
    await owner.local_action(checkout.model_copy(update={"expected_branch": ""}))
    assert git(workspace, "branch", "--show-current").strip() == "locally-named"


@pytest.mark.asyncio
async def test_local_tag_delete_binds_tag_object_not_only_peeled_commit(workspace: Path) -> None:
    git(workspace, "init", "--initial-branch=main")
    git(workspace, "commit", "--allow-empty", "-m", "base")
    commit = git(workspace, "rev-parse", "HEAD").strip()
    owner = WorkspaceGit(WorkspaceFilePaths(workspace=workspace, workspace_id="selected", bindings=None))
    repository_id = (await owner.status()).repositories[0].repository_id
    create = WorkspaceGitLocalActionRequest(action="create_tag", tag="v1", message="First annotation",
        repository_id=repository_id, ref=WorkspaceGitSelectedRef(id="HEAD", revision=commit))
    await owner.local_action(create)
    old, = (ref for ref in (await owner.history_refs(repository_id)).refs if ref.id == "refs/tags/v1")
    assert old.revision == commit and old.tag_object and old.tag_object != commit
    git(workspace, "tag", "-fam", "Replacement annotation on same commit", "v1", commit)
    with pytest.raises(GitCommandFailed):
        await owner.local_action(WorkspaceGitLocalActionRequest(action="delete_tag", repository_id=repository_id,
            ref=WorkspaceGitSelectedRef(id=old.id, revision=old.tag_object)))
    changed, = (ref for ref in (await owner.history_refs(repository_id)).refs if ref.id == old.id)
    assert changed.revision == commit and changed.tag_object and changed.tag_object != old.tag_object
    await owner.local_action(WorkspaceGitLocalActionRequest(action="delete_tag", repository_id=repository_id,
        ref=WorkspaceGitSelectedRef(id=changed.id, revision=changed.tag_object)))
    assert not git(workspace, "tag", "--list", "v1").strip()


@pytest.mark.asyncio
async def test_native_stash_shared_reads_and_selected_reflog_reject_shift(workspace: Path) -> None:
    git(workspace, "init", "--initial-branch=main")
    file = workspace / "tracked.txt"
    file.write_text("base\n")
    git(workspace, "add", "--", file.name)
    git(workspace, "commit", "-m", "base")
    git(workspace, "config", "user.name", "Fixture")
    git(workspace, "config", "user.email", "fixture@example.invalid")
    owner = WorkspaceGit(WorkspaceFilePaths(workspace=workspace, workspace_id="selected", bindings=None))
    repository_id = (await owner.status()).repositories[0].repository_id
    assert (await owner.stashes(repository_id)).stashes == []
    file.write_text("stored\n")
    git(workspace, "add", "--", file.name)
    untracked = workspace / "new.txt"
    untracked.write_text("untracked\n")
    base = WorkspaceGitLocalActionRequest(action="stash", repository_id=repository_id, expected_branch="main",
        message="stash fixture", stash=WorkspaceGitStashRequest(mode="push_staged"))
    await owner.local_action(base)
    assert file.read_text() == "base\n" and untracked.read_text() == "untracked\n"
    original, = (await owner.stashes(repository_id)).stashes
    assert original.index == 0 and original.description == "stash fixture" and original.branch == "main"
    assert len(original.parents) == 2
    git(workspace, "stash", "push", "--include-untracked", "-m", "external")
    old = WorkspaceGitStashRequest(mode="drop", index=0, revision=original.revision)
    with pytest.raises(GitComparisonChanged, match="储藏条目已变化"):
        await owner.local_action(base.model_copy(update={"stash": old}))
    with pytest.raises(GitComparisonChanged, match="储藏条目已变化"):
        await owner.local_action(base.model_copy(update={"stash": WorkspaceGitStashRequest(
            mode="clear", confirmed_revisions=[original.revision])}))
    new, old = (await owner.stashes(repository_id)).stashes
    assert old.index == 1 and len(new.parents) == 3
    for entry in (new, old):
        request = WorkspaceGitStashRequest(mode="pop", index=0, revision=entry.revision)
        await owner.local_action(base.model_copy(update={"stash": request}))
    assert file.read_text() == "stored\n" and untracked.read_text() == "untracked\n"
    assert (await owner.stashes(repository_id)).stashes == []


@pytest.mark.asyncio
async def test_local_branch_delete_requires_confirmation_and_keeps_selected_ref(workspace: Path) -> None:
    git(workspace, "init", "--initial-branch=main")
    git(workspace, "commit", "--allow-empty", "-m", "base")
    base = git(workspace, "rev-parse", "HEAD").strip()
    git(workspace, "switch", "-c", "topic")
    git(workspace, "commit", "--allow-empty", "-m", "unmerged")
    topic = git(workspace, "rev-parse", "HEAD").strip()
    git(workspace, "switch", "main")
    owner = WorkspaceGit(WorkspaceFilePaths(workspace=workspace, workspace_id="selected", bindings=None))
    repo, = (await owner.status()).repositories

    async def rename(expected: str, name: str):
        return await owner.local_action(WorkspaceGitLocalActionRequest(action="rename_branch",
            repository_id=repo.repository_id, expected_branch=expected, branch=name))

    async def delete(revision: str, *, force: bool = False):
        return await owner.local_action(WorkspaceGitLocalActionRequest(
            action="force_delete_branch" if force else "delete_branch", expected_branch="trunk",
            repository_id=repo.repository_id, ref=WorkspaceGitSelectedRef(id="refs/heads/topic", revision=revision)))

    assert (await rename("main", "trunk")).outcome == "succeeded"
    assert git(workspace, "symbolic-ref", "--short", "HEAD").strip() == "trunk"
    with pytest.raises(GitComparisonChanged, match="分支已变化"):
        await rename("main", "not-selected")
    assert (await delete(topic)).outcome == "confirmation_required"
    assert git(workspace, "rev-parse", "topic").strip() == topic

    git(workspace, "update-ref", "refs/heads/topic", base, topic)
    with pytest.raises(GitComparisonChanged, match="引用变化"):
        await delete(topic, force=True)
    assert git(workspace, "rev-parse", "topic").strip() == base
    assert (await delete(base)).outcome == "succeeded"
    assert git(workspace, "branch", "--list", "topic") == ""

    git(workspace, "branch", "topic", topic)
    assert (await delete(topic)).outcome == "confirmation_required"
    assert (await delete(topic, force=True)).outcome == "succeeded"
    assert git(workspace, "branch", "--list", "topic") == ""
    assert git(workspace, "rev-parse", "HEAD").strip() == base


@pytest.mark.skipif(sys.platform == "win32", reason="本探针使用 POSIX Git commit hook")
@pytest.mark.asyncio
async def test_commit_variants_keep_target_head_index_hooks_and_message(workspace: Path) -> None:
    git(workspace, "init", "--initial-branch=main")
    git(workspace, "config", "user.name", "Fixture")
    git(workspace, "config", "user.email", "fixture@example.invalid")
    git(workspace, "config", "commit.gpgsign", "false")
    tracked = workspace / "tracked.txt"
    tracked.write_text("base\n")
    git(workspace, "add", "--", tracked.name)
    git(workspace, "commit", "-qm", "base subject")
    owner = WorkspaceGit(WorkspaceFilePaths(workspace=workspace, workspace_id="selected", bindings=None))
    repo, = (await owner.status()).repositories
    initial = git(workspace, "rev-parse", "HEAD").strip()
    tracked.write_text("index content\n")
    git(workspace, "add", "--", tracked.name)
    (workspace / "untracked.txt").write_text("not committed\n")
    hook = workspace / ".git/hooks/pre-commit"
    hook.write_text("#!/bin/sh\necho fixture-hook-failed >&2\nexit 1\n")
    hook.chmod(0o700)

    def commit(**arguments) -> WorkspaceGitLocalActionRequest:
        return WorkspaceGitLocalActionRequest(action="commit", repository_id=repo.repository_id,
                                              expected_branch="main", **arguments)

    with pytest.raises(GitCommandFailed, match="fixture-hook-failed"):
        await owner.local_action(commit(message="regular commit"))
    assert git(workspace, "rev-parse", "HEAD").strip() == initial
    amend = WorkspaceGitCommitOptions(amend=True, signoff=True, no_verify=True)
    with pytest.raises(GitComparisonChanged, match="HEAD 已变化"):
        await owner.local_action(commit(expected_head="0" * 40, commit_options=amend))
    assert git(workspace, "show", ":tracked.txt") == "index content\n"
    result = await owner.local_action(commit(expected_head=initial, commit_options=amend))
    assert result.outcome == "succeeded"
    amended = git(workspace, "rev-parse", "HEAD").strip()
    assert amended != initial and git(workspace, "rev-list", "--count", "HEAD").strip() == "1"
    assert git(workspace, "log", "-1", "--format=%B").strip() == "base subject\n\nSigned-off-by: Fixture <fixture@example.invalid>"
    assert git(workspace, "show", "HEAD:tracked.txt") == "index content\n"
    assert git(workspace, "status", "--porcelain") == "?? untracked.txt\n"

    allowed = WorkspaceGitCommitOptions(allow_empty=True, no_verify=True)
    result = await owner.local_action(commit(message="explicit empty", commit_options=allowed))
    assert result.outcome == "succeeded"
    assert git(workspace, "rev-parse", "HEAD^{tree}") == git(workspace, "rev-parse", "HEAD^1^{tree}")
    assert git(workspace, "rev-parse", "HEAD^1").strip() == amended


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["merge", "rebase", "cherry_pick"])
async def test_git_integration_uses_selected_ref_and_exposes_real_conflict_state(workspace: Path, operation: str) -> None:
    git(workspace, "init", "--initial-branch=main")
    git(workspace, "config", "user.name", "Fixture")
    git(workspace, "config", "user.email", "fixture@example.invalid")
    git(workspace, "config", "commit.gpgsign", "false")
    file = workspace / "conflict.txt"
    file.write_text("base\n")
    git(workspace, "add", "conflict.txt")
    git(workspace, "commit", "-m", "base")
    git(workspace, "switch", "-c", "feature")
    file.write_text("feature\n")
    git(workspace, "commit", "-am", "feature subject")
    git(workspace, "tag", "-am", "selected tag", "feature-tag")
    git(workspace, "switch", "main")
    file.write_text("main\n")
    git(workspace, "commit", "-am", "main")
    head = git(workspace, "rev-parse", "HEAD").strip()
    owner = WorkspaceGit(WorkspaceFilePaths(workspace=workspace, workspace_id="fixture", bindings=None))
    repository_id = (await owner.status()).repositories[0].repository_id
    refs = await owner.history_refs(repository_id, details=True)
    feature = next(ref for ref in refs.refs if ref.id == "refs/heads/feature")
    tag = next(ref for ref in refs.refs if ref.id == "refs/tags/feature-tag")
    assert feature.revision == tag.revision and tag.subject == "feature subject" and tag.timestamp
    assert feature.author == "Test"
    assert feature.revision is not None
    ref = WorkspaceGitSelectedRef(id=feature.id, revision=feature.revision)

    async def run(action, branch="main", *, selected=None, paths=()):
        return await owner.local_action(WorkspaceGitLocalActionRequest(
            action=action, repository_id=repository_id, expected_branch=branch, repository_paths=list(paths),
            ref=selected if action != "cherry_pick" else None,
            commit_id=selected.revision[:12] if action == "cherry_pick" else None))

    if operation != "cherry_pick":
        with pytest.raises(GitComparisonChanged, match="引用变化"):
            await run(operation, selected=WorkspaceGitSelectedRef(id=feature.id, revision=head))
    with pytest.raises(GitComparisonChanged, match="分支已变化"):
        await run(operation, branch="unrelated", selected=ref)
    assert file.read_text() == "main\n" and git(workspace, "rev-parse", "HEAD").strip() == head

    async def enter_conflict():
        with pytest.raises(GitCommandFailed):
            await run(operation, selected=ref)
        state = (await owner.status(refresh=True)).repositories[0]
        assert state.merging is (operation == "merge") and state.rebasing is (operation == "rebase")
        assert state.cherry_picking is (operation == "cherry_pick")
        assert [entry.repository_path for entry in state.changes if entry.conflicted] == ["conflict.txt"]

    stopped_branch = "" if operation == "rebase" else "main"
    await enter_conflict()
    if operation == "merge":
        root_uri = (await owner.status()).repositories[0].root_uri
        uri = file_uri_child(root_uri, file.name)
        before = file.read_bytes()
        assert await owner.merge_preview(repository_id, uri, root_uri, diff3=False) == (
            "<<<<<<< Current\nmain\n=======\nfeature\n>>>>>>> Incoming\n"
        )
        assert "||||||| Base\nbase\n" in await owner.merge_preview(repository_id, uri, root_uri, diff3=True)
        assert file.read_bytes() == before
    assert (await run(operation + "_abort", stopped_branch)).outcome == "succeeded"
    assert file.read_text() == "main\n" and git(workspace, "rev-parse", "HEAD").strip() == head
    with pytest.raises(GitComparisonChanged, match="已结束"):
        await run(operation + "_abort")
    await enter_conflict()
    file.write_text("resolved\n")
    assert (await run("stage", stopped_branch, paths=("conflict.txt",))).outcome == "succeeded"
    if operation == "cherry_pick":
        assert (await owner.local_action(WorkspaceGitLocalActionRequest(
            action="commit", repository_id=repository_id, expected_branch="main", message="resolved cherry-pick"))).outcome == "succeeded"
    else:
        assert (await run(operation + "_continue", stopped_branch)).outcome == "succeeded"
    state = (await owner.status(refresh=True)).repositories[0]
    assert not state.merging and not state.rebasing and not state.cherry_picking and not state.changes
    assert git(workspace, "show", "HEAD:conflict.txt") == "resolved\n"
    assert git(workspace, "branch", "--show-current").strip() == "main"


@pytest.mark.asyncio
async def test_git_reference_picker_can_sort_by_ref_name_or_commit_date(workspace: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    git(workspace, "init", "--initial-branch=alpha")
    monkeypatch.setenv("GIT_COMMITTER_DATE", "2025-01-01T12:00:00Z")
    git(workspace, "commit", "--allow-empty", "-m", "older")
    git(workspace, "switch", "-c", "zeta")
    monkeypatch.setenv("GIT_COMMITTER_DATE", "2025-01-02T12:00:00Z")
    git(workspace, "commit", "--allow-empty", "-m", "newer")
    owner = WorkspaceGit(WorkspaceFilePaths(workspace=workspace, workspace_id="fixture", bindings=None))
    repository_id = (await owner.status()).repositories[0].repository_id
    alphabetical = await owner.history_refs(repository_id, sort="alphabetically")
    recent = await owner.history_refs(repository_id, sort="committerdate")
    assert [ref.name for ref in alphabetical.refs] == ["alpha", "zeta"]
    assert [ref.name for ref in recent.refs] == ["zeta", "alpha"]


@pytest.mark.asyncio
async def test_workspace_owner_local_actions_reject_replaced_repository(workspace: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(workspace.parent))
    owner = WorkspaceGit(WorkspaceFilePaths(workspace=workspace, workspace_id="fixture", bindings=None))
    before = await owner.status()
    assert not before.repositories and before.parent is None
    initialized = await owner.local_action(WorkspaceGitLocalActionRequest(action="initialize", branch="main"))
    assert initialized.outcome == "succeeded" and initialized.repository_id
    repository_id = initialized.repository_id
    assert (await owner.branches(repository_id)).current == "main"
    with pytest.raises(GitComparisonChanged, match="分支已变化"):
        await owner.local_action(WorkspaceGitLocalActionRequest(action="commit", repository_id=repository_id,
                                                                message="wrong branch", expected_branch="other"))
    with pytest.raises(GitComparisonChanged, match="已经属于"):
        await owner.local_action(WorkspaceGitLocalActionRequest(action="initialize", branch="another"))

    (workspace / "local.txt").write_text("not staged using expired identity\n")
    (workspace / ".git").rename(workspace / "old.git")
    git(workspace, "init")
    after, = (await owner.status()).repositories
    assert after.repository_id and after.repository_id != repository_id
    with pytest.raises(GitComparisonChanged, match="已不可用"):
        await owner.local_action(WorkspaceGitLocalActionRequest(action="stage", repository_id=repository_id,
                                                                repository_paths=["local.txt"]))
    assert next(change for change in (await owner.status()).repositories[0].changes if change.repository_path == "local.txt").untracked


@pytest.mark.asyncio
async def test_undo_commit_checks_original_head_and_preserves_worktree(workspace: Path) -> None:
    git(workspace, "init", "--initial-branch=main")
    owner = WorkspaceGit(WorkspaceFilePaths(workspace=workspace, workspace_id="fixture", bindings=None))
    repository_id = (await owner.status()).repositories[0].repository_id
    assert repository_id is not None and (await owner.head(repository_id)).commit is None
    file = workspace / "tracked.txt"
    file.write_text("root\n")
    git(workspace, "add", file.name)
    git(workspace, "commit", "-m", "first commit")
    first = await owner.head(repository_id)
    file.write_text("next\n")
    git(workspace, "commit", "-am", "next commit")
    last = await owner.head(repository_id)
    assert last.parents == [first.commit] and last.message == "next commit\n"
    file.write_text("external worktree edit\n")

    async def undo(commit: str | None):
        return await owner.local_action(WorkspaceGitLocalActionRequest(action="undo_commit", repository_id=repository_id,
            expected_branch="main", expected_head=commit))

    with pytest.raises(GitComparisonChanged, match="HEAD 已变化"):
        await undo(first.commit)
    assert (await owner.head(repository_id)).commit == last.commit
    assert (await undo(last.commit)).outcome == "succeeded"
    assert (await owner.head(repository_id)).commit == first.commit
    assert git(workspace, "show", ":tracked.txt") == "next\n"
    assert file.read_text() == "external worktree edit\n"
    assert (await undo(first.commit)).outcome == "succeeded"
    assert (await owner.head(repository_id)).commit is None and git(workspace, "ls-files") == ""
    assert file.read_text() == "external worktree edit\n"


@pytest.mark.asyncio
async def test_git_history_uses_frozen_commit_objects_and_rename_paths(workspace: Path) -> None:
    git(workspace, "init", "--initial-branch=main")
    original = "旧 名称.txt"
    renamed = "新 名称.txt"
    base_text = "base\n" * 24
    (workspace / original).write_text(base_text, encoding="utf-8")
    git(workspace, "add", "--", original)
    git(workspace, "commit", "-m", "initial")
    first = git(workspace, "rev-parse", "HEAD").strip()
    git(workspace, "tag", "-a", "first", "-m", "annotated")
    git(workspace, "mv", "--", original, renamed)
    (workspace / renamed).write_text(base_text + "revision\n", encoding="utf-8")
    git(workspace, "add", "--", renamed)
    git(workspace, "commit", "-m", "rename [file]")
    second = git(workspace, "rev-parse", "HEAD").strip()
    (workspace / renamed).write_text("not part of history\n", encoding="utf-8")
    git(workspace, "add", "--", renamed)

    paths = WorkspaceFilePaths(workspace=workspace, workspace_id="workspace", bindings=None)
    owner = WorkspaceGit(paths)
    repo, = (await owner.status()).repositories
    refs = await owner.history_refs(repo.repository_id)
    assert refs.head.id == "refs/heads/main" and refs.head.revision == second and refs.upstream is None
    assert next(ref for ref in refs.refs if ref.id == "refs/tags/first").revision == first
    page = await owner.history_page(repo.repository_id, revisions=(second,), skip=0, limit=10, search="", exact=None)
    assert [(c.id, c.parents, c.subject) for c in page.commits] == [(second, [first], "rename [file]"), (first, [], "initial")]
    match = await owner.history_page(repo.repository_id, revisions=(second,), skip=0, limit=10, search="[file]", exact=None)
    assert [c.id for c in match.commits] == [second]
    assert (await owner.history_ancestor(repo.repository_id, first, second)).commit == first

    delta = await owner.history_changes(repo.repository_id, second, None)
    change, = delta.changes
    assert delta.base_commit == first and change.kind == "R" and change.original_repository_path == original
    assert change.path == file_uri_child(paths.workspace_uri, renamed)
    diff = await owner.history_file(repo.repository_id, change.path, repository_root=paths.workspace_uri,
        commit=second, base_commit=delta.base_commit, original_repository_path=change.original_repository_path)
    assert diff.comparison == "history" and diff.original == base_text and diff.modified == base_text + "revision\n"
    current = await owner.compare(repo.repository_id, change.path, "staged")
    assert current.modified == "not part of history\n"
    with pytest.raises(GitComparisonChanged, match="缺少已固定"):
        await owner.history_file(repo.repository_id, change.path, repository_root=paths.workspace_uri,
            commit=second, base_commit=None, original_repository_path=None)
    root = await owner.history_changes(repo.repository_id, first, None)
    assert root.base_commit is None and [(entry.path, entry.kind) for entry in root.changes] == [
        (file_uri_child(paths.workspace_uri, original), "A"),
    ]
    reverse = await owner.history_changes(repo.repository_id, first, second)
    assert reverse.base_commit == second
    assert [(entry.path, entry.kind, entry.original_repository_path) for entry in reverse.changes] == [
        (file_uri_child(paths.workspace_uri, original), "R", renamed),
    ]
    git(workspace, "restore", "--source=HEAD", "--staged", "--worktree", "--", renamed)
    detached = await owner.local_action(WorkspaceGitLocalActionRequest(action="checkout", repository_id=repo.repository_id,
        expected_branch="main", detached=True, commit_id=first))
    assert detached.outcome == "succeeded"
    assert git(workspace, "branch", "--show-current") == "" and git(workspace, "rev-parse", "HEAD").strip() == first


@pytest.mark.asyncio
async def test_discard_preserves_index_and_only_deletes_confirmed_untracked_files(workspace: Path) -> None:
    git(workspace, "init", "--initial-branch=main")
    tracked = workspace / "tracked.txt"
    restore = workspace / "deleted.txt"
    for file in (tracked, restore):
        file.write_text("baseline\n")
    git(workspace, "add", "--", tracked.name, restore.name)
    git(workspace, "commit", "-m", "baseline")
    tracked.write_text("staged content\n")
    git(workspace, "add", "--", tracked.name)
    tracked.write_text("local draft\n")
    restore.unlink()
    remove = workspace / "remove.txt"
    keep = workspace / "keep.txt"
    remove.write_text("remove only on explicit selection\n")
    keep.write_text("do not remove\n")
    owner = WorkspaceGit(WorkspaceFilePaths(workspace=workspace, workspace_id="fixture", bindings=None))
    repo, = (await owner.status()).repositories
    discard = WorkspaceGitLocalActionRequest.model_validate({
        "action": "discard", "repository_id": repo.repository_id,
        "repository_paths": [tracked.name, restore.name], "discard_untracked": {"paths": [remove.name]},
    })
    git(workspace, "add", "--", remove.name)
    with pytest.raises(GitComparisonChanged, match="未跟踪文件"):
        await owner.local_action(discard)
    assert tracked.read_text() == "local draft\n" and remove.exists() and not restore.exists()
    git(workspace, "restore", "--staged", "--", remove.name)
    assert (await owner.local_action(discard)).outcome == "succeeded"
    assert tracked.read_text() == git(workspace, "show", ":" + tracked.name) == "staged content\n"
    assert git(workspace, "show", "HEAD:" + tracked.name) == "baseline\n"
    assert restore.read_text() == "baseline\n"
    assert keep.exists() and not remove.exists()


@pytest.mark.asyncio
async def test_stage_selection_checks_original_sides_and_only_writes_index(workspace: Path) -> None:
    git(workspace, "init", "--initial-branch=main")
    file = workspace / "one,document.txt"
    file.write_bytes(b"old first\nunchanged\nold last\n")
    git(workspace, "add", file.name)
    git(workspace, "commit", "-m", "base")
    file.write_bytes(b"new first\nunchanged\nnew last\n")
    owner = WorkspaceGit(WorkspaceFilePaths(workspace=workspace, workspace_id="fixture", bindings=None))
    state, = (await owner.status()).repositories
    assert state.repository_id is not None
    comparison = await owner.compare(state.repository_id, state.changes[0].path, "unstaged", original_only=True)
    assert comparison.original_revision and comparison.modified is None
    request = WorkspaceGitLocalActionRequest(action="stage_selection", repository_id=state.repository_id,
        repository_paths=[file.name], selection=WorkspaceGitSelectionRequest(
            base_revision=comparison.original_revision, modified_revision=hashlib.sha256(file.read_bytes()).hexdigest(),
            content="new first\nunchanged\nold last\n"))

    file.write_bytes(b"new first\nunchanged\nexternal update\n")
    with pytest.raises(GitComparisonChanged, match="工作树文件已变化"):
        await owner.local_action(request)
    file.write_bytes(b"new first\nunchanged\nnew last\n")
    receipt = await owner.local_action(request)
    assert receipt.selection is not None
    assert git(workspace, "show", f":{file.name}") == receipt.selection.content == "new first\nunchanged\nold last\n"
    assert file.read_bytes() == b"new first\nunchanged\nnew last\n"
    with pytest.raises(GitComparisonChanged, match="index 已变化"):
        await owner.local_action(request)
    staged = await owner.compare(state.repository_id, state.changes[0].path, "staged")
    assert staged.original_revision and staged.modified_revision
    undo = WorkspaceGitLocalActionRequest(action="unstage_selection", repository_id=state.repository_id,
        repository_paths=[file.name], selection=WorkspaceGitSelectionRequest(
            base_revision=staged.original_revision, modified_revision=staged.modified_revision, content=staged.original))
    git(workspace, "add", file.name)
    with pytest.raises(GitComparisonChanged, match="index 已变化"):
        await owner.local_action(undo)
    full = await owner.compare(state.repository_id, state.changes[0].path, "staged")
    assert full.modified_revision and undo.selection
    undo.selection.modified_revision = full.modified_revision
    undo.selection.content = "old first\nunchanged\nnew last\n"
    assert (await owner.local_action(undo)).selection.content == undo.selection.content
    assert git(workspace, "show", f":{file.name}") == undo.selection.content
    assert file.read_bytes() == b"new first\nunchanged\nnew last\n"
    unstaged = await owner.compare(state.repository_id, state.changes[0].path, "unstaged")
    verify = WorkspaceGitLocalActionRequest(action="verify_revert_selection", repository_id=state.repository_id,
        repository_paths=[file.name], selection=WorkspaceGitSelectionRequest(
            base_revision=unstaged.original_revision, modified_revision=hashlib.sha256(file.read_bytes()).hexdigest()))
    assert (await owner.local_action(verify)).outcome == "succeeded"
    git(workspace, "add", file.name)
    with pytest.raises(GitComparisonChanged, match="index 已变化"):
        await owner.local_action(verify)
    git(workspace, "symbolic-ref", "HEAD", "refs/heads/unborn")
    assert undo.selection
    undo.selection.modified_revision = hashlib.sha256(file.read_bytes()).hexdigest()
    with pytest.raises(GitComparisonChanged, match="HEAD 已变化"):
        await owner.local_action(undo)


def test_unavailable_git_is_not_no_repository(workspace: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PATH", str(workspace))
    with pytest.raises(RuntimeError, match="找不到 Git 可执行文件"):
        WorkspaceGitRepository.open(workspace)


@pytest.mark.asyncio
async def test_autofetch_shares_owned_fetch_and_keeps_other_focused_client(
    workspace: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    remote, local = workspace / "remote.git", workspace / "local"
    git(workspace, "init", "--bare", "--initial-branch=main", str(remote))
    git(workspace, "clone", str(remote), str(local))
    git(local, "commit", "--allow-empty", "-qm", "initial")
    git(local, "push", "-u", "origin", "main")
    git(remote, "update-ref", "refs/heads/first", "refs/heads/main")
    owner = WorkspaceGit(WorkspaceFilePaths(workspace=local, workspace_id="local", bindings=None))
    repo, = (await owner.status()).repositories
    preferences = [WorkspaceGitAutoFetch(repository_id=repo.repository_id, mode="all", period_seconds=1)]
    executed: asyncio.Queue[tuple[str, ...]] = asyncio.Queue()
    actual = git_workspace.run_git_network_phase

    async def fetch(root: Path, action: str, *args: str, **kwargs) -> None:
        assert root == local and action == "fetch"
        await actual(root, action, *args, **kwargs)
        executed.put_nowait(args)

    monkeypatch.setattr(git_workspace, "run_git_network_phase", fetch)
    async with aclosing(owner.autofetch_events(preferences, focused=False)) as background:
        assert (await anext(background)).ready
        await asyncio.sleep(0)
        assert executed.empty()
        async with aclosing(owner.autofetch_events(preferences, focused=True)) as second:
            assert (await anext(second)).ready
            async with aclosing(owner.autofetch_events(preferences, focused=True)) as first:
                assert (await anext(first)).ready
                assert await asyncio.wait_for(executed.get(), 3) == ("--all",)
                assert git(local, "rev-parse", "refs/remotes/origin/first") == git(remote, "rev-parse", "refs/heads/first")
            git(remote, "update-ref", "refs/heads/second", "refs/heads/main")
            assert await asyncio.wait_for(executed.get(), 3) == ("--all",)
            assert git(local, "rev-parse", "refs/remotes/origin/second") == git(remote, "rev-parse", "refs/heads/second")
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(executed.get(), 1.1)


@pytest.mark.asyncio
async def test_git_network_uses_selected_remote_and_never_pushes_after_failed_pull(workspace: Path) -> None:
    remote, local, peer = (workspace / name for name in ("remote.git", "local", "peer"))
    git(workspace, "init", "--bare", "--initial-branch=main", str(remote))
    git(workspace, "init", "--initial-branch=main", str(local))
    git(local, "config", "user.name", "Fixture")
    git(local, "config", "user.email", "fixture@example.invalid")
    git(local, "config", "commit.gpgsign", "false")
    git(local, "config", "pull.rebase", "false")
    git(local, "remote", "add", "origin", str(remote))
    (local / "conflict.txt").write_text("base\n")
    separated = "".join(f"middle {line}\n" for line in range(1, 10))
    (local / "autostash.txt").write_text("first\n" + separated + "last\n")
    git(local, "add", ".")
    git(local, "commit", "-m", "baseline")
    owner = WorkspaceGit(WorkspaceFilePaths(workspace=local, workspace_id="fixture", bindings=None))
    initial, = (await owner.status()).repositories
    repository_id = initial.repository_id
    assert initial.has_remotes and initial.upstream is None
    assert (initial.branch, initial.commit) == ("main", git(local, "rev-parse", "HEAD").strip())

    async def plan(action, options=None):
        if options is None:
            options = await owner.network_options(repository_id)
        return WorkspaceGitNetworkRequest(action=action, repository_id=repository_id, remote="origin",
            expected_branch=options.branch, expected_upstream_remote=options.upstream_remote,
            expected_upstream_ref=options.upstream_ref, expected_remote_revision=options.remote_revisions["origin"])

    async def execute(request: WorkspaceGitNetworkRequest):
        pending = owner.start_network_action(request)
        return await owner.wait_for_network_result(pending.operation_id)

    unpublished = await owner.network_options(repository_id)
    assert (list(unpublished.remote_revisions), unpublished.upstream_ref) == (["origin"], None)
    published = await execute(await plan("publish", unpublished))
    assert published.outcome == "succeeded" and published.completed == ["push"], published
    tracking, = (await owner.status()).repositories
    assert (tracking.upstream, tracking.ahead, tracking.behind) == ("origin/main", 0, 0)
    assert git(remote, "rev-parse", "refs/heads/main") == git(local, "rev-parse", "HEAD")
    fetched = await execute(await plan("fetch"))
    assert fetched.outcome == "succeeded" and fetched.completed == ["fetch"], fetched
    pulled = await execute(await plan("sync"))
    assert pulled.outcome == "succeeded" and pulled.completed == ["pull"], pulled
    confirmation = await plan("sync")
    other_remote = workspace / "unrelated.git"
    git(workspace, "init", "--bare", str(other_remote))
    git(local, "remote", "set-url", "--push", "origin", str(other_remote))
    with pytest.raises(GitComparisonChanged, match="remote 的配置已变化"):
        await execute(confirmation)
    assert git(other_remote, "for-each-ref", "refs/heads/") == ""
    git(local, "config", "--unset", "remote.origin.pushurl")
    git(local, "config", "branch.main.merge", "refs/heads/other")
    with pytest.raises(GitComparisonChanged, match="upstream 已变化"):
        await execute(confirmation)
    git(local, "config", "branch.main.merge", "refs/heads/main")
    git(local, "switch", "-c", "other")
    with pytest.raises(GitComparisonChanged, match="分支或 upstream"):
        await execute(confirmation)
    git(local, "switch", "main")
    (local / "push.txt").write_text("push\n")
    git(local, "add", ".")
    git(local, "commit", "-m", "separate push")
    pushed = await execute(await plan("push"))
    assert pushed.outcome == "succeeded" and pushed.completed == ["push"], pushed
    assert git(remote, "rev-parse", "main") == git(local, "rev-parse", "HEAD")

    git(workspace, "clone", str(remote), str(peer))
    (peer / "autostash.txt").write_text("remote first\n" + separated + "last\n")
    git(peer, "commit", "-am", "remote autostash fixture")
    git(peer, "tag", "only-fetch-with-tags")
    git(peer, "push", "origin", "main", "HEAD:refs/heads/extra", "refs/tags/only-fetch-with-tags")
    git(local, "remote", "add", "secondary", str(remote))
    for name in ("origin", "secondary"):
        git(local, "config", f"remote.{name}.tagOpt", "--no-tags")
    git(local, "branch", "checkout-updated")
    git(local, "config", "branch.checkout-updated.remote", "origin")
    git(local, "config", "branch.checkout-updated.merge", "refs/heads/extra")
    choice = WorkspaceGitSelectedRef(id="refs/heads/checkout-updated", revision=git(local, "rev-parse", "HEAD").strip())
    checked = await owner.local_action(WorkspaceGitLocalActionRequest(action="checkout", repository_id=repository_id,
        expected_branch="main", ref=choice, pull_before_checkout=True))
    assert checked.outcome == "succeeded" and checked.detail is None, checked
    assert git(local, "symbolic-ref", "HEAD").strip() == choice.id
    assert git(local, "rev-parse", "HEAD") == git(peer, "rev-parse", "HEAD")
    git(local, "switch", "main")
    (local / "autostash.txt").write_text("first\n" + separated + "local last\n")
    options = (await plan("sync")).model_dump() | {"fetch_before_pull": True, "pull_tags": True, "auto_stash": True}
    automatic = await execute(WorkspaceGitNetworkRequest.model_validate(options))
    assert automatic.outcome == "succeeded" and automatic.completed == ["fetch", "pull"], automatic
    assert (local / "autostash.txt").read_text() == "remote first\n" + separated + "local last\n"
    assert git(local, "rev-parse", "refs/remotes/secondary/extra") == git(peer, "rev-parse", "HEAD")
    assert git(local, "tag", "--list", "only-fetch-with-tags").strip() == "only-fetch-with-tags"
    git(local, "restore", "--worktree", "autostash.txt")

    git(local, "tag", "-f", "only-fetch-with-tags", "HEAD^")
    # 未确认时只返回遇到的标签，分支与本地标签保持原对象。
    pull_with_tags = (await plan("pull")).model_copy(update={"pull_tags": True})
    conflict = await execute(pull_with_tags)
    [tag] = conflict.conflicting_tags
    assert conflict.outcome == "failed" and tag.id == "refs/tags/only-fetch-with-tags"
    assert git(local, "rev-parse", tag.id).strip() == tag.revision
    git(local, "tag", "-f", "only-fetch-with-tags", "HEAD^^")
    replaced = await execute(pull_with_tags.model_copy(update={"confirmed_conflicting_tags": [tag]}))
    assert replaced.outcome == "failed" and replaced.conflicting_tags[0].revision != tag.revision
    replaced = await execute(pull_with_tags.model_copy(update={"confirmed_conflicting_tags": replaced.conflicting_tags}))
    assert replaced.outcome == "succeeded" and replaced.completed == ["fetch", "pull"], replaced
    assert git(local, "rev-parse", tag.id) == git(peer, "rev-parse", tag.id)
    git(local, "tag", "-f", "only-fetch-with-tags", "HEAD^")
    automatic_replacement = await execute(pull_with_tags.model_copy(update={"replace_conflicting_tags": True}))
    assert automatic_replacement.outcome == "succeeded" and git(local, "rev-parse", tag.id) == git(peer, "rev-parse", tag.id)

    (peer / "conflict.txt").write_text("remote\n")
    git(peer, "commit", "-am", "peer change")
    git(peer, "push")
    remote_before = git(remote, "rev-parse", "main")
    (local / "conflict.txt").write_text("local\n")
    git(local, "commit", "-am", "local change")
    force = (await plan("push")).model_copy(update={"force_mode": "lease"})
    rejected = await execute(force)
    assert rejected.outcome == "failed" and rejected.completed == [] and "stale info" in rejected.detail
    assert git(remote, "rev-parse", "main") == remote_before
    fetched = await execute(await plan("fetch"))
    assert fetched.outcome == "succeeded", fetched
    divergent, = (await owner.status()).repositories
    assert (divergent.upstream, divergent.ahead, divergent.behind) == ("origin/main", 1, 1)
    repo = WorkspaceGitRepository.open(local)
    assert repo is not None and not repo.status("conflict.txt").changes
    with pytest.raises(ValueError, match="强制推送模式"):
        WorkspaceGitNetworkRequest.model_validate((await plan("sync")).model_dump() | {"force_mode": "force"})
    result = await execute(await plan("sync"))
    assert result.outcome == "failed" and result.completed == [] and "CONFLICT" in git(local, "diff", "--name-only", "--diff-filter=U").upper()
    assert git(remote, "rev-parse", "main") == remote_before
    git(local, "merge", "--abort")
    completed = await execute(force)
    assert completed.outcome == "succeeded" and completed.completed == ["push"]
    assert git(remote, "rev-parse", "main") == git(local, "rev-parse", "HEAD")


@pytest.mark.asyncio
async def test_pull_warns_before_merging_rebased_equivalent_upstream(workspace: Path) -> None:
    remote = workspace / "origin.git"
    git(workspace, "init", "--bare", "--initial-branch=main", str(remote))
    local = workspace / "local"
    git(workspace, "init", "--initial-branch=main", str(local))
    git(local, "config", "pull.rebase", "false")
    git(local, "commit", "--allow-empty", "-m", "base")
    base = git(local, "rev-parse", "HEAD").strip()
    (local / "edit.txt").write_text("equivalent patch\n")
    git(local, "add", "edit.txt")
    git(local, "commit", "-m", "local patch")
    previous = git(local, "rev-parse", "HEAD").strip()
    tree = git(local, "rev-parse", "HEAD^{tree}").strip()
    rewritten = git(local, "commit-tree", tree, "-p", base, "-m", "upstream patch").strip()
    git(local, "remote", "add", "origin", str(remote))
    git(local, "push", "origin", rewritten + ":refs/heads/main")
    git(local, "branch", "--set-upstream-to=origin/main")
    owner = WorkspaceGit(WorkspaceFilePaths(workspace=local, workspace_id="selected", bindings=None))
    repository_id = (await owner.status()).repositories[0].repository_id
    options = await owner.network_options(repository_id)
    pull = WorkspaceGitNetworkRequest(action="pull", repository_id=repository_id, remote="origin",
        expected_branch=options.branch, expected_upstream_remote=options.upstream_remote,
        expected_upstream_ref=options.upstream_ref, expected_remote_revision=options.remote_revisions["origin"])
    preview = await owner.wait_for_network_result(owner.start_network_action(pull).operation_id)
    assert preview.rebase_warning and not preview.completed
    assert git(local, "rev-parse", "HEAD").strip() == previous
    approved = pull.model_copy(update={"skip_rebase_warning": True})
    receipt = await owner.wait_for_network_result(owner.start_network_action(approved).operation_id)
    assert receipt.outcome == "succeeded" and receipt.completed == ["pull"], receipt
    assert git(local, "rev-parse", "HEAD^2").strip() == rewritten


@pytest.mark.asyncio
async def test_git_network_explicit_branch_and_tag_pushes_do_not_retarget_upstream(workspace: Path) -> None:
    remote, local = (workspace / name for name in ("remote.git", "local"))
    git(workspace, "init", "--bare", "--initial-branch=main", str(remote))
    git(workspace, "init", "--initial-branch=main", str(local))
    git(local, "remote", "add", "origin", str(remote))
    git(local, "commit", "--allow-empty", "-m", "baseline")
    git(local, "push", "--set-upstream", "origin", "main")
    base = git(local, "rev-parse", "HEAD").strip()
    git(local, "commit", "--allow-empty", "-m", "explicit")
    head = git(local, "rev-parse", "HEAD").strip()
    git(local, "tag", "-am", "reachable annotation", "annotated", head)
    git(local, "tag", "lightweight", head)
    owner = WorkspaceGit(WorkspaceFilePaths(workspace=local, workspace_id="selected", bindings=None))
    repository_id = (await owner.status()).repositories[0].repository_id
    revision = (await owner.network_options(repository_id)).remote_revisions["origin"]

    async def execute(action, **kwargs):
        command = WorkspaceGitNetworkRequest(action=action, repository_id=repository_id, remote="origin",
            expected_branch="main", expected_upstream_remote="origin", expected_upstream_ref="refs/heads/main",
            expected_remote_revision=revision, **kwargs)
        pending = owner.start_network_action(command)
        result = await owner.wait_for_network_result(pending.operation_id)
        assert result.outcome == "succeeded", result
        assert result.completed == [action]

    await execute("push", destination_ref="refs/heads/review", tags="follow")
    assert git(remote, "rev-parse", "refs/heads/main").strip() == base
    assert git(remote, "rev-parse", "refs/heads/review").strip() == head
    assert git(remote, "tag", "--list").splitlines() == ["annotated"]
    git(local, "reset", "--hard", base)
    await execute("pull", destination_ref="refs/heads/review")
    assert git(local, "rev-parse", "HEAD").strip() == head
    assert git(local, "rev-parse", "--symbolic-full-name", "@{upstream}").strip() == "refs/remotes/origin/main"
    await execute("push", tags="all")
    assert git(remote, "rev-parse", "refs/heads/main").strip() == base
    assert git(remote, "tag", "--list").splitlines() == ["annotated", "lightweight"]
    add = owner.start_network_action(WorkspaceGitNetworkRequest(action="add_remote", repository_id=repository_id,
        remote="temporary", remote_source=remote.as_uri()))
    assert (await owner.wait_for_network_result(add.operation_id)).completed == ["add_remote", "fetch"]
    assert git(local, "rev-parse", "refs/remotes/temporary/review").strip() == head
    remove = owner.start_network_action(WorkspaceGitNetworkRequest(action="remove_remote", repository_id=repository_id,
        remote="temporary", expected_remote_revision=(await owner.network_options(repository_id)).remote_revisions["temporary"]))
    assert (await owner.wait_for_network_result(remove.operation_id)).completed == ["remove_remote"]
    assert git(local, "remote").splitlines() == ["origin"]


@pytest.mark.asyncio
async def test_git_deletes_only_the_selected_remote_branch_revision(workspace: Path) -> None:
    remote, local = (workspace / name for name in ("remote.git", "local"))
    git(workspace, "init", "--bare", "--initial-branch=main", str(remote))
    git(workspace, "init", "--initial-branch=main", str(local))
    git(local, "remote", "add", "origin", str(remote))
    git(local, "commit", "--allow-empty", "-m", "baseline")
    base = git(local, "rev-parse", "HEAD").strip()
    git(local, "push", "--set-upstream", "origin", "main")
    git(local, "push", "origin", "HEAD:refs/heads/review")
    git(local, "commit", "--allow-empty", "-m", "updated remotely")
    git(local, "push", "origin", "HEAD:refs/heads/other")
    head = git(local, "rev-parse", "HEAD").strip()
    git(remote, "update-ref", "refs/heads/review", head)

    owner = WorkspaceGit(WorkspaceFilePaths(workspace=local, workspace_id="selected", bindings=None))
    repository_id = (await owner.status()).repositories[0].repository_id
    revision = (await owner.network_options(repository_id)).remote_revisions["origin"]

    async def remove(branch: str, expected: str):
        request = WorkspaceGitNetworkRequest(action="delete_remote_branch", repository_id=repository_id, remote="origin",
            expected_remote_revision=revision, destination_ref=f"refs/heads/{branch}", expected_destination_commit=expected)
        return await owner.wait_for_network_result(owner.start_network_action(request).operation_id)

    stale = await remove("review", base)
    assert stale.outcome == "failed" and stale.completed == []
    assert git(remote, "rev-parse", "refs/heads/review").strip() == head
    with pytest.raises(GitComparisonChanged, match="活动分支"):
        await remove("main", base)
    git(local, "fetch", "origin")
    deleted = await remove("review", head)
    assert deleted.outcome == "succeeded" and deleted.completed == ["push"]
    assert git(remote, "branch", "--list", "review") == ""
    assert git(local, "branch", "-r", "--list", "origin/review") == ""
    assert git(remote, "rev-parse", "refs/heads/main").strip() == base
    assert git(remote, "rev-parse", "refs/heads/other").strip() == head


@pytest.mark.asyncio
async def test_git_timeline_pages_keep_original_path_for_renamed_files(workspace: Path) -> None:
    git(workspace, "init", "--initial-branch=main")
    (workspace / "old.txt").write_text("before\n")
    git(workspace, "add", "--", "old.txt")
    git(workspace, "commit", "-m", "created")
    initial = git(workspace, "rev-parse", "HEAD").strip()
    git(workspace, "mv", "--", "old.txt", "new.txt")
    git(workspace, "commit", "-m", "renamed")
    (workspace / "new.txt").write_text("after\n")
    git(workspace, "commit", "-am", "edited")

    paths = WorkspaceFilePaths(workspace=workspace, workspace_id="selected", bindings=None)
    owner = WorkspaceGit(paths)
    repo, = (await owner.status()).repositories
    original = file_uri_child(repo.root_uri, "old.txt")
    current = file_uri_child(repo.root_uri, "new.txt")

    async def page(cursor=None, cursor_path=None):
        return await owner.history_timeline(repo.repository_id, repository_root=repo.root_uri,
            path=current, cursor=cursor, cursor_path=cursor_path, limit=1)

    first = await page()
    assert first.entries[0].commit.subject == "edited"
    assert first.next_path == current
    second = await page(first.next_commit, first.next_path)
    rename, = second.entries
    assert rename.commit.subject == "renamed" and rename.path == current
    assert rename.previous_path == "old.txt" and rename.previous_commit == initial
    assert second.next_commit == initial and second.next_path == original
    last = await page(second.next_commit, second.next_path)
    assert last.entries[0].commit.subject == "created" and last.entries[0].path == original
    assert last.next_commit is None
    comparison = await owner.history_file(repo.repository_id, current, repository_root=repo.root_uri,
        commit=rename.commit.id, base_commit=rename.previous_commit, original_repository_path=rename.previous_path)
    assert comparison.original == comparison.modified == "before\n"


@pytest.mark.asyncio
async def test_git_blame_preserves_committed_owners_and_reads_only_the_selected_baseline(workspace: Path) -> None:
    git(workspace, "init", "--initial-branch=main")
    file = workspace / "blame.txt"
    file.write_text("one\ntwo\nthree\n")
    git(workspace, "add", "--", file.name)
    git(workspace, "commit", "-m", "original")
    original = git(workspace, "rev-parse", "HEAD").strip()
    file.write_text("one\nreplaced\nthree\n")
    git(workspace, "commit", "-am", "replacement")
    replacement = git(workspace, "rev-parse", "HEAD").strip()
    file.write_text("inserted\none\nreplaced\nthree\n")
    git(workspace, "add", "--", file.name)
    file.write_text("unsaved by Git\n")
    owner = WorkspaceGit(WorkspaceFilePaths(workspace=workspace, workspace_id="selected", bindings=None))
    repo, = (await owner.status()).repositories
    uri = file_uri_child(repo.root_uri, file.name)
    current = await owner.file_blame(repo.repository_id, uri, repo.root_uri, None, ignore_whitespace=False)
    assert current.committed == "one\nreplaced\nthree\n"
    assert current.index == "inserted\none\nreplaced\nthree\n"
    assert [(row.start, row.end, row.commit, row.subject) for row in current.ranges] == [
        (1, 2, original, "original"), (2, 3, replacement, "replacement"), (3, 4, original, "original"),
    ]
    history = await owner.file_blame(repo.repository_id, uri, repo.root_uri, original, ignore_whitespace=True)
    assert history.committed == "one\ntwo\nthree\n" and history.index is None
    assert [(row.start, row.end, row.commit) for row in history.ranges] == [(1, 4, original)]


@pytest.mark.asyncio
async def test_git_reads_and_deletes_exact_tag_object_from_push_destination(workspace: Path) -> None:
    fetch, push, local = (workspace / name for name in ("fetch.git", "push.git", "local"))
    git(workspace, "init", "--bare", str(fetch))
    git(workspace, "init", "--bare", str(push))
    git(workspace, "init", "--initial-branch=main", str(local))
    git(local, "remote", "add", "origin", str(fetch))
    git(local, "remote", "set-url", "--push", "origin", str(push))
    git(local, "commit", "--allow-empty", "-m", "base")
    git(local, "tag", "-am", "original annotation", "review")
    git(local, "tag", "other")
    git(local, "push", "origin", "--tags")
    assert git(fetch, "tag", "--list") == ""
    owner = WorkspaceGit(WorkspaceFilePaths(workspace=local, workspace_id="selected", bindings=None))
    repository_id = (await owner.status()).repositories[0].repository_id
    revision = (await owner.network_options(repository_id)).remote_revisions["origin"]

    async def remove(tag: WorkspaceGitSelectedRef):
        request = WorkspaceGitNetworkRequest(action="delete_remote_tag", repository_id=repository_id, remote="origin",
            expected_remote_revision=revision, remote_tag=tag)
        return await owner.wait_for_network_result(owner.start_network_action(request).operation_id)

    original = {tag.id: tag for tag in (await owner.remote_tags(repository_id, "origin", revision)).tags}
    assert original["refs/tags/review"].revision == git(push, "rev-parse", "refs/tags/review").strip()
    assert original["refs/tags/review"].revision != git(local, "rev-parse", "HEAD").strip()
    git(local, "tag", "-fam", "replacement annotation", "review")
    git(local, "push", "--force", "origin", "refs/tags/review")
    assert (await remove(original["refs/tags/review"])).outcome == "failed"
    replacement = {tag.id: tag for tag in (await owner.remote_tags(repository_id, "origin", revision)).tags}
    assert replacement["refs/tags/review"].revision != original["refs/tags/review"].revision
    deleted = await remove(replacement["refs/tags/review"])
    assert deleted.outcome == "succeeded" and deleted.completed == ["push"]
    assert git(push, "tag", "--list").splitlines() == ["other"]
    assert git(local, "tag", "--list").splitlines() == ["other", "review"]


@pytest.mark.asyncio
async def test_clone_targets_selected_workspace_parent_and_reports_the_created_repository(workspace: Path) -> None:
    source, selected = workspace / "upstream.git", workspace / "selected"
    git(workspace, "init", "--initial-branch=main", str(source))
    (source / "file.txt").write_text("remote source\n")
    git(source, "add", "file.txt")
    git(source, "commit", "-m", "upstream")
    dest = selected / "nested"
    (dest / "upstream").mkdir(parents=True)
    (dest / "upstream" / "keep.txt").write_text("existing\n")
    paths = WorkspaceFilePaths(workspace=selected, workspace_id="selected", bindings=None)
    git_owner = WorkspaceGit(paths)
    parent = file_uri_child(paths.workspace_uri, "nested")
    request = WorkspaceGitCloneRequest(source=source.as_uri(), parent=parent, folder="upstream")
    started = git_owner.start_clone(request)
    assert started.workspace_id == "selected" and started.repository_id is None
    receipt = await git_owner.wait_for_network_result(started.operation_id)
    assert receipt.outcome == "succeeded" and receipt.completed == ["clone"], receipt
    assert receipt.root_uri == file_uri_child(parent, "upstream-1")
    cloned = dest / "upstream-1"
    assert git(cloned, "rev-parse", "HEAD") == git(source, "rev-parse", "HEAD")
    assert (dest / "upstream" / "keep.txt").read_text() == "existing\n"
    opened, = (await git_owner.status(scan_depth=0, scan_paths=("nested/upstream-1",))).repositories
    assert opened.repository_id == receipt.repository_id

    wrong_parent = request.model_copy(update={"parent": parent.replace("/selected/", "/another/")})
    blocked = await git_owner.wait_for_network_result(git_owner.start_clone(wrong_parent).operation_id)
    assert blocked.outcome == "failed" and blocked.repository_id is None
    assert not (dest / "upstream-2").exists()
    helper = request.model_copy(update={"source": "ext::invalid", "folder": "helper"})
    blocked = await git_owner.wait_for_network_result(git_owner.start_clone(helper).operation_id)
    assert blocked.outcome == "failed" and "transport 'ext' not allowed" in (blocked.detail or "")
    assert not (dest / "helper").exists()


@pytest.mark.asyncio
async def test_create_linked_worktree_binds_plan_and_opens_an_independent_index(workspace: Path) -> None:
    git(workspace, "init", "--initial-branch=main")
    (workspace / "shared.txt").write_text("base\n")
    (workspace / ".gitignore").write_text("*.private\n/cache/\n")
    (workspace / "copied.private").write_text("copy settings\n")
    (workspace / "unselected.private").write_text("stay in source\n")
    (workspace / "cache").mkdir()
    (workspace / "cache/example.txt").write_text("shared cache\n")
    git(workspace, "add", "shared.txt", ".gitignore")
    git(workspace, "commit", "-m", "base")
    paths = WorkspaceFilePaths(workspace=workspace, workspace_id="selected", bindings=None)
    owner = WorkspaceGit(paths)
    main, = (await owner.status()).repositories
    destination = file_uri_child(paths.workspace_uri, "worktrees", "new-helper")
    payload = WorkspaceGitLocalActionRequest(action="create_worktree", repository_id=main.repository_id,
        worktree=WorkspaceGitCreateWorktree(destination=destination, new_branch="new-helper",
            reference="HEAD", expected_commit=git(workspace, "rev-parse", "HEAD").strip(),
            include_files=["copied.private"], symlink_folders=["/cache/"] if os.name != "nt" else []))
    git(workspace, "commit", "--allow-empty", "-m", "external")
    with pytest.raises(GitComparisonChanged, match="引用变化"):
        await owner.local_action(payload)
    assert not (workspace / "worktrees").exists()
    assert "new-helper" not in git(workspace, "branch")
    payload.worktree.expected_commit = git(workspace, "rev-parse", "HEAD").strip()
    receipt = await owner.local_action(payload)
    assert receipt.created_root_uri == destination and receipt.repository_id == main.repository_id
    _, linked = (await owner.status(scan_depth=0, scan_paths=("worktrees/new-helper",))).repositories
    assert linked.linked_worktree and linked.repository_id != main.repository_id
    path = workspace / "worktrees/new-helper"
    assert git(path, "branch", "--show-current").strip() == "new-helper"
    assert receipt.detail is None, receipt.detail
    assert (path / "copied.private").read_text() == "copy settings\n"
    assert not (path / "unselected.private").exists()
    if os.name != "nt":
        assert (path / "cache").is_symlink() and (path / "cache/example.txt").read_text() == "shared cache\n"
    (path / "shared.txt").write_text("isolated index\n")
    await owner.local_action(WorkspaceGitLocalActionRequest(action="stage", repository_id=linked.repository_id,
                                                            repository_paths=["shared.txt"]))
    assert git(path, "show", ":shared.txt") == "isolated index\n"
    assert git(workspace, "show", ":shared.txt") == "base\n"
    listing = await owner.worktrees(linked.repository_id)
    assert [(item.repository_id, item.main, item.branch) for item in listing.worktrees] == [
        (main.repository_id, True, "main"), (linked.repository_id, False, "new-helper"),
    ]
    assert [item.root_uri for item in listing.worktrees] == [paths.workspace_uri, destination]
    deletion = WorkspaceGitLocalActionRequest(action="delete_worktree", repository_id=main.repository_id,
                                              worktree_repository_id=linked.repository_id)
    confirmation = await owner.local_action(deletion)
    assert confirmation.outcome == "confirmation_required"
    assert (path / "shared.txt").read_text() == "isolated index\n"
    assert git(path, "show", ":shared.txt") == "isolated index\n"
    forced = deletion.model_copy(update={"action": "force_delete_worktree"})
    assert (await owner.local_action(forced)).outcome == "succeeded"
    assert not path.exists()
    assert [item.repository_id for item in (await owner.worktrees(main.repository_id)).worktrees] == [main.repository_id]
    assert git(workspace, "show", ":shared.txt") == "base\n"
    assert git(workspace, "rev-parse", "new-helper") == git(workspace, "rev-parse", "HEAD")
    with pytest.raises(GitComparisonChanged):
        await owner.local_action(forced)


@pytest.mark.parametrize("conflicting_commit", [False, True])
@pytest.mark.asyncio
async def test_worktree_migration_moves_only_selected_changes_and_restores_source_on_conflict(
    workspace: Path, conflicting_commit: bool,
) -> None:
    git(workspace, "init", "--initial-branch=main")
    tracked = workspace / "tracked.txt"
    tracked.write_text("base\n")
    git(workspace, "add", "tracked.txt")
    git(workspace, "commit", "-m", "base")
    tracked.write_text("older user stash\n")
    git(workspace, "stash", "push", "-m", "keep")
    old_stash = git(workspace, "rev-parse", "refs/stash")
    linked = workspace / "linked"
    git(workspace, "worktree", "add", "-b", "side", str(linked))
    (linked / "tracked.txt").write_text("staged on side\n")
    git(linked, "add", "tracked.txt")
    (linked / "tracked.txt").write_text("unstaged on side\n")
    (linked / "untracked.txt").write_text("untracked on side\n")
    owner = WorkspaceGit(WorkspaceFilePaths(workspace=workspace, workspace_id="selected", bindings=None))
    main, = (await owner.status(scan_depth=0)).repositories
    _, side = (await owner.worktrees(main.repository_id)).worktrees
    request = WorkspaceGitLocalActionRequest(action="inspect_worktree_migration", repository_id=main.repository_id,
        worktree_repository_id=side.repository_id, expected_branch="main")
    assert (await owner.local_action(request)).outcome == "confirmation_required"
    assert tracked.read_text() == "base\n"
    assert git(linked, "show", ":tracked.txt") == "staged on side\n"
    assert git(workspace, "rev-parse", "refs/stash") == old_stash

    migrate = request.model_copy(update={"action": "migrate_worktree"})
    tracked.write_text("changed during confirmation\n")
    with pytest.raises(GitComparisonChanged, match="tracked.txt"):
        await owner.local_action(migrate)
    assert tracked.read_text() == "changed during confirmation\n"
    assert (linked / "tracked.txt").read_text() == "unstaged on side\n"
    if conflicting_commit:
        git(workspace, "commit", "-am", "diverged in main")
    else:
        git(workspace, "restore", "tracked.txt")

    result = await owner.local_action(migrate)
    assert git(workspace, "rev-parse", "refs/stash") == old_stash
    if conflicting_commit:
        assert result.outcome == "conflicts"
        assert git(workspace, "diff", "--name-only", "--diff-filter=U").strip() == "tracked.txt"
        assert git(linked, "show", ":tracked.txt") == "staged on side\n"
        assert (linked / "tracked.txt").read_text() == "unstaged on side\n"
        assert (linked / "untracked.txt").read_text() == "untracked on side\n"
    else:
        assert result.outcome == "succeeded"
        assert git(workspace, "show", ":tracked.txt") == "base\n"
        assert tracked.read_text() == "unstaged on side\n"
        assert (workspace / "untracked.txt").read_text() == "untracked on side\n"
        assert git(linked, "status", "--porcelain") == ""
        assert (await owner.local_action(request)).outcome == "succeeded"


@pytest.mark.skipif(sys.platform == "win32", reason="本探针使用 POSIX Git hook")
@pytest.mark.asyncio
async def test_git_network_disconnect_does_not_cancel_and_operator_can_stop_actual_process(workspace: Path) -> None:
    remote, local = (workspace / name for name in ("remote.git", "local"))
    git(workspace, "init", "--bare", "--initial-branch=main", str(remote))
    git(workspace, "init", "--initial-branch=main", str(local))
    git(local, "remote", "add", "origin", str(remote))
    git(local, "commit", "--allow-empty", "-m", "baseline")
    hook = local / ".git/hooks/pre-push"
    hook.write_text("#!/bin/sh\nprintf '%s' \"$$\" > .git/push-started\nexec sleep 60\n")
    hook.chmod(0o700)
    nested = local / "nested"
    nested.mkdir()
    git(nested, "init", "--initial-branch=main")
    (nested / "separate.txt").write_text("independent index\n")
    owner = WorkspaceGit(WorkspaceFilePaths(workspace=local, workspace_id="fixture", bindings=None))
    primary, other = (await owner.status()).repositories
    repository_id = primary.repository_id
    remote_revision = (await owner.network_options(repository_id)).remote_revisions["origin"]
    operation = owner.start_network_action(WorkspaceGitNetworkRequest(action="publish", repository_id=repository_id,
        remote="origin", expected_branch="main", expected_remote_revision=remote_revision))
    waiter = asyncio.create_task(owner.wait_for_network_result(operation.operation_id))
    try:
        async with asyncio.timeout(6):
            while not (local / ".git/push-started").is_file():
                await asyncio.sleep(0.05)
            waiter.cancel()
            with pytest.raises(asyncio.CancelledError):
                await waiter
            with pytest.raises(GitComparisonChanged, match="已有 Git 网络操作"):
                owner.start_network_action(WorkspaceGitNetworkRequest(action="fetch", repository_id=repository_id,
                    remote="origin", expected_remote_revision=remote_revision))
            separate = await owner.local_action(WorkspaceGitLocalActionRequest(action="stage",
                repository_id=other.repository_id, repository_paths=["separate.txt"]))
            assert separate.outcome == "succeeded"
            assert git(nested, "show", ":separate.txt") == "independent index\n"
            cancelled = await owner.cancel_network_and_wait(operation.operation_id)
    finally:
        await owner.cancel_network_and_wait(operation.operation_id)
    assert cancelled.outcome == "cancelled" and cancelled.completed == [], cancelled
    assert git(remote, "for-each-ref", "refs/heads/") == ""
    assert (await owner.network_options(repository_id)).upstream_ref is None
def test_current_git_changes_use_real_worktree_and_do_not_update_index(workspace: Path) -> None:
    git(workspace, "init")
    files = workspace / "src"
    files.mkdir()
    (files / "暂存 文件.txt").write_text("baseline\n", encoding="utf-8")
    (files / "deleted.txt").write_text("remove me\n", encoding="utf-8")
    git(workspace, "add", "src")
    git(workspace, "commit", "-m", "baseline")
    (files / "暂存 文件.txt").write_text("staged\n", encoding="utf-8")
    git(workspace, "add", "src/暂存 文件.txt")
    (files / "暂存 文件.txt").write_text("current\n", encoding="utf-8")
    (files / "new.txt").write_text("untracked\n", encoding="utf-8")
    (files / "deleted.txt").unlink()
    (workspace / "sibling.txt").write_text("root change\n", encoding="utf-8")
    index = workspace / ".git/index"
    before = index.read_bytes()

    repository = WorkspaceGitRepository.open(files)
    assert repository is not None
    assert repository.root == workspace
    assert set(repository.status().changes) == {"src/暂存 文件.txt", "src/new.txt", "src/deleted.txt", "sibling.txt"}
    root_uri = "boxteam://workspace/workspace/resources/files/root"

    def compare(name, group, *, original_only=False):
        return repository.compare("workspace", uri=file_uri_child(root_uri, "src", name),
                                  parts=("src", name), comparison=group, original_only=original_only)

    staged, unstaged = compare("暂存 文件.txt", "staged"), compare("暂存 文件.txt", "unstaged")
    assert (staged.original, staged.modified) == ("baseline\n", "staged\n")
    assert (unstaged.original, unstaged.modified) == ("staged\n", "current\n")
    editable = compare("暂存 文件.txt", "unstaged", original_only=True)
    assert (editable.original, editable.modified) == ("staged\n", None)
    with pytest.raises(GitComparisonChanged, match="没有可编辑"):
        compare("deleted.txt", "unstaged", original_only=True)
    with pytest.raises(GitComparisonChanged, match="没有可编辑"):
        compare("暂存 文件.txt", "staged", original_only=True)
    assert (compare("new.txt", "untracked").original, compare("new.txt", "untracked").modified) == (None, "untracked\n")
    assert (compare("deleted.txt", "unstaged").original, compare("deleted.txt", "unstaged").modified) == ("remove me\n", None)
    with pytest.raises(GitComparisonChanged):
        compare("new.txt", "staged")
    (files / "new.txt").write_bytes(b"not text\x00")
    with pytest.raises(GitComparisonUnavailable, match="二进制"):
        compare("new.txt", "untracked")
    assert index.read_bytes() == before

    (files / "new.txt").write_text("new staged file\n", encoding="utf-8")
    git(workspace, "add", "--", "src/new.txt", "src/deleted.txt")
    added = compare("new.txt", "staged")
    deleted = compare("deleted.txt", "staged")
    assert (added.original, added.original_revision, added.modified) == (None, None, "new staged file\n")
    assert added.modified_revision == hashlib.sha256(b"new staged file\n").hexdigest()
    assert (deleted.original, deleted.modified, deleted.modified_revision) == ("remove me\n", None, None)
    assert deleted.original_revision == hashlib.sha256(b"remove me\n").hexdigest()


def test_staged_rename_uses_both_paths_and_target_git_ignore_rules(workspace: Path) -> None:
    git(workspace, "init")
    git(workspace, "config", "status.renames", "true")
    name = "原名 %.txt"
    renamed = "新名 %.txt"
    (workspace / name).write_text("base\n" * 100, encoding="utf-8")
    (workspace / ".gitignore").write_text("ignored.log\n", encoding="utf-8")
    git(workspace, "add", "--", ".gitignore", name)
    git(workspace, "commit", "-m", "baseline")
    git(workspace, "mv", "--", name, renamed)
    (workspace / renamed).write_text("disk\n" * 100, encoding="utf-8")
    (workspace / "ignored.log").touch()
    (workspace / ".boxteam").mkdir()
    (workspace / ".boxteam" / "included.txt").touch()
    repo = WorkspaceGitRepository.open(workspace)
    assert repo is not None
    entries = repo.status().changes
    assert set(entries) == {renamed, ".boxteam/included.txt"}
    assert (entries[renamed].staged, entries[renamed].unstaged, entries[renamed].original) == ("R", "M", name)
    path = file_uri_child("boxteam://workspace/workspace/resources/files/root", renamed)
    for group, modified in (("staged", "base\n"), ("unstaged", "disk\n")):
        diff = repo.compare("workspace", uri=path, parts=(renamed,), comparison=group, original=name)
        assert (diff.original, diff.modified) == ("base\n" * 100, modified * 100)
    git(workspace, "config", "status.renames", "false")
    entries = repo.status().changes
    assert (entries[renamed].staged, entries[name].staged) == ("A", "D")
    with pytest.raises(GitComparisonChanged):
        repo.compare("workspace", uri=path, parts=(renamed,), comparison="staged", original=name)


@pytest.mark.asyncio
async def test_conflict_staging_rechecks_markers_and_uses_explicit_deletion_choice(workspace: Path) -> None:
    git(workspace, "init", "--initial-branch=main")
    paths = ("content.txt", "keep.txt", "delete.txt")
    for path in paths:
        (workspace / path).write_text("baseline\n")
    git(workspace, "add", "--", *paths)
    git(workspace, "commit", "-m", "base")
    git(workspace, "switch", "-c", "other")
    (workspace / paths[0]).write_text("incoming\n")
    git(workspace, "rm", "--", *paths[1:])
    git(workspace, "commit", "-am", "incoming")
    git(workspace, "switch", "main")
    for path in paths:
        (workspace / path).write_text("current\n")
    git(workspace, "commit", "-am", "current")
    with pytest.raises(subprocess.CalledProcessError):
        git(workspace, "merge", "other")
    owner = WorkspaceGit(WorkspaceFilePaths(workspace=workspace, workspace_id="fixture", bindings=None))
    repo, = (await owner.status()).repositories
    request = WorkspaceGitLocalActionRequest(action="inspect_conflicts", repository_id=repo.repository_id, repository_paths=list(paths))
    inspected = (await owner.local_action(request)).conflict_options
    assert inspected is not None
    assert [(entry.status, entry.needs_confirmation) for entry in inspected.entries] == [("UU", True), ("UD", False), ("UD", False)]
    choices = [{"path": entry.path, "revision": entry.revision, "delete": entry.path == "delete.txt"} for entry in inspected.entries]
    operation = WorkspaceGitLocalActionRequest(action="resolve_conflicts", repository_id=repo.repository_id,
        conflict_resolution={"choices": choices})
    with pytest.raises(GitComparisonChanged, match="重新确认"):
        await owner.local_action(operation)
    assert set(git(workspace, "diff", "--name-only", "--diff-filter=U").splitlines()) == set(paths)
    (workspace / paths[0]).write_text("resolved\n")
    assert (await owner.local_action(operation)).outcome == "succeeded"
    assert git(workspace, "diff", "--name-only", "--diff-filter=U") == ""
    assert git(workspace, "show", ":keep.txt") == "current\n"
    assert git(workspace, "show", ":content.txt") == "resolved\n"
    assert not (workspace / "delete.txt").exists()
    assert git(workspace, "diff", "--cached", "--diff-filter=D", "--name-only") == "delete.txt\n"


def test_verbose_commit_preview_matches_commit_mode_without_updating_real_index(workspace: Path) -> None:
    git(workspace, "init")
    tracked = workspace / "tracked.txt"
    tracked.write_text("base\n")
    git(workspace, "add", "tracked.txt")
    git(workspace, "commit", "-m", "base")
    base = git(workspace, "rev-parse", "HEAD").strip()
    tracked.write_text("staged\n")
    git(workspace, "add", "tracked.txt")
    tracked.write_text("working\n")
    (workspace / "untracked.txt").write_text("untracked\n")
    index = (workspace / ".git/index").read_bytes()
    repo = WorkspaceGitRepository.open(workspace)
    assert repo is not None
    patch = repo.commit_patch("index", expected_head=base, amend=False)
    assert "+staged" in patch and "+working" not in patch and "untracked.txt" not in patch
    patch = repo.commit_patch("tracked", expected_head=base, amend=False)
    assert "+working" in patch and "+staged" not in patch and "untracked.txt" not in patch
    patch = repo.commit_patch("all", expected_head=base, amend=False)
    assert "+working" in patch and "+untracked" in patch
    patch = repo.commit_patch("index", expected_head=base, amend=True)
    assert "new file mode" in patch and "+staged" in patch
    assert (workspace / ".git/index").read_bytes() == index
    assert git(workspace, "rev-parse", "HEAD").strip() == base
    with pytest.raises(GitComparisonChanged, match="HEAD"):
        repo.commit_patch("index", expected_head="", amend=False)


@pytest.mark.asyncio
async def test_manage_unsafe_repository_uses_git_and_trusts_only_the_selected_target(
    workspace: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    home = workspace / "git-home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home / ".config"))
    git(workspace, "init")
    root = workspace / "nested"
    root.mkdir()
    git(root, "init")
    environment = git_changes.git_environment
    monkeypatch.setattr(git_changes, "git_environment",
                        lambda *, write: {**environment(write=write), "GIT_TEST_ASSUME_DIFFERENT_OWNER": "1"})
    owner = WorkspaceGit(WorkspaceFilePaths(workspace=workspace, workspace_id="workspace", bindings=None))
    candidates = (await owner.status()).unsafe_repositories
    assert {candidate.native_root for candidate in candidates} == {str(workspace), str(root)}
    selected = next(candidate for candidate in candidates if candidate.native_root == str(root))
    with pytest.raises(GitComparisonChanged, match="所有权状态"):
        await owner.trust_repository(selected.repository_id, owner.paths.workspace_uri)
    assert not (home / ".gitconfig").exists()
    await owner.trust_repository(selected.repository_id, selected.root_uri)
    assert git(workspace, "config", "--global", "--get-all", "safe.directory").splitlines() == [root.as_posix()]
    status = await owner.status()
    assert [candidate.native_root for candidate in status.unsafe_repositories] == [str(workspace)]
    opened, = status.repositories
    assert opened.root_uri == selected.root_uri
    assert (await owner.branches(opened.repository_id)).workspace_id == "workspace"


@pytest.mark.asyncio
async def test_parent_discovery_and_open_use_real_root_not_subdirectory(workspace: Path) -> None:
    git(workspace, "init")
    child = workspace / "src"
    child.mkdir()
    (child / "inside.txt").write_text("inside\n")
    (workspace / "outside.txt").write_text("outside\n")
    git(workspace, "add", "outside.txt")
    gateway_root = "boxteam://gateway/gateway_aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa/resources/files/019a0000000070008000000000000001"

    class Binding:
        def bind(self, root: Path) -> str:
            assert root == workspace
            return gateway_root

        def resolve(self, parsed) -> Path:
            return workspace

    denied = WorkspaceGit(WorkspaceFilePaths(workspace=child, workspace_id="workspace", bindings=None))
    detected = await denied.status()
    assert detected.parent and not detected.parent.can_open and detected.parent.native_root == str(workspace)
    assert not detected.repositories
    with pytest.raises(GitComparisonChanged, match="访问范围"):
        await denied.status(parent_repository_id=detected.parent.repository_id)

    allowed = WorkspaceGit(WorkspaceFilePaths(workspace=child, workspace_id="workspace", bindings=Binding()))
    opened, = (await allowed.status(parent_repository_id=detected.parent.repository_id)).repositories
    assert opened.root_uri == gateway_root and opened.repository_id == detected.parent.repository_id
    assert [(entry.repository_path, entry.workspace_path) for entry in opened.changes] == [
        ("outside.txt", None),
        ("src/inside.txt", file_uri_child(allowed.paths.workspace_uri, "inside.txt")),
    ]
    diff = await allowed.compare(opened.repository_id, file_uri_child(gateway_root, "outside.txt"), "staged")
    assert diff.modified == "outside\n" and diff.original is None
    closed = await allowed.status(parent_repository_id=opened.repository_id, closed_repository_ids=frozenset({opened.repository_id}))
    assert not closed.repositories and closed.parent == detected.parent.model_copy(update={"can_open": True})
    assert (await allowed.status(parent_repository_id=opened.repository_id)).repositories[0].repository_id == opened.repository_id
    with pytest.raises(ValueError, match="不属于"):
        await allowed.compare(opened.repository_id, file_uri_child(allowed.paths.workspace_uri, "outside.txt"), "staged")


@pytest.mark.asyncio
async def test_selected_workspace_discovers_separate_nested_worktrees_and_uses_their_index(workspace: Path) -> None:
    git(workspace, "init", "--initial-branch=main")
    child = workspace / "nested"
    hidden = workspace / "ignored"
    deep = workspace / "folder" / "deep"
    for folder in (child, hidden, deep):
        folder.mkdir(parents=True)
        git(folder, "init", "--initial-branch=main")
        (folder / "main.txt").write_text(folder.name + "\n")
    (workspace / "main.txt").write_text("outer\n")
    paths = WorkspaceFilePaths(workspace=workspace, workspace_id="workspace", bindings=None)
    owner = WorkspaceGit(paths)

    default = await owner.status(ignored_folders=("ignored",))
    assert [repo.name for repo in default.repositories] == [workspace.name, "nested"]
    assert [repo.name for repo in (await owner.status(scan_depth=0)).repositories] == [workspace.name]
    selected = await owner.status(ignored_folders=("ignored",), scan_paths=("folder/deep", "../other"))
    outer, extra, inner = selected.repositories
    assert [extra.name, inner.name] == ["deep", "nested"]
    assert len({item.repository_id for item in selected.repositories}) == 3
    assert inner.root_uri == file_uri_child(paths.workspace_uri, "nested")
    closed = await owner.status(ignored_folders=("ignored",), closed_repository_ids=frozenset({inner.repository_id}))
    assert [repo.repository_id for repo in closed.repositories] == [outer.repository_id]
    assert [repo.repository_id for repo in (await owner.status(ignored_folders=("ignored",))).repositories] == [
        outer.repository_id, inner.repository_id,
    ]
    change, = inner.changes
    assert change.repository_path == "main.txt"
    assert change.workspace_path == change.path == file_uri_child(inner.root_uri, "main.txt")
    cold = WorkspaceGit(paths)
    diff = await cold.compare(inner.repository_id, change.path, "untracked", repository_root=inner.root_uri)
    assert diff.modified == "nested\n"
    with pytest.raises(ValueError, match="不属于"):
        await owner.compare(inner.repository_id, outer.changes[0].path, "untracked")
    await owner.local_action(WorkspaceGitLocalActionRequest(action="stage", repository_id=inner.repository_id,
                                                            repository_paths=[change.repository_path]))
    assert git(workspace, "ls-files") == ""
    assert git(child, "show", ":main.txt") == "nested\n"
    (child / ".git").rename(child / "retired.git")
    with pytest.raises(GitComparisonChanged):
        await owner.branches(inner.repository_id)


@pytest.mark.asyncio
async def test_git_discovery_respects_submodule_and_linked_worktree_settings(workspace: Path) -> None:
    git(workspace, "init", "--initial-branch=main")
    git(workspace, "commit", "--allow-empty", "-m", "main")
    module = workspace / "modules" / "nested"
    module.mkdir(parents=True)
    git(module, "init", "--initial-branch=main")
    git(module, "commit", "--allow-empty", "-m", "nested")
    git(workspace, "config", "--file", ".gitmodules", "submodule.nested.path", "modules/nested")
    worktree = workspace / "linked"
    git(workspace, "worktree", "add", "-b", "linked", str(worktree))
    owner = WorkspaceGit(WorkspaceFilePaths(workspace=workspace, workspace_id="fixture", bindings=None))
    assert [repo.name for repo in (await owner.status(scan_depth=0)).repositories] == [workspace.name, module.name]
    assert [repo.name for repo in (await owner.status(scan_depth=0, submodule_limit=0)).repositories] == [workspace.name]
    status = await owner.status(scan_depth=0, worktree_limit=2)
    assert [repo.name for repo in status.repositories] == [workspace.name, module.name, worktree.name]
    assert status.repositories[-1].linked_worktree
    ignored = await owner.status(scan_depth=0, submodule_limit=1, worktree_limit=1, ignored_repositories=("modules/nested",))
    assert [repo.name for repo in ignored.repositories] == [workspace.name, worktree.name]


@pytest.mark.asyncio
async def test_git_status_setting_keeps_exact_rename_and_rejects_incomplete_status(workspace: Path) -> None:
    git(workspace, "init")
    old = workspace / "before.txt"
    old.write_text("".join(f"line {number:03d}\n" for number in range(25)))
    git(workspace, "add", "before.txt")
    git(workspace, "commit", "-m", "base")
    new = workspace / "after.txt"
    old.rename(new)
    new.write_text(new.read_text().replace("line 005", "line changed"))
    git(workspace, "add", "-A")
    owner = WorkspaceGit(WorkspaceFilePaths(workspace=workspace, workspace_id="workspace", bindings=None))
    normal, = (await owner.status(status_limit=1)).repositories
    rename, = normal.changes
    assert (rename.staged, rename.original_repository_path) == ("R", "before.txt")
    with pytest.raises(GitComparisonUnavailable, match="git.statusLimit"):
        await owner.status(similarity_threshold=100, status_limit=1)
    strict, = (await owner.status(similarity_threshold=100, status_limit=0)).repositories
    assert [(change.repository_path, change.staged) for change in strict.changes] == [("after.txt", "A"), ("before.txt", "D")]
    split = await owner.compare(strict.repository_id, strict.changes[0].path, "staged", similarity_threshold=100)
    assert split.original is None and "line changed" in split.modified
    git(workspace, "commit", "-m", "rename")
    commit = git(workspace, "rev-parse", "HEAD").strip()
    assert [change.kind for change in (await owner.history_changes(strict.repository_id, commit, None)).changes] == ["R"]
    assert [change.kind for change in (await owner.history_changes(strict.repository_id, commit, None, similarity_threshold=100)).changes] == ["A", "D"]


@pytest.fixture
async def git_observation(workspace: Path):
    config = Mock(spec=ConfigService)
    config.get_workspace_preview_max_bytes.return_value = 1_048_576
    config.get_workspace_preview_binary_sample_bytes.return_value = 8192
    service = WorkspaceService(config_service=config, workspace_root=workspace)
    watcher = WorkspaceFileWatchService(workspace_root=workspace)
    await service.start()
    service.git.start(watcher, service.file_operations)
    try:
        yield service, watcher
    finally:
        await service.git.stop()
        await service.stop()
        service.close()
        await watcher.shutdown()


@pytest.mark.asyncio
async def test_git_status_delta_covers_coalesced_invalidations_and_layout_reset(workspace, git_observation):
    service, _ = git_observation
    owner = service.git
    for name in ("first", "second", "third"):
        root = workspace / name
        root.mkdir()
        git(root, "init")
        git(root, "commit", "--allow-empty", "-m", "baseline")

    async with asyncio.timeout(8), aclosing(owner.events()) as events:
        assert (await anext(events)).ready
        initial = await owner.status()
        assert {repo.name for repo in initial.repositories} == {"first", "second", "third"}
        for name in ("first", "second"):
            changed = workspace / name / "untracked.txt"
            changed.write_text(name)
            owner.files_changed((changed,))
        assert not (await anext(events)).ready

        changed = await owner.status(since=initial.status_cursor)
        assert changed.partial
        assert {repo.name for repo in changed.repositories} == {"first", "second"}
        assert all([entry.repository_path for entry in repo.changes] == ["untracked.txt"]
                   for repo in changed.repositories)
        assert (await owner.status(since=changed.status_cursor)).repositories == []

        other = workspace / "fourth"
        other.mkdir()
        git(other, "init")
        owner.files_changed((other,), directory_operation=True)
        full = await owner.status(since=changed.status_cursor)
        assert not full.partial
        assert {repo.name for repo in full.repositories} == {"first", "second", "third", "fourth"}


async def _watch_state(events, owner, root: Path, state: str):
    while True:
        await anext(events)
        repositories = (await owner.status()).repositories
        selected = next(repo for repo in repositories if repo.watch_native_root == str(root))
        if selected.watch_state == state:
            return selected
        assert selected.watch_state != "failed", selected.watch_error


@pytest.mark.asyncio
async def test_git_default_status_and_application_writes_without_native_registration(workspace, git_observation):
    service, watcher = git_observation
    owner = service.git
    git(workspace, "init", "--initial-branch=main")
    (workspace / ".git/info/exclude").write_text(".boxteam/\n")
    tracked = workspace / "tracked.txt"
    tracked.write_text("base\n")
    git(workspace, "add", tracked.name)
    git(workspace, "commit", "-m", "baseline")
    (workspace / "untracked.txt").write_text("new\n")
    first, = (await owner.status()).repositories
    assert first.watch_state == "disabled"
    assert [(entry.repository_path, entry.untracked) for entry in first.changes] == [("untracked.txt", True)]
    assert watcher._runtime._process is None

    async with asyncio.timeout(8), aclosing(owner.events()) as first_events, aclosing(owner.events()) as second_events:
        assert (await anext(first_events)).ready and (await anext(second_events)).ready
        await owner.status()
        external = workspace / "external.txt"
        external.write_text("outside\n")
        assert all(entry.repository_path != external.name for entry in (await owner.status()).repositories[0].changes)
        uri = file_uri_child(owner.paths.workspace_uri, tracked.name)
        await service.update_file_content(
            path=uri, content="editor\n", expected_revision=hashlib.sha256(b"base\n").hexdigest(),
        )
        await asyncio.gather(anext(first_events), anext(second_events))
        entries = {entry.repository_path: entry for entry in (await owner.status()).repositories[0].changes}
        assert entries[tracked.name].unstaged == "M"
        await owner.local_action(WorkspaceGitLocalActionRequest(
            action="stage", repository_id=first.repository_id, repository_paths=[tracked.name],
        ))
        await asyncio.gather(anext(first_events), anext(second_events))
        entries = {entry.repository_path: entry for entry in (await owner.status()).repositories[0].changes}
        assert entries[tracked.name].staged == "M"
        assert watcher._runtime._process is None


@pytest.mark.asyncio
async def test_git_prunes_native_registration_and_shares_repository_reads(
    workspace, git_observation, request, monkeypatch,
):
    service, watcher = git_observation
    owner = service.git
    git(workspace, "init", "--initial-branch=main")
    other = workspace / "other"
    other.mkdir()
    git(other, "init", "--initial-branch=main")
    ignored_dirs = 0
    for i in range(800):
        generated = workspace / "out" / str(i) / "a" / "b"
        generated.mkdir(parents=True)
        (generated / "generated.txt").touch()
        ignored_dirs += 3
    (workspace / ".gitignore").write_text("out/\n")
    (workspace / ".git/info/exclude").write_text("other/\nrepo-scratch/\n.boxteam/\n")
    (workspace / "repo-scratch/deep").mkdir(parents=True)
    (workspace / "source/ignore-me/deep").mkdir(parents=True)
    (workspace / "source/.gitignore").write_text("ignore-me/\n")
    global_ignore = workspace / ".test-global-exclude"
    global_ignore.write_text("global-scratch/\n")
    (workspace / "global-scratch/deep").mkdir(parents=True)
    git(workspace, "config", "core.excludesFile", str(global_ignore))
    retained = workspace / "out/tracked/retained.txt"
    retained.parent.mkdir()
    retained.write_text("base\n")
    git(workspace, "add", "-f", retained.relative_to(workspace).as_posix())
    git(workspace, "commit", "-m", "tracked inside ignored tree")
    calls = []
    native_watch = watcher._runtime.watch

    def observe(root, *others, **options):
        calls.append((root, *others))
        assert options["recursive"] is False
        return native_watch(root, *others, **options)

    monkeypatch.setattr(watcher._runtime, "watch", observe)
    reads = []
    read_repository = owner._read_repository

    def read(repo, *options):
        reads.append(repo.root)
        return read_repository(repo, *options)

    monkeypatch.setattr(owner, "_read_repository", read)
    async with asyncio.timeout(20), aclosing(owner.events()) as first, aclosing(owner.events()) as second:
        assert (await anext(first)).ready and (await anext(second)).ready
        status_samples = []
        for _ in range(5):
            start = time.perf_counter()
            await owner.status(refresh=True)
            status_samples.append(round((time.perf_counter() - start) * 1000, 2))
        assert calls == []
        start = time.perf_counter()
        owner.configure_watches(["."])
        await _watch_state(first, owner, workspace, "ready")
        activation_ms = (time.perf_counter() - start) * 1000
        await anext(second)
        assert len(calls) == 1
        roots = set(calls[0])
        assert retained.parent in roots
        assert not any(root.is_relative_to(workspace / ignored) for root in roots for ignored in (
            "out/0", "out/799", "repo-scratch", "source/ignore-me", "global-scratch", "other",
        ))
        metrics = {"ignored_directories": ignored_dirs, "native_registration_paths": len(roots),
                   "initial_git_ms": status_samples, "activation_to_status_ms": round(activation_ms, 2)}
        if sys.platform.startswith("linux"):
            pid = watcher._runtime._process.pid
            proc = Path(f"/proc/{pid}")
            native_lines = [line for info in (proc / "fdinfo").iterdir()
                            for line in info.read_text().splitlines() if line.startswith("inotify wd:")]
            assert len(native_lines) == len(roots)
            rss = next(line for line in (proc / "status").read_text().splitlines() if line.startswith("VmRSS:"))
            metrics.update({"kernel_inotify_watches": len(native_lines), "watch_worker_rss": rss.split(":", 1)[1].strip()})
        reads.clear()
        retained.write_text("changed\n")
        start = time.perf_counter()
        await asyncio.gather(anext(first), anext(second))
        one, two = await asyncio.gather(owner.status(), owner.status())
        assert one == two and reads == [workspace]
        assert [(change.repository_path, change.unstaged) for change in one.repositories[0].changes
                if change.repository_path == "out/tracked/retained.txt"] == [("out/tracked/retained.txt", "M")]
        metrics.update({"scans_for_two_clients": len(reads), "event_to_status_ms": round((time.perf_counter() - start) * 1000, 2)})
        await asyncio.to_thread(git, workspace, "rm", "--cached", "--", "out/tracked/retained.txt")
        while len(calls) == 1 or (await owner.status()).repositories[0].watch_state != "ready":
            await anext(first)
        assert not any(path.is_relative_to(workspace / "out") for path in calls[-1])
        global_ignore.write_text("")
        while not any(path.is_relative_to(workspace / "global-scratch") for path in calls[-1]):
            await anext(first)
        owner.configure_watches([".", "other"])
        await _watch_state(first, owner, other, "ready")
        assert {repo.watch_native_root: repo.watch_state for repo in (await owner.status()).repositories} == {
            str(workspace): "ready", str(other): "ready",
        }
        reads.clear()
        (other / "only-other.txt").write_text("只修改第二个仓库\n")
        changed = await _watch_state(first, owner, other, "ready")
        assert [entry.repository_path for entry in changed.changes] == ["only-other.txt"]
        assert reads == [other]
        await asyncio.to_thread(git, other, "remote", "add", "origin", str(workspace))
        updated = await _watch_state(first, owner, other, "ready")
        assert updated.has_remotes and updated.refs_revision > changed.refs_revision
        owner.configure_watches([])
        await _watch_state(first, owner, workspace, "disabled")
        assert not watcher._runtime._queues
        run = TestRunContext.from_test_file(Path(request.node.path)).prepare()
        (run.artifacts_dir / "git-native-watch-cost.json").write_text(json.dumps(metrics, indent=2) + "\n")
        print(json.dumps(metrics))


@pytest.mark.asyncio
async def test_selected_linked_worktree_observes_external_index(workspace, git_observation):
    service, _ = git_observation
    owner = service.git
    workspace.joinpath("main").mkdir()
    primary = workspace / "main"
    linked = workspace / "linked"
    git(primary, "init", "--initial-branch=main")
    git(primary, "commit", "--allow-empty", "-m", "base")
    git(primary, "worktree", "add", "-b", "linked", str(linked))
    async with asyncio.timeout(10), aclosing(owner.events()) as events:
        assert (await anext(events)).ready
        owner.configure_watches(["linked"])
        selected = await _watch_state(events, owner, linked, "ready")
        assert selected.linked_worktree
        (linked / "new.txt").write_text("external\n")
        await asyncio.to_thread(git, linked, "add", "new.txt")
        while True:
            await anext(events)
            repositories = (await owner.status()).repositories
            current = next(repo for repo in repositories if repo.repository_id == selected.repository_id)
            if any(change.staged == "A" for change in current.changes):
                break
        assert next(repo for repo in repositories if repo.watch_native_root == str(primary)).watch_state == "disabled"
