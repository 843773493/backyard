"""验证缺失资源的 HTTP detail 保留纯文本。"""

from __future__ import annotations

from app.api.errors import client_error_message, not_found_http_error
from app.core.exceptions import NotFoundError


def test_not_found_error_detail_does_not_leak_dict_repr() -> None:
    error = NotFoundError("Session ses_x not found")

    detail = not_found_http_error(error).detail

    assert detail == "Session ses_x not found"
    assert "{" not in str(detail)
    assert "code" not in str(detail)


def test_key_error_detail_does_not_leak_quotes() -> None:
    error = KeyError("会话目录节点不存在: ses_x")

    detail = not_found_http_error(error).detail

    assert detail == "会话目录节点不存在: ses_x"
    assert not str(detail).startswith("'")


def test_not_found_error_falls_back_to_message_when_no_details() -> None:
    error = NotFoundError()

    detail = not_found_http_error(error).detail

    assert isinstance(detail, str)
    assert "{" not in detail


def test_client_error_message_strips_key_error_quotes_for_400() -> None:
    """400 入口（非法 cursor、未知 operation ID）复用同一套抽取，不出现两种形态。"""
    assert client_error_message(KeyError("会话目录 cursor 格式无效")) == (
        "会话目录 cursor 格式无效"
    )
    assert client_error_message(ValueError("bad cursor")) == "bad cursor"
