"""服务单测共用的显式会话准入装具，不替代真实 catalog 集成验证。"""

import pytest


class _TestSessionLifecycleGuard:
    def __init__(self) -> None:
        self.checked_session_ids: list[str] = []

    def __call__(self, session_id: str) -> None:
        prefix, separator, identity = session_id.partition("_")
        if prefix not in {"ses", "session"} or not separator or not identity:
            raise AssertionError(f"测试传入了无效的伪 Session identity: {session_id!r}")
        self.checked_session_ids.append(session_id)


@pytest.fixture
def session_lifecycle_guard() -> _TestSessionLifecycleGuard:
    """仅为 Job 显式端口单测校验伪 identity；真实 catalog 由集成装具保护。"""
    return _TestSessionLifecycleGuard()


