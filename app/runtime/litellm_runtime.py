"""统一 SDK 懒加载；公共模型目录本地优先，远程刷新不占用业务期限。"""

from __future__ import annotations

import asyncio
import importlib
import json
import logging
import os
import sys
import tempfile
import time
from collections.abc import Mapping
from copy import deepcopy
from hashlib import sha256
from importlib.metadata import distribution
from pathlib import Path
from threading import Event, Lock, Thread
from types import ModuleType
from typing import TYPE_CHECKING, Any

import httpx

from app.runtime.network_proxy import ProxyRoutes

if TYPE_CHECKING:
    import litellm
    from langchain_litellm import ChatLiteLLM
    from litellm.llms.custom_httpx.http_handler import AsyncHTTPHandler, HTTPHandler

__all__ = ["AsyncHTTPHandler", "ChatLiteLLM", "HTTPHandler", "litellm"]

logger = logging.getLogger(__name__)
_LOCAL_ONLY = "LITELLM_LOCAL_MODEL_COST_MAP"
_import_lock = Lock()
_import_local_only: bool | None = None
_runtime_lock = Lock()
_runtime: ModelMetadataRuntime | None = None
_owner_runtimes: dict[str, tuple[str, ModelMetadataRuntime]] = {}
_retired_runtimes: dict[str, list[ModelMetadataRuntime]] = {}


def _import_litellm() -> ModuleType:
    global _import_local_only
    with _import_lock:
        if "litellm" in sys.modules:
            sdk = importlib.import_module("litellm")
        else:
            previous = os.environ.get(_LOCAL_ONLY)
            # TODO: 上游提供无网络导入参数后移除此临时开关；不修改 SDK 的下载函数。
            _import_local_only = (previous or "").lower() == "true"
            os.environ[_LOCAL_ONLY] = "true"
            try:
                sdk = importlib.import_module("litellm")
            finally:
                if previous is None:
                    os.environ.pop(_LOCAL_ONLY, None)
                else:
                    os.environ[_LOCAL_ONLY] = previous
                _import_local_only = None
        # Backyard 使用上游返回的用量，关闭 LiteLLM 的本地估算以免在请求中加载分词器。
        sdk.disable_token_counter = True
        return sdk


def _local_only_mode() -> bool:
    # 不等待后台 SDK 导入，也不能把导入期临时值当成用户配置。
    importing = _import_local_only
    return importing if importing is not None else os.environ.get(_LOCAL_ONLY, "").lower() == "true"


def chatgpt_default_instructions() -> str:
    """冻结 ChatGPT 适配器本来会补入的说明，保留 SDK 的配置语义。"""
    _import_litellm()
    from litellm.llms.chatgpt.common_utils import get_chatgpt_default_instructions

    return get_chatgpt_default_instructions()


def native_stream_adapter(payload: Mapping[str, Any], *, chat: bool) -> tuple[str, str] | None:
    """沿 LiteLLM 的元数据入口核实实际协议。查询模型身份不能触发认证或读取用户凭据。"""
    _import_litellm()
    from litellm.litellm_core_utils.get_llm_provider_logic import (
        resolve_model_and_provider_for_metadata,
    )
    from litellm.llms.chatgpt.responses.transformation import ChatGPTResponsesAPIConfig
    from litellm.llms.openai.chat.gpt_reasoning_transformation import OpenAIGPT5Config
    from litellm.llms.openai.chat.gpt_transformation import (
        OpenAIGPTConfig,
        OpenAIUnknownModelConfig,
    )
    from litellm.llms.openai.responses.transformation import OpenAIResponsesAPIConfig
    from litellm.responses.bridge_check import responses_api_bridge_check
    from litellm.responses.main import native_responses_dispatch
    from litellm.types.utils import LlmProviders
    from litellm.utils import ProviderConfigManager, declares_system_first

    requested = payload["model"]
    provider = payload["custom_llm_provider"]
    base = payload.get("api_base")
    if chat:
        model, route = resolve_model_and_provider_for_metadata(requested, provider, base)
        if route != provider:
            return None
        # 工具与推理参数可令 SDK 将 Chat 改走 Responses，不能在该分支截短消息。
        info, model = responses_api_bridge_check(
            model, provider, tools=payload.get("tools"), reasoning_effort=payload.get("reasoning_effort"),
            api_base=base,
        )
        if info.get("mode") == "responses":
            return None
        config = ProviderConfigManager.get_provider_chat_config(model, LlmProviders(provider))
        if type(config) not in (OpenAIGPTConfig, OpenAIGPT5Config, OpenAIUnknownModelConfig):
            return None
    else:
        dispatch = native_responses_dispatch(requested, provider, None, base)
        if dispatch is None:
            return None
        model, config = dispatch.model, dispatch.provider_config
        if type(config) is not (ChatGPTResponsesAPIConfig if provider == "chatgpt" else OpenAIResponsesAPIConfig):
            return None
    if (declares_system_first(model, provider, None)
            or config.should_fake_stream(model=model, stream=True, custom_llm_provider=provider)):
        return None
    return model, type(config).__name__


