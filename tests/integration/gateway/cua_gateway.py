"""正向用本机回环，反向用原生 SSH 配对、隧道和授权。"""

import asyncio
import os

if "BACKYARD_TEST_TARGET_HTTP_LOG" in os.environ:
    from app.gateway.main import app
else:
    from tests.support.e2e_control.gateway_app import app
    from tests.support.target_gateway_network import _loopback_lifespan

    app.router.lifespan_context = _loopback_lifespan


def desktop_target():
    """故障点在目标 Gateway 即将向来源写回的 HTTP 正文，不改变插件执行。"""
    from pathlib import Path
    from unittest.mock import patch

    from app.core.path_utils import get_gateway_root
    from app.gateway.credentials import FederationCredentialStore
    from app.gateway.server.service_plugin_proxy import (
        _ServiceResponse,
        send_upstream_request,
    )
    from tests.integration.gateway.test_user_data_management import (
        create_unregistered_gateway,
    )

    reverse = "BACKYARD_GATEWAY_SSH_KNOWN_HOSTS_FILE" in os.environ
    gateway = app if reverse else create_unregistered_gateway()
    marker = Path(os.environ["BACKYARD_TEST_TARGET_HTTP_LOG"]).with_name("drop-click")
    revoke = marker.with_name("revoke-image")
    stream_response = _ServiceResponse.stream_response

    async def dispatch(client, request):
        if marker.with_suffix(".restart").exists() and request.method == "POST" and "/services/mcp" in request.url.path:
            marker.with_suffix(".redispatched").touch()
        if revoke.with_suffix(".revoked").exists() and request.method == "POST" and "/services/mcp" in request.url.path:
            revoke.with_suffix(".dispatched").touch()
        return await send_upstream_request(client, request)

    async def observe(response, send):
        original = response.body_iterator

        async def before_delivery():
            async for chunk in original:
                if revoke.is_file() and b"iVBORw0KGgo" in chunk:
                    if reverse:
                        revoke.rename(revoke.with_suffix(".produced"))
                        try:
                            async with asyncio.timeout(25):
                                await asyncio.Future()
                        except asyncio.CancelledError:
                            revoke.with_suffix(".cancelled").touch()
                            raise
                    credentials = FederationCredentialStore(storage_path=get_gateway_root() / "credentials/federation.json")
                    token = response.request.headers["X-Backyard-Federation-Token"]
                    credential = credentials.verify_inbound(token)
                    assert credential.peer_gateway_id == response.route.mcp_peer
                    credentials.remove(credential.connection_id)
                    revoke.rename(revoke.with_suffix(".revoked"))
                yield chunk

        response.body_iterator = before_delivery()
        async def record(message):
            if reverse and revoke.with_suffix(".produced").exists() and b"iVBORw0KGgo" in message.get("body", b""):
                revoke.with_suffix(".leaked").touch()
            await send(message)

        await stream_response(response, record)

    async def run(scope, receive, send):
        if scope["type"] == "lifespan":
            with (patch.object(_ServiceResponse, "stream_response", observe),
                  patch("app.gateway.server.service_plugin_proxy.send_upstream_request", dispatch)):
                return await gateway(scope, receive, send)
        if scope["type"] != "http" or scope["method"] != "POST" or not scope["path"].endswith("/services/mcp/"):
            return await gateway(scope, receive, send)

        async def forward(message):
            if revoke.with_suffix(".revoked").exists() and message.get("body") and b"iVBORw0KGgo" in message["body"]:
                revoke.with_suffix(".leaked").touch()
            if marker.is_file() and b"Clicked" in message.get("body", b""):
                marker.rename(marker.with_suffix(".dropped"))
                raise ConnectionResetError("目标 Gateway 收到点击回执后中断跨端传输")
            await send(message)

        await gateway(scope, receive, forward)

    return run
