from __future__ import annotations

import json
import os
import subprocess
from collections.abc import AsyncIterator, Generator
from pathlib import Path

import httpx
import pytest

from app.core.mounted_workspaces import MountedWorkspace
from configs.runtime import read_jsonc_object
from tests.harness.python.run_context import TestRunContext
from tests.harness.python.upstream import UpstreamSelection
from tests.harness.python.upstream_assets import register_recording
from tests.support.model_stream.config import (
    ModelStreamRecording,
    ModelStreamReplay,
    prepare_e2e_model_stream_config,
)
from tests.support.paths import output_root_for_test
from tests.support.ports import TestFilePorts, e2e_ports_for_file
from tests.support.processes.gateway import reset_gateway_persistent_state
from tests.support.processes.workspace import (
    close_backend_process,
    start_backend_process,
    workspace_backend_id_for_root,
)
from tests.support.voice_live_upstream import (
    live_voice_upstream as live_voice_upstream,  # noqa: PLC0414
)
from tests.support.workspaces import (
    install_test_workspace_config,
    prepare_default_test_workspace,
)


def pytest_addoption(parser: pytest.Parser) -> None:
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
def e2e_config_path(module_upstream: UpstreamSelection) -> str:
    dependency = "composer_prediction" if "composer_prediction" in module_upstream.dependencies else "model"
    name = "default.jsonc" if module_upstream.mode_for(dependency) == "replay" else "live.jsonc"
    return str(Path.cwd() / "configs/tests/workspace" / name)


@pytest.fixture(scope="module")
def e2e_model_stream_config_path() -> str | None:
    """允许单个 E2E 模块显式注入 model stream JSONC；默认不启用。"""

    return None


@pytest.fixture(scope="module")
def e2e_model_environment(
    request: pytest.FixtureRequest, module_upstream: UpstreamSelection, e2e_workspace_config_path: str,
    e2e_model_stream_runtime_config_path: str | None,
) -> dict[str, str]:
    """只给受测后端所选主模型的密钥，不给备用模型或驱动。"""
    dependency = "composer_prediction" if "composer_prediction" in module_upstream.dependencies else "model"
    if module_upstream.mode_for(dependency) == "replay":
        if e2e_model_stream_runtime_config_path is None:
            return {}
        return {"TEST_REPLAY_API_KEY": "replay-test-key"}
    plan = (request.config.getoption("--live-tool-plan") if "live_tools" in module_upstream.dependencies
            else module_upstream.model_plan)
    config = read_jsonc_object(Path(e2e_workspace_config_path))
    plans = config["settings"]["workspace"]["llm"]["model_plans"]
    provider = plans[plan]["primary"]["provider_id"]
    options = config["profiles"][f"provider.{provider}"]["settings"]["model_options"]
    key = options.get("api_key", "")
    if not key.startswith("${") or not key.endswith("}"):
        pytest.fail(f"UNMET_PREREQUISITE: 方案 {plan} 需要单独声明认证来源")
    return module_upstream.credentials(dependency, key[2:-1])


@pytest.fixture(scope="module")
def e2e_model_stream_inputs() -> dict:
    """可录放场景提供本次合成输入规则；真实模型正文仍逐请求核验。"""
    return {}


@pytest.fixture(scope="module")
def e2e_model_stream_runtime_config_path(
    request: pytest.FixtureRequest,
    e2e_model_stream_config_path: str | None,
    module_upstream: UpstreamSelection,
    e2e_model_stream_inputs: dict,
) -> str | None:
    if e2e_model_stream_config_path is None:
        if module_upstream.mode_for("model") == "record" or "composer_prediction" in module_upstream.dependencies:
            pytest.fail("录制前须声明 e2e_model_stream_config_path")
        return None

    context = TestRunContext.from_test_file(Path(request.node.path))
    runtime = context.runtime_root_for_node(request.node.nodeid)
    recorded_root = None
    if module_upstream.dependencies & {"model", "composer_prediction"}:
        nodes = tuple(item.nodeid for item in request.session.items if item.path == request.path
                      and "e2e_model_stream_runtime_config_path" in item.fixturenames)
        recording = ModelStreamRecording.start(
            context, e2e_model_stream_config_path, upstream=module_upstream, nodes=nodes,
            inputs=e2e_model_stream_inputs, artifacts_dir=context.run_root / "artifacts",
        )
        recorded_root = recording.replay_root(runtime)
        register_recording(request.config, nodes, recording)
    return str(
        prepare_e2e_model_stream_config(
            e2e_model_stream_config_path,
            runtime_root=runtime,
            recorded_fixture_root=recorded_root,
            # 后端与 transport 按模块复用，录制归本次文件运行，不能挂在首个用例下。
            artifacts_dir=context.run_root / "artifacts",
            upstream=module_upstream,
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
    if Path(e2e_config_path).name == "live.jsonc":
        # 只复用工作区的 Agent、工具和开发设置；真实模型方案由 live.jsonc 完整声明。
        common = read_jsonc_object(Path.cwd() / "configs/tests/workspace/default.jsonc")["settings"]["workspace"]
        live = read_jsonc_object(target_path)
        live["settings"]["workspace"].update({key: value for key, value in common.items() if key != "llm"})
        target_path.write_text(json.dumps(live, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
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
def fixed_provider() -> ModelStreamReplay | None:
    """需要手写协议输出与现场共用流程的模块显式导入对应装具。"""
    return None


@pytest.fixture(scope="module")
def e2e_backend_composition(fixed_provider: ModelStreamReplay | None) -> tuple[str, dict[str, str]]:
    """模块显式选择测试 composition；普通 E2E 保持生产入口。"""
    if fixed_provider:
        return "tests.support.e2e_control.backend_app:app", {
            **fixed_provider.environment, "TEST_REPLAY_API_KEY": "replay-test-key",
        }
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
    e2e_model_environment: dict[str, str],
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
    env_overrides.update(e2e_model_environment)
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
