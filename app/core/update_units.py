"""升级单元声明与只读状态投影；不执行迁移，也不持久化第二份状态。

每个数据 owner 声明自己的升级单元（层级、目标版本、只读预检、依赖），由进程内
唯一注册表投影出"当前/目标/待升级/失败"给统一状态面。真正的迁移仍由各 owner 的
既有账本、备份与事务原语执行；本模块不创建账本、不扫描目录决定顺序。
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass
from typing import Literal

from app.core.failures import bounded_failure_text

# 分层：制品/绑定解析 < 结构版本 < 内容迁移。数值只用于排序，不参与持久化。
UpdateTier = Literal["artifact", "schema", "content"]
UpdateResource = Literal["gateway", "workspace", "session"]
UpdateState = Literal["current", "pending", "error"]

_TIER_ORDER: dict[UpdateTier, int] = {"artifact": 0, "schema": 1, "content": 2}


@dataclass(frozen=True, slots=True)
class UpdateUnit:
    """一个 owner 的可升级对象；`preview` 只读探测，缺失存储时返回 None。"""

    owner_id: str
    tier: UpdateTier
    resource: UpdateResource
    target: str
    preview: Callable[[], int | str | None]
    depends_on: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class UpdateUnitStatus:
    owner_id: str
    tier: UpdateTier
    resource: UpdateResource
    current: str | None
    target: str
    state: UpdateState
    error: str | None = None
    # 依赖中尚未结清的单元；只表达顺序事实，不改变本单位自身的版本状态。
    blocked_by: tuple[str, ...] = ()


class UpdateRegistry:
    """进程内唯一的升级单元登记与只读投影；执行入口不在这里。"""

    def __init__(self) -> None:
        self._units: dict[str, UpdateUnit] = {}

    def register(self, unit: UpdateUnit) -> None:
        if not unit.owner_id:
            raise ValueError("升级单元必须有 owner_id")
        if unit.owner_id in self._units:
            raise ValueError(f"升级单元重复登记: {unit.owner_id}")
        if unit.owner_id in unit.depends_on:
            raise ValueError(f"升级单元不能依赖自身: {unit.owner_id}")
        self._units[unit.owner_id] = unit

    def extend(self, units: Iterable[UpdateUnit]) -> None:
        for unit in units:
            self.register(unit)

    def get(self, owner_id: str) -> UpdateUnit:
        return self._units[owner_id]

    def units(self) -> tuple[UpdateUnit, ...]:
        """按层级、owner_id 稳定排序；顺序只用于展示，不驱动执行。"""
        return tuple(sorted(self._units.values(), key=lambda unit: (_TIER_ORDER[unit.tier], unit.owner_id)))

    def validate(self) -> None:
        """依赖必须指向已登记单元且不成环；装配错误在启动阶段直接失败。"""
        for unit in self._units.values():
            missing = [owner for owner in unit.depends_on if owner not in self._units]
            if missing:
                raise ValueError(f"升级单元依赖未登记: {unit.owner_id} -> {', '.join(missing)}")
        visiting: set[str] = set()
        visited: set[str] = set()

        def visit(owner_id: str, path: tuple[str, ...]) -> None:
            if owner_id in visited:
                return
            if owner_id in visiting:
                raise ValueError(f"升级单元依赖形成环: {' -> '.join((*path, owner_id))}")
            visiting.add(owner_id)
            for dependency in self._units[owner_id].depends_on:
                visit(dependency, (*path, owner_id))
            visiting.discard(owner_id)
            visited.add(owner_id)

        for owner_id in self._units:
            visit(owner_id, ())

    def statuses(self) -> tuple[UpdateUnitStatus, ...]:
        """只读投影；单个单元探测失败不隐藏，投影为 error 并保留原因为公开文本。

        依赖按拓扑顺序求值，`blocked_by` 记录仍未结清的依赖；它只表示执行顺序，
        不把依赖失败改写成本单位版本未知。
        """
        projected: dict[str, UpdateUnitStatus] = {}
        for unit in self._ordered():
            try:
                current = unit.preview()
            except Exception as error:  # noqa: BLE001 - 探测失败必须显式投影，不静默跳过
                projected[unit.owner_id] = UpdateUnitStatus(
                    owner_id=unit.owner_id, tier=unit.tier, resource=unit.resource,
                    current=None, target=unit.target, state="error",
                    error=bounded_failure_text(f"{type(error).__name__}: {error}", max_bytes=512),
                )
                continue
            pending = current is not None and str(current) != unit.target
            blocked_by = tuple(
                dependency for dependency in unit.depends_on
                if dependency in projected and projected[dependency].state != "current"
            )
            projected[unit.owner_id] = UpdateUnitStatus(
                owner_id=unit.owner_id, tier=unit.tier, resource=unit.resource,
                current=None if current is None else str(current), target=unit.target,
                state="pending" if pending else "current", blocked_by=blocked_by,
            )
        order = [unit.owner_id for unit in self.units()]
        return tuple(projected[owner_id] for owner_id in order)

    def _ordered(self) -> tuple[UpdateUnit, ...]:
        """依赖优先的稳定顺序；未登记依赖保持原顺序（validate 负责报错）。"""
        remaining = {unit.owner_id: unit for unit in self._units.values()}
        ordered: list[UpdateUnit] = []
        while remaining:
            ready = [unit for unit in remaining.values()
                     if all(dependency not in remaining for dependency in unit.depends_on)]
            if not ready:  # 成环时按稳定顺序输出，避免投影无限等待。
                ready = [remaining[min(remaining, key=lambda key: (_TIER_ORDER[remaining[key].tier], key))]]
            for unit in sorted(ready, key=lambda item: (_TIER_ORDER[item.tier], item.owner_id)):
                ordered.append(unit)
                del remaining[unit.owner_id]
        return tuple(ordered)
