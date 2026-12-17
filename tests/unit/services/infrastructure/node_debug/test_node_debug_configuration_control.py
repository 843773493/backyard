from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest

from app.schemas.internal_v2.node_debug import (
    NodeDebugConfigurationBreakpointDTO,
    NodeDebugConfigurationDraftRequest,
    NodeDebugConfigurationDTO,
)
from app.services.infrastructure.config_service import ConfigService
from app.services.infrastructure.external_resource_leases import (
    ExternalResourceLeaseLedger,
)
from app.services.infrastructure.node_debug.runtime_state import NodeDebugRuntime
from app.services.infrastructure.node_debug.service import NodeDebugService
from app.services.infrastructure.node_debug.session.session_store import (
    NodeDebugSessionStore,
)
from configs.installer import install_workspace_configuration
from tests.support.node_debug_dependencies import (
    TEST_THREAD_ID,
    node_debug_binding_snapshot,
    node_debug_file_paths,
    permissive_node_debug_session_admission,
)


class _SessionCatalogResolverStub:
    def __init__(self, session_root: Path) -> None:
        self._session_root = session_root

    def resolve_session_node(self, session_id: str) -> Path:
        path = self._session_root / session_id
        path.mkdir(parents=True, exist_ok=True)
        return path

    def get_node(self, node_id: str) -> object:
        raise KeyError(node_id)

    def main_thread_id(self, session_id: str) -> str:
        return TEST_THREAD_ID

    def resolve_thread_node(self, session_id: str, thread_id: str) -> Path:
        path = self._session_root / session_id / "threads" / thread_id
        path.mkdir(parents=True, exist_ok=True)
        return path


def _service(tmp_path: Path) -> NodeDebugService:
    workspace_root = tmp_path / "workspace"
    workspace_root.mkdir(exist_ok=True)
    install_workspace_configuration(workspace_root=workspace_root)
    (workspace_root / "entry.mjs").write_text(
        "const value = 1;\nconsole.log(value);\nexport {};\n",
        encoding="utf-8",
    )
    return NodeDebugService(
        workspace_root=workspace_root,
        file_paths=node_debug_file_paths(workspace_root),
        config_service=ConfigService(workspace_root=workspace_root),
        session_store=NodeDebugSessionStore(
            _SessionCatalogResolverStub(tmp_path / "sessions"),
            workspace_debug_directory=workspace_root / ".boxteam/debug/node",
        ),
        session_admission=permissive_node_debug_session_admission(),
        external_resource_leases=ExternalResourceLeaseLedger(),
    )


def _portable_configuration(name: str = "可导入方案") -> NodeDebugConfigurationDTO:
    now = datetime.now(UTC)
    return NodeDebugConfigurationDTO(
        configuration_id="dbgcfg_" + "a" * 32,
        name=name,
        script_path="entry.mjs",
        breakpoints=[
            NodeDebugConfigurationBreakpointDTO(
                breakpoint_id="node-bp-imported",
                path="entry.mjs",
                line=1,
                original_line=1,
                created_at=now,
            )
        ],
        created_at=now,
        updated_at=now,
    )


@pytest.mark.asyncio
async def test_shared_configuration_edit_does_not_replace_run_and_delete_requires_exit(tmp_path: Path) -> None:
    service = _service(tmp_path)
    imported = service.import_workspace_configuration(_portable_configuration())
    assert imported.breakpoints[0].path == "entry.mjs"
    runtime = NodeDebugRuntime(
        session_id=None, thread_id=None, configuration_id=imported.configuration_id,
        debugger_binding=node_debug_binding_snapshot(), workspace_root=service._workspace_root,
        script_path=service._workspace_root / "entry.mjs", relative_script_path="entry.mjs",
        status="running",
    )
    service._runtimes[runtime.owner] = runtime
    edited = await service.update_workspace_configuration(
        imported.configuration_id, NodeDebugConfigurationDraftRequest(name="运行时改名", script_path="entry.mjs"),
        imported.revision,
    )
    assert edited.breakpoints == imported.breakpoints
    assert service._runtimes[runtime.owner] is runtime
    with pytest.raises(RuntimeError, match="调试运行尚未结清"):
        await service.delete_workspace_configuration(edited.configuration_id, edited.revision)
    runtime.target_exited = True
    assert await service.delete_workspace_configuration(edited.configuration_id, edited.revision) == edited
    assert service.list_workspace_configurations() == []
