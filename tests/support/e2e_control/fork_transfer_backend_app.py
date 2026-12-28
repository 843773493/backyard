"""在指定 Fork 的第二块真实 HTTP 响应中途断开连接。"""

import json
import os

from starlette.types import Message, Receive, Scope, Send

from tests.support.e2e_control.backend_app import app as backend

# isort: split
from app.core.phase_observer import observe_phase
from app.schemas.internal_v2.session_fork_transfer import FORK_TRANSFER_CHUNK_BYTES

_KEY = os.environ["BACKYARD_TEST_INTERRUPT_FORK_KEY"]


async def app(scope: Scope, receive: Receive, send: Send) -> None:
    if scope["type"] != "http" or scope["path"] != "/api/v1/sessions/fork-transfer":
        await backend(scope, receive, send)
        return
    body = bytearray()
    interrupted = None

    async def read_request() -> Message:
        message = await receive()
        if message["type"] == "http.request":
            body.extend(message["body"])
        return message

    async def send_response(message: Message) -> None:
        nonlocal interrupted
        if message["type"] == "http.response.start" and message["status"] == 200:
            payload = json.loads(body)
            if (
                payload["request"]["idempotency_key"] == _KEY and payload["action"] == "chunk"
                and payload["offset"] == FORK_TRANSFER_CHUNK_BYTES
                and payload["file_name"] == f'{payload["capture"]["source_session_id"]}/rollout/index.sqlite'
            ):
                interrupted = payload
        if interrupted and message["type"] == "http.response.body":
            encoded = message["body"]
            prefix = encoded[:len(encoded) // 2]
            # 保留原 Content-Length，交给实际 Gateway HTTP 客户端识别短读。
            await send({**message, "body": prefix, "more_body": True})
            await observe_phase(interrupted["capture"]["copy_operation_id"], "test.fork.partial_response", details={
                "file_name": interrupted["file_name"], "offset": interrupted["offset"],
                "sent_bytes": len(prefix), "total_bytes": len(encoded),
                "chunk_sha256": json.loads(encoded)["data"]["chunk_sha256"],
            })
            raise ConnectionResetError("测试中断已发送部分字节的 Fork 分块响应")
        await send(message)

    await backend(scope, read_request, send_response)
