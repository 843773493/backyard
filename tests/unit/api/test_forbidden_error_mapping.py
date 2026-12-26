"""验证路径保护错误在 API 边界返回 403。"""

from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, Mock

import pytest
from fastapi import HTTPException, Request

from app.api import workspace as workspace_api
from app.api.errors import client_error_message, forbidden_http_error

_THREAD_ID = "thr_00000000700070008000000000000001"

from app.api.node_debug import (
    apply_node_debug_action,
    create_workspace_debug_configuration,
    get_workspace_debug_configuration,
    start_node_debug,
)
from app.core.exceptions import ForbiddenError
from app.core.execution_identity import reset_current_gateway_id, set_current_gateway_id
from app.core.resource_uri import file_uri_child, resource_display_uri
from app.schemas.internal_v2.node_debug import (
    NodeDebugConfigurationDraftRequest,
    NodeDebugSetBreakpointActionRequest,
    NodeDebugSetBreakpointParams,
    NodeDebugStartRequest,
)
from app.schemas.internal_v2.workspace import WorkspaceFileCreateRequest
from app.schemas.internal_v2.workspace_file_operations import (
    WorkspaceFileMutationIntentDTO,
)
from app.services.infrastructure.config_service import ConfigService
from app.services.infrastructure.workspace_service import WorkspaceService

_TRAVERSAL = "../../../../etc/passwd"


@pytest.fixture(autouse=True)
def gateway_identity():
    token = set_current_gateway_id("gateway_6c8b2f9317a5a2c6c4569958b1e23d84")
    try:
        yield
    finally:
        reset_current_gateway_id(token)


def _workspace_config_service_mock() -> Mock:
    config_service = Mock(spec=ConfigService)
    config_service.get_workspace_file_default_limit.return_value = 500
    config_service.get_workspace_preview_max_bytes.return_value = 1024 * 1024
    config_service.get_workspace_preview_binary_sample_bytes.return_value = 8192
    return config_service


@pytest.fixture
def workspace_root(tmp_path: Path) -> Path:
    root = tmp_path / "workspace"
    root.mkdir()
    (root / "real.txt").write_text("hello\n", encoding="utf-8")
    return root


@pytest.fixture
async def workspace_service(workspace_root: Path):
    service = WorkspaceService(
        config_service=_workspace_config_service_mock(),
        workspace_root=workspace_root,
    )
    await service.start()
    yield service
    await service.stop()
    service.close()


# --- 映射层单元：ForbiddenError -> 403 + 消息本体 -----------------------------


def test_forbidden_http_error_maps_to_403_without_dict_repr() -> None:
    error = ForbiddenError("Path traversal detected")

    mapped = forbidden_http_error(error)

    assert mapped.status_code == 403
    assert mapped.detail == "Path traversal detected"
    assert "{" not in str(mapped.detail)
    assert "403000" not in str(mapped.detail)
    assert "500" not in str(mapped.detail)


def test_client_error_message_extracts_forbidden_message_body() -> None:
    error = ForbiddenError("Path traversal detected")

    assert client_error_message(error) == "Path traversal detected"
    assert str(error) == "Path traversal detected"


# --- node_debug：9 处入口 ---------------------------------------------------


def _node_debug_service_raising(error: Exception) -> MagicMock:
    service = MagicMock()
    service.create_workspace_configuration = Mock(side_effect=error)
    service.get_workspace_configuration = Mock(side_effect=error)
    service.start = AsyncMock(side_effect=error)
    service.apply_action = AsyncMock(side_effect=error)
    return service


@pytest.mark.asyncio
async def test_node_debug_create_configuration_traversal_is_403() -> None:
    service = _node_debug_service_raising(ForbiddenError("Path traversal detected"))

    with pytest.raises(HTTPException) as raised:
        await create_workspace_debug_configuration(
            payload=NodeDebugConfigurationDraftRequest(
                name="t",
                script_path=_TRAVERSAL,
            ),
            _="local", request_id="req", service=service,
        )

    assert raised.value.status_code == 403
    assert raised.value.detail == "Path traversal detected"


@pytest.mark.asyncio
async def test_node_debug_get_configuration_traversal_is_403() -> None:
    service = _node_debug_service_raising(ForbiddenError("Path traversal detected"))

    with pytest.raises(HTTPException) as raised:
        await get_workspace_debug_configuration(
            configuration_id="dbgcfg_x",
            _="local", request_id="req", service=service,
        )

    assert raised.value.status_code == 403
    assert raised.value.detail == "Path traversal detected"


