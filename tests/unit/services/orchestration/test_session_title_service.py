from __future__ import annotations

import pytest

from app.domain.session_catalog import SessionTitleWidthError
from app.services.orchestration.session_title_service import (
    build_session_title_from_first_message,
    validate_model_title,
)


@pytest.mark.parametrize(
    ("body", "title"),
    [
        ("one two three four five six seven eight nine ten", "one two three four five six seven eight"),
        ("请只回复：自动命名测试完成", "请只回复：自动命名"),
    ],
)
def test_local_title_preserves_first_message_truncation(body: str, title: str) -> None:
    assert build_session_title_from_first_message(body) == title


@pytest.mark.parametrize("title", ["中" * 20, "a" * 40, "中" * 10 + "a" * 20, "e\u0301" * 40])
def test_model_title_uses_display_columns(title: str) -> None:
    assert validate_model_title(f"  {title}  ") == title
    with pytest.raises(SessionTitleWidthError, match="40 显示列"):
        validate_model_title(title + "a")
