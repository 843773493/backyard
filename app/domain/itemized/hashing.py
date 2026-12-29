"""RFC 8785 JCS v1 hash primitives。"""

from __future__ import annotations

import hashlib
import math
import re
import sys
from collections.abc import Mapping, Sequence
from enum import StrEnum
from operator import itemgetter

import orjson
import rfc8785

from app.domain.itemized.errors import ItemSchemaError

_SHA256_JCS_PATTERN = re.compile(r"^sha256:jcs:v1:[0-9a-f]{64}$")
_UNICODE_SURROGATE_PATTERN = re.compile(r"[\ud800-\udfff]")
_JSON_SCALAR_TYPES = frozenset({str, int, float, bool, type(None)})


def _immutable(*args: object, **kwargs: object) -> None:
    raise TypeError("已接纳的 Item 不可修改")


class _FrozenObject(dict):
    """保持原 JSON object / array 的只读访问和编码语义。"""

    __slots__ = ()
    __init__ = __setitem__ = __delitem__ = __ior__ = clear = pop = popitem = setdefault = update = _immutable

    def __reduce__(self):
        return freeze_item_value, (dict(self),)

    def __copy__(self) -> dict:
        return self

    def __deepcopy__(self, memo: dict) -> dict:
        return self


class _FrozenArray(list):
    __slots__ = ()
    __init__ = __setitem__ = __delitem__ = __iadd__ = __imul__ = append = clear = extend = insert = pop = remove = reverse = sort = _immutable

    def __reduce__(self):
        return freeze_item_value, (list(self),)

    def __copy__(self) -> list:
        return self

    def __deepcopy__(self, memo: dict) -> list:
        return self


# 空值不持有业务数据。历史数组另带位置身份，仍由各自的创建入口独立分配。
_EMPTY_OBJECT = dict.__new__(_FrozenObject)
_EMPTY_ARRAY = list.__new__(_FrozenArray)


class _FrozenHistory(_FrozenArray):
    """仅活动历史带前驱标记。首条请求级说明独立核对，不保留上一份数组。"""

    __slots__ = ("has_header", "position", "predecessor")
    __setattr__ = __delattr__ = _immutable


def extend_frozen_history(previous: list | None, additions: Sequence[object]) -> list:
    """先沿已冻结前驱复制引用，再接纳新增项。独立构造的相同内容没有前驱资格。"""
    if previous is not None:
        if type(previous) is not _FrozenHistory or previous.has_header:
            raise TypeError("只能追加未附请求说明的冻结历史")
        if not additions:
            return previous
    result = list.__new__(_FrozenHistory)
    if previous is not None:
        list.extend(result, previous)
    list.extend(result, map(freeze_item_value, additions))
    object.__setattr__(result, "position", object())
    object.__setattr__(result, "predecessor", previous.position if previous is not None else None)
    object.__setattr__(result, "has_header", False)
    return result


def prepend_frozen_history(header: object, history: list) -> list:
    if type(history) is not _FrozenHistory or history.has_header:
        raise TypeError("只能为冻结历史附加一次请求说明")
    result = list.__new__(_FrozenHistory)
    list.append(result, freeze_item_value(header))
    list.extend(result, history)
    object.__setattr__(result, "position", history.position)
    object.__setattr__(result, "predecessor", history.predecessor)
    object.__setattr__(result, "has_header", True)
    return result


def frozen_history_offset(history: list, wire: object) -> int | None:
    """仅原冻结数组或它附加本次请求说明后的值可复用逐项计量。"""
    if type(history) is _FrozenHistory and type(wire) is _FrozenHistory and wire.position is history.position:
        return int(wire.has_header)
    return None


def continues_frozen_history(old: list, new: list) -> bool:
    return (
        type(old) is _FrozenHistory and type(new) is _FrozenHistory
        and (old.position is new.predecessor or old.position is new.position)
        and old.has_header == new.has_header and (not old.has_header or old[0] == new[0])
    )


def is_frozen_json_container(value: object) -> bool:
    """只有本模块冻结的 object / array 通过，数字仍须满足各编码器自身的约束。"""
    return type(value) in (_FrozenObject, _FrozenArray, _FrozenHistory)


