"""入口已收到目标的真实回执后，截断首次写回，随后两次查验只交付普通 404。"""

from starlette.responses import JSONResponse, Response
from starlette.types import Message, Receive, Scope, Send

from app.gateway.main import app as gateway

_pending: dict[str, int] = {}


async def app(scope: Scope, receive: Receive, send: Send) -> None:
    if scope["type"] != "http" or not scope["path"].startswith("/api/v1/agent-memory/writes/"):
        await gateway(scope, receive, send)
        return
    path = scope["path"]
    write = scope["method"] == "POST"
    if not write and not _pending.get(path):
        await gateway(scope, receive, send)
        return
    request_id = dict(scope["headers"])[b"x-request-id"].decode()
    original = bytearray()

    async def intercept(message: Message) -> None:
        if message["type"] == "http.response.start":
            assert message["status"] == 200
            assert dict(message["headers"])[b"x-request-id"].decode() == request_id
            return
        original.extend(message.get("body", b""))
        if message.get("more_body"):
            return
        if write:
            assert path not in _pending
            _pending[path] = 2
            response = Response(bytes(original[:-1]), media_type="application/json", headers={"X-Request-ID": request_id})
        else:
            _pending[path] -= 1
            response = JSONResponse({"request_id": request_id, "detail": "Not Found"}, status_code=404,
                                    headers={"X-Request-ID": request_id})
        await response(scope, receive, send)

    await gateway(scope, receive, intercept)
