"""保留真实 Gateway 和业务端口，仅模拟旧联邦握手不声明新操作。"""

from app.gateway.federation import endpoint
from app.gateway.main import app  # noqa: F401 - 隔离测试进程的 ASGI 入口

_build_hello = endpoint.build_hello_payload


def _legacy_welcome(*, local_gateway_id: str, public_key_pem: str, channel_epoch: int) -> dict[str, object]:
    payload = _build_hello(local_gateway_id=local_gateway_id, public_key_pem=public_key_pem, channel_epoch=channel_epoch)
    del payload["capabilities"]
    return payload


endpoint.build_hello_payload = _legacy_welcome
