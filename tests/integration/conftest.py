from __future__ import annotations

import json
import os
import shutil
import subprocess
from collections.abc import AsyncIterator, Generator
from pathlib import Path
from zipfile import ZipFile

import httpx
import pytest

from app.core import identifier
from app.core.mounted_workspaces import MountedWorkspace
from app.runtime.model_stream import (
    ModelStreamTransportController,
    configure_model_stream_from_environment,
)
from tests.harness.python.run_context import TestRunContext
from tests.support.browser_plugin_runtime import (
    browser_plugin as browser_plugin,  # noqa: PLC0414 - pytest fixture
)
from tests.support.channel_gateway import (
    channel_gateway_case as channel_gateway_case,  # noqa: PLC0414 - pytest fixture
)
from tests.support.channel_gateway import prepare_channel_provider_package
from tests.support.e2e_control.runtime_ports import ControlledIdentifiers
from tests.support.federated_search import (
    federated_search_network as federated_search_network,  # noqa: PLC0414 - pytest fixture
)
from tests.support.mcp.plugin_lifecycle import (
    mcp_gateway_app as mcp_gateway_app,  # noqa: PLC0414 - pytest fixture
)
from tests.support.mcp.plugin_lifecycle import (
    mcp_plugin_case as mcp_plugin_case,  # noqa: PLC0414 - pytest fixture
)
from tests.support.mcp.plugin_lifecycle import (
    mcp_plugin_custom_tools as mcp_plugin_custom_tools,  # noqa: PLC0414 - pytest fixture
)
from tests.support.mcp.plugin_lifecycle import (
    mcp_plugin_tool_restrictions as mcp_plugin_tool_restrictions,  # noqa: PLC0414 - pytest fixture
)
from tests.support.mcp.plugin_lifecycle import (
    mcp_plugin_vision as mcp_plugin_vision,  # noqa: PLC0414 - pytest fixture
)
from tests.support.model_stream.config import ModelStreamReplay, model_stream_replay
from tests.support.paths import output_root_for_test
from tests.support.plugin_package import native_plugin_target
from tests.support.ports import TestFilePorts, integration_ports_for_file
from tests.support.processes.gateway import (
    LOCAL_TOKEN_HEADERS,
    reset_gateway_persistent_state,
)
from tests.support.processes.workspace import (
    close_backend_process,
    resolve_workspace_python_executable,
    start_backend_process,
    workspace_backend_id_for_root,
)
from tests.support.service_plugin_probe import (
    plugin_gateway as plugin_gateway,  # noqa: PLC0414 - pytest fixture
)
from tests.support.service_plugin_probe import (
    plugin_source as plugin_source,  # noqa: PLC0414 - pytest fixture
)
from tests.support.target_gateway_network import (
    target_gateway_network as target_gateway_network,  # noqa: PLC0414 - pytest fixture
)
from tests.support.workspace_plugin_probe import (
    workspace_plugin_case as workspace_plugin_case,  # noqa: PLC0414 - pytest fixture
)
from tests.support.workspaces import (
    install_test_workspace_config,
    prepare_default_test_workspace,
)

_PROXY_ENV_NAMES = (
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "ALL_PROXY",
    "http_proxy",
    "https_proxy",
    "all_proxy",
    "NO_PROXY",
    "no_proxy",
)


@pytest.fixture
async def inprocess_model_replay(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch,
) -> AsyncIterator[tuple[ModelStreamReplay, ModelStreamTransportController]]:
    """普通进程内业务共用精确身份回放；HTTP/SDK专项仍由其网络装具负责。"""
    context = TestRunContext.from_test_file(Path(request.node.path)).prepare()
    with model_stream_replay(
        context.artifacts_dir, runtime_root=context.runtime_root_for_node(request.node.nodeid),
        business_assertion=request.node.nodeid,
    ) as replay, monkeypatch.context() as replay_patch:
        for key, value in replay.environment.items():
            replay_patch.setenv(key, value)
        replay_patch.setattr(identifier, "_identifier_factory", identifier._identifier_factory)
        identifier.bind_identifier_factory(ControlledIdentifiers(
            json.loads(replay.environment["BACKYARD_E2E_TEST_CONTROL"]),
        ))
        controller = configure_model_stream_from_environment(project_root=Path.cwd())
        assert controller is not None
        try:
            yield replay, controller
        finally:
            await controller.aclose()


@pytest.fixture(scope="session", autouse=True)
def _hermetic_proxy_env():
    """R19 测试内 hermetic 修复：整个 integration 会话清掉本机代理变量。

    integration 用例全部经 127.0.0.1 本地端口访问真实后端子进程，不经
    任何外部网络；而环境的 NO_PROXY 含 IPv6 字面量（``::1``/``[::1]``）
    会让测试进程与后端子进程内的 httpx 客户端在代理解析时直接抛
    ``InvalidURL: Invalid port: ':1]'``——属外部环境噪声混入测试。与
    R18/R19 对 unit 层 gateway 客户端的同类修复一致（任务书许可的清
    ``*_proxy`` 做法）。session 级在最先装配，保证后端子进程
    （``start_backend_process`` 继承 os.environ）同样拿到干净环境；
    会话结束后原样恢复。
    """
    saved = {
        name: os.environ.pop(name)
        for name in _PROXY_ENV_NAMES
        if name in os.environ
    }
    try:
        yield
    finally:
        os.environ.update(saved)


