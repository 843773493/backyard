from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest

from app.api.node_debug import (
    get_node_debug_capabilities,
    start_node_debug,
)
from app.core.execution_identity import (
    reset_current_gateway_id,
    set_current_gateway_id,
)
from app.schemas.internal_v2.node_debug import (
    NodeDebugCapabilitiesDTO,
    NodeDebugLaunchProfileDTO,
    NodeDebugStartRequest,
    NodeDebugStateDTO,
)
from app.services.infrastructure.node_debug.service import NodeDebugService

_MAIN_THREAD_ID = "thr_00000000700070008000000000000001"


@pytest.fixture
def node_debug_service() -> MagicMock:
    service = MagicMock(spec=NodeDebugService)
    service.get_capabilities.return_value = NodeDebugCapabilitiesDTO(
        enabled=True,
        default_adapter="node_inspector",
        supported_adapters=["node_inspector"],
        launch_profiles=[
            NodeDebugLaunchProfileDTO(
                name="node-test",
                adapter="node_inspector",
                runtime="node",
                supported=True,
            )
        ],
    )
    service.start = AsyncMock(
        return_value=NodeDebugStateDTO(
            session_id="ses_test",
            thread_id=_MAIN_THREAD_ID,
            status="running",
            script_path="fixtures/debug.mjs",
            launch_profile_name="node-test",
            working_directory="fixtures",
        )
    )
    return service


@pytest.mark.asyncio
async def test_capabilities_endpoint_returns_safe_profiles(
    node_debug_service: MagicMock,
) -> None:
    response = await get_node_debug_capabilities(
        _="local-token",
        request_id="req_capabilities",
        node_debug_service=node_debug_service,
    )

    assert response.request_id == "req_capabilities"
    assert response.data is not None
    assert response.data.launch_profiles[0].name == "node-test"


@pytest.mark.asyncio
async def test_start_endpoint_forwards_profile_and_working_directory(
    node_debug_service: MagicMock,
) -> None:
    payload = NodeDebugStartRequest(
        session_id="ses_test",
        thread_id=_MAIN_THREAD_ID,
        path="fixtures/debug.mjs",
        working_directory="fixtures",
        launch_profile_name="node-test",
        args=["23"],
    )

    gateway_token = set_current_gateway_id("gateway_789f146c159aa74461af8dacca7341ca")
    try:
        response = await start_node_debug(
            payload=payload,
            _="local-token",
            request_id="req_start",
            node_debug_service=node_debug_service,
        )
    finally:
        reset_current_gateway_id(gateway_token)

    assert response.request_id == "req_start"
    node_debug_service.start.assert_awaited_once_with(
        session_id="ses_test",
        thread_id=_MAIN_THREAD_ID,
        path="fixtures/debug.mjs",
        args=["23"],
        breakpoints=[],
        launch_profile_name="node-test",
        working_directory="fixtures",
        debugger_registration_id=None,
        gateway_id="gateway_789f146c159aa74461af8dacca7341ca",
        request_id="req_start",
    )
