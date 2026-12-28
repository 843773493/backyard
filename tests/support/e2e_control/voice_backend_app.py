"""独立语音用例进程。先绑定同一套通信观测，再限定本次语音出口。"""

import json
import os
from functools import partial

from tests.support.e2e_control.communication_backend_app import app
from tests.support.voice_exchange import VoiceExchange

scenario = json.loads(os.environ.pop("BACKYARD_TEST_VOICE_EXCHANGE"))
desktop = scenario.pop("desktop", None)
exchange = VoiceExchange(**scenario)
if desktop:
    from app.domain.itemized.identity.tool_call_identity import provider_tool_call_id
    from app.main import _model_stream_controller
    from app.services.orchestration.execution_step import runner
    from app.testing.model_stream import matcher
    from tests.e2e.clients.web.cua_voice_inputs import desktop_inputs, desktop_response
    from tests.support.e2e_control.tool_observations import ObservedCanonicalItemSink

    searches = {}

    class DesktopSink(ObservedCanonicalItemSink):
        async def complete_tool_result(self, completion):
            item = await super().complete_tool_result(completion)
            payload = item.payload
            if payload.get("name") == "search_tools" and payload["execution_confirmed"] and payload["tool_outcome"] == "success":
                call_id = provider_tool_call_id(item.projection_identity, completion.tool_call_id)
                key = (self._session_id, self._thread_id, call_id)
                if key in searches:
                    raise ValueError("同一桌面发现调用有多份回执")
                searches[key] = payload["content"]
            return item

    runner.CanonicalItemSink = DesktopSink
    matcher.normalize_verified_inputs = partial(desktop_inputs, target=desktop, searches=searches)
    _model_stream_controller.ensure_installed()
    _model_stream_controller.transport.observe_response = partial(desktop_response, call=exchange.call)
exchange.bind()

__all__ = ["app"]
