"""仅投影已落盘的身份回执；运行中读回执无需导入离线迁移执行器。"""

from __future__ import annotations

import json
from pathlib import Path

from app.schemas.gateway.workspaces import WorkspaceIdentityRecoveryDTO

WORKSPACE_IDENTITY_JOURNAL = ".workspace-identity-migration.json"


def read_identity_migration_object(path: Path) -> dict[str, object] | None:
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    value = json.loads(raw)
    if not isinstance(value, dict):
        raise TypeError(f"Gateway registry 必须是 JSON 对象: {path}")
    return value


def read_completed_client_recovery(*, gateway_root: Path, gateway_id: str) -> WorkspaceIdentityRecoveryDTO | None:
    """只公开该 Gateway 已提交的冻结映射，不从当前注册表猜测历史归属。"""
    root = gateway_root.expanduser().resolve()
    journal = read_identity_migration_object(root / WORKSPACE_IDENTITY_JOURNAL)
    if journal is None or journal.get("state") == "restored":
        return None
    if journal.get("gateway_root") != str(root) or journal.get("state") != "completed":
        raise ValueError("工作区身份迁移尚未完成或属于另一 Gateway 根，不能恢复客户端数据")
    recovery = WorkspaceIdentityRecoveryDTO.model_validate(journal["recovery"])
    if recovery.registry_gateway_id != gateway_id or recovery.migration_id != journal.get("migration_id"):
        raise ValueError("客户端恢复记录与已提交的 Gateway 身份迁移不一致")
    aliases = [mapping.legacy_workspace_id for mapping in recovery.mappings]
    if len(set(aliases)) != len(aliases):
        raise ValueError("客户端恢复记录包含重复旧工作区别名")
    return recovery
