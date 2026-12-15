from __future__ import annotations

import pytest

from app.services.orchestration.session_title_service import (
    build_session_title_from_first_message,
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
