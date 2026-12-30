from __future__ import annotations

import asyncio
import json
import shutil
import subprocess
import sys
from contextlib import aclosing
from pathlib import Path
from unittest.mock import Mock

import pytest

from app.services.infrastructure.config_service import ConfigService
from app.services.infrastructure.workspace_file_watch_service import (
    WorkspaceFileWatchService,
)
from app.services.infrastructure.workspace_files.git_workspace import WorkspaceGit
from app.services.infrastructure.workspace_service import WorkspaceService
from tests.harness.python.run_context import TestRunContext


@pytest.fixture
def workspace(request: pytest.FixtureRequest) -> Path:
    if shutil.which("git") is None:
        pytest.skip("需要 Git 验证实际文件监听")
    run = TestRunContext.from_test_file(Path(request.node.path)).prepare()
    root = run.workspace_root / run.run_root.name / request.node.name
    root.mkdir(parents=True)
    return root


def _git(root: Path, *args: str) -> None:
    subprocess.run(
        ("git", "-c", "user.name=Test", "-c", "user.email=test@example.invalid", *args),
        cwd=root, check=True, timeout=10, capture_output=True,
    )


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


async def _wait_for_watch(events, owner: WorkspaceGit, root: Path) -> None:
    async with asyncio.timeout(8):
        while True:
            await anext(events)
            repositories = (await owner.status()).repositories
            selected = next(repo for repo in repositories if repo.watch_native_root == str(root))
            if selected.watch_state == "ready":
                return
            assert selected.watch_state != "failed", selected.watch_error


@pytest.mark.asyncio
async def test_git_native_observation_releases_without_subscribers_and_reopens_on_wake(
    workspace: Path, git_observation, request: pytest.FixtureRequest,
) -> None:
    service, watcher = git_observation
    owner = service.git
    _git(workspace, "init", "--initial-branch=main")
    owner.configure_watches(["."])

    assert watcher._runtime._queues == {}
    samples: list[dict[str, object]] = []

    def sample(state: str) -> None:
        process = watcher._runtime._process
        values: dict[str, object] = {
            "state": state,
            "pid": process.pid if process is not None else None,
            "watcher_queues": len(watcher._runtime._queues),
            "git_tasks": len(owner._watch_tasks),
            "file_commit_task": owner._file_commits is not None,
            "cached_snapshots": len(owner._snapshots),
            "cached_layouts": len(owner._layouts),
        }
        if sys.platform.startswith("linux") and process is not None and process.pid is not None:
            proc = Path(f"/proc/{process.pid}")
            values["rss"] = next(
                line.split(":", 1)[1].strip()
                for line in (proc / "status").read_text().splitlines()
                if line.startswith("VmRSS:")
            )
            values["inotify_watches"] = sum(
                line.startswith("inotify wd:")
                for descriptor in (proc / "fdinfo").iterdir()
                for line in descriptor.read_text().splitlines()
            )
        samples.append(values)

    async with asyncio.timeout(8), aclosing(owner.events()) as events:
        assert (await anext(events)).ready
        await _wait_for_watch(events, owner, workspace)
        assert len(watcher._runtime._queues) == 1
        sample("active-0")
        first_pid = watcher._runtime._process.pid
        (workspace / "first.txt").write_text("首个观察期\n", encoding="utf-8")
        async with asyncio.timeout(8):
            while True:
                await anext(events)
                if any(change.repository_path == "first.txt" for change in (await owner.status()).repositories[0].changes):
                    break

    async with asyncio.timeout(8):
        while owner._watch_tasks or owner._file_commits is not None or watcher._runtime._queues:
            await asyncio.sleep(0)
    assert not owner._snapshots and not owner._layouts
    assert watcher._runtime._process.pid == first_pid
    sample("released-0")

    for cycle in range(3):
        async with asyncio.timeout(8), aclosing(owner.events()) as events:
            owner.configure_watches(["."])
            assert (await anext(events)).ready
            await _wait_for_watch(events, owner, workspace)
            assert len(watcher._runtime._queues) == 1
            sample(f"active-{cycle + 1}")
            (workspace / f"cycle-{cycle}.txt").write_text(f"观察周期 {cycle}\n", encoding="utf-8")
            async with asyncio.timeout(8):
                while True:
                    await anext(events)
                    paths = {change.repository_path for change in (await owner.status()).repositories[0].changes}
                    expected = {"first.txt", *(f"cycle-{index}.txt" for index in range(cycle + 1))}
                    if expected <= paths:
                        break

        async with asyncio.timeout(8):
            while owner._watch_tasks or owner._file_commits is not None or watcher._runtime._queues:
                await asyncio.sleep(0)
        assert not owner._snapshots and not owner._layouts
        assert not owner._watch_tasks and owner._file_commits is None
        assert watcher._runtime._queues == {}
        assert watcher._runtime._process.pid == first_pid
        sample(f"released-{cycle + 1}")
        owner.configure_watches([])

    async with asyncio.timeout(8), aclosing(owner.events()) as events:
        owner.configure_watches(["."])
        assert (await anext(events)).ready
        await _wait_for_watch(events, owner, workspace)
        assert len(watcher._runtime._queues) == 1
        paths = {change.repository_path for change in (await owner.status()).repositories[0].changes}
        assert {"first.txt", "cycle-0.txt", "cycle-1.txt", "cycle-2.txt"} <= paths
        sample("active-final")
    async with asyncio.timeout(8):
        while owner._watch_tasks or owner._file_commits is not None or watcher._runtime._queues:
            await asyncio.sleep(0)
    sample("released-final")
    if sys.platform.startswith("linux"):
        active = [sample for sample in samples if sample["state"].startswith("active")]
        released = [sample for sample in samples if sample["state"].startswith("released")]
        assert active[0]["inotify_watches"] > 0
        assert all(sample["inotify_watches"] == active[0]["inotify_watches"] for sample in active)
        assert all(sample["inotify_watches"] == 0 for sample in released)
    run = TestRunContext.from_test_file(Path(request.node.path)).prepare()
    (run.artifacts_dir / "workspace-git-residency.json").write_text(
        json.dumps({"samples": samples}, indent=2) + "\n", encoding="utf-8",
    )
