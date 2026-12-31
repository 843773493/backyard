"""升级单元注册表的 owner 守卫：新增迁移目录必须先决定是否接入注册表。"""

from __future__ import annotations

from pathlib import Path

from app.gateway.control.gateway_state import GatewayStateStore
from app.gateway.server.gateway_update_units import build_gateway_update_registry
from app.services.infrastructure.update_status import build_workspace_update_registry

# 已接入统一升级状态的 owner；新增登记时同步更新这两个集合。
UNIFIED_OWNERS = {
    "app/gateway/registry/migrations",
    "app/services/infrastructure/agent_memory/migrations",
    "app/gateway/secrets/migrations",
    "app/services/infrastructure/provider_usage/migrations",
    "app/gateway/control/provider_usage/migrations",
    "app/core/session_catalog_store/migrations",
    "app/gateway/control/gateway_state/migrations",
    "app/services/infrastructure/attachment_blob_catalog/migrations",
    "app/services/infrastructure/compaction_policy/migrations",
    "app/services/infrastructure/external_resource_leases/migrations",
    "app/services/infrastructure/message_stream_index/migrations",
    "app/services/infrastructure/rollout_context/operations/migrations",
    "app/services/infrastructure/workspace_files/migrations",
    "app/services/infrastructure/workspace_state_store/migrations",
}
PENDING_UNIFICATION = {
    # JSON owner 记录先由产品启动及升级预检统一停写处理。
    "app/services/business/workspace_resources/migrations",
    "app/core/session_control_communication_ledger/migrations",
    "app/core/session_control_operation_lease/migrations",
    "app/core/session_control_store/migrations",
    "app/core/session_control_thread_catalog/migrations",
    "app/core/session_control_thread_owner_binding/migrations",
    "app/services/infrastructure/config/migrations",
    "app/services/infrastructure/llm_request_logs/migrations",
    "app/services/infrastructure/rollout_context/activation/migrations",
    "app/services/infrastructure/rollout_context/fork/migrations",
    "app/services/infrastructure/rollout_context/storage/migrations",
    "app/services/infrastructure/session_trace/migrations",
}


def test_every_migration_owner_is_declared() -> None:
    # 共享 worktree 可能保留已移除迁移目录的 Python 字节码。
    discovered = {
        path.as_posix()
        for path in Path("app").rglob("migrations")
        if path.is_dir() and any(file.is_file() and "__pycache__" not in file.parts for file in path.rglob("*"))
    }
    declared = UNIFIED_OWNERS | PENDING_UNIFICATION
    assert discovered == declared, (
        "新增或移除了迁移目录，必须同步决定是否接入统一升级状态；"
        f"未登记={sorted(discovered - declared)}，已失效={sorted(declared - discovered)}"
    )


def test_declared_owners_are_actually_registered(tmp_path: Path) -> None:
    gateway_state = GatewayStateStore(path=tmp_path / "gateway.sqlite")
    try:
        gateway_registry = build_gateway_update_registry(gateway_state=gateway_state)
        gateway_owners = {unit.owner_id for unit in gateway_registry.units()}
        gateway_status = next(status for status in gateway_registry.statuses() if status.owner_id == "gateway_state")
        # 预检无需升级时按目标版本投影，避免状态面出现空版本。
        assert gateway_status.state == "current"
        assert gateway_status.current == gateway_status.target
    finally:
        gateway_state.close()
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / ".bkyd" / "sessions").mkdir(parents=True)
    workspace_registry = build_workspace_update_registry(
        workspace_root=workspace, sessions_root=workspace / ".bkyd" / "sessions",
        preview_message_stream_activity=lambda: 1,
    )
    workspace_owners = {unit.owner_id for unit in workspace_registry.units()}
    assert gateway_owners == {"personal_memory", "gateway_state", "gateway_workspace_registry", "gateway_provider_usage", "gateway_secret_vault", "runtime_diagnostics"}
    assert workspace_owners == {"workspace_memory", "workspace_provider_usage", "workspace_config", "workspace_files", "compaction_policy", "resource_leases", "attachment_catalog", "session_catalog", "workspace_state", "message_stream_activity", "rollout_history_prune"}
    activity = next(status for status in workspace_registry.statuses() if status.owner_id == "message_stream_activity")
    assert (activity.current, activity.target, activity.state) == ("1", "4", "pending")
