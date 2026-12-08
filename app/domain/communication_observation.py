"""远端通信观察的公开错误合同，不依赖持久账本或传输实现。"""

from __future__ import annotations

OBSERVATION_ERROR_CODES = frozenset({
    "read-snapshot-invalid", "read-snapshot-mismatch", "read-snapshot-expired",
    "operation-retry-expired", "target-deleted", "selector_not_found",
})


class RemoteObservationError(ValueError):
    """跨 API/Gateway/工具使用同一不含内部解析细节的错误闭集。"""

    def __init__(self, code: str) -> None:
        if code not in OBSERVATION_ERROR_CODES:
            raise ValueError(f"未知 observation 错误码: {code}")
        self.code = code
        super().__init__(code)

    def to_wire(self) -> dict[str, object]:
        return {"code": self.code, "message": self.code, "detail": {}}


def observation_error_code(value: object) -> str | None:
    """只接受闭集 code，不转发远端错误 message/detail。"""
    if isinstance(value, str):
        return value if value in OBSERVATION_ERROR_CODES else None
    if isinstance(value, dict):
        code = value.get("code")
        if isinstance(code, str) and code in OBSERVATION_ERROR_CODES:
            return code
        return observation_error_code(value.get("detail"))
    return None
