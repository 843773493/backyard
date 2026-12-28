"""只给控制时序场景选择专用观察进程，沿用正式 Gateway 及受控端口。"""

from functools import partial

from tests.support.e2e_control.gateway_app import (
    app,
    local_workspace,
    start_local_backend_process,
)

__all__ = ["app"]

local_workspace.start_local_backend_process = partial(
    start_local_backend_process, asgi_app="tests.integration.clients.web.control_timing_backend:app",
)
