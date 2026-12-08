from __future__ import annotations

from datetime import UTC, datetime
from unittest.mock import Mock

import pytest

from app.services.business.session_navigation.service import (
    AutoSessionTitleMutationResult,
)
from app.services.infrastructure.config_service.config_agents import (
    SessionNamingSettings,
)
from app.services.orchestration.job_execution_service import session_title_message
from app.services.orchestration.session_title_service import SessionTitleService


def test_internal_goal_title_uses_objective_instead_of_system_reminder():
    assert (
        session_title_message(
            "<system_reminder>内部提示</system_reminder>",
            {
                "internal": True,
                "goal_continuation": True,
                "goal_objective": "验证 Goal 控制",
            },
        )
        == "验证 Goal 控制"
    )
    assert (
        session_title_message(
            "内部维护消息",
            {"internal": True},
        )
        is None
    )


class _FakeSession:
    def __init__(self, title: str, title_source: str = "default") -> None:
        self.session_id = "ses_title_test"
        self.title = title
        self.title_source = title_source
        self.current_agent_id = "default"
        self.created_at = datetime.now(UTC)
        self.updated_at = self.created_at


class _FakeSessionService:
    def __init__(self, title: str, title_source: str = "default") -> None:
        self.session = _FakeSession(title, title_source)

    async def get(self, session_id: str):
        assert session_id == self.session.session_id
        return self.session


class _FakeSessionCatalogService:
    def __init__(self, session: _FakeSession) -> None:
        self.session = session
        self.commands: list[dict[str, str]] = []

    async def auto_title_session(
        self,
        session_id: str,
        *,
        expected_title: str,
        title: str,
    ) -> AutoSessionTitleMutationResult:
        assert session_id == self.session.session_id
        self.commands.append({"expected_title": expected_title, "title": title})
        if (
            self.session.title_source != "default"
            or self.session.title != expected_title
        ):
            return AutoSessionTitleMutationResult("not_applicable", self.session)
        self.session.title = title
        self.session.title_source = "auto"
        self.session.updated_at = datetime.now(UTC)
        return AutoSessionTitleMutationResult("applied", self.session)


@pytest.fixture
def fake_session_service() -> _FakeSessionService:
    return _FakeSessionService("新会话")


@pytest.fixture
def fake_session_catalog_service(
    fake_session_service: _FakeSessionService,
) -> _FakeSessionCatalogService:
    return _FakeSessionCatalogService(fake_session_service.session)


@pytest.fixture
def session_title_service(
    fake_session_service: _FakeSessionService,
    fake_session_catalog_service: _FakeSessionCatalogService,
) -> SessionTitleService:
    config = Mock()
    config.get_session_naming_settings.return_value = SessionNamingSettings("off", None, "", "latest_user_message")
    return SessionTitleService(
        session_service=fake_session_service,  # type: ignore[arg-type]
        session_catalog_service=fake_session_catalog_service,  # type: ignore[arg-type]
        config=config, history=Mock(), registry=Mock(), background_store=Mock(), derived=Mock(),
    )


@pytest.mark.asyncio
async def test_auto_title_updates_default_session_title_from_first_message(
    fake_session_service: _FakeSessionService,
    fake_session_catalog_service: _FakeSessionCatalogService,
    session_title_service: SessionTitleService,
) -> None:
    title_mutation = await session_title_service.maybe_auto_title_before_first_message(
        session_id="ses_title_test",
        user_message="one two three four five six seven eight nine ten",
    )

    assert title_mutation.outcome == "applied"
    assert title_mutation.session.title == "one two three four five six seven eight"
    assert (
        fake_session_service.session.title == "one two three four five six seven eight"
    )
    assert fake_session_service.session.title_source == "auto"
    assert fake_session_catalog_service.commands == [
        {
            "expected_title": "新会话",
            "title": "one two three four five six seven eight",
        }
    ]


@pytest.mark.asyncio
async def test_auto_title_supports_chinese_first_message(
    fake_session_service: _FakeSessionService,
    session_title_service: SessionTitleService,
) -> None:
    fake_session_service.session.title = "未命名"

    title_mutation = await session_title_service.maybe_auto_title_before_first_message(
        session_id="ses_title_test",
        user_message="请只回复：自动命名测试完成",
    )

    assert title_mutation.session.title == "请只回复：自动命名"
    assert fake_session_service.session.title == "请只回复：自动命名"


@pytest.mark.asyncio
async def test_auto_title_does_not_overwrite_custom_session_title(
    fake_session_service: _FakeSessionService,
    fake_session_catalog_service: _FakeSessionCatalogService,
    session_title_service: SessionTitleService,
) -> None:
    fake_session_service.session.title = "用户手动标题"
    fake_session_service.session.title_source = "user"

    title_mutation = await session_title_service.maybe_auto_title_before_first_message(
        session_id="ses_title_test",
        user_message="hello",
    )

    assert title_mutation.outcome == "not_applicable"
    assert fake_session_catalog_service.commands == []
    assert fake_session_service.session.title == "用户手动标题"


@pytest.mark.asyncio
async def test_auto_title_does_not_overwrite_user_title_that_matches_default_text(
    fake_session_service: _FakeSessionService,
    fake_session_catalog_service: _FakeSessionCatalogService,
    session_title_service: SessionTitleService,
) -> None:
    fake_session_service.session.title_source = "user"

    title_mutation = await session_title_service.maybe_auto_title_before_first_message(
        session_id="ses_title_test",
        user_message="hello",
    )

    assert title_mutation.outcome == "not_applicable"
    assert fake_session_service.session.title == "新会话"
    assert fake_session_catalog_service.commands == []
