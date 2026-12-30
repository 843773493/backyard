"""构造由模型实例持有的协议 HTTP client；只消费 owner 已准备的代理路由。"""

from __future__ import annotations

import os
from collections.abc import Callable, Iterator, Mapping
from contextlib import closing, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from importlib.metadata import PackageNotFoundError, version
from ssl import SSLContext
from typing import TYPE_CHECKING, Any

import httpx
import openai
import pydantic_core
from pydantic_core import to_json

from app.agents.sealed_assembly_dispatch import (
    begin_provider_delivery,
    begin_provider_encoding,
    is_exact_provider_replay,
    observe_provider_response,
    provider_dispatch_writes,
    sdk_history,
)
from app.domain.itemized.hashing import is_frozen_json_container
from app.runtime.http_tls import auxiliary_service_tls_context
from app.runtime.litellm_runtime import (
    AsyncHTTPHandler,
    HTTPHandler,
    litellm,
    native_stream_adapter,
)
from app.runtime.model_stream import (
    model_stream_async_transport,
    model_stream_sync_transport,
)
from app.runtime.network_proxy import ProxyRoutes
from app.services.infrastructure.provider_usage.capture import (
    observe_async_response,
    observe_async_send,
    observe_response,
    observe_send,
)

if TYPE_CHECKING:
    from app.services.infrastructure.rollout_context.provider.target_projection import (
        EncodingAttempt,
    )

try:
    _LITELLM_VERSION = version("litellm")
except PackageNotFoundError:
    _LITELLM_VERSION = None

# 工具执行间隙允许复用模型连接，保留 HTTPX 原有的池容量。
_MODEL_HTTP_LIMITS = httpx.Limits(max_connections=100, max_keepalive_connections=20, keepalive_expiry=60.0)

# 单次大正文走小批检查。投影首次冷建可接纳密集工具组，命中后只检查增量和外层。
# Unicode 码点按最多 6 字节计。前缀保留原 2 MiB 结构预算，字符串另计引号和分隔符。
_MAX_JSON_VALUES = 4096
_MAX_PREFIX_SYNTAX_BYTES = 2 << 20
_MIN_LARGE_TEXT = 256 << 10
_UNSIGNED_HEADERS = frozenset({
    "accept", "authorization", "content-type", "user-agent", "originator", "session_id",
    "chatgpt-account-id", "openai-organization", "openai-project", "openai-beta",
    "accept-encoding", "connection",
})


def _unsigned(headers: Mapping[str, object]) -> bool:
    for key, value in headers.items():
        name = key.lower()
        if name == "authorization" and value and not (isinstance(value, str) and value.startswith("Bearer ")):
            return False
        if name == "content-type" and value != "application/json":
            return False
        if name not in _UNSIGNED_HEADERS and not name.startswith("x-stainless-"):
            return False
    return True


def _plain_json(body: object, field: str, *, large_only: bool) -> bool:
    if type(body) is not dict:
        return False
    items = body.get(field)
    if type(items) is not list or (large_only and len(items) > 16) or is_exact_provider_replay():
        return False

    limit = 32 * _MAX_JSON_VALUES if large_only else _MAX_PREFIX_SYNTAX_BYTES
    remaining = limit
    chars = 0
    large = False

    def check(value: object, depth: int) -> bool:
        nonlocal remaining, chars, large
        # 字符串的键和值都已按字符计入，只需覆盖两对引号、冒号和逗号。
        # 其它值保留 64 位整数、容器和分隔符的最坏开销。小批路径仍限制 4096 项。
        kind = type(value)
        remaining -= 16 if not large_only and kind is str else 32
        if remaining < 0 or depth > 24:
            return False
        if kind is str:
            chars += len(value)
            large |= len(value) >= _MIN_LARGE_TEXT
            return True
        if kind is dict or (isinstance(value, dict) and is_frozen_json_container(value)):
            for key, child in value.items():
                if not large_only and key in {"cache_control", "prompt_cache_breakpoint", "file_id"}:
                    return False
                if type(key) is not str or not check(child, depth + 1):
                    return False
                chars += len(key)
            return True
        if kind is list or (isinstance(value, list) and is_frozen_json_container(value)):
            for child in value:
                if not check(child, depth + 1):
                    return False
            return True
        # 原 SDK 拒绝非有限数，有限浮点的指数写法也可能不同。
        return value is None or kind is bool or (kind is int and -(2**63) <= value < 2**63)

    # 消息短时跳过整个工具目录。其余值只检查 SDK 最终交付的一份容器。
    if not check(items, 1) or (large_only and not large):
        return False
    for key, value in body.items():
        if type(key) is not str or (key != field and not check(value, 1)):
            return False
        chars += len(key)
    return chars <= ((32 << 20) - limit) // 6


