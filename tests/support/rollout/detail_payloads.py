"""在隔离测试库中观察或损坏已登记的 detail 正文。"""

import sqlite3
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path

from app.core.path_utils import get_session_path_resolver
from app.core.sqlite_state import sqlite_file_uri
from app.domain.itemized.identity.detail_ref import DetailRef
from app.services.infrastructure.rollout_context.assembly.detail_identity import (
    detail_ref_key,
)
from app.services.infrastructure.rollout_context.runtime.detail_store import (
    ContextPlanDetailStore,
)
from app.services.infrastructure.rollout_context.store import RolloutContextStore


@dataclass(frozen=True)
class DetailPayload:
    node: Path
    ref: DetailRef

    @classmethod
    def for_owner(cls, store: ContextPlanDetailStore, ref: DetailRef):
        node = get_session_path_resolver(store.sessions_dir).resolve_thread_node(
            ref.session_id, ref.thread_id,
        )
        return cls(node, ref)

    def _select(self) -> bytes | None:
        index = self.node / "rollout/index.sqlite"
        with closing(sqlite3.connect(sqlite_file_uri(index) + "?mode=ro", uri=True)) as connection:
            row = connection.execute(
                "SELECT payload FROM context_plan_details WHERE detail_ref=?", (detail_ref_key(self.ref),),
            ).fetchone()
        return None if row is None else row[0]

    def read(self) -> bytes:
        raw = self._select()
        assert isinstance(raw, bytes)
        return raw

    def exists(self) -> bool:
        return self._select() is not None

    def replace(self, raw: bytes | None) -> None:
        with closing(sqlite3.connect(self.node / "rollout/index.sqlite")) as connection, connection:
            result = connection.execute(
                "UPDATE context_plan_details SET payload=? WHERE detail_ref=?", (raw, detail_ref_key(self.ref)),
            )
            assert result.rowcount == 1


def register_detail(store: ContextPlanDetailStore, **kwargs):
    prepared = store.prepare(**kwargs)
    RolloutContextStore(store.sessions_dir).assemblies.register_context_plan_details((prepared,))
    return prepared.record
