"""fork 物化输入的严格解析边界。"""

from __future__ import annotations

import re

from app.services.infrastructure.rollout_context.assembly.validation import (
    non_negative_int,
    one_of_text,
    optional_text,
    required_text,
    sqlite_bool,
)


def optional_identity(value: object, *, field: str) -> str | None:
    if value is None:
        return None
    return required_text(value, field=field)

def required_sha256(value: object, *, field: str) -> str:
    digest = required_text(value, field=field)
    if re.fullmatch(r"[0-9a-f]{64}", digest) is None:
        raise ValueError(f"{field} 必须是小写 SHA-256 hex digest")
    return digest


__all__ = [
    "non_negative_int",
    "one_of_text",
    "optional_identity",
    "optional_text",
    "required_sha256",
    "required_text",
    "sqlite_bool",
]
