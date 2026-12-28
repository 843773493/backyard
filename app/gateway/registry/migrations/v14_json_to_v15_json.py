"""只给已核验的注册表建立新登记，不为历史操作推断绑定。"""

import json
import sqlite3
from uuid import uuid4


# backyard.migrations:gateway.workspace-registry:14:15
# backyard.plan:workspace-identity
def register_migrated_connections(payload: dict[str, object]) -> dict[str, object]:
    records = payload.get("remote_gateway_connections")
    if payload.get("schema_version") != 14 or not isinstance(records, list):
        raise ValueError("工作区注册表不符合 v14 合同")
    if any(not isinstance(item, dict) or "registration_id" in item for item in records):
        raise ValueError("工作区身份迁移的连接记录异常，保留原件")
    return {**payload, "schema_version": 15, "remote_gateway_connections": [
        {**item, "registration_id": uuid4().hex} for item in records
    ]}


def publish_registered_connections(connection: sqlite3.Connection, candidate: dict[str, object]) -> None:
    """调用方持有停写锁与写事务，目标行不变，只发布元数据及对应的修订号。"""
    revision = candidate["registry_revision"]
    if type(revision) is not int or revision < 0:
        raise ValueError("Gateway 注册表修订号无效")
    updated = connection.execute(
        "UPDATE registry_meta SET revision=revision+1 WHERE registry_key='workspace' AND revision=?", (revision,),
    )
    if updated.rowcount != 1:
        raise ValueError("Gateway 注册表修订号不一致，保留原件")
    metadata = {key: value for key, value in candidate.items() if key != "targets"}
    metadata["registry_revision"] = revision + 1
    updated = connection.execute(
        "UPDATE gateway_config SET payload_json=? WHERE config_key='workspace_registry_meta'",
        (json.dumps(metadata, ensure_ascii=False),),
    )
    if updated.rowcount != 1:
        raise ValueError("Gateway 注册表缺少元数据，保留原件")
