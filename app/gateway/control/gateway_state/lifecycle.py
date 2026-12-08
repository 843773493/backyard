"""Gateway 全局状态库的 legacy 秘密迁移垂直链路。

承载 legacy ``gateway_config`` KV 行与来源层中秘密引用的迁移；
连接生命周期与 KV 读写方法保留在 facade ``__init__.py``。

错误分类沿用 gateway_state 约定：``ValueError`` 输入形态非法、
``ConfigConflictError`` CAS/并发冲突、``RuntimeError`` 事务后读取失败。
"""

from __future__ import annotations

import json

from app.core.sqlite_state import utc_now_text
from app.services.infrastructure.config.state import (
    dump_json,
    migrate_legacy_secret_payload,
)


class GatewayLifecycleMixin:
    """legacy 秘密迁移方法族（唯一实现点）。"""

    def migrate_legacy_config_secrets(self, config_key: str) -> tuple[str, ...]:
        """升级旧 Gateway 配置表和 source layer 中的秘密引用。

        字面量 key 保留原文（已受支持）；只有旧版本写入的不可逆
        ``literal-sha256:`` 摘要才会被记为阻断路径。
        """

        connection = self._database.connection()
        blocked: set[str] = set()
        try:
            connection.execute("BEGIN IMMEDIATE")
            legacy_row = connection.execute(
                "SELECT payload_json FROM gateway_config WHERE config_key = ?",
                (config_key,),
            ).fetchone()
            if legacy_row is not None:
                migrated, paths = migrate_legacy_secret_payload(
                    json.loads(str(legacy_row[0]))
                )
                blocked.update(paths)
                connection.execute(
                    "UPDATE gateway_config SET payload_json = ?, updated_at = ? WHERE config_key = ?",
                    (dump_json(migrated), utc_now_text(), config_key),
                )
            source_row = connection.execute(
                """
                SELECT payload_json, previous_payload_json
                FROM config_source_layers WHERE config_key = ?
                """,
                (config_key,),
            ).fetchone()
            if source_row is not None:
                migrated_payload = None
                migrated_previous = None
                if source_row[0] is not None:
                    migrated_payload, paths = migrate_legacy_secret_payload(
                        json.loads(str(source_row[0]))
                    )
                    blocked.update(paths)
                if source_row[1] is not None:
                    migrated_previous, paths = migrate_legacy_secret_payload(
                        json.loads(str(source_row[1]))
                    )
                    blocked.update(paths)
                connection.execute(
                    """
                    UPDATE config_source_layers
                    SET payload_json = ?, previous_payload_json = ?, updated_at = ?
                    WHERE config_key = ?
                    """,
                    (
                        dump_json(migrated_payload)
                        if migrated_payload is not None
                        else None,
                        dump_json(migrated_previous)
                        if migrated_previous is not None
                        else None,
                        utc_now_text(),
                        config_key,
                    ),
                )
            connection.execute("COMMIT")
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()
        return tuple(sorted(blocked))
