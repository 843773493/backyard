"""真实 plan 创建、修订和封存事实的只读结果。"""

from __future__ import annotations

from dataclasses import dataclass, field

from app.domain.itemized.assembly_snapshot import ContextAssemblySnapshot
from app.domain.itemized.plans.request import ContextRequestPlan


@dataclass(frozen=True, slots=True)
class ContextPlanRegistration:
    """fork 保留原创建草稿、revision、hash 与 sealed snapshot，不重造 plan。

    revision 从 0 开始，只在 draft 实际变化且修订 CAS 成功后递增；seal 不递增。
    creation_hash 排除顶层 plan_id/plan_hash 及 refs/tool_set_refs 中的 plan_id，
    仍绑定 session/thread owner、source/ref identity 与顺序。
    seal_input_hash 记录封存输入摘要；seal_hash 绑定 sealed snapshot、detail key 与
    seal_input_hash，不能替代 plan_hash 或 request_hash。历史 scope 的只读授权由目标本地 binding 决定。
    """

    session_id: str
    thread_id: str
    draft: ContextRequestPlan
    creation_hash: str | None
    draft_hash: str | None
    draft_manifest: bytes | None = field(repr=False)
    revision: int
    plan_state: str
    assembly_id: str | None
    seal_idempotency_key: str | None
    seal_hash: str | None
    seal_input_hash: str | None = None
    sealed_snapshot: ContextAssemblySnapshot | None = field(default=None, compare=False, repr=False)


@dataclass(frozen=True, slots=True)
class ContextPlanAdoption:
    """普通采用只登记创建身份，写入队列不持有整份草稿。"""

    session_id: str
    thread_id: str
    plan_id: str
    creation_key: str
    assembly_id: str | None = None

    @property
    def plan_state(self) -> str:
        return "sealed" if self.assembly_id is not None else "unsealed"


@dataclass(frozen=True, slots=True)
class ContextPlanSeal:
    """同一封存事务核验并写入的投影，不脱离事务保存。"""

    registered: ContextPlanRegistration | ContextPlanAdoption
    snapshot: ContextAssemblySnapshot
    projection: dict[str, object] | None = field(repr=False)
    seal_idempotency_key: str
    seal_input_hash: str | None
    detail_key: str | None
    seal_hash: str | None


@dataclass(frozen=True, slots=True)
class ContextAssemblySealReceipt:
    """storage authority 已提交且完整核验的 assembly，不跨请求缓存。"""

    commit_id: int
    snapshot: ContextAssemblySnapshot