def model_request_url(connection: Mapping[str, Any]) -> str:
    """显式模型测试使用实际 SDK 的地址规则，不创建客户端或发起网络调用。"""
    _import_litellm()
    from litellm.secret_managers.main import get_secret_bool
    from litellm.types.utils import LlmProviders
    from litellm.utils import ProviderConfigManager

    protocol = connection["api_mode"]["protocol"]
    provider = connection["custom_llm_provider"]
    endpoint = connection["endpoint"]
    if protocol == "anthropic_messages":
        # TODO: LiteLLM 将 main._complete_anthropic 的地址准备公开后直接调用它。
        if not get_secret_bool("LITELLM_ANTHROPIC_DISABLE_URL_SUFFIX") and not endpoint.endswith("/v1/messages"):
            endpoint += "/v1/messages"
        return endpoint
    if protocol == "responses":
        if provider == "chatgpt":
            # TODO: SDK 提供无认证副作用的地址准备入口后直接复用；当前构造器会创建令牌目录。
            # 与 ChatGPTResponsesAPIConfig.get_complete_url 的显式 api_base 分支一致。
            return endpoint.rstrip("/") + "/responses"
        config = ProviderConfigManager.get_provider_responses_api_config(provider, connection["model"], api_base=endpoint)
        if config is None:
            raise ValueError(f"Provider {provider} 没有 Responses 地址合同")
        return config.get_complete_url(api_base=endpoint, litellm_params={})
    config = ProviderConfigManager.get_provider_chat_config(connection["model"], LlmProviders(provider))
    if config is None:
        raise ValueError(f"Provider {provider} 没有 Chat Completions 地址合同")
    return config.get_complete_url(api_base=endpoint, api_key=None, model=connection["model"],
                                   optional_params={}, litellm_params={})


def anthropic_request_body(
    payload: Mapping[str, Any], *, allow_reasoning_params: bool = False,
) -> dict[str, Any]:
    """用 LiteLLM 生成一次最终 Anthropic 正文，供封存和直接发送。"""
    sdk = _import_litellm()
    from litellm.utils import get_optional_params

    params = deepcopy(dict(payload))
    model = params.pop("model")
    messages = params.pop("messages")
    config = sdk.AnthropicConfig()
    messages = config.translate_developer_role_to_system_role(
        messages=messages, model=model, custom_llm_provider="anthropic",
        api_base=params.get("api_base"), model_info=params.get("model_info"),
    )
    # 配置已声明思考能力时，放行 LiteLLM 目录未知的自定义模型；映射仍由 SDK 负责。
    allowed = (["reasoning_effort", "thinking"] if allow_reasoning_params else None)
    options = get_optional_params(
        model=model, messages=messages, custom_llm_provider="anthropic",
        allowed_openai_params=allowed, **params,
    )
    # Anthropic 正文没有 reasoning_effort 字段；SDK 在放行路径上会保留原始键。
    options.pop("reasoning_effort", None)
    # 与原 handler 一致：流模式在完成正文转换后写入，内部控制值不进入 HTTP 正文。
    # TODO: LiteLLM 公开 handler 的最终正文转换后，直接复用并移除此处控制字段拆分。
    stream = options.pop("stream", None)
    options.pop("json_mode", None)
    options.pop("is_vertex_request", None)
    options.pop("vertex_count_tokens_location", None)
    body = config.transform_request(model=model, messages=messages, optional_params=options,
                                    litellm_params={}, headers={})
    if stream:
        body["stream"] = True
    return body


