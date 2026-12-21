from pathlib import Path

import httpx
import pytest

from tests.harness.python.run_context import TestRunContext
from tests.support.ports import integration_ports_for_file
from tests.support.processes.gateway import (
    LOCAL_TOKEN_HEADERS,
    GatewayProcess,
    close_gateway_process,
    start_gateway_process,
)


@pytest.fixture
def plugin_control_environment() -> dict[str, str]:
    return {}


@pytest.fixture
def plugin_control_gateway(
    request: pytest.FixtureRequest,
    integration_workspace_root_path: str,
    plugin_control_environment: dict[str, str],
):
    context = TestRunContext.from_test_file(Path(request.node.path)).prepare()
    port = integration_ports_for_file(context.test_file).port("plugin-control-gateway")

    # 安装控制面不调用工作区；挂接外部地址避免启动不参与本场景的 Backend。
    def start() -> GatewayProcess:
        return start_gateway_process(
            workspace_root=Path(integration_workspace_root_path),
            default_backend_url="http://127.0.0.1:1",
            port=port,
            backyard_home=context.backyard_home_for_node(request.node.nodeid),
            artifacts_dir=context.artifacts_dir,
            extra_env=plugin_control_environment,
        )

    handle: GatewayProcess | None = start()

    def restart(*, crash: bool = False) -> None:
        nonlocal handle
        assert handle is not None
        previous, handle = handle, None
        # 崩溃场景跳过 lifespan，仍由同一装具回收进程和日志。
        close_gateway_process(previous, force=crash)
        handle = start()

    try:
        with httpx.Client(
            base_url=f"http://127.0.0.1:{port}",
            headers=LOCAL_TOKEN_HEADERS,
            timeout=30,
            trust_env=False,
        ) as client:
            yield client, context, restart
    finally:
        if handle is not None:
            close_gateway_process(handle)
