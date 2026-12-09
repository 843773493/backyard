import asyncio
import shutil
import subprocess
from contextlib import aclosing
from pathlib import Path

import pytest

from app.core.resource_uri import file_uri_child
from app.services.infrastructure.workspace_file_watch_service import (
    WorkspaceFileWatchService,
)
from app.services.infrastructure.workspace_files.git_changes import (
    GitComparisonChanged,
    GitComparisonUnavailable,
    WorkspaceGitRepository,
)
from app.services.infrastructure.workspace_files.git_status import WorkspaceGitStatus
from app.services.infrastructure.workspace_files.paths import WorkspaceFilePaths
from tests.harness.python.run_context import TestRunContext


@pytest.fixture
def workspace(request: pytest.FixtureRequest) -> Path:
    if shutil.which("git") is None:
        pytest.skip("需要 Git 验证当前工作树差异")
    run = TestRunContext.from_test_file(Path(request.node.path)).prepare()
    root = run.workspace_root / run.run_root.name / request.node.name
    root.mkdir(parents=True)
    return root


def git(workspace: Path, *args: str) -> None:
    subprocess.run(
        ("git", "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
         "-c", "commit.gpgsign=false", *args), cwd=workspace, check=True, timeout=10, capture_output=True,
    )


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
    index = workspace / ".git/index"
    before = index.read_bytes()

    repository = WorkspaceGitRepository.open(files)
    assert repository is not None
    assert set(repository.status()) == {"暂存 文件.txt", "new.txt", "deleted.txt"}
    root_uri = "boxteam://workspace/workspace/resources/files/root"

    def compare(name, group):
        return repository.compare("workspace", uri=file_uri_child(root_uri, name), parts=(name,), comparison=group)

    staged, unstaged = compare("暂存 文件.txt", "staged"), compare("暂存 文件.txt", "unstaged")
    assert (staged.original, staged.modified) == ("baseline\n", "staged\n")
    assert (unstaged.original, unstaged.modified) == ("staged\n", "current\n")
    assert (compare("new.txt", "untracked").original, compare("new.txt", "untracked").modified) == (None, "untracked\n")
    assert (compare("deleted.txt", "unstaged").original, compare("deleted.txt", "unstaged").modified) == ("remove me\n", None)
    with pytest.raises(GitComparisonChanged):
        compare("new.txt", "staged")
    (files / "new.txt").write_bytes(b"not text\x00")
    with pytest.raises(GitComparisonUnavailable, match="二进制"):
        compare("new.txt", "untracked")
    assert index.read_bytes() == before


@pytest.mark.asyncio
async def test_linked_worktree_refreshes_when_only_ignored_watch_paths_change(workspace: Path) -> None:
    primary = workspace / "primary"
    primary.mkdir()
    linked = workspace / "linked"
    git(primary, "init")
    (primary / ".DS_Store").write_text("tracked\n")
    git(primary, "add", "-f", ".DS_Store")
    git(primary, "commit", "-m", "baseline")
    git(primary, "worktree", "add", "-b", "fixture", str(linked))
    paths = WorkspaceFilePaths(workspace=linked, workspace_id="workspace", bindings=None)
    watcher = WorkspaceFileWatchService(workspace_root=linked)
    status = WorkspaceGitStatus(paths)

    async def next_change(events):
        event = await anext(events)
        assert event.error is None, event.error
        return event

    try:
        async with asyncio.timeout(12):
            async with aclosing(status.events(watcher)) as events:
                assert (await next_change(events)).ready
                first = await status.status()
                assert first.repository_id and not first.changes
                (linked / ".DS_Store").write_text("modified by external process\n")
                await next_change(events)
                assert [(change.path, change.unstaged) for change in (await status.status()).changes] == [
                    (file_uri_child(paths.workspace_uri, ".DS_Store"), "M"),
                ]
                await asyncio.to_thread(git, linked, "add", "-f", ".DS_Store")
                await next_change(events)
                assert [(change.staged, change.unstaged) for change in (await status.status()).changes] == [("M", "")]
            (linked / ".git").unlink()
            async with aclosing(status.events(watcher)) as events:
                assert (await next_change(events)).ready
                # 测试根位于项目自身的 Git 工作树内；不能再命中上一条 linked worktree 的缓存。
                current = WorkspaceGitRepository.open(linked)
                assert (await status.status()).repository_id == (current.repository_id if current else None)
                assert current is None or current.repository_id != first.repository_id
    finally:
        await watcher.shutdown()
