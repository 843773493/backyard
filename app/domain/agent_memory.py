"""稳定记忆来源及已核验的派生条目。"""

from dataclasses import dataclass

from app.domain.itemized.hashing import sha256_jcs


@dataclass(frozen=True, slots=True)
class MemorySource:
    gateway_id: str
    workspace_id: str
    session_id: str
    thread_id: str

    @property
    def scope(self) -> tuple[str, str, str, str]:
        return self.gateway_id, self.workspace_id, self.session_id, self.thread_id

    @property
    def identity(self) -> str:
        return sha256_jcs(self.scope)


@dataclass(frozen=True, slots=True)
class HistoryMemory:
    source: MemorySource
    connection_id: str | None
    boundary: str
    text: str
