"""转换已发布的 Terminal／Browser owner JSON v1，保留原有身份和备份。"""

import json
from pathlib import Path

from pydantic_core import to_json

from app.abstractions.workspace_resources import ResourceKind
from app.core.filesystem import atomic_write, native_io_path
from app.core.sqlite_state import SQLiteProcessOwnership
from app.core.workspace_identity import read_workspace_id
from app.services.business.workspace_resources.records import (
    RESOURCE_RECORD_SCHEMA_VERSION,
    decode_resource_records,
)

# TODO：支持窗口不再包含 1.0.36 且没有更早支持版本依赖此转换时移除。
INSIDERS_136 = "ada300916db8071043d31eb1dda81ee9fb079ee4"


# backyard.migrations:workspace.resource_records:1:2
# backyard.plan:workspace-resource-records
# backyard.source:INSIDERS_136
def upgrade_resource_records(workspace_root: Path, *, preview: bool) -> tuple[Path, ...]:
    def prepare() -> list[tuple[Path, Path, bytes, bytes]]:
        changes = []
        kinds: tuple[ResourceKind, ...] = ("terminal", "browser")
        for kind in kinds:
            path = native_io_path(workspace_root / ".bkyd" / f"{kind}-resources.json")
            if not path.exists():
                continue
            original = path.read_bytes()
            payload = json.loads(original)
            if not isinstance(payload, dict) or type(payload.get("schema_version")) is not int:
                raise ValueError(f"资源 owner 记录格式未知，保留原件: {path}")
            version = payload["schema_version"]
            if version == RESOURCE_RECORD_SCHEMA_VERSION:
                continue
            workspace_id = read_workspace_id(workspace_root)
            if (version != 1 or payload.keys() != {"schema_version", "workspace_id", "records"}
                    or payload["workspace_id"] != workspace_id or not isinstance(payload["records"], list)):
                raise ValueError(f"资源 owner 记录来源不受支持，保留原件: {path}")
            for record in payload["records"]:
                if not isinstance(record, dict):
                    raise TypeError(f"资源 owner 记录形状未知，保留原件: {path}")
                receipts = record.pop("fork_attachments", {})
                if not isinstance(receipts, dict) or any(
                    not isinstance(receipt, dict) or receipt.get("state") not in {"committed", "rejected"}
                    for receipt in receipts.values()
                ):
                    raise ValueError(f"资源 owner 存在未结算的 Fork 关联回执，保留原件: {path}")
                record.pop("thread_associations", None)
                record.pop("unattached_since", None)
                if "creator_kind" in record or "command_source" in record:
                    raise ValueError(f"资源 owner 旧记录含未知身份字段，保留原件: {path}")
                if kind == "browser" and record.get("browser_profile") is None:
                    # 沿用 v1 对资料类型的解释。来源 Thread 无法证明实际创建者。
                    record["browser_profile"] = "persistent" if record.get("source_thread") is None else "isolated"
            payload["schema_version"] = RESOURCE_RECORD_SCHEMA_VERSION
            candidate = decode_resource_records(payload, workspace_id, kind)
            payload["records"] = list(candidate.values())
            backup = path.with_name(f"{path.name}.v1.bak")
            if backup.exists() and backup.read_bytes() != original:
                raise ValueError(f"资源 owner 原始备份与来源不同，拒绝覆盖: {backup}")
            changes.append((path, backup, original, to_json(payload)))
        return changes

    changes = prepare()
    if not changes or preview:
        return tuple(path for path, _, _, _ in changes)
    ownership = SQLiteProcessOwnership(workspace_root / ".bkyd/state/workspace.sqlite")
    ownership.acquire()
    try:
        changes = prepare()
        for path, backup, original, candidate in changes:
            if not backup.exists():
                atomic_write(backup, original, exclusive=True)
            atomic_write(path, candidate, retry_windows_replace=True)
    finally:
        ownership.release()
    return tuple(path for path, _, _, _ in changes)