def freeze_item_value(value: object) -> object:
    """接纳时与生产者脱离，已冻结的子树在同一进程内共享。"""
    if type(value) is str:
        _ensure_json_value(value)
        return value
    if is_frozen_json_container(value):
        return value
    if type(value) is dict or isinstance(value, Mapping):
        if not value:
            return _EMPTY_OBJECT
        result = dict.__new__(_FrozenObject)
        for key, child in value.items():
            if not isinstance(key, str):
                raise ItemSchemaError("Item object key 必须是字符串")
            _ensure_json_value(key)
            dict.__setitem__(result, key, freeze_item_value(child))
        return result
    if isinstance(value, (list, tuple)):
        if not value:
            return _EMPTY_ARRAY
        array = list.__new__(_FrozenArray)
        list.extend(array, map(freeze_item_value, value))
        return array
    _ensure_json_value(value)
    if isinstance(value, int) and abs(value) > 2**53 - 1:
        _jcs_input(value)
    return value


def copy_json_value(value: object) -> object:
    """隔离 JSON 容器的引用，保留 list/tuple 的既有序列化形状。"""
    # 普通 JSON 叶值不可变，无需逐个执行 Mapping ABC 检测。
    # 只匹配精确类型，子类仍按原 Mapping/容器语义复制，不改变隔离边界。
    if type(value) in _JSON_SCALAR_TYPES:
        return value
    if type(value) is dict or isinstance(value, Mapping):
        return {
            key: child if type(child) in _JSON_SCALAR_TYPES else copy_json_value(child)
            for key, child in value.items()
        }
    if isinstance(value, list):
        return [
            child if type(child) in _JSON_SCALAR_TYPES else copy_json_value(child)
            for child in value
        ]
    if isinstance(value, tuple):
        return tuple(copy_json_value(child) for child in value)
    return value


def _ensure_json_value(value: object, path: str = "value", allow_tuple: bool = True) -> None:
    """完整校验 JSON，报告原始字段路径；不在这里转换数字或容器。"""
    if isinstance(value, str):
        if not str.isascii(value) and _UNICODE_SURROGATE_PATTERN.search(value) is not None:
            raise ItemSchemaError(f"{path!r} 包含非法 Unicode surrogate")
        return
    if value is None or isinstance(value, int):
        return
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ItemSchemaError(f"{path} 包含非有限浮点数")
        return
    if type(value) is dict or isinstance(value, Mapping):
        for key, child in value.items():
            if not isinstance(key, str):
                raise ItemSchemaError(f"{path} object key 必须是字符串")
            if not str.isascii(key):
                _ensure_json_value(key, f"{path} object key")
            _ensure_json_value(child, f"{path}.{key}", allow_tuple)
        return
    if isinstance(value, (list, tuple)):
        if not allow_tuple and isinstance(value, tuple):
            raise ItemSchemaError(f"{path} 必须已规范化为 JSON 数组")
        for index, child in enumerate(value):
            _ensure_json_value(child, f"{path}[{index}]", allow_tuple)
        return
    raise ItemSchemaError(f"{path} 不是 JSON value: {type(value).__name__}")


def _can_encode_jcs_directly(value: object) -> bool:
    """仅普通 JSON 容器、ASCII 键和安全整数可直接交给原生排序与编码。"""
    kind = type(value)
    if kind is str or value is None or kind is bool:
        return True
    if kind is dict or kind is _FrozenObject:
        for key, child in value.items():
            if type(key) is not str or not key.isascii():
                return False
            if type(child) is not str and not _can_encode_jcs_directly(child):
                return False
        return True
    if kind in (list, tuple, _FrozenArray, _FrozenHistory):
        return all(map(_can_encode_jcs_directly, value))
    if kind is int:
        return -(2**53 - 1) <= value <= 2**53 - 1
    # 领域枚举作为值时与普通字符串使用同一编码，不能让它拖慢整份工具清单。
    return isinstance(value, StrEnum)


def _jcs_input(value: object) -> object:
    """按 UTF-16 排好对象键；数字仍由 RFC 8785 编码，字节输出交给原生编码器。"""
    if value is None or isinstance(value, (str, bool)):
        return value
    if isinstance(value, int):
        value = int(value)
        if abs(value) <= 2**53 - 1:
            return value
        if abs(value) > int(sys.float_info.max):
            raise ItemSchemaError("整数超出 IEEE-754 有限数字范围")
        number = float(value)
        if int(number) != value and rfc8785.dumps(number).decode("utf-8") != str(value):
            raise ItemSchemaError("整数不能无损映射到 JCS/IEEE-754，须编码为字符串")
        return orjson.Fragment(rfc8785.dumps(number))
    if isinstance(value, float):
        return orjson.Fragment(rfc8785.dumps(float(value)))
    if isinstance(value, Mapping):
        items = list(value.items())
        # ASCII 键的字符串序与 UTF-16 序相同，不为排序逐键编码。
        # 字符串子类保留原 encode 语义；仅选择比较键，不改变 JCS 投影。
        items.sort(key=itemgetter(0) if all(
            type(key) is str and key.isascii() for key, _ in items
        ) else lambda item: item[0].encode("utf-16be"))
        return {str.__str__(key): _jcs_input(child) for key, child in items}
    if isinstance(value, (list, tuple)):
        return [_jcs_input(child) for child in value]
    raise TypeError(f"不是 JSON value: {type(value).__name__}")


