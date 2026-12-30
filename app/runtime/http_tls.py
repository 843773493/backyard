"""原生辅助服务复用 HTTPX 的默认信任上下文，避免每次请求重载证书。"""

from __future__ import annotations

from functools import cache
from ssl import SSLContext


@cache
def auxiliary_service_tls_context(*, http2: bool = False) -> SSLContext:
    """httpcore 建连时会改写 ALPN，按协议策略隔离缓存，避免并发连接相互覆盖。"""
    import httpx

    return httpx.create_ssl_context(trust_env=False)
