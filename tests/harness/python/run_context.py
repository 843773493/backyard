from __future__ import annotations

import json
import os
from collections.abc import Callable
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import UTC, datetime
from hashlib import sha1
from pathlib import Path
from typing import ClassVar, Literal, Self
from uuid import uuid4

TestResultStatus = Literal[
    "passed",
    "failed",
    "skipped",
    "UNMET_PREREQUISITE",
]

_PROCESS_RUN_ID = f"pid-{os.getpid()}-{uuid4().hex}"
_PROCESS_STARTED_AT = datetime.now(UTC).isoformat()
test_path_observer: ContextVar[Callable[[Path, str], None] | None] = ContextVar(
    "test_path_observer", default=None,
)


def observe_test_path(path: Path, kind: str) -> None:
    """由正在运行的测试登记可写路径；独立脚本不隐式回收目录。"""
    observer = test_path_observer.get()
    if observer is not None:
        observer(path, kind)


def _run_directory_name() -> str:
    run_identity = (
        os.getenv("BACKYARD_TEST_RUN_ID")
        or os.getenv("PYTEST_XDIST_TESTRUNUID")
        or _PROCESS_RUN_ID
    )
    worker_id = os.getenv("PYTEST_XDIST_WORKER")
    if worker_id:
        run_identity = f"{run_identity}-{worker_id}"
    return f"run-{sha1(run_identity.encode('utf-8')).hexdigest()[:12]}"


def _node_directory_name(node_id: str) -> str:
    if not node_id.strip():
        raise ValueError("pytest 节点 ID 不能为空")
    return f"node-{sha1(node_id.encode('utf-8')).hexdigest()[:12]}"


def _pytest_node_id() -> str | None:
    current_test = os.getenv("PYTEST_CURRENT_TEST")
    if current_test is None:
        return None
    node_id, separator, phase = current_test.rpartition(" (")
    if (
        not separator
        or not phase.endswith(")")
        or phase[:-1]
        not in {
            "setup",
            "call",
            "teardown",
        }
    ):
        raise ValueError(f"PYTEST_CURRENT_TEST 格式无效: {current_test!r}")
    return node_id


def _pytest_node_directory_name() -> str | None:
    node_id = _pytest_node_id()
    return _node_directory_name(node_id) if node_id is not None else None


@dataclass(slots=True)
class TestRunContext:
    __test__: ClassVar[bool] = False

    project_root: Path
    test_file: Path
    output_root: Path
    run_root: Path
    workspace_root: Path
    backyard_home: Path
    _cleanups: list[tuple[str, Callable[[], None]]] = field(default_factory=list)
    _closed: bool = False

    @classmethod
    def from_test_file(
        cls,
        test_file: Path,
        *,
        project_root: Path | None = None,
    ) -> TestRunContext:
        root = (project_root or Path.cwd()).resolve()
        resolved_test_file = (root / test_file).resolve()
        parts = resolved_test_file.parts[len(root.parts):] if resolved_test_file.is_relative_to(root) else ()
        if len(parts) >= 2 and parts[0] == "tests":
            relative_test_file = Path(*parts[1:])
        elif len(parts) >= 4 and parts[0] == "plugins" and parts[2] == "tests":
            relative_test_file = Path(*parts)
        else:
            raise ValueError(f"测试文件必须位于 {root}/tests 或 {root}/plugins/<package>/tests 内，实际为 {resolved_test_file}")
        relative_output = relative_test_file.with_suffix("")
        output_root = root / "out" / "tests" / relative_output
        run_root = output_root / "runs" / _run_directory_name()
        return cls(
            project_root=root,
            test_file=resolved_test_file,
            output_root=output_root,
            run_root=run_root,
            workspace_root=output_root / "workspace",
            backyard_home=output_root / "backyard-home",
        )

    @property
    def performance_dir(self) -> Path:
        """性能产物单独按冻结日期归档，不移动已有工作区和运行产物。"""
        return self.performance_dir_for_node(_pytest_node_id())

    def performance_dir_for_node(self, node_id: str | None) -> Path:
        started = datetime.fromisoformat(os.getenv("BACKYARD_TEST_RUN_STARTED_AT", _PROCESS_STARTED_AT))
        root = self.output_root / "artifacts" / started.strftime("%Y/%m/%d") / self.run_root.name
        return root / _node_directory_name(node_id) if node_id is not None else root

    @property
    def artifacts_dir(self) -> Path:
        node_directory = _pytest_node_directory_name()
        if node_directory is None:
            return self.run_root / "artifacts"
        return self.run_root / "nodes" / node_directory / "artifacts"

    def prepare(self) -> TestRunContext:
        observe_test_path(self.run_root, "artifact")
        observe_test_path(self.workspace_root, "workspace")
        observe_test_path(self.backyard_home, "workspace")
        observe_test_path(self.run_root / "runtime", "runtime")
        self.workspace_root.mkdir(parents=True, exist_ok=True)
        self.artifacts_dir.mkdir(parents=True, exist_ok=True)
        self.backyard_home.mkdir(parents=True, exist_ok=True)
        return self

    def runtime_root_for_node(self, node_id: str) -> Path:
        """返回同一测试文件内按 pytest 节点隔离的运行目录。"""
        observe_test_path(self.output_root / "runtime" / self.run_root.name, "runtime")
        return (
            self.output_root
            / "runtime"
            / self.run_root.name
            / _node_directory_name(node_id)
        )

    def backyard_home_for_node(self, node_id: str) -> Path:
        """返回同一测试文件内按 pytest 节点隔离的全局配置目录。"""
        return self.runtime_root_for_node(node_id) / "backyard-home"

    def add_cleanup(self, label: str, cleanup: Callable[[], None]) -> None:
        if self._closed:
            raise RuntimeError("测试运行上下文已经关闭，不能再注册清理动作")
        self._cleanups.append((label, cleanup))

    def write_result(
        self,
        status: TestResultStatus,
        details: dict[str, object] | None = None,
    ) -> dict[str, object]:
        artifacts_dir = self.artifacts_dir
        artifacts_dir.mkdir(parents=True, exist_ok=True)
        result: dict[str, object] = {
            "schema_version": 1,
            "run_id": self.run_root.name,
            "node_id": _pytest_node_id(),
            "test_id": self.test_file.relative_to(self.project_root / "tests")
            .with_suffix("")
            .as_posix(),
            "status": status,
            "recorded_at": datetime.now(UTC).isoformat(),
            "details": details or {},
        }
        (artifacts_dir / "result.json").write_text(
            json.dumps(result, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        return result

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        cleanups, self._cleanups = self._cleanups, []
        failures: list[BaseException] = []
        for label, cleanup in reversed(cleanups):
            try:
                cleanup()
            except BaseException as exc:  # noqa: BLE001
                exc.add_note(f"清理 {label} 失败")
                failures.append(exc)
        if failures:
            raise BaseExceptionGroup("测试资源清理失败", failures)

    def __enter__(self) -> Self:
        return self.prepare()

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: object,
    ) -> None:
        del exc_type, exc, traceback
        self.close()
