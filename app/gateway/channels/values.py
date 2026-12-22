"""通道领域共用的失败投影和带时区时间解析。"""

from __future__ import annotations

from datetime import UTC, datetime

from backyard_plugin_sdk.failures import bounded_failure_text

from app.schemas.gateway.channels import ChannelFailureDTO


def channel_failure(
    code: str,
    message: str,
    *,
    retryable: bool = False,
) -> ChannelFailureDTO:
    return ChannelFailureDTO(
        code=code,
        message=bounded_failure_text(message, max_bytes=4000),
        retryable=retryable,
    )


def parse_channel_deadline(value: str | None) -> datetime | None:
    if value is None:
        return None
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        raise ValueError("通道时间必须带时区")
    return parsed.astimezone(UTC)


__all__ = ["channel_failure", "parse_channel_deadline"]
