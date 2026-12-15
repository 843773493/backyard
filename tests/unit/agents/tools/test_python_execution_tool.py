from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

import psutil
import pytest
from langchain_core.tools import ToolException
from pydantic import ValidationError

from app.agents.model_tool_schema import get_model_tool_schema
from app.agents.tool_invocation_context import ToolInvocationContext
from app.agents.tools import python_execution
from app.core.execution_pause import ExecutionPause, bind_execution_pause


@pytest.fixture
def interpreter_paths(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> dict[str, Path]:
    venv_python_path = (
        Path("Scripts") / "python.exe"
        if sys.platform == "win32"
        else Path("bin") / "python"
    )
    workspace_root = tmp_path / "workspace"
    project_root = tmp_path / "project"
    uv_env = tmp_path / "uv-env"
    paths = {
        "explicit": tmp_path / "custom-python" / venv_python_path,
        "workspace": workspace_root / ".venv" / venv_python_path,
        "project": project_root / ".venv" / venv_python_path,
        "uv": uv_env / venv_python_path,
    }
    for path in paths.values():
        path.parent.mkdir(parents=True)
        path.touch()

    monkeypatch.delenv("BOXTEAM_PYTHON_EXECUTABLE", raising=False)
    monkeypatch.setenv("UV_PROJECT_ENVIRONMENT", str(uv_env))
    monkeypatch.setenv("BOXTEAM_PROJECT_ROOT", str(project_root))
    monkeypatch.setattr(python_execution, "get_workspace_root", lambda: workspace_root)
    monkeypatch.setattr(python_execution, "get_project_root", lambda: project_root)
    return paths


@pytest.mark.parametrize("source", ["explicit", "uv", "workspace", "project", "backend"])
def test_python_executable_selection(
    monkeypatch: pytest.MonkeyPatch,
    interpreter_paths: dict[str, Path],
    source: str,
) -> None:
    if source == "explicit":
        monkeypatch.setenv("BOXTEAM_PYTHON_EXECUTABLE", str(interpreter_paths["explicit"]))
    elif source == "workspace":
        monkeypatch.delenv("UV_PROJECT_ENVIRONMENT")
    elif source == "project":
        monkeypatch.delenv("UV_PROJECT_ENVIRONMENT")
        interpreter_paths["workspace"].unlink()
    elif source == "backend":
        monkeypatch.delenv("UV_PROJECT_ENVIRONMENT")
        interpreter_paths["workspace"].unlink()
        interpreter_paths["project"].unlink()

    expected = Path(sys.executable) if source == "backend" else interpreter_paths[source]
    assert python_execution.get_python_executable() == expected


def test_python_executable_rejects_invalid_explicit_override(
    monkeypatch: pytest.MonkeyPatch,
    interpreter_paths: dict[str, Path],
) -> None:
    missing_python = interpreter_paths["explicit"]
    missing_python.unlink()
    monkeypatch.setenv("BOXTEAM_PYTHON_EXECUTABLE", str(missing_python))

    with pytest.raises(FileNotFoundError, match="BOXTEAM_PYTHON_EXECUTABLE"):
        python_execution.get_python_executable()


@pytest.fixture
def python_tool(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("BOXTEAM_PYTHON_EXECUTABLE", sys.executable)
    monkeypatch.setattr(python_execution, "get_workspace_root", lambda: tmp_path)
    return python_execution.create_python_execution_tool(None, invocation_context=ToolInvocationContext())


async def test_python_tool_rejects_timeout_above_published_limit(python_tool, tmp_path: Path) -> None:
    schema = get_model_tool_schema(python_tool)
    assert schema.model_json_schema()["properties"]["timeout_seconds"]["maximum"] == 600
    assert schema.model_validate({"code": "pass", "timeout_seconds": 600}).timeout_seconds == 600
    pause = ExecutionPause()
    with bind_execution_pause(pause), pytest.raises(ValidationError, match="timeout_seconds"):
        await python_tool.ainvoke({"code": "pass", "timeout_seconds": 1_000_000_000})
    assert pause.latest_operation_deadline is None
    assert not (tmp_path / ".boxteam").exists()


async def test_cancellation_waits_for_processes_holding_output_pipes(python_tool, tmp_path: Path) -> None:
    marker = tmp_path / "processes.json"
    program = """
        import json, os, subprocess, sys, time
        from pathlib import Path

        child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
        Path("processes.tmp").write_text(json.dumps([os.getpid(), child.pid]))
        Path("processes.tmp").replace("processes.json")
        time.sleep(30)
    """
    pause = ExecutionPause()
    earliest_deadline = pause.clock() + 30
    with bind_execution_pause(pause):
        invocation = asyncio.create_task(python_tool.ainvoke({"code": program}))
    try:
        async with asyncio.timeout(8):
            while not marker.is_file():
                if invocation.done():
                    await invocation
                    pytest.fail("Python 工具在进程树准备前已完成")
                await asyncio.sleep(0.02)
        script, = (tmp_path / ".boxteam/cache/python_exec").glob("*.py")
        pids = json.loads(marker.read_text())
        deadline = pause.latest_operation_deadline
        assert deadline is not None and deadline >= earliest_deadline
        invocation.cancel("原取消")
        await asyncio.sleep(0)
        invocation.cancel("重复取消")
        with pytest.raises(asyncio.CancelledError, match="原取消"):
            await invocation
        assert pause.latest_operation_deadline is None
        for pid in pids:
            try:
                status = psutil.Process(pid).status()
            except psutil.NoSuchProcess:
                continue
            assert status == psutil.STATUS_ZOMBIE
        assert not script.exists()
    finally:
        if not invocation.done():
            invocation.cancel()
            await asyncio.gather(invocation, return_exceptions=True)


async def test_real_exit_code_124_remains_an_exit_failure(python_tool) -> None:
    with pytest.raises(ToolException) as caught:
        await python_tool.ainvoke({"code": "raise SystemExit(124)"})
    failure = json.loads(str(caught.value))
    assert failure["result"] == "Python 代码执行失败（退出码 124）"
    assert failure["diagnostics"] == {"stdout": "", "stderr": ""}
