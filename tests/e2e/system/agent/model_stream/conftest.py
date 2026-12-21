from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path

import httpx
import pytest

from tests.support.ports import TestFilePorts
from tests.support.processes.gateway import (
    LOCAL_TOKEN_HEADERS,
    close_gateway_process,
    start_gateway_process,
)


@pytest.fixture(scope="module")
def e2e_backend_composition(e2e_service_ports: TestFilePorts) -> tuple[str, dict[str, str]]:
    return "app.main:app", {"BACKYARD_GATEWAY_URL": f"http://127.0.0.1:{e2e_service_ports.port(1)}"}


@pytest.fixture
async def gateway_client(
    e2e_backend_process: object,
    e2e_workspace_root_path: str,
    e2e_service_ports: TestFilePorts,
    client_base_url: str,
) -> AsyncIterator[httpx.AsyncClient]:
    gateway = start_gateway_process(
        workspace_root=Path(e2e_workspace_root_path),
        default_backend_url=client_base_url,
        port=e2e_service_ports.port(1),
    )
    try:
        async with httpx.AsyncClient(
            base_url=f"http://127.0.0.1:{gateway.port}", headers=LOCAL_TOKEN_HEADERS,
        ) as client:
            yield client
    finally:
        close_gateway_process(gateway)


@pytest.fixture(scope="module")
def e2e_model_stream_config_path(request: pytest.FixtureRequest) -> str:
    config_name = getattr(request.module, "MODEL_STREAM_CONFIG_NAME", None)
    if not isinstance(config_name, str) or not config_name:
        raise RuntimeError(
            "model stream E2E 模块必须声明非空 MODEL_STREAM_CONFIG_NAME: "
            f"{request.module.__name__}"
        )
    return str(
        Path.cwd()
        / "configs"
        / "tests"
        / "model_stream"
        / config_name
    )
