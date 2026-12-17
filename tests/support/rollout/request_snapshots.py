"""观察测试中仍可精确恢复的模型请求。"""

from app.domain.itemized.assembly_snapshot import ContextAssemblySnapshot
from app.services.infrastructure.rollout_context.store import RolloutContextStore


def read_retained_request_snapshots(
    store: RolloutContextStore,
    session_id: str,
    thread_id: str,
    *,
    turn_id: str | None = None,
    checkpoint_ns: str = "",
) -> tuple[ContextAssemblySnapshot, ...]:
    """在同一只读快照中按封存顺序读取仍保留正文的请求。"""
    query = (
        "SELECT assembly_id FROM context_assemblies "
        "WHERE status IN ('sealed','terminal') AND replay_retired_at IS NULL"
    )
    params: tuple[str, ...] = ()
    if turn_id is not None:
        query += " AND turn_id = ?"
        params = (turn_id,)
    with store.storage.open_read_snapshot(session_id, thread_id, checkpoint_ns) as snapshot:
        connection = snapshot.connection
        return tuple(
            store.assemblies._read_context_assembly_connection(
                connection, session_id, thread_id, assembly_id=assembly_id,
                checkpoint_ns=checkpoint_ns,
            )[0]
            for assembly_id, in connection.execute(query + " ORDER BY rowid", params)
        )
