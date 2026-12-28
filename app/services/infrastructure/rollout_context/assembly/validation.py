"""sealed assembly 的 SQLite manifest 严格解析边界。"""

from __future__ import annotations

import json
import sqlite3
from itertools import pairwise


def sealed_model_call_id(
    connection: sqlite3.Connection, *, assembly_id: str, session_id: str, thread_id: str,
    execution_id: str, latest_call_id: str | None,
) -> str | None:
    """同一封存首次调用固定资源身份，重试只推进实际派发指针。"""
    attempts = connection.execute(
        "SELECT model_call_id,retry_of_model_call_id,outcome,dispatch_state,session_id,thread_id,execution_id "
        "FROM model_calls WHERE assembly_id=? ORDER BY session_id,thread_id,execution_id,attempt",
        (assembly_id,),
    ).fetchall()
    if not attempts:
        # 封存成功到首次派发登记之间还没有 callback。
        return latest_call_id
    owner = (session_id, thread_id, execution_id)
    if (
        attempts[-1][0] != latest_call_id
        or any(row[4:] != owner for row in attempts)
        or any(
            current[1] != previous[0] or previous[2:4] != ("failed", "failed")
            for previous, current in pairwise(attempts)
        )
    ):
        raise RuntimeError(f"source-mismatch: assembly 重试链与派发身份不一致: {assembly_id}")
    return attempts[0][0]


def required_text(value: object, *, field: str) -> str:
    if not isinstance(value, str) or not value:
        raise RuntimeError(f"assembly manifest {field} 必须是非空字符串")
    return value


def optional_text(value: object, *, field: str) -> str | None:
    if value is not None and (not isinstance(value, str) or not value):
        raise RuntimeError(f"assembly manifest {field} 必须是非空字符串或 NULL")
    return value


def non_negative_int(value: object, *, field: str) -> int:
    if not isinstance(value, int) or isinstance(value, bool) or value < 0:
        raise RuntimeError(f"assembly manifest {field} 必须是非负整数")
    return value


def sqlite_bool(value: object, *, field: str) -> bool:
    if not isinstance(value, int) or isinstance(value, bool) or value not in {0, 1}:
        raise RuntimeError(f"assembly manifest {field} 必须是 SQLite 0/1")
    return value == 1


def one_of_text(value: object, allowed: set[str], *, field: str) -> str:
    if not isinstance(value, str) or value not in allowed:
        raise RuntimeError(f"assembly manifest {field} 值非法: {value!r}")
    return value


def json_text(value: object, *, field: str) -> object:
    if not isinstance(value, str):
        raise TypeError(f"assembly manifest {field} 必须是 JSON 文本")
    try:
        return json.loads(value)
    except json.JSONDecodeError as error:
        raise RuntimeError(f"assembly manifest {field} JSON 非法") from error


def exact_row(actual: object, expected: object, *, field: str) -> None:
    """按类型和值比较 SQLite 行，仅在嵌套行或错误时构造字段路径。"""
    if isinstance(expected, (tuple, list)):
        if type(actual) is not type(expected) or len(actual) != len(expected):
            raise RuntimeError(f"{field} 字段数量或容器类型不一致")
        for index, (value, required) in enumerate(zip(actual, expected, strict=True)):
            if value is None and required is None:
                continue
            if type(value) is type(required) and type(value) in (str, int) and value == required:
                continue
            exact_row(value, required, field=f"{field}[{index}]")
        return
    # SQLite 将 str/int 的枚举子类还原成内置类型，bool 不得冒充整数。
    expected_type = type(expected)
    if isinstance(expected, str):
        expected_type = str
    elif isinstance(expected, int) and not isinstance(expected, bool):
        expected_type = int
    if type(actual) is not expected_type or actual != expected:
        raise RuntimeError(
            f"{field} 与 sealed snapshot 不一致: "
            f"expected={expected!r}, actual={actual!r}"
        )


__all__ = [
    "exact_row",
    "json_text",
    "non_negative_int",
    "one_of_text",
    "optional_text",
    "required_text",
    "sealed_model_call_id",
    "sqlite_bool",
]
