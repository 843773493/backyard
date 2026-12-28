"""Gateway 进程内登记的升级单元；只做只读预检，执行仍归各数据 owner。"""

from __future__ import annotations

from app.core.path_utils import get_backyard_home
from app.core.sqlite_state import SQLiteStateDatabase
from app.core.update_units import UpdateRegistry, UpdateUnit
from app.gateway.control.gateway_state import GatewayStateStore
from app.gateway.control.gateway_state._schema import _GATEWAY_MIGRATIONS
from app.gateway.control.provider_usage import MIGRATIONS, usage_path
from app.gateway.credentials import load_or_create_gateway_id
from app.gateway.registry import REGISTRY_SCHEMA_VERSION
from app.gateway.runtime.diagnostic_history import HISTORY_MIGRATIONS, history_path
from app.gateway.secrets.migrations.v1_json_to_v2_json import secret_vault_version
from app.gateway.secrets.vault import VAULT_FORMAT_VERSION
from app.services.infrastructure.agent_memory.store import (
    MEMORY_SCHEMA_VERSION,
    PERSONAL_DATABASE,
    preview_memory_database,
)


def build_gateway_update_registry(*, gateway_state: GatewayStateStore) -> UpdateRegistry:
    """登记 Gateway 自身状态库；工作区单元由各自 Backend 声明后汇总。"""
    target = len(_GATEWAY_MIGRATIONS)

    def preview() -> int:
        # 预检返回 None 表示无需升级；投影为目标版本，状态面不出现空版本。
        current = SQLiteStateDatabase.preview_upgrade(gateway_state.path, _GATEWAY_MIGRATIONS)
        return target if current is None else current

    registry = UpdateRegistry()
    registry.register(UpdateUnit(
        owner_id="gateway_state",
        tier="schema",
        resource="gateway",
        target=str(target),
        preview=preview,
    ))
    registry.register(UpdateUnit(
        owner_id="gateway_workspace_registry", tier="schema", resource="gateway",
        target=str(REGISTRY_SCHEMA_VERSION), depends_on=("gateway_state",),
        preview=lambda: _registry_version(gateway_state),
    ))
    registry.register(UpdateUnit(
        owner_id="gateway_secret_vault",
        tier="schema",
        resource="gateway",
        target=str(VAULT_FORMAT_VERSION),
        preview=lambda: secret_vault_version(gateway_state.path.parent),
    ))
    registry.register(UpdateUnit(
        owner_id="gateway_provider_usage",
        tier="schema",
        resource="gateway",
        target=str(len(MIGRATIONS)),
        preview=lambda: SQLiteStateDatabase.preview_upgrade(usage_path(), MIGRATIONS) or len(MIGRATIONS),
    ))
    registry.register(UpdateUnit(
        owner_id="runtime_diagnostics", tier="schema", resource="gateway",
        target=str(len(HISTORY_MIGRATIONS)),
        preview=lambda: SQLiteStateDatabase.preview_upgrade(history_path(get_backyard_home()), HISTORY_MIGRATIONS)
        or len(HISTORY_MIGRATIONS),
    ))
    registry.register(UpdateUnit(
        owner_id="personal_memory", tier="schema", resource="gateway", target=str(MEMORY_SCHEMA_VERSION),
        preview=lambda: preview_memory_database(
            get_backyard_home() / PERSONAL_DATABASE, "home",
            lambda: load_or_create_gateway_id(gateway_state.path.parent / "identity.json", read_only=True),
        ) or MEMORY_SCHEMA_VERSION,
    ))
    registry.validate()
    return registry


def _registry_version(gateway_state: GatewayStateStore) -> int | None:
    metadata = gateway_state.get_config("workspace_registry_meta")
    if metadata is None:
        return None
    version = metadata.payload["schema_version"]
    if type(version) is not int or version < 1:
        raise ValueError("Gateway registry schema_version 必须是正整数")
    return version
