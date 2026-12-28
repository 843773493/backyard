"""验证原过程回收时两个独立 Workbench 的历史、提醒和续接。"""

import pytest

from tests.harness.python.web_workbench import (
    web_workbench_assets as web_workbench_assets,  # noqa: PLC0414
)
from tests.integration.clients.web.test_async_user_questions import run_composer_status
from tests.integration.clients.web.test_basic_chat_tool_loop import (
    chat_backend as chat_backend,  # noqa: PLC0414
)
from tests.integration.clients.web.test_basic_chat_tool_loop import (
    chat_backend_backyard_home as chat_backend_backyard_home,  # noqa: PLC0414
)
from tests.integration.clients.web.test_basic_chat_tool_loop import (
    chat_loop_web_assets as chat_loop_web_assets,  # noqa: PLC0414
)


@pytest.mark.parametrize("chat_backend", ["tests.integration.clients.web.message_stream_retirement_app:app"],
                         indirect=True, ids=["bounded-retirement"])
async def test_retirement_preserves_history_and_notices(chat_backend, chat_backend_backyard_home, chat_loop_web_assets, request):
    result = await run_composer_status(
        chat_backend, chat_backend_backyard_home, chat_loop_web_assets, request, "composer_status_notices", retirement=True,
    )
    retirement = result["retirement"]
    assert retirement["batch"]["expired"] >= 1
    assert retirement["batch"]["released_bytes"] == 0
    assert retirement["reconnectMilliseconds"] <= 2000
    assert retirement["warmP95"] <= 500 and retirement["warmMax"] <= 1500
