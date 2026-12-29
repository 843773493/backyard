"""locator / 路径预算验证器与生命周期栅栏原语。

承载 ``validate_storage_relative_locator`` 的分桶与 id 内嵌日期一致性断言、``uuid7_embedded_utc_date`` 的唯一解码口径、
``validate_path_budget`` 的落盘预算校验，以及 ``SessionLifecycleFence`` 的
state + generation CAS 原语。

错误分类沿用宿主约定：``TypeError`` 输入类型错误、``ValueError`` 输入形态
非法、``KeyError`` 目标行不存在、``RuntimeError`` 语义冲突。
"""

from __future__ import annotations

import calendar
import os
from datetime import UTC, date, datetime, timedelta
from functools import lru_cache
from pathlib import Path

from app.core.identifier import validate_session_id
from app.core.session_catalog_store._schema import (
    _MAX_PATH_COMPONENT_BYTES,
    _MAX_PATH_TOTAL_BYTES,
    _STORAGE_LOCATOR_PATTERN,
)


def validate_operation_idempotency_key(idempotency_key: str) -> None:
    """操作 key 只作非空账本身份；不清洗，也不参与物理路径。"""
    if not isinstance(idempotency_key, str):
        raise TypeError(f"idempotency_key 必须是字符串: {idempotency_key!r}")
    if not idempotency_key:
        raise ValueError("idempotency_key 不能为空")


def validate_operation_journal_metadata(
    *, idempotency_key: str, state: str, abort_reason: str | None,
    record_created_at: str, record_updated_at: str,
) -> None:
    """创建/删除 journal 共用记账合同；不按墙钟先后推断状态转换。"""
    validate_operation_idempotency_key(idempotency_key)
    if state == "aborted":
        if not isinstance(abort_reason, str) or not abort_reason:
            raise ValueError("aborted journal 必须保留非空 abort_reason")
    elif abort_reason is not None:
        raise ValueError("非 aborted journal 不得携带 abort_reason")
    validate_journal_timestamps(record_created_at, record_updated_at)


def validate_journal_timestamps(record_created_at: str, record_updated_at: str) -> None:
    """记账时间必须可解析且带时区；墙钟回拨与时区文本不改变历史事实。"""
    for field, value in (("record_created_at", record_created_at), ("record_updated_at", record_updated_at)):
        moment = datetime.fromisoformat(value)
        if moment.tzinfo is None:
            raise ValueError(f"journal {field} 必须带时区: {value!r}")


def validate_storage_relative_locator(value: str) -> None:
    """校验 storage locator：``sessions/YYYY/MM/DD/{session_id}`` 且日期真实存在。

    YYYY 为 4 位数字，MM 必须在 01-12，DD 按 ``calendar.monthrange`` 对应
    月份合法（含闰年）；叶名 session_id 必须过完整 session 验证器。

    日期段还必须与 session_id 内嵌的 48 bit Unix 毫秒时间戳按 UTC 推导出的
    日期逐段一致（design D4/§4.1）：本断言只凭 locator 字符串自身（id 内嵌
    时间 + 日期段）推出，MUST NOT 依赖另存的 ``created_at`` 或两次独立取时；
    不一致即 fail-closed，绝不扫盘修正或悄悄改桶。
    """
    if not isinstance(value, str):
        raise TypeError(f"storage_relative_locator 必须是字符串: {value!r}")
    _validate_locator_text(value)


@lru_cache(maxsize=128)
def _validate_locator_text(value: str) -> None:
    match = _STORAGE_LOCATOR_PATTERN.fullmatch(value)
    if match is None:
        raise ValueError(f"storage_relative_locator 形态非法: {value!r}")
    year_text, month_text, day_text, session_id = match.groups()
    validate_session_id(session_id)
    month = int(month_text)
    if not 1 <= month <= 12:
        raise ValueError(f"storage_relative_locator 月份非法: {value!r}")
    day = int(day_text)
    _, last_day = calendar.monthrange(int(year_text), month)
    if not 1 <= day <= last_day:
        raise ValueError(f"storage_relative_locator 日期非法: {value!r}")
    locator_date = date(int(year_text), month, day)
    embedded_date = uuid7_embedded_utc_date(session_id[4:])
    if locator_date != embedded_date:
        raise ValueError(
            "storage_relative_locator 日期段必须等于 session_id 内嵌 48 bit "
            "毫秒时间戳的 UTC 日期（分桶与 id 漂移，fail-closed）: "
            f"locator={value!r}, locator_date={locator_date.isoformat()}, "
            f"embedded_date={embedded_date.isoformat()}"
        )