_SDK_PARAMS = frozenset({
    "model", "client", "custom_llm_provider", "api_key", "api_base", "organization", "timeout",
    "max_retries", "num_retries", "stream", "extra_headers", "tools", "tool_choice", "parallel_tool_calls",
    "prompt_cache_key", "reasoning_effort", "max_tokens", "max_completion_tokens", "max_output_tokens",
})
_CHAT_PARAMS = _SDK_PARAMS | {"messages", "stream_options", "n", "stop"}
_RESPONSES_PARAMS = _SDK_PARAMS | {
    "input", "instructions", "include", "store", "reasoning", "text", "extra_body", "litellm_session_id",
}


def _verified_versions() -> tuple[str, ...] | None:
    """全量快速编码和前缀拼接只接管同一组已核对过实收字节的 SDK。"""
    verified = ("1.116.0", "3.76.1", "0.28.1", "2.46.4")
    versions = (_LITELLM_VERSION, openai.__version__, httpx.__version__, pydantic_core.__version__)
    return verified if versions == verified else None


def _verified_adapter(payload: dict[str, Any], field: str) -> tuple[str, ...] | None:
    """只接纳已逐字节验证的异步流式 SDK 组合。需要全量输入的 SDK 功能在切片前退出。"""
    versions = _verified_versions()
    if versions is None:
        return None
    chat = field == "messages"
    provider = payload.get("custom_llm_provider")
    if (provider != "openai" and (chat or provider != "chatgpt")
            or type(payload.get("client")) is not (AsyncOpenAI if chat else _ProviderAsyncHTTPHandler)
            or payload.get("stream") is not True or payload.get("max_retries") != 0 or payload.get("num_retries") != 0
            or not payload.keys() <= (_CHAT_PARAMS if chat else _RESPONSES_PARAMS)
            or payload.get("extra_body") and (provider != "chatgpt" or payload["extra_body"] != {"instructions": ""})
            or not _unsigned(payload.get("extra_headers") or {}) or is_exact_provider_replay()):
        return None
    if (litellm.openai_system_messages_first or litellm.enable_anthropic_prompt_caching
            or litellm.drop_params or litellm.modify_params
            or litellm.cache is not None or not litellm.disable_token_counter or litellm.add_function_to_prompt
            or litellm.logging_callback_manager.get_all_callbacks() or litellm.input_callback
            or litellm._async_input_callback or litellm.pre_call_rules or litellm.post_call_rules
            or litellm.model_alias_map or litellm.fallbacks or litellm.context_window_fallbacks
            or any(not isinstance(tool, dict) or tool.get("type") != "function" for tool in payload.get("tools", ()))):
        return None
    base = payload.get("api_base") or ""
    if any(char in base for char in "?#@"):
        return None
    adapter = native_stream_adapter(payload, chat=chat)
    if adapter is None:
        return None
    identity = (field, provider, base, *adapter, *versions)
    if provider != "chatgpt":
        return identity
    # SDK 的默认说明可变，核对本次已冻结的 developer 首项，不能仅凭配置名称复用。
    items = payload[field]
    first = items[0] if items else None
    if not isinstance(first, dict) or first.get("role") != "developer" or first.get("type") != "message":
        return None
    content = first.get("content")
    if not isinstance(content, list) or len(content) != 1 or not isinstance(content[0], dict):
        return None
    text = content[0].get("text")
    if content[0].get("type") != "input_text" or not isinstance(text, str):
        return None
    return (*identity, text)


@dataclass(slots=True)
class _Delivery:
    field: str
    attempt: EncodingAttempt | None
    error: Exception | None = None