@pytest.fixture(scope="session", autouse=True)
def integration_is_debug() -> bool:
    return os.getenv("BACKYARD_INTEGRATION_BACKEND_DEBUGPY") == "1"


@pytest.fixture(scope="session")
def prepared_mcp_stdio_package() -> Path:
    """普通 MCP 集成用例共享一次完整的、不可变的本机目标包。"""
    project_root = Path.cwd().resolve()
    context = TestRunContext.from_test_file(Path("tests/integration/conftest.py")).prepare()
    output = context.run_root / "runtime" / "mcp-stdio.zip"
    output.parent.mkdir(parents=True, exist_ok=True)
    python = str(resolve_workspace_python_executable(project_root))
    uv = shutil.which("uv")
    if uv is None:
        raise RuntimeError("构建 MCP stdio 测试包需要 PATH 中可用的 uv")
    subprocess.run(
        [
            "bun", "scripts/plugins/pack-mcp-stdio.mjs",
            "--out", str(output),
            "--target-json", json.dumps(native_plugin_target("python")),
            "--python", python,
            "--uv", uv,
        ],
        cwd=project_root,
        check=True,
        capture_output=True,
        text=True,
        timeout=600,
    )
    return output


@pytest.fixture(scope="session")
def prepared_channel_provider_package() -> Path:
    context = TestRunContext.from_test_file(Path(__file__)).prepare()
    return prepare_channel_provider_package(context)


@pytest.fixture(scope="session")
def prepared_mcp_stdio_version(prepared_mcp_stdio_package: Path) -> str:
    with ZipFile(prepared_mcp_stdio_package) as package:
        return json.loads(package.read("plugin.jsonc"))["version"]


@pytest.fixture(scope="module")
def integration_workspace_root_path(request: pytest.FixtureRequest) -> str:
    project_root = Path.cwd().resolve()
    output_root = output_root_for_test(
        Path(request.node.fspath),
        test_layer="integration",
        project_root=project_root,
    )
    # Gateway 控制面状态位于工作区旁的 backyard-home，与工作区一样跨运行持久；
    # 重建工作区前一并清掉，避免上一次运行遗留的工作区注册项把导航节点集合或
    # 跨工作区目录聚合结果多算一份。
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
def integration_config_path() -> str:
    return str(
        Path.cwd().resolve()
        / "configs"
        / "tests"
        / "workspace"
        / "default.jsonc"
    )


@pytest.fixture(scope="module", autouse=True)
def integration_workspace_config_path(
    integration_workspace_root_path: str,
    integration_config_path: str,
) -> str:
    target_path = install_test_workspace_config(
        workspace_root=Path(integration_workspace_root_path),
        config_path=Path(integration_config_path),
        schema_path=Path.cwd().resolve() / "configs" / "workspace_schema.jsonc",
    )
    return str(target_path)


@pytest.fixture(scope="module")
def integration_service_ports(request: pytest.FixtureRequest) -> TestFilePorts:
    return integration_ports_for_file(Path(request.node.fspath))


@pytest.fixture(scope="module")
def integration_backend_port(integration_service_ports: TestFilePorts) -> int:
    return integration_service_ports.port(0)


@pytest.fixture(scope="module")
def integration_startup_mount() -> MountedWorkspace | None:
    """需要辅助服务的场景通过 fixture 显式提供该工作区完整 mount。"""
    return None


@pytest.fixture(scope="module")
def integration_backend_process(
    integration_startup_mount: MountedWorkspace | None,
    integration_workspace_root_path: str,
    integration_workspace_config_path: str,
    integration_backend_port: int,
    integration_is_debug: bool,
) -> Generator[subprocess.Popen[str], None, None]:
    if not Path(integration_workspace_config_path).is_file():
        raise FileNotFoundError(
            f"集成测试工作区配置不存在: {integration_workspace_config_path}"
        )
    debugpy_port = (
        int(os.getenv("BACKYARD_INTEGRATION_BACKEND_DEBUGPY_PORT"))
        if integration_is_debug
        else None
    )
    handle = start_backend_process(
        startup_mount=integration_startup_mount,
        workspace_root=integration_workspace_root_path,
        port=integration_backend_port,
        log_name="integration-backend",
        debugpy_port=debugpy_port,
    )
    try:
        yield handle.process
    finally:
        close_backend_process(handle)


@pytest.fixture
async def integration_client(
    integration_backend_process: subprocess.Popen[str],
    integration_backend_port: int,
    integration_workspace_root_path: str,
    integration_is_debug: bool,
) -> AsyncIterator[httpx.AsyncClient]:
    del integration_backend_process
    backend_workspace_id = workspace_backend_id_for_root(
        integration_workspace_root_path
    )
    async with httpx.AsyncClient(
        base_url=f"http://127.0.0.1:{integration_backend_port}",
        timeout=None if integration_is_debug else 60,
        headers=LOCAL_TOKEN_HEADERS | {"X-Backyard-Workspace-Id": backend_workspace_id},
    ) as client:
        yield client
