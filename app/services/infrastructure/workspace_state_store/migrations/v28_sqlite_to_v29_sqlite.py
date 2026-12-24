"""回填当前任务定义的会话索引；原任务、运行和 Goal 不改写。"""

from __future__ import annotations

import sqlite3

from app.core.sqlite_state import _execute_migration_sql, load_sql
from app.schemas.internal_v2.persistent_task import PersistentTaskConfigurationDTO
from app.services.infrastructure.persistent_tasks.associations import (
    set_configuration_sessions,
)


def migrate(connection: sqlite3.Connection) -> None:
    _execute_migration_sql(connection, load_sql(__package__, "v28_sqlite_to_v29_sqlite.sql"))
    for task_id, workspace_id, configuration in connection.execute(
        "SELECT t.task_id,t.workspace_id,json_remove(d.configuration_json,'$.action.queue_dispatch_policy') "
        "FROM persistent_tasks t "
        "JOIN persistent_task_definitions d USING (task_id,definition_revision) "
        "WHERE t.application_type='automation' AND t.retired_at IS NULL"
    ):
        set_configuration_sessions(
            connection, task_id, PersistentTaskConfigurationDTO.model_validate_json(configuration), workspace_id,
        )