_DELIVERY: ContextVar[_Delivery | None] = ContextVar("provider_sdk_delivery", default=None)


@contextmanager
def sdk_delivery(payload: dict[str, Any], field: str) -> Iterator[dict[str, Any]]:
    """每次发送独立借用字节。完整冻结输入留给原调用和重试，SDK 只取得可写的本次输入。"""
    items = payload.get(field)
    if not isinstance(items, list) or not is_frozen_json_container(items):
        yield payload
        return
    adapter = _verified_adapter(payload, field)
    attempt = begin_provider_encoding(adapter, items) if adapter is not None else None
    if attempt is None:
        yield {**payload, field: sdk_history(items)}
        return
    with closing(attempt):
        delta = items[attempt.offset:]
        # 冻结输入可能含浮点、过大的单次增量或要求跨消息重排的缓存标记。
        # 此处还持有完整输入，可安全放弃复用。SDK 转换后的实际类型在最终入口复核。
        body = {key: value for key, value in payload.items() if key not in {
            "client", "timeout", "api_key", "extra_headers", "api_base", "organization",
        }}
        body[field] = delta
        if not _plain_json(body, field, large_only=False):
            yield {**payload, field: sdk_history(items)}
            return
        delivery = _Delivery(field, attempt)
        token = _DELIVERY.set(delivery)
        try:
            yield {**payload, field: sdk_history(delta)}
        except Exception:
            # SDK 会把本地编码错误包装成可重试的网络错误，保留原异常及未发送的事实。
            if delivery.error is not None:
                raise delivery.error from None
            raise
        finally:
            _DELIVERY.reset(token)
            delivery.attempt = None
            delivery.error = None


def _encode_prefix(body: dict[str, Any], field: str, attempt: EncodingAttempt) -> bytes:
    """数组元素块不含括号。按原字段顺序编码，所有块仅在交付完整正文时连续拼接一次。"""
    blocks = attempt.borrow_blocks()
    if attempt.offset and not blocks:
        raise ValueError("编码前缀不可用，拒绝发送不完整的历史")
    block = to_json(body[field])[1:-1]
    parts = [b"{"]
    for key, value in body.items():
        if len(parts) > 1:
            parts.append(b",")
        parts.extend((to_json(key), b":"))
        if key != field:
            parts.append(to_json(value))
            continue
        parts.append(b"[")
        for previous in blocks:
            parts.extend((previous, b","))
        if block:
            parts.append(block)
        elif blocks:
            parts.pop()
        parts.append(b"]")
    parts.append(b"}")
    content = b"".join(parts)
    attempt.publish(block)
    return content


def _content(body: Any, field: str, *, eligible: bool) -> bytes | None:
    delivery = _DELIVERY.get()
    if delivery is None:
        if not eligible or _verified_versions() is None:
            return None
        return to_json(body) if _plain_json(body, field, large_only=True) else None
    # Chat 经 OpenAI.post 编码后还会进入同一 HTTPX 客户端，此时已没有待编码的 JSON。
    if delivery.field != field and body is None:
        return None
    attempt = delivery.attempt
    if attempt is None:
        raise RuntimeError("模型请求的编码尝试已结束")
    try:
        if delivery.field == field and eligible and _plain_json(body, field, large_only=False):
            return _encode_prefix(body, field, attempt)
        if attempt.offset:
            raise ValueError("最终 SDK 请求已不满足增量拼接条件，拒绝发送不完整的历史")
        return None
    except Exception as error:
        delivery.error = error
        raise


def _chat_content(client: openai.OpenAI | openai.AsyncOpenAI, path: str, kwargs: dict[str, Any]) -> None:
    options = kwargs.get("options", {})
    extra = options.get("extra_json")
    excluded = (path != "/chat/completions" or kwargs.get("files") is not None or kwargs.get("content") is not None
            or (extra is not None and (type(extra) is not dict or extra)) or options.get("params") or client.base_url.query
            or client.default_query or not _unsigned(options.get("headers", {})) or not _unsigned(client.default_headers))
    if (content := _content(kwargs.get("body"), "messages", eligible=not excluded)) is not None:
        # LiteLLM 没有扩展参数时也交付空字典，OpenAI 仍会把它当成待合并正文。
        if extra is not None:
            kwargs["options"] = {key: value for key, value in options.items() if key != "extra_json"}
        kwargs.pop("body")
        kwargs["content"] = content


