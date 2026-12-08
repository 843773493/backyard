from __future__ import annotations

import asyncio
import json
import os
import sys
import tempfile
import textwrap
from pathlib import Path

from langchain_core.tools import BaseTool, ToolException, tool

from app.core.env import get_project_root
from app.core.path_utils import get_workspace_root


def get_python_executable() -> Path:
    venv_python_path = (
        Path("Scripts") / "python.exe" if os.name == "nt" else Path("bin") / "python"
    )

    configured_python_executable = os.environ.get("BOXTEAM_PYTHON_EXECUTABLE")
    if configured_python_executable:
        executable_path = Path(configured_python_executable).expanduser()
        if not executable_path.is_file():
            raise FileNotFoundError(
                f"BOXTEAM_PYTHON_EXECUTABLE 未指向现存 Python 文件: {executable_path}"
            )
        return executable_path

    configured_uv_environment_root = os.environ.get("UV_PROJECT_ENVIRONMENT")
    if configured_uv_environment_root:
        uv_environment_root = Path(configured_uv_environment_root).expanduser()
        uv_environment_python_executable = uv_environment_root / venv_python_path
        if not uv_environment_python_executable.is_file():
            raise FileNotFoundError(
                "UV_PROJECT_ENVIRONMENT 未包含当前平台的 Python 解释器: "
                f"{uv_environment_python_executable}"
            )
        return uv_environment_python_executable

    candidate_executables = [
        get_workspace_root() / ".venv" / venv_python_path,
        get_project_root() / ".venv" / venv_python_path,
    ]
    if sys.executable:
        candidate_executables.append(Path(sys.executable).expanduser())

    for python_executable in candidate_executables:
        if python_executable.is_file():
            return python_executable

    searched_executables = "\n".join(str(path) for path in candidate_executables)
    raise RuntimeError(
        "未找到可用的 Python 解释器。\n"
        "已检查以下路径：\n"
        f"{searched_executables}\n"
        "请确认仓库根目录或工作区根目录下存在 .venv 虚拟环境，"
        "或者通过 BOXTEAM_PYTHON_EXECUTABLE 显式指定。"
    )


def create_python_execution_tool(
    session_id: str | None, agent_id: str = "default"
) -> BaseTool:
    """创建用于执行 Python 代码的工具。"""
    del session_id, agent_id
    python_executable = get_python_executable()

    @tool("python_exec")
    async def python_exec(
        code: str, timeout_seconds: int = 30
    ) -> dict[str, str | int | None]:
        """使用工作区 .venv 虚拟环境中的 Python 解释器执行 Python 代码。"""
        if not code.strip():
            raise ToolException("code 不能为空")

        workspace_root = get_workspace_root()
        cache_dir = workspace_root / ".boxteam" / "cache" / "python_exec"
        cache_dir.mkdir(parents=True, exist_ok=True)

        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            suffix=".py",
            dir=cache_dir,
            delete=False,
        ) as temp_file:
            script_path = Path(temp_file.name)
            temp_file.write(textwrap.dedent(code))

        env = os.environ.copy()
        existing_pythonpath = env.get("PYTHONPATH", "")
        env["PYTHONPATH"] = os.pathsep.join(
            [str(workspace_root), existing_pythonpath]
            if existing_pythonpath
            else [str(workspace_root)]
        )

        timed_out = False
        try:
            process = await asyncio.create_subprocess_exec(
                str(python_executable),
                str(script_path),
                cwd=str(workspace_root),
                env=env,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )

            # 保留同一份管道读取任务，超时后仍能读到已捕获的输出。
            output = asyncio.create_task(process.communicate())
            try:
                stdout_bytes, stderr_bytes = await asyncio.wait_for(
                    asyncio.shield(output),
                    timeout=timeout_seconds,
                )
            except (TimeoutError, asyncio.CancelledError) as error:
                if process.returncode is None:
                    process.kill()
                if isinstance(error, asyncio.CancelledError):
                    output.cancel()
                    raise
                stdout_bytes, stderr_bytes = await output
                timed_out = True
        finally:
            script_path.unlink(missing_ok=True)

        diagnostics = {
            "stdout": stdout_bytes.decode("utf-8", errors="replace"),
            "stderr": stderr_bytes.decode("utf-8", errors="replace"),
        }

        if timed_out or process.returncode != 0:
            if timed_out:
                summary = f"Python 代码执行超时（{timeout_seconds}s）"
            else:
                _, marker, traceback = diagnostics["stderr"].rpartition("Traceback (most recent call last):\n")
                # 标准 traceback 的帧和源码均有缩进，异常正文从首个顶格行开始。
                reason = next((
                    line for line in traceback.splitlines() if line and not line[0].isspace()
                ), "") if marker else ""
                summary = f"{reason or 'Python 代码执行失败'}（退出码 {process.returncode}）"
            # 复用工具卡片的 result 摘要字段，双流诊断留在展开的结果里。
            raise ToolException(json.dumps({
                "result": summary,
                "returncode": process.returncode,
                "diagnostics": diagnostics,
            }, ensure_ascii=False, indent=2))

        return {"returncode": process.returncode, **diagnostics}

    return python_exec