def openrouter_chat_defaults(model: str) -> dict[str, Any]:
    """只解析 SDK 的路由名称和正文默认值，不二次转换消息、工具或显式参数。"""
    sdk = _import_litellm()
    resolved, _, _, _ = sdk.get_llm_provider(model=model, custom_llm_provider="openrouter")
    defaults = sdk.OpenrouterConfig().transform_request(
        model=resolved, messages=[], optional_params={}, litellm_params={}, headers={},
    )
    defaults.pop("messages")
    return defaults


def mapped_chat_parameters(
    *, model: str, custom_llm_provider: str, parameters: Mapping[str, Any],
    messages: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """把 Chat 参数交给 LiteLLM 映射成最终可选参数；扩展正文仍按原样进入正文。"""
    _import_litellm()
    from litellm.utils import get_optional_params

    from app.agents.providers.request_parameters import WIRE_EXCLUDED_KEYS

    params = {key: value for key, value in parameters.items() if key not in WIRE_EXCLUDED_KEYS}
    extra_body = params.pop("extra_body", None)
    model_name = params.pop("model", None)
    # completion() 默认传 None；get_optional_params() 自身默认 False，会把缺省写进封存正文。
    params.setdefault("stream", None)
    mapped = get_optional_params(
        model=model, custom_llm_provider=custom_llm_provider, messages=messages, **params,
    )
    if model_name is not None:
        mapped["model"] = model_name
    if extra_body is not None:
        mapped["extra_body"] = extra_body
    return mapped


def validate_reasoning_effort_supported(
    *, model: str, custom_llm_provider: str, parameters: Mapping[str, Any],
) -> None:
    """按 LiteLLM 目录声明的档位快速失败；目录没有声明时交给上游判断。"""
    effort = parameters.get("reasoning_effort")
    if not isinstance(effort, str):
        return
    sdk = _import_litellm()
    from litellm.litellm_core_utils.reasoning_effort_capability import (
        resolve_supported_reasoning_efforts,
    )

    entry = sdk.model_cost.get(f"{custom_llm_provider}/{model}") or sdk.model_cost.get(model)
    if not isinstance(entry, dict):
        return
    supported = resolve_supported_reasoning_efforts(entry, deployment_is_mapped=True)
    if supported is None or effort in supported:
        return
    allowed = "、".join(supported) if supported else "无"
    raise ValueError(
        f"{custom_llm_provider}/{model} 不支持 reasoning_effort={effort!r}；"
        f"LiteLLM 目录声明可用档位：{allowed}"
    )


class ModelMetadataRuntime:
    """同一 Workspace／有效路由共享刷新；后台只发布缓存，后续读取才采用。"""

    def __init__(
        self, *, cache_root: Path | None, routes: ProxyRoutes | None = None,
        refresh_timeout_seconds: float = 30, freshness_seconds: float = 86400,
        retry_interval_seconds: float = 300,
    ) -> None:
        if min(
            refresh_timeout_seconds, freshness_seconds, retry_interval_seconds,
        ) <= 0:
            raise ValueError("模型目录刷新期限和缓存期限必须为正数")
        self._cache_root = cache_root
        self._routes = routes
        self._refresh_timeout = refresh_timeout_seconds
        self._freshness = freshness_seconds
        self._retry_interval = retry_interval_seconds
        self._lock = Lock()
        self._finished = Event()
        self._catalog: dict[str, object] | None = None
        self._worker: Thread | None = None
        self._pending: dict[str, object] | None = None
        self._next_refresh = 0.0
        self._source_url = ""
        self._cache_path: Path | None = None
        self._closed = False
        self._refresh_loop: asyncio.AbstractEventLoop | None = None
        self._refresh_task: asyncio.Task[object] | None = None

    def catalog(self) -> Mapping[str, object]:
        """配置读取只加载数据文件；不导入 SDK、不联网，也不另建缓存。"""
        with self._lock:
            if self._catalog is None:
                bundled = distribution("litellm").locate_file("litellm/model_prices_and_context_window_backup.json")
                self._catalog = json.loads(bundled.read_text(encoding="utf-8"))
                self._source_url = os.environ.get("LITELLM_MODEL_COST_MAP_URL",
                    "https://raw.githubusercontent.com/BerriAI/litellm/main/model_prices_and_context_window.json")
                self._cache_path = (self._cache_root / (sha256(self._source_url.encode()).hexdigest() + ".json")
                                    if self._cache_root is not None else None)
                if self._cache_path is not None and not _local_only_mode():
                    self._load_cache()
            self._adopt_pending()
            return self._catalog

    def refresh(self) -> None:
        """准备本 owner 的本地目录，再调度有界下载；SDK 导入也留在后台。"""
        self.catalog()
        with self._lock:
            if self._closed:
                raise RuntimeError("模型目录 owner 已关闭")
            if not _local_only_mode() and self._routes is not None and time.monotonic() >= self._next_refresh and (
                self._worker is None or not self._worker.is_alive()
            ):
                self._finished.clear()
                self._next_refresh = time.monotonic() + self._retry_interval
                self._worker = Thread(target=self._refresh, name="model-metadata-refresh", daemon=True)
                self._worker.start()

    def _adopt_pending(self) -> None:
        if self._pending is not None and not self._closed:
            self._catalog = self._pending
            self._pending = None

    def _load_cache(self) -> None:
        assert self._cache_path is not None
        if not self._cache_path.exists():
            return
        try:
            cached = json.loads(self._cache_path.read_text(encoding="utf-8"))
            if not isinstance(cached, dict) or cached.get("source_url") != self._source_url:
                raise ValueError("模型目录缓存来源不匹配")
            catalog = cached["catalog"]
            fetched_at = cached["fetched_at"]
            if not isinstance(fetched_at, (int, float)) or not isinstance(catalog, dict):
                raise TypeError("模型目录缓存结构无效")
            if not catalog or not all(isinstance(item, dict) for item in catalog.values()):
                raise ValueError("模型目录缓存条目无效")
        except (OSError, ValueError, TypeError, KeyError) as error:
            logger.warning("模型目录缓存不可用，使用已有目录: path=%s error=%s", self._cache_path, error)
            return
        self._catalog = catalog
        self._next_refresh = time.monotonic() + max(0, self._freshness - (time.time() - fetched_at))
        logger.info("已加载模型目录缓存: source=%s fetched_at=%s", self._source_url, fetched_at)

    async def _download(self) -> dict[str, object] | None:
        _import_litellm()
        from litellm.litellm_core_utils.get_model_cost_map import (
            RETRYABLE_FETCH_STATUS_CODES,
            ModelCostMap,
            RustRejected,
            fetch_policy,
            model_cost_inputs,
        )
        from litellm.litellm_core_utils.offline_mode import is_offline_mode
        from litellm.utils import calculate_retry_after

        if is_offline_mode():
            return None
        assert self._routes is not None
        verify = httpx.create_ssl_context(trust_env=True)
        # SDK 的 refetch 自行联网并发布全局目录；请求和取消必须由工作区客户端持有。
        async with asyncio.timeout(self._refresh_timeout), httpx.AsyncClient(
            verify=verify, trust_env=False, mounts=self._routes.async_mounts(verify=verify),
        ) as client:
            retries = fetch_policy(None, None).max_attempts - 1
            remaining = retries
            while True:
                try:
                    response = await client.get(self._source_url)
                    response.raise_for_status()
                    break
                except (httpx.TransportError, httpx.HTTPStatusError) as error:
                    failed = error.response if isinstance(error, httpx.HTTPStatusError) else None
                    if not remaining or (failed is not None and failed.status_code not in RETRYABLE_FETCH_STATUS_CODES):
                        raise
                    await asyncio.sleep(calculate_retry_after(remaining, retries, failed.headers if failed else None))
                    remaining -= 1

        # 独立目录沿用 SDK 的完整性阈值、条目校验和别名展开，不改变全局注册或来源。
        catalog = ModelCostMap.from_bundled(
            min_model_count=model_cost_inputs.min_model_count, max_shrink_ratio=model_cost_inputs.max_shrink_ratio,
        )
        result = catalog.install(response.content)
        if isinstance(result, RustRejected):
            logger.warning("模型目录后台刷新失败，保留旧目录: %s", result.reason)
            return None
        return result.rows

    async def _run_download(self) -> dict[str, object] | None:
        with self._lock:
            if self._closed:
                return None
            self._refresh_loop = asyncio.get_running_loop()
            self._refresh_task = asyncio.current_task()
        try:
            return await self._download()
        finally:
            with self._lock:
                self._refresh_loop = self._refresh_task = None

    def cancel(self) -> None:
        with self._lock:
            self._closed = True
            if self._refresh_loop is not None and self._refresh_task is not None:
                self._refresh_loop.call_soon_threadsafe(self._refresh_task.cancel)

    def close(self) -> None:
        self.cancel()
        if self._worker is not None:
            self._worker.join(timeout=self._refresh_timeout + 1)
            if self._worker.is_alive():
                raise RuntimeError("模型目录 owner 关闭后后台刷新仍未退出")

    def _refresh(self) -> None:
        try:
            catalog = asyncio.run(self._run_download())
            if catalog is None:
                return
            self._save_cache(catalog)
            with self._lock:
                self._pending = catalog
                self._next_refresh = time.monotonic() + self._freshness
            logger.info("模型目录后台刷新成功，后续请求可采用新目录: source=%s", self._source_url)
        except asyncio.CancelledError:
            logger.debug("模型目录 owner 关闭，取消后台刷新")
        except (OSError, ValueError, TimeoutError, httpx.HTTPError) as error:
            logger.warning("模型目录后台刷新失败，保留旧目录: %s: %s", type(error).__name__, error)
        finally:
            self._finished.set()

    def _save_cache(self, catalog: dict[str, object]) -> None:
        assert self._cache_path is not None
        assert self._cache_root is not None
        self._cache_root.mkdir(parents=True, exist_ok=True)
        payload = {"source_url": self._source_url, "fetched_at": time.time(), "catalog": catalog}
        temporary: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=self._cache_root, delete=False) as stream:
                temporary = Path(stream.name)
                json.dump(payload, stream, ensure_ascii=False)
            temporary.replace(self._cache_path)
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)


