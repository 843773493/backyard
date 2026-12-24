"""一次性移除具备等价 FIFO 行为的持久任务动作字段。"""

import sqlite3


def require_equivalent_task_actions(connection: sqlite3.Connection) -> None:
    # TODO：在最早支持来源越过 v34 后随其余历史迁移退役。
    conflict = connection.execute(
        "SELECT task_id,definition_revision FROM persistent_task_definitions "
        "WHERE json_type(configuration_json,'$.action.queue_dispatch_policy') IS NOT NULL AND "
        "json_extract(configuration_json,'$.action.queue_dispatch_policy') IS NOT 'after_execution' LIMIT 1",
    ).fetchone()
    if conflict is not None:
        task_id, revision = conflict
        raise RuntimeError(f"持久任务动作仍使用旧投递策略，保留原件: task_id={task_id}, definition_revision={revision}")


def migrate(connection: sqlite3.Connection) -> None:
    require_equivalent_task_actions(connection)
    connection.execute(
        "UPDATE persistent_task_definitions SET configuration_json="
        "json_remove(configuration_json,'$.action.queue_dispatch_policy') "
        "WHERE json_extract(configuration_json,'$.action.queue_dispatch_policy')='after_execution'",
    )
