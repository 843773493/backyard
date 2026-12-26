from __future__ import annotations

import os
import subprocess
from collections.abc import AsyncIterator, Generator
from pathlib import Path

import httpx
import pytest

from app.core.mounted_workspaces import MountedWorkspace
from tests.harness.python.run_context import TestRunContext
from tests.support.model_stream.config import prepare_e2e_model_stream_config
from tests.support.paths import output_root_for_test
from tests.support.ports import TestFilePorts, e2e_ports_for_file
from tests.support.processes.gateway import reset_gateway_persistent_state
from tests.support.processes.workspace import (
    close_backend_process,
    start_backend_process,
    workspace_backend_id_for_root,
)
from tests.support.voice_live_upstream import live_voice_upstream as live_voice_upstream
from tests.support.workspaces import (
    install_test_workspace_config,
    prepare_default_test_workspace,
)


def pytest_addoption(parser: pytest.Parser) -> None:
    parser.addoption(
        "--live-voice-tests", action="store_true",
        help="显式启用请求真实 OpenAI 上游的语音工作台验收",
    )
    parser.addoption(
        "--live-tool-tests", action="store_true",
        help="显式启用会请求真实上游的 Agent 工具用例",
    )
    parser.addoption(
        "--live-tool-plan", default="default",
        help="真实工具用例使用的现有测试模型方案 ID",
    )
    parser.addoption(
        "--keep-docker-runtime",
        action="store_true",
        default=False,
        help="仅运行一个 Docker E2E 时保留该测试启动的宿主机和容器内进程",
    )
    parser.addoption(
        "--model-stream-mode",
        choices=("off", "record", "replay"),
        default=os.getenv("BACKYARD_E2E_MODEL_STREAM_MODE"),
        help=(
            "覆盖显式 model stream E2E 的运行模式；off 走真实模型且不录制，"
            "record 走真实模型并录制，replay 使用现有 fixture"
        ),
    )


@pytest.fixture(scope="session", autouse=True)
def is_debug() -> bool:
    return os.getenv("BACKYARD_E2E_BACKEND_DEBUGPY") == "1"


@pytest.fixture(scope="module")
def e2e_workspace_root_path(request: pytest.FixtureRequest) -> str:
    project_root = Path.cwd().resolve()
    output_root = output_root_for_test(
        Path(request.node.fspath),
        test_layer="e2e",
        project_root=project_root,
    )
    # Gateway 控制面状态位于工作区旁的 backyard-home，与工作区一样跨运行持久；
    # 重建工作区前一并清掉，避免上一次运行遗留的工作区注册项或用户配置残留被
    # 本次 Gateway 重新加载。
    reset_gateway_persistent_state(workspace_root=output_root / "workspace")
    workspace_root = prepare_default_test_workspace(
        workspace_root=output_root / "workspace",
        template_root=(
            project_root
            / "tests"
            / "fixtures"
            / "workspaces"
            / "default_test_workspace"
        ),
        shared_skill_root=project_root / "resources" / "skills",
    )
    return str(workspace_root)


@pytest.fixture(scope="module")
def e2e_config_path() -> str:
    return str(
        Path.cwd().resolve() / "configs" / "tests" / "workspace" / "default.jsonc"
    )


@pytest.fixture(scope="module")
def e2e_model_stream_config_path() -> str | None:
    """允许单个 E2E 模块显式注入 model stream JSONC；默认不启用。"""

    return None


@pytest.fixture(scope="module")
def e2e_model_stream_mode(request: pytest.FixtureRequest) -> str | None:
    return request.config.getoption("model_stream_mode")


@pytest.fixture(scope="module")
def e2e_model_stream_runtime_config_path(
    request: pytest.FixtureRequest,
    e2e_model_stream_config_path: str | None,
    e2e_model_stream_mode: str | None,
) -> str | None:
    if e2e_model_stream_config_path is None:
        if e2e_model_stream_mode in {"record", "replay"}:
            pytest.fail(
                "--model-stream-mode=record/replay 需要当前 E2E 文件提供 "
                "e2e_model_stream_config_path"
            )
        return None

    context = TestRunContext.from_test_file(Path(request.node.path))
    return str(
        prepare_e2e_model_stream_config(
            e2e_model_stream_config_path,
            runtime_root=context.runtime_root_for_node(request.node.nodeid),
            # 后端与 transport 按模块复用，录制归本次文件运行，不能挂在首个用例下。
            artifacts_dir=context.run_root / "artifacts",
            mode=e2e_model_stream_mode,
        )
    )


