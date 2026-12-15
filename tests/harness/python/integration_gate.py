from __future__ import annotations

import subprocess
import time
from collections.abc import Iterator
from contextlib import ExitStack
from pathlib import Path

import portalocker
import pytest
from _pytest.terminal import TerminalReporter

from tests.harness.performance.record import stage

INTEGRATION_SLOTS = 3
INTEGRATION_WAIT_SECONDS = 600


class IntegrationSlots(portalocker.NamedBoundedSemaphore):
    def get_filename(self, number: int) -> Path:
        # 正在运行的单名额进程已锁住 session.lock，沿用它作为第一个名额。
        if number == 0:
            return Path(self.directory) / f"{self.name}.lock"
        return super().get_filename(number)


def integration_gate_path(project_root: Path) -> Path:
    """同一 Git 仓库的 worktree 共用主工作树中的名额；源码归档使用显式根。"""
    root = project_root.resolve()
    if (root / ".git").exists():
        worktrees = subprocess.run(
            ["git", "-C", str(root), "worktree", "list", "--porcelain", "-z"],
            check=True, capture_output=True, encoding="utf-8", timeout=10,
        ).stdout
        first_record = worktrees.split("\0", 1)[0]
        if not first_record.startswith("worktree "):
            raise ValueError(f"Git 未返回主工作树位置: {first_record!r}")
        root = Path(first_record.removeprefix("worktree "))
        if not root.is_absolute():
            raise ValueError(f"Git 主工作树位置不是绝对路径: {first_record!r}")
    return root / "out/tests/harness/python/integration_gate/runtime/session.lock"


def integration_gate(
    lock_path: Path, *, timeout: float = INTEGRATION_WAIT_SECONDS,
) -> IntegrationSlots:
    """每个 pytest 进程占用一个名额，进程退出时由 OS 回收。"""
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    # 锁文件不能删除，否则既有等待者和后来者可能锁住不同 inode。
    return IntegrationSlots(
        INTEGRATION_SLOTS, name=lock_path.stem, directory=str(lock_path.parent), timeout=timeout,
    )


@pytest.fixture(scope="session", autouse=True)
def integration_test_gate(request: pytest.FixtureRequest) -> Iterator[None]:
    """集成/E2E 在任何模块装具之前取得跨进程名额；单测不占用。"""
    root = Path.cwd().resolve()
    files = sorted({
        item.path.relative_to(root)
        for item in request.session.items
        if any(item.path.is_relative_to(root / "tests" / layer) for layer in ("integration", "e2e"))
    })
    if not files:
        yield
        return
    lock_path = integration_gate_path(root)
    reporter = request.config.pluginmanager.getplugin("terminalreporter")
    if isinstance(reporter, TerminalReporter):
        reporter.write_line(
            f"集成/E2E 等待运行名额（共{INTEGRATION_SLOTS}个，最多{INTEGRATION_WAIT_SECONDS}秒）: {lock_path.parent}",
        )
        reporter.flush()
    deadline = time.monotonic() + INTEGRATION_WAIT_SECONDS
    with ExitStack() as resources:
        with stage("integration.gate.wait", scope="session"):
            # 同一 checkout 的同一文件共用工作区和 Home，按固定顺序先取得文件锁。
            for file in files:
                file_lock = root / "out" / file.with_suffix("") / "runtime" / "pytest-session.lock"
                file_lock.parent.mkdir(parents=True, exist_ok=True)
                resources.enter_context(portalocker.Lock(
                    file_lock, timeout=max(0, deadline - time.monotonic()), raise_on_release_error=True,
                ))
            slot = resources.enter_context(
                integration_gate(lock_path, timeout=max(0, deadline - time.monotonic())),
            )
            assert slot is not None  # 满额超时由 portalocker 抛出 AlreadyLocked。
            slot.raise_on_release_error = True
        if isinstance(reporter, TerminalReporter):
            reporter.write_line("集成/E2E 已取得运行名额")
        yield
