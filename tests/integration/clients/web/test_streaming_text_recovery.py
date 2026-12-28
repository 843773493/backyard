"""验证展示流换代时两个独立 Workbench 的正文和续点。"""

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


@pytest.mark.parametrize("chat_backend", ["tests.integration.clients.web.streaming_text_recovery_app:app"],
                         indirect=True, ids=["controlled-stream-epoch"])
async def test_thread_recovery(chat_backend, chat_backend_backyard_home, chat_loop_web_assets, request):
    result = await run_composer_status(
        chat_backend, chat_backend_backyard_home, chat_loop_web_assets, request, "composer_status_notices", recovery=True,
    )
    reads = sorted(sample["milliseconds"] for sample in result["warm"])
    assert len(reads) == 20 and reads[18] <= 500 and reads[-1] <= 1500