# SDK 以类名组成 User-Agent，沿用原名。只接管实例上的公开入口。
class OpenAI(openai.OpenAI):
    def post(self, path: str, **kwargs: Any) -> Any:
        _chat_content(self, path, kwargs)
        return super().post(path, **kwargs)


class AsyncOpenAI(openai.AsyncOpenAI):
    async def post(self, path: str, **kwargs: Any) -> Any:
        _chat_content(self, path, kwargs)
        return await super().post(path, **kwargs)


def _responses_content(client: httpx.Client | httpx.AsyncClient, method: str, url: str | httpx.URL,
                       kwargs: dict[str, Any]) -> None:
    excluded = (method != "POST" or not str(url).endswith("/responses") or kwargs.get("params") or client.params
            or not _unsigned(client.headers)
            or any(kwargs.get(key) is not None for key in ("content", "data", "files")))
    headers = httpx.Headers(kwargs.get("headers"))
    content = _content(kwargs.get("json"), "input", eligible=not excluded and _unsigned(headers))
    if content is not None:
        kwargs.pop("json")
        kwargs["content"] = content
        headers.setdefault("Content-Type", "application/json")
        kwargs["headers"] = headers


@contextmanager
def _physical_send(request: httpx.Request) -> Iterator[None]:
    """模型专用客户端的每次 SDK 尝试均重新准入，包括短连接重试。"""
    if request.method != "POST" or (delivery := begin_provider_delivery()) is None:
        yield
        return
    previous = delivery.received
    if not previous:
        delivery.received = None

    try:
        yield
    except (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout):
        if delivery.pending:
            delivery.pending = False
            delivery.received = previous
            if writes := provider_dispatch_writes():
                writes.cancel_unsent_attempt()
        raise


def _response(response: httpx.Response) -> None:
    # 代理错误和鉴权失败不能证明模型已接收输入。
    if response.request.method == "POST":
        observe_provider_response(accepted=response.is_success)


async def _async_response(response: httpx.Response) -> None:
    _response(response)


class _ProviderClient(httpx.Client):
    def send(self, request: httpx.Request, **kwargs: Any) -> httpx.Response:
        if request.method == "POST" and (writes := provider_dispatch_writes()):
            writes.wait_provider_dispatch_sync()
        with _physical_send(request):
            return super().send(request, **kwargs)

    def build_request(self, method: str, url: str | httpx.URL, **kwargs: Any) -> httpx.Request:
        _responses_content(self, method, url, kwargs)
        return super().build_request(method, url, **kwargs)


class _ProviderAsyncClient(httpx.AsyncClient):
    async def send(self, request: httpx.Request, **kwargs: Any) -> httpx.Response:
        if request.method == "POST" and (writes := provider_dispatch_writes()):
            await writes.wait_provider_dispatch()
        with _physical_send(request):
            return await super().send(request, **kwargs)

    def build_request(self, method: str, url: str | httpx.URL, **kwargs: Any) -> httpx.Request:
        _responses_content(self, method, url, kwargs)
        return super().build_request(method, url, **kwargs)


class _NoAuthentication(httpx.Auth):
    """显式无认证在发送边界移除 LiteLLM 从环境补入的认证头。"""

    def auth_flow(self, request: httpx.Request) -> Iterator[httpx.Request]:
        request.headers.pop("Authorization", None)
        request.headers.pop("X-Api-Key", None)
        yield request


class _OmitEmptyAuthorization(httpx.Auth):
    """SDK 用空认证头声明匿名请求；实际发送时移除，保留显式配置的认证头。"""

    def auth_flow(self, request: httpx.Request) -> Iterator[httpx.Request]:
        if request.headers.get("Authorization") == "":
            del request.headers["Authorization"]
        yield request


