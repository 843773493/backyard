"""连接操作复用唯一 WorkspaceStateStore，不创建另一份数据库或队列。"""

from __future__ import annotations

import time
from collections.abc import Iterable
from contextlib import closing

from app.schemas.internal_v2.mcp import McpConnectionOperationDTO
from app.services.infrastructure.workspace_state_store import WorkspaceStateStore


class McpConnectionOperationStore:
    def __init__(self, store: WorkspaceStateStore) -> None:
        self._store = store

    def get(self, operation_id: str) -> McpConnectionOperationDTO:
        with closing(self._store.connection()) as connection:
            row = connection.execute("SELECT o.* FROM mcp_connection_operations o JOIN mcp_connection_operation_aliases a USING (operation_id) WHERE a.intent_id = ?", (operation_id,)).fetchone()
        if row is None:
            raise LookupError("MCP 连接操作不存在")
        return self._operation(dict(row))

    @staticmethod
    def _operation(row: dict[str, object]) -> McpConnectionOperationDTO:
        return McpConnectionOperationDTO.model_validate({key: value for key, value in row.items() if key != "configuration_ref"})

    def configuration_ref(self, operation_id: str) -> str:
        with closing(self._store.connection()) as connection:
            row = connection.execute("SELECT o.configuration_ref FROM mcp_connection_operations o JOIN mcp_connection_operation_aliases a USING (operation_id) WHERE a.intent_id = ?", (operation_id,)).fetchone()
        if row is None:
            raise LookupError("MCP 连接操作不存在")
        return str(row[0])

    def continuation_operation(self, operation_id: str) -> tuple[McpConnectionOperationDTO, str, bool]:
        """读取原操作及其后的断开事实，同配置重连也不能恢复旧继续意图。"""
        with closing(self._store.connection()) as connection:
            row = connection.execute(
                "SELECT original.*, EXISTS (SELECT 1 FROM mcp_connection_operations AS later "
                "WHERE later.connection_id=original.connection_id AND later.rowid>original.rowid "
                "AND later.action='disconnect' AND later.status='succeeded') AS subsequently_disconnected "
                "FROM mcp_connection_operations AS original "
                "JOIN mcp_connection_operation_aliases AS alias USING (operation_id) WHERE alias.intent_id=?",
                (operation_id,),
            ).fetchone()
        if row is None:
            raise LookupError("MCP 连接操作不存在")
        values = dict(row)
        disconnected = bool(values.pop("subsequently_disconnected"))
        return self._operation(values), row["configuration_ref"], disconnected

    def active(self) -> tuple[McpConnectionOperationDTO, ...]:
        with closing(self._store.connection()) as connection:
            rows = connection.execute("SELECT * FROM mcp_connection_operations WHERE status IN ('pending', 'waiting_user', 'verifying') ORDER BY created_at").fetchall()
        return tuple(self._operation(dict(row)) for row in rows)

    def latest(self, connection_ids: Iterable[str]) -> list[McpConnectionOperationDTO]:
        """仅查可见连接原账本最后受理的行，点查与每连接历史长度无关。"""
        with closing(self._store.connection()) as connection:
            return [
                self._operation(dict(row))
                for connection_id in connection_ids
                if (row := connection.execute(
                    "SELECT * FROM mcp_connection_operations WHERE connection_id = ? ORDER BY rowid DESC LIMIT 1",
                    (connection_id,),
                ).fetchone()) is not None
            ]

    def begin(self, *, operation_id: str, connection_id: str, server_id: str, action: str,
              configuration_ref: str, deadline: float) -> tuple[McpConnectionOperationDTO, bool]:
        """同一意图重放返回原操作；同连接同时 connect 加入原有效操作。"""
        now = time.time()
        with closing(self._store.connection()) as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                row = connection.execute("SELECT o.* FROM mcp_connection_operations o JOIN mcp_connection_operation_aliases a USING (operation_id) WHERE a.intent_id = ?", (operation_id,)).fetchone()
                if row is not None:
                    operation = self._operation(dict(row))
                    if (operation.connection_id, operation.server_id, operation.action) != (connection_id, server_id, action):
                        raise ValueError("MCP operation_id 已被不同连接意图使用")
                    connection.commit()
                    return operation, False
                row = connection.execute("SELECT * FROM mcp_connection_operations WHERE connection_id = ? AND status IN ('pending', 'waiting_user', 'verifying')", (connection_id,)).fetchone()
                if row is not None:
                    operation = self._operation(dict(row))
                    if action != operation.action:
                        raise RuntimeError("MCP 连接已有进行中的相反操作")
                    if row["configuration_ref"] != configuration_ref:
                        raise RuntimeError("MCP 在途连接的配置或 Gateway 路由不同")
                    connection.execute("INSERT INTO mcp_connection_operation_aliases VALUES (?, ?)", (operation_id, operation.operation_id))
                    connection.commit()
                    return operation, False
                connection.execute(
                    "INSERT INTO mcp_connection_operations (operation_id, connection_id, server_id, action, configuration_ref, status, stage, created_at, deadline, updated_at, error_code) VALUES (?, ?, ?, ?, ?, 'pending', 'queued', ?, ?, ?, NULL)",
                    (operation_id, connection_id, server_id, action, configuration_ref, now, deadline, now),
                )
                connection.execute("INSERT INTO mcp_connection_operation_aliases VALUES (?, ?)", (operation_id, operation_id))
                connection.commit()
            except Exception:
                connection.rollback()
                raise
        return self.get(operation_id), True

    def advance(self, operation_id: str, *, status: str, stage: str, error_code: str | None = None, error_message: str | None = None) -> McpConnectionOperationDTO:
        """终态不可被晚回调改写；真实目录提交前的资格由同一行核实。"""
        with closing(self._store.connection()) as connection:
            connection.execute(
                "UPDATE mcp_connection_operations SET status = ?, stage = ?, error_code = ?, error_message = ?, updated_at = ? "
                "WHERE operation_id = ? AND status IN ('pending', 'waiting_user', 'verifying')",
                (status, stage, error_code, error_message, time.time(), operation_id),
            )
        return self.get(operation_id)

    def record_cleanup_failure(
        self, operation_id: str, error_code: str, *, error_message: str | None = None,
    ) -> McpConnectionOperationDTO:
        """取消／过期不恢复准入；清理失败作为同一终态的诊断补全。"""
        with closing(self._store.connection()) as connection:
            connection.execute(
                "UPDATE mcp_connection_operations SET stage = 'cleanup', error_code = ?, error_message = ?, updated_at = ? "
                "WHERE operation_id = ? AND status IN ('cancelled', 'expired')",
                (error_code, error_message, time.time(), operation_id),
            )
        return self.get(operation_id)