def canonical_json_bytes(value: object) -> bytes:
    """返回 RFC 8785 JCS 的无空白 UTF-8 字节。"""
    try:
        if _can_encode_jcs_directly(value):
            return orjson.dumps(value, option=orjson.OPT_SORT_KEYS)
        return orjson.dumps(_jcs_input(value))
    except (rfc8785.CanonicalizationError, UnicodeError, TypeError, AttributeError, ItemSchemaError) as error:
        # 只在失败时完整验证原始输入，保留结构错误路径和数字范围错误的既有先后。
        _ensure_json_value(value)
        if isinstance(error, ItemSchemaError):
            raise
        raise ItemSchemaError(f"RFC 8785 JCS 无法编码 value: {error}") from error


def canonical_json_bytes_and_hash(value: object) -> tuple[bytes, str]:
    """同次规范化的不可变字节与摘要；不持有输入引用或跨调用缓存。"""
    encoded = canonical_json_bytes(value)
    return encoded, "sha256:jcs:v1:" + hashlib.sha256(encoded).hexdigest()


def sha256_jcs(value: object) -> str:
    return canonical_json_bytes_and_hash(value)[1]


def validate_hash_token(value: object, field_name: str) -> str:
    """校验内部唯一 content_hash 的跨进程 token 语法。"""
    if not isinstance(value, str) or _SHA256_JCS_PATTERN.fullmatch(value) is None:
        raise ItemSchemaError(f"{field_name} 必须符合 sha256:jcs:v1:<64位小写hex>")
    return value


def content_hash(payload_kind: str, payload: object) -> str:
    if not isinstance(payload_kind, str) or not payload_kind:
        raise ItemSchemaError("payload_kind 必须是非空字符串")
    return sha256_jcs({"payload_kind": payload_kind, "payload": payload})


def payload_content_length(payload_kind: str, payload: object) -> int:
    """返回协议定义的 payload 正文长度。

    文本的长度是原始 UTF-8 正文长度；结构化 payload 使用其 JCS UTF-8
    编码长度。它与 JSONL 行长度、Python ``len(str(...))`` 和 wire message
    长度都不同，必须由所有 ref/catalog/projector 共享。
    """
    if not isinstance(payload_kind, str) or not payload_kind:
        raise ItemSchemaError("payload_kind 必须是非空字符串")
    if payload_kind == "text":
        if not isinstance(payload, str):
            raise ItemSchemaError("text payload 必须是字符串")
        _ensure_json_value(payload)
        return len(payload.encode("utf-8"))
    return len(canonical_json_bytes(payload))


def contribution_content_hash(contribution_kind: str, body: object) -> str:
    return _contribution_content_bytes_and_hash(contribution_kind, body)[1]


def contribution_content_hash_and_length(
    contribution_kind: str, body: object,
) -> tuple[str, int]:
    """同次 JCS 编码给出 contribution 摘要与正文的结构化长度。"""
    encoded, digest = _contribution_content_bytes_and_hash(contribution_kind, body)
    # JCS 固定按 body、contribution_kind 排列两个键；扣除信封即可取得正文长度，
    # 不为长度再编码正文。kind 的转义仍交给同一 JCS 编码器处理。
    body_length = len(encoded) - len(canonical_json_bytes(contribution_kind)) - len(
        b'{"body":,"contribution_kind":}'
    )
    return digest, body_length


def _contribution_content_bytes_and_hash(
    contribution_kind: str, body: object,
) -> tuple[bytes, str]:
    if not isinstance(contribution_kind, str) or not contribution_kind:
        raise ItemSchemaError("contribution_kind 必须是非空字符串")
    return canonical_json_bytes_and_hash({
        "contribution_kind": contribution_kind, "body": body,
    })