@pytest.fixture(scope="module", autouse=True)
def e2e_workspace_config_path(
    e2e_workspace_root_path: str,
    e2e_config_path: str,
) -> str:
    target_path = install_test_workspace_config(
        workspace_root=Path(e2e_workspace_root_path),
        config_path=Path(e2e_config_path),
        schema_path=Path.cwd().resolve() / "configs" / "workspace_schema.jsonc",
    )
    return str(target_path)


@pytest.fixture(scope="module")
def e2e_service_ports(request: pytest.FixtureRequest) -> TestFilePorts:
    return e2e_ports_for_file(Path(request.node.fspath))


@pytest.fixture(scope="module")
def e2e_backend_port(e2e_service_ports: TestFilePorts) -> int:
    return e2e_service_ports.port(0)


@pytest.fixture(scope="module")
def e2e_startup_mount() -> MountedWorkspace | None:
    """需要辅助服务的场景通过 fixture 显式提供该工作区完整 mount。"""
    return None


@pytest.fixture(scope="module")
def e2e_backend_composition() -> tuple[str, dict[str, str]]:
    """模块显式选择测试 composition；普通 E2E 保持生产入口。"""
    return "app.main:app", {}


@pytest.fixture(scope="module")
def e2e_backend_process(
    e2e_startup_mount: MountedWorkspace | None,
    e2e_workspace_root_path: str,
    e2e_workspace_config_path: str,
    e2e_backend_port: int,
    is_debug: bool,
    e2e_model_stream_runtime_config_path: str | None,
    e2e_backend_composition: tuple[str, dict[str, str]],
) -> Generator[subprocess.Popen[str], None, None]:
    if not Path(e2e_workspace_config_path).is_file():
        raise FileNotFoundError(f"E2E 工作区配置不存在: {e2e_workspace_config_path}")
    debugpy_port = (
        int(os.getenv("BACKYARD_E2E_BACKEND_DEBUGPY_PORT")) if is_debug else None
    )
    env_overrides = (
        {"BACKYARD_TEST_MODEL_STREAM_CONFIG": e2e_model_stream_runtime_config_path}
        if e2e_model_stream_runtime_config_path is not None
        else {}
    )
    asgi_app, composition_environment = e2e_backend_composition
    env_overrides.update(composition_environment)
    handle = start_backend_process(
        startup_mount=e2e_startup_mount,
        workspace_root=e2e_workspace_root_path,
        port=e2e_backend_port,
        log_name="e2e-backend",
        debugpy_port=debugpy_port,
        env_overrides=env_overrides,
        env_unset=("BACKYARD_TEST_MODEL_STREAM_CONFIG",),
        asgi_app=asgi_app,
    )
    if debugpy_port is not None:
        print(
            f"启动 e2e 后端进程: port={e2e_backend_port}, debugpy_port={debugpy_port}, "
            f"workspace={e2e_workspace_root_path}, pid={handle.process.pid}"
        )
    else:
        print(
            f"启动 e2e 后端进程: port={e2e_backend_port}, "
            f"workspace={e2e_workspace_root_path}, pid={handle.process.pid}"
        )

    try:
        yield handle.process
    finally:
        close_backend_process(handle)


@pytest.fixture(scope="module")
def client_base_url(e2e_backend_port: int) -> str:
    return f"http://127.0.0.1:{e2e_backend_port}"


@pytest.fixture
async def client(
    e2e_backend_process: subprocess.Popen[str],
    e2e_workspace_root_path: str,
    client_base_url: str,
    is_debug: bool,
) -> AsyncIterator[httpx.AsyncClient]:
    backend_workspace_id = workspace_backend_id_for_root(e2e_workspace_root_path)
    async with httpx.AsyncClient(
        base_url=client_base_url,
        timeout=30 if not is_debug else None,
        headers={
            "X-Local-Token": "local-dev-token",
            "X-Backyard-Workspace-Id": backend_workspace_id,
        },
    ) as client:
        yield client
