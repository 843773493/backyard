"""真实旧会话在当前版本无完整升级链时，初始化保留配置、控制面和历史原件。"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import tarfile
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path

import psutil
import pytest

from tests.harness.python.run_context import TestRunContext
from tests.support.ports import integration_ports_for_file
from tests.support.processes.workspace import (
    resolve_workspace_python_executable,
    terminate_process,
)

LEGACY_COMMIT = "bf0f2e1d9d037efcb0210c458fa157fb4d54a27a"


@dataclass(frozen=True)
class LegacyInput:
    context: TestRunContext
    workspace: Path
    home: Path
    artifacts: Path


def _command(command: list[str], *, cwd: Path, artifacts: Path, label: str,
             environment: dict[str, str] | None = None, deadline: int = 240, expected_exit: int = 0) -> None:
    """保留真实命令、原始输出与退出码；子进程继承测试外部的内存上限。"""
    with (artifacts / f"{label}.stdout.log").open("wb") as stdout, (artifacts / f"{label}.stderr.log").open("wb") as stderr:
        process = subprocess.Popen(command, cwd=cwd, env=environment, stdout=stdout, stderr=stderr, text=True)
        completed = False
        try:
            returncode = process.wait(timeout=deadline)
            completed = True
        finally:
            if process.poll() is None:
                # 中断等待时先记住整棵子进程树，不能只杀驱动而遗留旧服务。
                children: list[psutil.Process] = []
                with suppress(psutil.NoSuchProcess):
                    children = psutil.Process(process.pid).children(recursive=True)
                for child in reversed(children):
                    with suppress(psutil.NoSuchProcess):
                        child.terminate()
                terminate_process(process)
                _, remaining = psutil.wait_procs(children, timeout=10)
                for child in remaining:
                    with suppress(psutil.NoSuchProcess):
                        child.kill()
                psutil.wait_procs(remaining, timeout=10)
            (artifacts / f"{label}.command.json").write_text(json.dumps({
                "command": command, "cwd": str(cwd), "returncode": process.returncode, "completed": completed,
            }, indent=2) + "\n", encoding="utf-8")
    assert returncode == expected_exit, f"{label} 失败，exit={returncode}；原件: {artifacts}"


@pytest.fixture
def legacy_input(request: pytest.FixtureRequest) -> LegacyInput:
    context = TestRunContext.from_test_file(Path(request.node.path)).prepare()
    runtime = context.runtime_root_for_node(request.node.nodeid)
    artifacts = context.artifacts_dir
    runtime.mkdir(parents=True, exist_ok=True)
    workspace = context.workspace_root / context.run_root.name
    home = runtime / "legacy-home"
    source = runtime / "legacy-source"
    archive = runtime / "legacy-source.tar"
    _command(["git", "archive", "--format=tar", f"--output={archive}", LEGACY_COMMIT],
             cwd=context.project_root, artifacts=artifacts, label="archive", deadline=120)
    source.mkdir()
    with tarfile.open(archive) as bundle:
        bundle.extractall(source, filter="data")
    _command(["uv", "sync", "--locked", "--python", str(resolve_workspace_python_executable(context.project_root))],
             cwd=source, artifacts=artifacts, label="legacy-dependencies", deadline=150)
    ports = integration_ports_for_file(Path(request.node.path))
    script = context.project_root / "tests/integration/gateway/workspace_identity_legacy_input.py"
    command = [str(resolve_workspace_python_executable(source)), "-c",
               "import runpy, sys; runpy.run_path(sys.argv.pop(1), run_name='__main__')", str(script),
               "--workspace", str(workspace), "--home", str(home), "--artifacts", str(artifacts / "legacy"),
               "--runtime", str(runtime / "legacy-control"), "--backend-port", str(ports.port(0)),
               "--gateway-port", str(ports.port(1)), "--model-port", str(ports.port(48))]
    _command(command, cwd=source, artifacts=artifacts, label="generate-legacy")
    (artifacts / "source.json").write_text(json.dumps({
        "legacy_commit": LEGACY_COMMIT, "archive_sha256": hashlib.sha256(archive.read_bytes()).hexdigest(),
        "legacy_source": str(source), "generator_sha256": hashlib.sha256(script.read_bytes()).hexdigest(),
    }, indent=2) + "\n", encoding="utf-8")
    return LegacyInput(context, workspace, home, artifacts)


def _asset_hashes(case: LegacyInput) -> dict[Path, str]:
    roots = (case.workspace / ".boxteam", case.home / "config", case.home / "state/gateway")
    return {path: hashlib.sha256(path.read_bytes()).hexdigest()
            for root in roots for path in root.rglob("*") if path.is_file() and not path.name.endswith(("-shm", "-wal"))}


def test_legacy_startup_refuses_incomplete_upgrade_without_rewriting_history(legacy_input: LegacyInput) -> None:
    case = legacy_input
    project = case.context.project_root
    original = _asset_hashes(case)
    assert case.home / "state/gateway/gateway.sqlite" in original
    assert case.workspace / ".boxteam/navigation/session-catalog.sqlite" in original
    assert any(path.name == "rollout.jsonl" for path in original)
    environment = {**os.environ, "BOXTEAM_HOME": str(case.home), "BOXTEAM_GATEWAY_ROOT": str(case.home / "state/gateway")}
    command = [str(resolve_workspace_python_executable(project)), "-m", "configs.boxteam",
               "initialize", "--project-root", str(project)]
    for label, args in (("preview", ["--preview"]), ("initialize", [])):
        _command([*command, *args], cwd=project, artifacts=case.artifacts,
                 label=label, environment=environment, deadline=60, expected_exit=1)
        assert "旧会话历史转换只到 catalog v12，缺少可用于当前版本的升级链" in (
            case.artifacts / f"{label}.stderr.log"
        ).read_text(encoding="utf-8")
        assert _asset_hashes(case) == original
