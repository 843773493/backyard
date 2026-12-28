"""工作区升级单元装配：只读预检，迁移执行仍归各数据 owner。"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from pathlib import Path

from app.core.config_migration_guard import require_settled_config_migration
from app.core.session_catalog_store import (
    SessionCatalogStore,
    catalog_database_path,
)
from app.core.session_catalog_store import (
    preview_schema_version as preview_catalog_version,
)
from app.core.update_units import UpdateRegistry, UpdateUnit
from app.core.workspace_identity import read_workspace_id
from app.services.infrastructure.agent_memory.store import (
    MEMORY_SCHEMA_VERSION,
    WORKSPACE_DATABASE,
    preview_memory_database,
)
from app.services.infrastructure.attachment_blob_catalog.directory_schema import (
    DIRECTORY_SCHEMA_VERSION,
)
from app.services.infrastructure.attachment_blob_catalog.directory_schema import (
    preview_schema_version as preview_attachment_catalog,
)
from app.services.infrastructure.compaction_policy.store import (
    COMPACTION_POLICY_SCHEMA_VERSION,
)
from app.services.infrastructure.compaction_policy.store import (
    preview_schema_version as preview_compaction_policy,
)
from app.services.infrastructure.external_resource_leases.database import (
    RESOURCE_LEDGER_SCHEMA_VERSION,
)
from app.services.infrastructure.external_resource_leases.database import (
    preview_schema_version as preview_resource_ledger,
)
from app.services.infrastructure.message_stream_index import (
    ACTIVITY_INDEX_SCHEMA_VERSION,
)
from app.services.infrastructure.provider_usage.store import (
    SCHEMA_VERSION as USAGE_SCHEMA_VERSION,
)
from app.services.infrastructure.provider_usage.store import (
    preview_schema_version as preview_usage,
)
from app.services.infrastructure.rollout_context.operations.history_schedule import (
    HISTORY_PRUNE_SCHEMA_VERSION,
    preview_history_schedule,
)
from app.services.infrastructure.workspace_files.store import (
    WORKSPACE_FILES_SCHEMA_VERSION,
)
from app.services.infrastructure.workspace_files.store import (
    preview_schema_version as preview_workspace_files,
)
from app.services.infrastructure.workspace_state_store import (
    WORKSPACE_SCHEMA_VERSION,
)
from app.services.infrastructure.workspace_state_store import (
    preview_schema_version as preview_workspace_state,
)

CONFIG_UNIT_OWNER = "workspace_config"


def _settled(preview, target: int):
    """把“无需升级”（预检返回 None）投影为当前版本，避免状态面出现空版本。"""
    return lambda: target if (version := preview()) is None else version


def preview_settled_config(config_paths: Sequence[Path]) -> str:
    """配置迁移未结清时返回 `unsettled`；与库打开前的启动屏障复用同一判定。"""
    for path in config_paths:
        try:
            require_settled_config_migration(path)
        except (RuntimeError, FileNotFoundError):
            return "unsettled"
    return "settled"


def build_workspace_update_registry(
    *, workspace_root: Path, sessions_root: Path, config_paths: Sequence[Path] = (),
    preview_message_stream_activity: Callable[[], int | None] | None = None,
) -> UpdateRegistry:
    """登记配置屏障、工作区状态库与会话目录库；依赖表达既有启动顺序。"""
    registry = UpdateRegistry()
    registry.register(UpdateUnit(
        owner_id="workspace_memory", tier="schema", resource="workspace", target=str(MEMORY_SCHEMA_VERSION),
        preview=_settled(lambda: preview_memory_database(
            workspace_root / WORKSPACE_DATABASE, "workspace", lambda: read_workspace_id(workspace_root),
        ), MEMORY_SCHEMA_VERSION),
    ))
    registry.register(UpdateUnit(
        owner_id="workspace_provider_usage", tier="schema", resource="workspace", target=str(USAGE_SCHEMA_VERSION),
        preview=_settled(lambda: preview_usage(workspace_root), USAGE_SCHEMA_VERSION),
    ))
    registry.register(UpdateUnit(
        owner_id=CONFIG_UNIT_OWNER,
        tier="schema",
        resource="workspace",
        target="settled",
        preview=lambda: preview_settled_config(config_paths),
    ))
    registry.register(UpdateUnit(
        owner_id="workspace_state",
        tier="schema",
        resource="workspace",
        target=str(WORKSPACE_SCHEMA_VERSION),
        preview=_settled(lambda: preview_workspace_state(workspace_root), WORKSPACE_SCHEMA_VERSION),
        depends_on=(CONFIG_UNIT_OWNER,),
    ))
    registry.register(UpdateUnit(
        owner_id="attachment_catalog",
        tier="schema",
        resource="workspace",
        target=str(DIRECTORY_SCHEMA_VERSION),
        preview=_settled(lambda: preview_attachment_catalog(workspace_root), DIRECTORY_SCHEMA_VERSION),
    ))
    registry.register(UpdateUnit(
        owner_id="compaction_policy",
        tier="schema",
        resource="workspace",
        target=str(COMPACTION_POLICY_SCHEMA_VERSION),
        preview=_settled(lambda: preview_compaction_policy(workspace_root), COMPACTION_POLICY_SCHEMA_VERSION),
    ))
    registry.register(UpdateUnit(
        owner_id="resource_leases",
        tier="schema",
        resource="workspace",
        target=str(RESOURCE_LEDGER_SCHEMA_VERSION),
        preview=_settled(lambda: preview_resource_ledger(workspace_root), RESOURCE_LEDGER_SCHEMA_VERSION),
    ))
    registry.register(UpdateUnit(
        owner_id="workspace_files",
        tier="schema",
        resource="workspace",
        target=str(WORKSPACE_FILES_SCHEMA_VERSION),
        preview=_settled(lambda: preview_workspace_files(workspace_root), WORKSPACE_FILES_SCHEMA_VERSION),
    ))
    registry.register(UpdateUnit(
        owner_id="session_catalog",
        tier="schema",
        resource="workspace",
        target=str(SessionCatalogStore.SCHEMA_VERSION),
        preview=_settled(lambda: preview_catalog_version(catalog_database_path(sessions_root)), SessionCatalogStore.SCHEMA_VERSION),
        depends_on=(CONFIG_UNIT_OWNER,),
    ))
    registry.register(UpdateUnit(
        owner_id="rollout_history_prune",
        tier="schema",
        resource="workspace",
        target=str(HISTORY_PRUNE_SCHEMA_VERSION),
        preview=_settled(lambda: preview_history_schedule(sessions_root), HISTORY_PRUNE_SCHEMA_VERSION),
        depends_on=(CONFIG_UNIT_OWNER,),
    ))
    if preview_message_stream_activity is not None:
        registry.register(UpdateUnit(
            owner_id="message_stream_activity",
            tier="schema",
            resource="session",
            target=str(ACTIVITY_INDEX_SCHEMA_VERSION),
            preview=_settled(preview_message_stream_activity, ACTIVITY_INDEX_SCHEMA_VERSION),
            depends_on=("session_catalog",),
        ))
    registry.validate()
    return registry
