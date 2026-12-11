"""升级单元注册表与只读状态投影的单元测试。"""

from __future__ import annotations

import pytest

from app.core.update_units import UpdateRegistry, UpdateUnit


def _unit(owner_id: str, *, tier: str = "schema", target: str = "3", current=None,
          depends_on: tuple[str, ...] = (), error: Exception | None = None) -> UpdateUnit:
    def preview() -> int | str | None:
        if error is not None:
            raise error
        return current

    return UpdateUnit(owner_id=owner_id, tier=tier, resource="workspace", target=target,
                      preview=preview, depends_on=depends_on)


def test_register_rejects_duplicate_and_self_dependency() -> None:
    registry = UpdateRegistry()
    registry.register(_unit("workspace_state"))
    with pytest.raises(ValueError, match="重复登记"):
        registry.register(_unit("workspace_state"))
    with pytest.raises(ValueError, match="依赖自身"):
        UpdateRegistry().register(_unit("a", depends_on=("a",)))


def test_validate_rejects_unknown_dependency() -> None:
    registry = UpdateRegistry()
    registry.register(_unit("a", depends_on=("missing",)))
    with pytest.raises(ValueError, match="依赖未登记"):
        registry.validate()
    registry.register(_unit("missing"))
    registry.validate()


def test_units_are_ordered_by_tier_then_owner() -> None:
    registry = UpdateRegistry()
    registry.extend([
        _unit("z_content", tier="content"),
        _unit("b_schema", tier="schema"),
        _unit("a_artifact", tier="artifact"),
        _unit("a_schema", tier="schema"),
    ])
    assert [unit.owner_id for unit in registry.units()] == [
        "a_artifact", "a_schema", "b_schema", "z_content",
    ]


def test_statuses_project_current_pending_and_error() -> None:
    registry = UpdateRegistry()
    registry.extend([
        _unit("current", target="3", current=3),
        _unit("pending", target="3", current=2),
        _unit("absent", target="3", current=None),
        _unit("broken", target="3", error=RuntimeError("原始读取失败")),
    ])
    statuses = {status.owner_id: status for status in registry.statuses()}
    assert statuses["current"].state == "current"
    assert statuses["current"].current == "3"
    assert statuses["pending"].state == "pending"
    assert statuses["pending"].current == "2"
    # 存储不存在时没有待升级项，不得报成 pending。
    assert statuses["absent"].state == "current"
    assert statuses["absent"].current is None
    assert statuses["broken"].state == "error"
    assert statuses["broken"].error is not None
    assert "原始读取失败" in statuses["broken"].error


def test_validate_rejects_dependency_cycle() -> None:
    registry = UpdateRegistry()
    registry.register(_unit("a", depends_on=("b",)))
    registry.register(_unit("b", depends_on=("a",)))
    with pytest.raises(ValueError, match="形成环"):
        registry.validate()


def test_blocked_by_tracks_unsettled_dependencies() -> None:
    registry = UpdateRegistry()
    registry.extend([
        _unit("gate", target="settled", current="unsettled"),
        _unit("dependent", target="3", current=3, depends_on=("gate",)),
        _unit("ready", target="3", current=3),
    ])
    statuses = {status.owner_id: status for status in registry.statuses()}
    # 依赖未结清只表达执行顺序，不改写本单位自身的版本状态。
    assert statuses["dependent"].state == "current"
    assert statuses["dependent"].blocked_by == ("gate",)
    assert statuses["ready"].blocked_by == ()
    assert statuses["gate"].blocked_by == ()


def test_error_text_is_bounded() -> None:
    registry = UpdateRegistry()
    registry.register(_unit("broken", error=RuntimeError("x" * 4000)))
    status = registry.statuses()[0]
    assert status.state == "error"
    assert status.error is not None
    assert len(status.error.encode("utf-8")) <= 512 + 64
