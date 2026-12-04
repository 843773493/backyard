"""从原不可变定义和已生成输出派生会话查找索引。"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterable

from app.core.resource_uri import parse_session_thread_uri
from app.schemas.internal_v2.persistent_task import (
    PersistentTaskConfigurationDTO,
    SessionGenerationActionDTO,
)


def configuration_sessions(configuration: PersistentTaskConfigurationDTO, workspace_id: str) -> set[str]:
    sessions: set[str] = set()
    uris = [configuration.trigger.source_uri]
    if configuration.condition.model is not None:
        uris.append(configuration.condition.model.thread_uri)
    action = configuration.action
    if isinstance(action, SessionGenerationActionDTO):
        source = action.generation.context_source
        target = action.generation.session_strategy.target
        sessions.update(reference.session_id for reference in (source, target)
                        if reference is not None and reference.workspace_id == workspace_id
                        and reference.session_id is not None)
    else:
        uris.append(action.target_uri)
    for uri in uris:
        if uri is not None:
            resource, session_id, _ = parse_session_thread_uri(uri)
            if resource.scope_id == workspace_id:
                sessions.add(session_id)
    return sessions


def set_configuration_sessions(
    connection: sqlite3.Connection, task_id: str, configuration: PersistentTaskConfigurationDTO, workspace_id: str,
) -> None:
    connection.execute(
        "DELETE FROM persistent_task_sessions WHERE task_id=? AND source='configuration'", (task_id,),
    )
    connection.executemany(
        "INSERT INTO persistent_task_sessions VALUES (?,?,'configuration')",
        ((session, task_id) for session in configuration_sessions(configuration, workspace_id)),
    )


def add_generation_sessions(
    connection: sqlite3.Connection, task_id: str, sessions: Iterable[str],
) -> bool:
    return connection.executemany(
        "INSERT INTO persistent_task_sessions VALUES (?,?,'generation') ON CONFLICT DO NOTHING",
        ((session, task_id) for session in sessions),
    ).rowcount > 0
