"""typed detail reference 与 SQLite key 的唯一严格编码边界。"""

from __future__ import annotations

import json
from functools import lru_cache

from app.domain.itemized.hashing import canonical_json_bytes
from app.domain.itemized.identity.detail_ref import DetailRef


def detail_ref_key(ref: DetailRef) -> str:
    if not isinstance(ref, DetailRef):
        raise TypeError("detail_ref 必须是 DetailRef，不接受裸 ID 或物理路径")
    if type(ref) is DetailRef and all(type(part) is str and len(part) <= 256 for part in (
        ref.session_id, ref.thread_id, ref.assembly_id, ref.detail_id,
    )):
        return _encode_short_detail_ref_key(ref)
    return canonical_json_bytes(ref.to_dict()).decode("utf-8")


@lru_cache(maxsize=1024)
def _encode_short_detail_ref_key(ref: DetailRef) -> str:
    return canonical_json_bytes(ref.to_dict()).decode("utf-8")


def optional_detail_ref_key(ref: DetailRef | None) -> str | None:
    return None if ref is None else detail_ref_key(ref)


def detail_ref_from_key(value: object) -> DetailRef:
    if not isinstance(value, str):
        raise TypeError("SQLite detail_ref 必须是规范 typed JSON key")
    if type(value) is str and len(value) <= 1024:
        return _decode_short_detail_ref_key(value)
    return _decode_detail_ref_key(value)


def _decode_detail_ref_key(value: str) -> DetailRef:
    ref = DetailRef.from_dict(json.loads(value))
    if detail_ref_key(ref) != value:
        raise ValueError("source-mismatch: SQLite detail_ref 不是规范 JCS key")
    return ref


# 键是完整 canonical JSON；逐次变化的归属与正文仍由调用方校验。
_decode_short_detail_ref_key = lru_cache(maxsize=1024)(_decode_detail_ref_key)