class _ProviderAsyncHTTPHandler(AsyncHTTPHandler):
    """沿 SDK 创建钩子固定策略；短连接重试也不改读隐式环境。"""

    def __init__(self, factory: Callable[[], httpx.AsyncClient]) -> None:
        self._provider_client_factory = factory
        super().__init__()
        # 与 SDK 的外部 client setter 保持同一所有权；驻留池只由模型 owner 关闭。
        self._owns_client = False

    def create_client(self, timeout: float | httpx.Timeout | None = None, **_kwargs: object) -> httpx.AsyncClient:
        client = self._provider_client_factory()
        if timeout is not None:
            client.timeout = httpx.Timeout(timeout)
        return client


def _provider_tls_context() -> SSLContext:
    # 未显式配置证书时，HTTPX 与辅助服务都使用 certifi 默认信任链。
    if os.environ.get("SSL_CERT_FILE") or os.environ.get("SSL_CERT_DIR"):
        return httpx.create_ssl_context(trust_env=True)
    return auxiliary_service_tls_context(http2=True)


def _async_client_factory(*, routes: ProxyRoutes, auth: httpx.Auth | None) -> Callable[[], httpx.AsyncClient]:
    verify = _provider_tls_context()

    def transport(proxy: httpx.Proxy | None = None) -> httpx.AsyncBaseTransport:
        # 直连与 CONNECT 隧道都由 TLS 协商协议，保留 HTTP/1.1，不重发请求。
        return model_stream_async_transport(
            lambda: httpx.AsyncHTTPTransport(
                proxy=proxy, verify=verify, trust_env=False, http2=True, limits=_MODEL_HTTP_LIMITS,
            ),
        )

    def create_client() -> httpx.AsyncClient:
        # 默认出口及各代理出口都经过同一录放 owner；重试各自持有新池。
        mounts = {pattern: None if proxy is None else transport(proxy) for pattern, proxy in routes.routes}
        return _ProviderAsyncClient(event_hooks={"request": [observe_async_send], "response": [_async_response, observe_async_response]},
                                transport=transport(), trust_env=False, verify=verify, mounts=mounts, auth=auth)

    return create_client


def _sync_client(*, routes: ProxyRoutes, auth: httpx.Auth | None) -> httpx.Client:
    verify = _provider_tls_context()

    def transport(proxy: httpx.Proxy | None = None) -> httpx.BaseTransport:
        return model_stream_sync_transport(
            lambda: httpx.HTTPTransport(
                proxy=proxy, verify=verify, trust_env=False, http2=True, limits=_MODEL_HTTP_LIMITS,
            ),
        )

    mounts = {pattern: None if proxy is None else transport(proxy) for pattern, proxy in routes.routes}
    return _ProviderClient(event_hooks={"request": [observe_send], "response": [_response, observe_response]},
                       transport=transport(), trust_env=False, verify=verify, mounts=mounts, auth=auth)


def build_provider_http_handler(*, is_async: bool, routes: ProxyRoutes, no_auth: bool) -> AsyncHTTPHandler | HTTPHandler:
    """Anthropic 和 Responses 使用 LiteLLM handler，外部注入的 httpx client 由调用方关闭。"""
    if is_async:
        return _ProviderAsyncHTTPHandler(_async_client_factory(routes=routes, auth=_NoAuthentication() if no_auth else None))
    return HTTPHandler(client=_sync_client(routes=routes, auth=_NoAuthentication() if no_auth else None))


def build_provider_openai_client(
    *,
    is_async: bool,
    base_url: str | None,
    api_key: str | None,
    routes: ProxyRoutes,
) -> Any:
    """Chat Completions 使用 OpenAI SDK client，并沿其 close 关闭连接池。"""
    auth = _OmitEmptyAuthorization() if api_key == "" else None
    client_type = AsyncOpenAI if is_async else OpenAI
    return client_type(
        api_key=api_key,
        _enforce_credentials=api_key != "",
        default_headers={"Authorization": ""} if api_key == "" else None,
        base_url=base_url,
        http_client=_async_client_factory(routes=routes, auth=auth)() if is_async else _sync_client(routes=routes, auth=auth),
    )


__all__ = [
    "build_provider_http_handler",
    "build_provider_openai_client",
    "sdk_delivery",
]
