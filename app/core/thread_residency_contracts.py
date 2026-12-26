"""runtime owner 与后台工作共用的驻留快照、blocker 和 generation 合同。"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Literal, Protocol, TypeAlias


@dataclass(frozen=True, slots=True)
class ResidencyBlocker:
    """仅携带 owner 核实的占用类别与脱敏话术。"""

    kind: str
    reason: str


# residency 是固定闭集；scope-owning runtime 的构建/释放在快照中投影为 loading/unloading。
ThreadResidencyStateName: TypeAlias = Literal[
    "cold", "loading", "resident", "unloading"
]


@dataclass(frozen=True, slots=True)
class ThreadResidencySnapshot:
    """只读 residency 快照（OpenSpec 2.8 字段清单）。

    ``residency``：``cold``（没有 resident runtime）、``loading``（builder 在飞）、
    ``resident``（runtime scope 可用）或 ``unloading``（scope 正在关闭或关闭失败待重试）。
    ``cold_eligible``：当前满足卸载条件且尚未卸载（无 blocker、idle 越过阈值、
    已登记 runtime generation）。
    ``execution_state``：execution 概要——有 blocker 时为 blocker 类别联合
    （如 ``node_debug_process``）；存在 runtime lease/admission 时为 ``active``，否则
    ``idle``。
    ``last_activity_at``/``idle_deadline``：墙钟展示值；阻断期间 ``idle_deadline``
    为 ``None``（idle 不累计，无 deadline 可言）。
    """

    session_id: str
    thread_id: str
    residency: ThreadResidencyStateName
    cold_eligible: bool
    execution_state: str
    last_activity_at: datetime | None
    idle_deadline: datetime | None
    idle_seconds: float | None
    blockers: tuple[ResidencyBlocker, ...]
    generation: int


class ResidencyBlockerSource(Protocol):
    def residency_blockers(
        self, session_id: str, thread_ids: tuple[str, ...],
    ) -> Mapping[str, Sequence[ResidencyBlocker]]: ...


class ThreadGenerationSnapshot(Protocol):
    @property
    def generation(self) -> int: ...


class BackgroundResidencyPort(Protocol):
    def add_blocker_source(self, source: ResidencyBlockerSource) -> None: ...

    def assert_blocker_admission(self, session_id: str, thread_id: str) -> None: ...

    def snapshot(self, session_id: str, thread_id: str) -> ThreadGenerationSnapshot: ...

    def is_current_generation(self, session_id: str, thread_id: str, generation: int) -> bool: ...