@pytest.mark.asyncio
async def test_node_debug_start_traversal_is_403() -> None:
    service = _node_debug_service_raising(ForbiddenError("Path traversal detected"))

    with pytest.raises(HTTPException) as raised:
        await start_node_debug(
            payload=NodeDebugStartRequest(
                session_id="ses_x", thread_id=_THREAD_ID, path=_TRAVERSAL,
            ),
            _="local", request_id="req", node_debug_service=service,
        )

    assert raised.value.status_code == 403
    assert raised.value.detail == "Path traversal detected"


@pytest.mark.asyncio
async def test_node_debug_action_traversal_is_403() -> None:
    service = _node_debug_service_raising(ForbiddenError("Path traversal detected"))

    with pytest.raises(HTTPException) as raised:
        await apply_node_debug_action(
            payload=NodeDebugSetBreakpointActionRequest(
                session_id="ses_x", thread_id=_THREAD_ID, action="set_breakpoint",
                params=NodeDebugSetBreakpointParams(path=_TRAVERSAL, line=1),
            ),
            _="local", request_id="req", node_debug_service=service,
        )

    assert raised.value.status_code == 403
    assert raised.value.detail == "Path traversal detected"


# --- workspace：符号链接逃逸（真实 WorkspaceService） ------------------------


def _make_escape_link(workspace_root: Path) -> None:
    link = workspace_root / "escape_link"
    if not link.is_symlink():
        link.symlink_to("/etc/passwd")


@pytest.mark.asyncio
async def test_workspace_file_content_symlink_escape_is_403_without_repr(
    workspace_root: Path,
    workspace_service: WorkspaceService,
) -> None:
    _make_escape_link(workspace_root)

    with pytest.raises(HTTPException) as raised:
        await workspace_api.get_workspace_file_content(
            path="escape_link", scope="workspace",
            _="local", request_id="req", workspace_service=workspace_service,
        )

    assert raised.value.status_code == 403
    assert raised.value.detail == "文件路径超出当前目标目录的访问能力"


@pytest.mark.asyncio
async def test_workspace_file_raw_symlink_escape_is_403_without_repr(
    workspace_root: Path,
    workspace_service: WorkspaceService,
) -> None:
    _make_escape_link(workspace_root)

    with pytest.raises(HTTPException) as raised:
        await workspace_api.get_workspace_raw_file(
            request=Request({"type": "http", "method": "GET"}),
            path="escape_link", scope="workspace",
            _="local", workspace_service=workspace_service,
        )

    assert raised.value.status_code == 403
    assert raised.value.detail == "文件路径超出当前目标目录的访问能力"


@pytest.mark.asyncio
async def test_workspace_list_files_symlink_escape_is_403(
    workspace_root: Path,
    workspace_service: WorkspaceService,
) -> None:
    link = workspace_root / "escape_dir"
    if not link.is_symlink():
        link.symlink_to("/etc")

    with pytest.raises(HTTPException) as raised:
        await workspace_api.list_workspace_files(
            path="escape_dir", scope="workspace", limit=None, cursor=None,
            _="local", request_id="req", workspace_service=workspace_service,
        )

    assert raised.value.status_code == 403
    assert raised.value.detail == "文件路径超出当前目标目录的访问能力"


@pytest.mark.asyncio
async def test_workspace_create_entry_symlink_escape_is_403(
    workspace_root: Path,
    workspace_service: WorkspaceService,
) -> None:
    link = workspace_root / "escape_dir"
    if not link.is_symlink():
        link.symlink_to("/etc")

    root_uri = resource_display_uri(scope="workspace", scope_id=workspace_service.workspace_id,
                                    kind="files", tail_segments=("root",))
    with pytest.raises(HTTPException) as raised:
        await workspace_api.create_workspace_file_entry(
            payload=WorkspaceFileCreateRequest(name="a", kind="file", intent=WorkspaceFileMutationIntentDTO(
                client_operation_id="op_00000000000040008000000000000002", client_sequence=1,
                expected_directory_revision=1,
                directory_key={"workspace_id": workspace_service.workspace_id, "scope": "workspace",
                               "root": root_uri, "path": file_uri_child(root_uri, "escape_dir")},
            )),
            path="escape_dir", scope="workspace",
            _="local", request_id="req", workspace_service=workspace_service,
        )

    assert raised.value.status_code == 403
    assert raised.value.detail == "文件路径超出当前目标目录的访问能力"