def _metadata_runtime() -> ModelMetadataRuntime:
    global _runtime
    with _runtime_lock:
        if _runtime is None:
            _runtime = ModelMetadataRuntime(cache_root=None)
        return _runtime


def local_model_catalog(*, owner_key: str | None = None) -> Mapping[str, object]:
    if owner_key is not None:
        with _runtime_lock:
            current = _owner_runtimes.get(owner_key)
        if current is not None:
            return current[1].catalog()
    return _metadata_runtime().catalog()


def refresh_model_metadata(*, owner_key: str, routes: ProxyRoutes) -> None:
    """Workspace owner 显式准备默认出口；同值重用，换代不复用旧下载客户端。"""
    from app.runtime.model_stream import is_model_stream_replay

    if _local_only_mode():
        return
    replay = is_model_stream_replay()
    from app.core.path_utils import get_backyard_home

    revision = routes.revision
    retired = None
    with _runtime_lock:
        current = _owner_runtimes.get(owner_key)
        if current is None or current[0] != revision:
            previous = _retired_runtimes.get(owner_key, [])
            _retired_runtimes[owner_key] = [item for item in previous if item._worker is not None and item._worker.is_alive()]
            if current is not None:
                retired = current[1]
                _retired_runtimes[owner_key].append(retired)
            identity = sha256((owner_key + "\0" + revision).encode()).hexdigest()
            runtime = ModelMetadataRuntime(
                cache_root=get_backyard_home() / "cache" / "model-metadata" / identity, routes=routes,
            )
            _owner_runtimes[owner_key] = (revision, runtime)
        else:
            runtime = current[1]
    if retired is not None:
        retired.cancel()
    if replay:
        runtime.catalog()
    else:
        runtime.refresh()