def validate_session_storage_identity(
    session_id: str, created_at: datetime, storage_relative_locator: str,
) -> None:
    """创建、发布和启动共用同一份 Session 身份、UTC 日期与 locator 校验。"""
    validate_session_id(session_id)
    validate_storage_relative_locator(storage_relative_locator)
    if not isinstance(created_at, datetime):
        raise TypeError(f"created_at 必须是 datetime: {created_at!r}")
    if created_at.tzinfo is None:
        raise ValueError(f"created_at 必须带时区: {created_at!r}")
    parts = storage_relative_locator.split("/")
    if parts[4] != session_id:
        raise ValueError(
            "locator 叶名必须等于 session_id: "
            f"locator={storage_relative_locator}, session_id={session_id}"
        )
    locator_date = date(int(parts[1]), int(parts[2]), int(parts[3]))
    created_date = created_at.astimezone(UTC).date()
    if locator_date != created_date:
        raise ValueError(
            "locator 日期必须等于 created_at 的 UTC 日期: "
            f"locator={storage_relative_locator}, "
            f"created_at={created_at.isoformat()}, utc_date={created_date.isoformat()}"
        )


def uuid7_embedded_utc_date(payload: str) -> date:
    """从 32 位 v7 hex payload 的前 48 bit 解出内嵌 Unix 毫秒并按 UTC 求日期。

    RFC 9562 v7 的前 48 bit 即 big-endian Unix 毫秒时间戳，等于 payload
    前 12 个 hex；本函数是分桶日期与 id 内嵌时间的唯一解码口径。
    """
    embedded_ms = int(payload[:12], 16)
    return (datetime(1970, 1, 1, tzinfo=UTC) + timedelta(milliseconds=embedded_ms)).date()


def validate_path_budget(base: Path, locator: str) -> None:
    """校验解析后绝对路径的组件与总长预算。

    每个路径组件不超过 255 bytes，完整路径不超过 4096 bytes；超限直接
    拒绝，不截断、不改写叶名或以 path hash 替代真实叶名。
    """
    _check_path_budget((base / locator).resolve())


@lru_cache(maxsize=128)
def _locator_components(root: Path, relative: str) -> tuple[Path, ...]:
    # 只复用已验证 locator 的路径分量和字节预算，不缓存任何文件系统事实。
    target = root / relative
    return root, *reversed(target.parents[:3]), target


def checked_session_path(sessions_root: Path, relative: str) -> Path:
    """根目录在 catalog 打开时已解析。仅对已校验的日期桶和会话名使用此入口。"""
    if os.name == "nt":
        # Windows 的目录联接和重解析点由系统解析，保留路径的原始大小写。
        target = sessions_root / relative
        _check_path_budget(target.resolve())
        return target
    components = _locator_components(sessions_root, relative)
    target = components[-1]
    _posix_path_budget(target.resolve() if any(map(Path.is_symlink, components)) else target)
    return target


@lru_cache(maxsize=128)
def _posix_path_budget(target: Path) -> None:
    _check_path_budget(target)


def _check_path_budget(target: Path) -> None:
    for part in target.parts:
        component_bytes = len(part.encode("utf-8"))
        if component_bytes > _MAX_PATH_COMPONENT_BYTES:
            raise ValueError(
                f"路径组件超出预算: {part!r} "
                f"({component_bytes} bytes > {_MAX_PATH_COMPONENT_BYTES})"
            )
    total_bytes = len(str(target).encode("utf-8"))
    if total_bytes > _MAX_PATH_TOTAL_BYTES:
        raise ValueError(
            f"路径总长超出预算: {target} "
            f"({total_bytes} bytes > {_MAX_PATH_TOTAL_BYTES})"
        )


class SessionLifecycleFence:
    """单 session 生命周期栅栏：state + generation 的 CAS 原语。

    ``active → deleting`` 是唯一合法转移，成功时 generation+1；
    ``deleting → active`` 恒拒绝（不可复活）。
    """

    def __init__(self, state: str = "active", generation: int = 0) -> None:
        if state not in ("active", "deleting"):
            raise ValueError(f"fence 初始状态非法: {state!r}")
        self.state = state
        self.generation = generation

    def cas_transition(self, expected_generation: int, new_state: str) -> bool:
        """generation 匹配且转移合法时推进状态并返回 True，否则返回 False。"""
        if new_state not in ("active", "deleting"):
            raise ValueError(f"fence 目标状态非法: {new_state!r}")
        if self.state != "active" or new_state != "deleting":
            return False
        if self.generation != expected_generation:
            return False
        self.generation += 1
        self.state = new_state
        return True
