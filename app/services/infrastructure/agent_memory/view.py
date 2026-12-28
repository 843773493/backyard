"""按真实库归属合并有界记忆，工具及 CSM 使用同一顺序与预算。"""

from dataclasses import dataclass

from app.domain.itemized.hashing import sha256_jcs
from app.schemas.internal_v2.agent_memory import MemoryTarget
from app.services.infrastructure.agent_memory.store import (
    ENTRY_BYTES,
    VIEW_BYTES,
    VIEW_LIMIT,
    AgentMemoryStore,
    MemoryView,
    PublishedMemory,
)


@dataclass(frozen=True, slots=True)
class LocatedMemory(PublishedMemory):
    target: MemoryTarget

    @property
    def identity(self) -> str:
        # 两类 ID 的格式均不含斜杠。连接是选路参数，不进入模型正文和内容修订。
        return f"{self.target.gateway_id}/{self.target.workspace_id or ''}/{self.memory_id}"


@dataclass(frozen=True, slots=True)
class CombinedMemoryView:
    revision: str
    entries: tuple[LocatedMemory, ...]
    # None 表示没有有效的个人快照。集合只包含写入回执尚未核实的旧条目身份。
    unavailable_personal: frozenset[str] | None = frozenset()


# 未绑定 Gateway 时没有权威个人快照，不能把缺少路由解释为已确认删除。
EMPTY_MEMORY_VIEW = CombinedMemoryView(sha256_jcs({}), (), unavailable_personal=None)


def combine_memory_views(
    workspace: MemoryView, workspace_target: MemoryTarget,
    personal: MemoryView | None, personal_target: MemoryTarget | None,
    *, store: AgentMemoryStore | None = None,
) -> CombinedMemoryView:
    if workspace_target.workspace_id is None:
        raise ValueError("项目记忆缺少工作区归属")
    if (personal is None) != (personal_target is None) or (personal_target and personal_target.workspace_id is not None):
        raise ValueError("个人记忆与来源不匹配")
    unavailable = None
    if personal is not None and personal_target is not None:
        visible = store.filter_personal_view(personal, personal_target) if store is not None else personal
        unavailable = frozenset(
            f"{personal_target.gateway_id}//{entry.memory_id}" for entry in personal.entries
            if entry not in visible.entries
        ) if visible is not personal else frozenset()
        personal = visible
    candidates = [
        LocatedMemory(item.memory_id, item.text, item.version, target)
        for view, target in ((workspace, workspace_target), (personal, personal_target))
        if view is not None and target is not None
        for item in view.entries
    ]
    candidates.sort(key=lambda item: (item.memory_id, item.target.audience, item.target.gateway_id))
    entries = []
    content: dict[str, str] = {}
    remaining = VIEW_BYTES
    for item in candidates[:VIEW_LIMIT]:
        size = len(item.text.encode())
        if not item.text.strip() or size > ENTRY_BYTES or item.version < 1 or item.identity in content:
            raise ValueError("记忆视图包含无效正文或重复的条目身份")
        remaining -= size + len(item.identity.encode())
        if remaining < 0:
            break
        entries.append(item)
        content[item.identity] = item.text
    return CombinedMemoryView(sha256_jcs(content), tuple(entries), unavailable)