async def release_model_metadata(owner_key: str) -> None:
    """Workspace 生命周期结束时移除本 owner 的当前代与尚在退出的旧下载。"""
    with _runtime_lock:
        current = _owner_runtimes.pop(owner_key, None)
        runtimes = _retired_runtimes.pop(owner_key, [])
        if current is not None:
            runtimes.append(current[1])
    for runtime in runtimes:
        runtime.cancel()
    await asyncio.gather(*(asyncio.to_thread(runtime.close) for runtime in runtimes))


def load_litellm() -> ModuleType:
    # SDK 全局目录只包含内置数据及显式注册，不采纳任意 Workspace 下载结果。
    return _import_litellm()


def prepare_model_request() -> None:
    """只准备 SDK 与显式回放 transport，目录刷新由 Workspace owner 调度。"""
    from app.runtime.model_stream import ensure_model_stream_installed

    load_litellm()
    ensure_model_stream_installed()


def __getattr__(name: str) -> object:
    if name == "litellm":
        return load_litellm()
    if name == "ChatLiteLLM":
        load_litellm()
        from langchain_litellm import ChatLiteLLM

        return ChatLiteLLM
    if name in {"AsyncHTTPHandler", "HTTPHandler"}:
        load_litellm()
        module = importlib.import_module("litellm.llms.custom_httpx.http_handler")
        return getattr(module, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
