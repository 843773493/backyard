from __future__ import annotations

import asyncio
import copy
import logging
from collections.abc import AsyncIterator, Awaitable, Iterator, Mapping
from typing import Any, ClassVar, cast
from uuid import NAMESPACE_URL, UUID, uuid4, uuid5

from langchain_core.callbacks import (
    AsyncCallbackManager,
    AsyncCallbackManagerForLLMRun,
    CallbackManagerForLLMRun,
)
from langchain_core.language_models.base import LanguageModelInput
from langchain_core.language_models.chat_models import (
    LC_ID_PREFIX,
    _filter_invocation_params_for_tracing,
    _format_for_tracing,
    _format_ls_structured_output,
    _gen_info_and_msg_metadata,
    _generate_response_from_error,
    _normalize_messages,
    _update_message_content_to_blocks,
    merge_chat_generation_chunks,
)
from langchain_core.messages import (
    AIMessage,
    AIMessageChunk,
    BaseMessage,
)
from langchain_core.outputs import (
    ChatGeneration,
    ChatGenerationChunk,
    ChatResult,
    LLMResult,
)
from langchain_core.runnables.config import RunnableConfig, ensure_config
from openai import AsyncStream
from pydantic import Field, PrivateAttr

from app.agents.model_retry_policy import (
    asend_model_request,
    record_visible_model_text,
    send_model_request,
    should_retry_model_request,
)
from app.agents.provider_api_mode import parse_provider_api_mode
from app.agents.provider_capabilities import (
    PROMPT_CACHE_KEY,
    parse_provider_capabilities,
)
from app.agents.providers._format_check import (
    FormatCheckItem,
    FormatCheckResult,
    check_history_messages_accepted,
    validate_provider_format,
)
from app.agents.providers.chat_history_projection import finalize_chat_messages
from app.agents.providers.litellm_history_projection import (
    LiteLLMHistoryProjectionMixin,
)
from app.agents.providers.litellm_stream_types import (
    _as_dict,
    _as_mapping,
    _close_sync_stream,
    _create_usage_metadata,
    _message_chunk_token,
    _StreamPartState,
)
from app.agents.providers.output_normalization import (
    MISSING,
    build_ai_message_content,
)
from app.agents.providers.provider_http_client import (
    build_provider_http_handler,
    build_provider_openai_client,
    sdk_delivery,
)
from app.agents.providers.response_normalization import canonicalize_ai_message
from app.agents.providers.stream_normalization import message_chunk_has_semantic_delta
from app.agents.providers.wire_finalize import (
    chat_send_params,
    chat_wire_profile,
    chat_wire_request_params,
    finalize_chat_wire,
    wire_request_params,
)
from app.agents.sealed_assembly_dispatch import (
    ProviderInvocationPurpose,
    SealedAssemblyDispatch,
    read_sealed_assembly_dispatch,
    read_sealed_provider_request,
    validate_composer_prediction_messages,
)
from app.agents.upstream_attempts import (
    record_upstream_attempt,
    record_upstream_error,
    record_upstream_response,
)
from app.core.cancelable_stream import CancelableStream, close_async_stream
from app.core.failures import mark_provider_failure
from app.core.model_delta_context import (
    get_current_model_delta_sink,
    resolve_model_run_id,
)
from app.core.turn_execution_scope import (
    ScopeCancelledError,
    get_current_turn_execution_scope,
)
from app.domain.itemized.identity.model_source import ModelSource
from app.runtime.litellm_runtime import (
    ChatLiteLLM,
    litellm,
    prepare_model_request,
)
from app.runtime.network_proxy import ProxyRoutes
from app.runtime.provider_errors import classify_provider_failure
from app.services.infrastructure.provider_usage.capture import UsageTarget, capture

logger = logging.getLogger(__name__)


class BackyardLiteLLMChatModel(LiteLLMHistoryProjectionMixin, ChatLiteLLM):
    """LiteLLM 模型包装层，统一输出 LangChain 标准 content blocks。"""

    invocation_purpose: ProviderInvocationPurpose = "agent"
    provider_id: str | None = None
    model_source: ModelSource | None = None
    cooldown_identity: str = Field(default="", exclude=True, repr=False)
    compaction_endpoint: dict[str, str] | None = Field(default=None, exclude=True, repr=False)
    redacted_thinking_replay: bool = False
    reasoning_content_replay: bool = False
    thinking_blocks_replay: bool = False
    image_input_replay: bool = False
    # 路由由所属配置准备边界冻结；不进入模型请求、公开结构或持久记录。
    proxy_routes: ProxyRoutes = Field(exclude=True, repr=False)

    _uses_http_handler: ClassVar[bool] = False
    _owned_sync_client: Any = PrivateAttr(default=None)
    _owned_async_client: Any = PrivateAttr(default=None)
    _usage_target: UsageTarget | None = PrivateAttr(default=None)

    @property
    def _uses_sdk_http_handler(self) -> bool:
        # 这里按 SDK dispatch 合同选择；Chat Completions 不代表使用 OpenAI client。
        return self._uses_http_handler or self.custom_llm_provider in {
            "anthropic", "deepseek", "openrouter", "opencode_go",
        }

    def _provider_http_client(self, *, is_async: bool) -> Any:
        """测试与正式调用复用本实例持有的 HTTP client。

        客户端类型遵循 SDK 适配族的实际传输合同；协议为 Chat Completions
        不代表一定接收 OpenAI SDK client。实例缓存池，避免每次请求重建。
        """
        client = self._owned_async_client if is_async else self._owned_sync_client
        if client is None:
            anonymous = self.api_key == "" and self.custom_llm_provider in {"openai", "anthropic"}
            client = (
                build_provider_http_handler(is_async=is_async, routes=self.proxy_routes, no_auth=anonymous)
                if self._uses_sdk_http_handler
                else build_provider_openai_client(
                    is_async=is_async, base_url=self.api_base, api_key=self.api_key, routes=self.proxy_routes,
                )
            )
            if is_async:
                self._owned_async_client = client
            else:
                self._owned_sync_client = client
        return client

    async def aclose(self) -> None:
        """关闭本实例创建的连接池；不触碰 LiteLLM 的共享连接。"""
        use_handler = self._uses_sdk_http_handler
        try:
            if self._owned_async_client is not None:
                client = self._owned_async_client
                await close_async_stream(client.client if use_handler else client)
                self._owned_async_client = None
        finally:
            # 一个池失败仍释放另一个池；失败引用保留，原生命周期 owner 可以重试。
            if self._owned_sync_client is not None:
                client = self._owned_sync_client
                (client.client if use_handler else client).close()
                self._owned_sync_client = None

    def _dispatch_run_config(self, config: RunnableConfig | None) -> RunnableConfig:
        """真实 callback run_id 使用 Bridge 为本次 handler 分配的 UUID。"""

        binding = read_sealed_assembly_dispatch(invocation_purpose=self.invocation_purpose)
        result = dict(config or {})
        if binding is None:
            return result
        run_id = UUID(binding.callback_model_call_id)
        if result.get("run_id") is not None and str(result["run_id"]) != str(run_id):
            raise ValueError("source-mismatch: Provider callback run_id 与 dispatch scope 不一致")
        result["run_id"] = run_id
        return result

    def invoke(
        self, input: LanguageModelInput, config: RunnableConfig | None = None,
        *, stop: list[str] | None = None, **kwargs: Any,
    ) -> AIMessage:
        return super().invoke(input, config=self._dispatch_run_config(config), stop=stop, **kwargs)

    async def ainvoke(
        self, input: LanguageModelInput, config: RunnableConfig | None = None,
        *, stop: list[str] | None = None, **kwargs: Any,
    ) -> AIMessage:
        return await super().ainvoke(input, config=self._dispatch_run_config(config), stop=stop, **kwargs)

    def stream(
        self, input: LanguageModelInput, config: RunnableConfig | None = None,
        *, stop: list[str] | None = None, **kwargs: Any,
    ) -> Iterator[AIMessageChunk]:
        if self.disable_streaming:
            message = self.invoke(input, config=config, stop=stop, **kwargs)
            yield AIMessageChunk(**message.model_dump(exclude={"type"}))
            return
        yield from super().stream(input, config=self._dispatch_run_config(config), stop=stop, **kwargs)

    async def astream(
        self,
        input: LanguageModelInput,
        config: RunnableConfig | None = None,
        *,
        stop: list[str] | None = None,
        **kwargs: Any,
    ) -> AsyncIterator[AIMessageChunk]:
        """保留 LangChain model run ID，并传入 provider 的唯一 delta bridge。

        BaseChatModel 当前调用 ``_astream`` 时没有转发 ``run_manager``。本项目
        的 provider delta 需要和外层 ``on_chat_model_*`` 使用同一个 model-call
        身份，否则工具循环中下一次请求会把前一次的 block 当成迟到数据。这里
        只复制上游生命周期编排，唯一的行为差异是显式传递 ``run_manager``。
        """
        if not self._should_stream(async_api=True, **{**kwargs, "stream": True}):
            message = await self.ainvoke(input, config=config, stop=stop, **kwargs)
            chunk = AIMessageChunk(**message.model_dump(exclude={"type"}))
            yield chunk
            return

        config = ensure_config(self._dispatch_run_config(config))
        messages = self._convert_input(input).to_messages()
        ls_structured_output_format = kwargs.pop(
            "ls_structured_output_format", None
        ) or kwargs.pop("structured_output_format", None)
        ls_structured_output_format_dict = _format_ls_structured_output(
            ls_structured_output_format
        )
        params = self._get_invocation_params(stop=stop, **kwargs)
        options = {"stop": stop, **kwargs, **ls_structured_output_format_dict}
        inheritable_metadata = {
            **(config.get("metadata") or {}),
            **self._get_ls_params_with_defaults(stop=stop, **kwargs),
        }
        callback_manager = AsyncCallbackManager.configure(
            config.get("callbacks"),
            self.callbacks,
            self.verbose,
            config.get("tags"),
            self.tags,
            inheritable_metadata,
            self.metadata,
            langsmith_inheritable_metadata=_filter_invocation_params_for_tracing(
                params
            ),
        )
        (run_manager,) = await callback_manager.on_chat_model_start(
            self._serialized,
            [_format_for_tracing(messages)],
            invocation_params=params,
            options=options,
            name=config.get("run_name"),
            run_id=config.pop("run_id", None),
            batch_size=1,
        )

        if self.rate_limiter:
            await self.rate_limiter.aacquire(blocking=True)

        chunks: list[ChatGenerationChunk] = []
        try:
            input_messages = _normalize_messages(messages)
            run_id = "-".join((LC_ID_PREFIX, str(run_manager.run_id)))
            yielded = False
            index = -1
            index_type = ""
            async for chunk in self._astream(
                input_messages,
                stop=stop,
                run_manager=run_manager,
                **kwargs,
            ):
                if chunk.message.id is None:
                    chunk.message.id = run_id
                chunk.message.response_metadata = _gen_info_and_msg_metadata(chunk)
                if self.output_version == "v1":
                    chunk.message = _update_message_content_to_blocks(
                        chunk.message, "v1"
                    )
                    for block in cast("list[dict[str, Any]]", chunk.message.content):
                        if block["type"] != index_type:
                            index_type = block["type"]
                            index += 1
                        if "index" not in block:
                            block["index"] = index
                await run_manager.on_llm_new_token(chunk.message.content, chunk=chunk)
                chunks.append(chunk)
                yield cast(AIMessageChunk, chunk.message)
                yielded = True

            if (
                yielded
                and isinstance(chunk.message, AIMessageChunk)
                and not chunk.message.chunk_position
            ):
                empty_content: str | list[str | dict[str, Any]] = (
                    "" if isinstance(chunk.message.content, str) else []
                )
                msg_chunk = AIMessageChunk(
                    content=empty_content,
                    chunk_position="last",
                    id=run_id,
                )
                await run_manager.on_llm_new_token(
                    "",
                    chunk=ChatGenerationChunk(message=msg_chunk),
                )
                yield msg_chunk
        except BaseException as error:
            generations_with_error_metadata = _generate_response_from_error(error)
            chat_generation_chunk = merge_chat_generation_chunks(chunks)
            if chat_generation_chunk:
                generations = [[chat_generation_chunk], generations_with_error_metadata]
            else:
                generations = [generations_with_error_metadata]
            await run_manager.on_llm_error(
                error,
                response=LLMResult(generations=generations),
            )
            raise

        generation = merge_chat_generation_chunks(chunks)
        if not generation:
            error = ValueError("No generation chunks were returned")
            await run_manager.on_llm_error(error, response=LLMResult(generations=[]))
            raise error
        await run_manager.on_llm_end(LLMResult(generations=[[generation]]))

    def _prepare_completion(self, kwargs: dict[str, Any], *, asynchronous: bool) -> SealedAssemblyDispatch | None:
        prepare_model_request()
        binding = read_sealed_assembly_dispatch(invocation_purpose=self.invocation_purpose)
        if "client" not in kwargs:
            kwargs["client"] = self._provider_http_client(is_async=asynchronous)
        if self.custom_llm_provider == "opencode_go":
            # 仅交给 SDK 的连接路由层；不改变封存正文或 prompt_cache_key。
            kwargs["litellm_session_id"] = (
                uuid5(NAMESPACE_URL, f"backyard:opencode-go:{binding.reference.session_id}:{binding.reference.thread_id}").hex
                if binding else uuid4().hex
            )
            if extra_headers := kwargs.get("extra_headers"):
                # 同一个静态头不能代替不同 Thread 的独立会话身份。
                kwargs["extra_headers"] = {
                    key: value for key, value in extra_headers.items()
                    if key.casefold() != "x-opencode-session"
                }
        kwargs["max_retries"] = kwargs["num_retries"] = 0
        if self.invocation_purpose == "composer_prediction":
            kwargs["no-log"] = True
            kwargs["caching"] = False
        return binding

    def _record_completion_attempt(self, *, asynchronous: bool,
                           binding: SealedAssemblyDispatch | None, model_call_id: str | None) -> None:
        record_upstream_attempt(
            model=self.model_name or self.model,
            provider=self.custom_llm_provider,
            api_base=self.api_base,
            call_type="acompletion" if asynchronous else "completion",
            dispatch_ref=binding.reference if binding is not None else None,
            model_call_id=model_call_id,
            diagnostic_resources=binding.diagnostic_resources if binding is not None else None,
        )

    def _record_completion_error(self, error: Exception) -> None:
        if self.invocation_purpose == "composer_prediction":
            return
        mark_provider_failure(error, secrets=(self.api_key,), diagnostic_logger=logger)
        classify_provider_failure(error)
        record_upstream_error(error)

    def completion_with_retry(
        self,
        run_manager: CallbackManagerForLLMRun | None = None,
        **kwargs: Any,
    ) -> Any:
        binding = self._prepare_completion(kwargs, asynchronous=False)

        def send() -> Any:
            self._record_completion_attempt(asynchronous=False, binding=binding,
                                    model_call_id=str(run_manager.run_id) if run_manager is not None else None)
            try:
                if self.custom_llm_provider == "anthropic":
                    from app.runtime.anthropic_messages import (
                        complete_anthropic_messages,
                    )

                    params = kwargs.copy()
                    body = params.pop("_anthropic_request")
                    return complete_anthropic_messages(
                        body, params=params, client=params["client"], asynchronous=False,
                    )
                return self.client.completion(**kwargs)
            except ScopeCancelledError:
                raise
            except Exception as error:
                self._record_completion_error(error)
                raise

        return send_model_request(send, limit=max(1, int(self.max_retries or 0)), delay=4, default_retry=(litellm.APIError,))

    async def acompletion_with_retry(
        self,
        run_manager: AsyncCallbackManagerForLLMRun | None = None,
        **kwargs: Any,
    ) -> Any:
        binding = self._prepare_completion(kwargs, asynchronous=True)

        async def send() -> Any:
            self._record_completion_attempt(asynchronous=True, binding=binding,
                                    model_call_id=str(run_manager.run_id) if run_manager is not None else None)
            try:
                if self.custom_llm_provider == "anthropic":
                    from app.runtime.anthropic_messages import (
                        complete_anthropic_messages,
                    )

                    params = kwargs.copy()
                    body = params.pop("_anthropic_request")
                    return await complete_anthropic_messages(
                        body, params=params, client=params["client"], asynchronous=True,
                    )
                with sdk_delivery(kwargs, "messages") as payload:
                    return await self.client.acompletion(**payload)
            except ScopeCancelledError:
                raise
            except Exception as error:
                self._record_completion_error(error)
                raise

        return await asend_model_request(send, limit=max(1, int(self.max_retries or 0)), delay=4,
                                         default_retry=(litellm.APIError,))

    def _stream_attempt_count(self) -> int:
        """返回包含首次请求在内的流式请求总尝试次数。"""
        return int(self.max_retries or 0) + 1

    @staticmethod
    def _has_real_stream_termination(raw_stream: Any) -> bool:
        """判断 LiteLLM 是否从真实上游收到终止原因。

        LiteLLM 会在底层迭代器直接 EOF 时合成一个 finish_reason="stop" chunk，
        因此不能检查转换后的 chunk；只有 wrapper 记录的终止原因能区分真实终止
        与合成终止。
        """
        # TODO: LiteLLM 提供公开的“真实终止”标记后，替换对 wrapper 状态字段的读取。
        return bool(
            getattr(raw_stream, "received_finish_reason", None)
            or getattr(raw_stream, "intermittent_finish_reason", None)
        )

    @staticmethod
    def _delivered_final_usage(stream: object, chunk: object) -> bool:
        # LiteLLM 1.115.1 在上游耗尽后交付合成用量，下一次读取会再次组装整条流。
        # 只省去已关闭的 OpenAI 流的空日志收尾，回调和限时检查仍由 SDK 驱动。
        if type(stream) is not litellm.CustomStreamWrapper or not stream.sent_stream_usage:
            return False
        upstream = stream.completion_stream
        log = stream.logging_obj
        return (
            getattr(chunk, "usage", None) is not None
            and type(upstream) is AsyncStream and upstream.response.is_closed
            and litellm.constants.LITELLM_MAX_STREAMING_DURATION_SECONDS is None
            and not litellm.logging_callback_manager.get_all_callbacks()
            and not log.dynamic_success_callbacks
            and not log.dynamic_async_success_callbacks
            and getattr(log, "_on_deferred_stream_complete", None) is None
        )

    def _incomplete_stream_error(self, attempts: int) -> RuntimeError:
        provider = self.provider_id or self.custom_llm_provider or "<unknown>"
        model = self.model_name or self.model
        return mark_provider_failure(
            RuntimeError(
                "模型流在上游返回真实 finish_reason 前提前结束；"
                f"provider={provider}，model={model}，已尝试 {attempts} 次。"
                "已经收到的半截 delta 不会静默重试，AgentLoop 必须将本次调用标记为失败。"
            )
        )

    def _convert_messages_to_dicts(
        self, messages: list[BaseMessage | dict[str, Any]]
    ) -> list[dict[str, Any]]:
        """历史消息回环的唯一入口：委托 finalize，不在 adapter 复制转换。"""
        return finalize_chat_messages(messages, profile=chat_wire_profile(self))

    def _create_message_dicts(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None,
        *,
        stream: bool = False,
        frozen_history: bool = False,
        **kwargs: Any,
    ) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        """Chat 真实消息与参数由唯一 finalize 实现产生；adapter 不再本地复制。

        `stream` 必须与真实入口一致，非流式请求不得被共享转换改写成流式。
        """
        params = chat_send_params(
            self, stop=stop, kwargs=kwargs,
            stream=stream,
        )
        profile = chat_wire_profile(self)
        if self.invocation_purpose == "composer_prediction":
            validate_composer_prediction_messages(messages)
        sealed = read_sealed_provider_request(
            invocation_purpose=self.invocation_purpose, profile=profile,
            params=chat_wire_request_params(self, params),
            frozen_history=frozen_history,
        )
        if self.custom_llm_provider == "anthropic":
            if sealed is None:
                sealed = finalize_chat_wire(
                    messages=finalize_chat_messages(messages, profile=profile),
                    tools=params.get("tools"),
                    params=wire_request_params(self, {key: value for key, value in params.items() if key != "tools"}),
                    custom_llm_provider="anthropic",
                    allow_reasoning_params=self.thinking_blocks_replay,
                )
            # Native body 与 SDK 响应解码参数一起交给原生发送入口，不再走 Chat 转换。
            params["_anthropic_request"] = sealed
        if sealed is not None:
            if self.custom_llm_provider != "anthropic" and "tools" in sealed:
                # 参数已与封存内容核对。SDK 可能改写 schema，每次交付独立的工具定义。
                params["tools"] = sealed["tools"]
            return cast(list[dict[str, Any]], sealed["messages"]), params
        return finalize_chat_messages(messages, profile=profile), params

    def _delta_reasoning(self, delta: Mapping[str, Any]) -> str:
        for key in ("reasoning_content", "reasoning"):
            value = delta.get(key)
            if isinstance(value, str) and value:
                return value
        model_extra = delta.get("model_extra")
        if isinstance(model_extra, dict):
            for key in ("reasoning_content", "reasoning"):
                value = model_extra.get(key)
                if isinstance(value, str) and value:
                    return value
        return ""

    def _delta_reasoning_blocks(
        self,
        delta: Mapping[str, Any],
        *,
        part_state: _StreamPartState,
    ) -> list[dict[str, Any]]:
        blocks: list[dict[str, Any]] = []
        thinking_blocks = delta.get("thinking_blocks")
        if isinstance(thinking_blocks, list):
            for raw_block in thinking_blocks:
                block = _as_dict(raw_block)
                if block.get("type") not in {"thinking", "redacted_thinking"}:
                    continue
                # thinking/redacted_thinking 已经是 LiteLLM 的完整 provider
                # block，直接作为 AIMessage.content 的一部分传递。
                blocks.append(block)
        reasoning_items = delta.get("reasoning_items")
        if isinstance(reasoning_items, list):
            items: list[dict[str, Any]] = []
            for index, raw_item in enumerate(reasoning_items):
                item = _as_dict(raw_item)
                if not item:
                    continue
                if not isinstance(item.get("id"), str) or not item["id"]:
                    item["id"] = part_state.item_id(index)
                items.append(item)
            if items:
                blocks.append(
                    {
                        "type": "reasoning_items",
                        "reasoning_items": items,
                    }
                )
        model_extra = delta.get("model_extra")
        if isinstance(model_extra, Mapping):
            blocks.extend(
                self._delta_reasoning_blocks(model_extra, part_state=part_state)
            )
        return blocks

    def _delta_tool_call_chunks(self, raw_tool_calls: Any) -> list[dict[str, Any]]:
        tool_call_chunks: list[dict[str, Any]] = []
        if not raw_tool_calls:
            return tool_call_chunks

        for raw_tool_call in raw_tool_calls:
            tool_call = _as_dict(raw_tool_call)
            function = _as_dict(tool_call.get("function"))
            tool_call_chunks.append(
                {
                    "name": function.get("name"),
                    "args": function.get("arguments"),
                    "id": tool_call.get("id"),
                    "index": tool_call.get("index"),
                }
            )
        return tool_call_chunks

    def _stream_content(
        self,
        content: Any,
        *,
        part_state: _StreamPartState,
    ) -> Any:
        normalized = self.normalize_output_content(content)
        if not isinstance(normalized, list):
            return normalized
        return [
            part_state.decorate(block) if isinstance(block, dict) else block
            for block in normalized
        ]

    def _delta_to_message_chunks(
        self,
        delta: Mapping[str, Any],
        *,
        part_state: _StreamPartState,
    ) -> list[AIMessageChunk]:
        chunks: list[AIMessageChunk] = []
        reasoning = self._delta_reasoning(delta)
        if reasoning and part_state.accept_reasoning_alias(
            "reasoning_content", reasoning
        ):
            chunks.append(
                AIMessageChunk(
                    content=self._stream_content(
                        [
                            {
                                "type": "reasoning_content",
                                "reasoning_content": reasoning,
                            }
                        ],
                        part_state=part_state,
                    ),
                )
            )

        structured_reasoning = self._delta_reasoning_blocks(
            delta,
            part_state=part_state,
        )
        for index, block in enumerate(structured_reasoning):
            block_type = block.get("type")
            block_text = block.get("thinking")
            if block_type != "thinking" or not isinstance(block_text, str) or not block_text:
                part_state.reset_reasoning_alias()
            if (
                block_type == "thinking"
                and isinstance(block_text, str)
                and block_text
                and not part_state.accept_reasoning_alias("thinking", block_text)
            ):
                continue
            if index:
                part_state.close()
            chunks.append(
                AIMessageChunk(
                    content=[part_state.decorate(block)],
                )
            )

        content = delta.get("content")
        if content:
            part_state.reset_reasoning_alias()
            chunks.append(
                AIMessageChunk(
                    content=self._stream_content(content, part_state=part_state),
                )
            )

        raw_tool_calls = delta.get("tool_calls")
        tool_call_chunks = self._delta_tool_call_chunks(raw_tool_calls)
        if tool_call_chunks:
            part_state.reset_reasoning_alias()
            part_state.close()
            chunks.append(
                AIMessageChunk(
                    content="",
                    additional_kwargs={"tool_calls": copy.deepcopy(raw_tool_calls)},
                    tool_call_chunks=tool_call_chunks,  # type: ignore[arg-type]
                )
            )

        provider_specific_fields = delta.get("provider_specific_fields") or delta.get(
            "vertex_ai_grounding_metadata"
        )
        if provider_specific_fields is not None:
            chunks.append(
                AIMessageChunk(
                    content="",
                    additional_kwargs={
                        "provider_specific_fields": copy.deepcopy(
                            provider_specific_fields
                        )
                    },
                )
            )

        return chunks

    def _stream(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: CallbackManagerForLLMRun | None = None,
        **kwargs: Any,
    ) -> Iterator[ChatGenerationChunk]:
        message_dicts, params = self._create_message_dicts(
            messages, stop, stream=True, **kwargs,
        )
        delta_sink = get_current_model_delta_sink()
        attempts = self._stream_attempt_count()
        with capture(self._usage_target) as meter:
            for attempt in range(1, attempts + 1):
                first_chunk_yielded = False
                part_state = _StreamPartState()
                semantic_delta_seen = False
                with meter.sending():
                    raw_stream = self.completion_with_retry(
                        messages=message_dicts,
                        run_manager=run_manager,
                        **params,
                    )
                scope = get_current_turn_execution_scope()
                hook_id = None
                if scope is not None:
                    hook_id = scope.effective_cancellation_signal.add_hook(
                        lambda _reason, stream=raw_stream: _close_sync_stream(stream)
                    )
                try:
                    try:
                        iterator = iter(raw_stream)
                    except ScopeCancelledError:
                        raise
                    except Exception as error:
                        self._record_completion_error(error)
                        raise
                    while True:
                        try:
                            with meter.sending():
                                raw_chunk = next(iterator)
                        except StopIteration:
                            break
                        except ScopeCancelledError:
                            raise
                        except Exception as error:
                            self._record_completion_error(error)
                            raise
                        meter.observe_chat_stream(raw_stream, raw_chunk)
                        if scope is not None:
                            scope.raise_if_cancelled()
                        for cg_chunk in self._convert_stream_response_chunk(
                            raw_chunk,
                            first_chunk_yielded=first_chunk_yielded,
                            part_state=part_state,
                        ):
                            if message_chunk_has_semantic_delta(cg_chunk.message):
                                semantic_delta_seen = True
                                if delta_sink is not None:
                                    raise RuntimeError(
                                        "同步 LiteLLM 模型流不能承载异步消息流 delta hook；"
                                        "AgentLoop 必须使用异步模型流"
                                    )
                            first_chunk_yielded = True
                            if run_manager:
                                run_manager.on_llm_new_token(
                                    _message_chunk_token(cg_chunk.message),
                                    chunk=cg_chunk,
                                )
                            yield cg_chunk
                finally:
                    meter.observe_chat_stream(raw_stream)
                    if scope is not None and hook_id is not None:
                        scope.cancellation_signal.remove_hook(hook_id)
                    _close_sync_stream(raw_stream)
                if scope is not None:
                    scope.raise_if_cancelled()
                if self._has_real_stream_termination(raw_stream):
                    record_upstream_response(part_state.response_metadata)
                    return
                error = self._incomplete_stream_error(attempt)
                record_upstream_error(error)
                meter.finish("failed")
                if semantic_delta_seen or not should_retry_model_request(error, sends=attempt, limit=attempts, default=True):
                    raise error
            raise self._incomplete_stream_error(attempts)

    async def _astream(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: AsyncCallbackManagerForLLMRun | None = None,
        **kwargs: Any,
    ) -> AsyncIterator[ChatGenerationChunk]:
        message_dicts, params = self._create_message_dicts(
            messages, stop, stream=True, frozen_history=self.custom_llm_provider == "openai", **kwargs,
        )
        delta_sink = get_current_model_delta_sink()
        model_call_id = resolve_model_run_id(delta_sink, run_manager)
        attempts = self._stream_attempt_count()
        with capture(self._usage_target) as meter:
            for attempt in range(1, attempts + 1):
                first_chunk_yielded = False
                part_state = _StreamPartState()
                semantic_delta_seen = False
                with meter.sending():
                    raw_stream = await self.acompletion_with_retry(
                        messages=message_dicts,
                        run_manager=run_manager,
                        **params,
                    )
                scope = get_current_turn_execution_scope()
                signal = scope.effective_cancellation_signal if scope else None
                try:
                    cancelable_stream = CancelableStream(raw_stream, signal)
                except ScopeCancelledError:
                    raise
                except Exception as error:
                    self._record_completion_error(error)
                    raise
                async with cancelable_stream:
                    iterator = aiter(cancelable_stream)
                    while True:
                        try:
                            with meter.sending():
                                raw_chunk = await anext(iterator)
                        except StopAsyncIteration:
                            meter.observe_chat_stream(raw_stream)
                            break
                        except (asyncio.CancelledError, ScopeCancelledError):
                            meter.observe_chat_stream(raw_stream)
                            raise
                        except Exception as error:
                            meter.observe_chat_stream(raw_stream)
                            self._record_completion_error(error)
                            raise
                        meter.observe_chat_stream(raw_stream, raw_chunk)
                        if scope is not None:
                            scope.raise_if_cancelled()
                        for cg_chunk in self._convert_stream_response_chunk(
                            raw_chunk,
                            first_chunk_yielded=first_chunk_yielded,
                            part_state=part_state,
                        ):
                            if message_chunk_has_semantic_delta(cg_chunk.message):
                                semantic_delta_seen = True
                                if delta_sink is not None:
                                    if model_call_id is None:
                                        await delta_sink.accept_message_chunk(
                                            cg_chunk.message
                                        )
                                    else:
                                        await delta_sink.accept_message_chunk(
                                            cg_chunk.message,
                                            model_call_id=model_call_id,
                                        )
                            first_chunk_yielded = True
                            if delta_sink is not None:
                                record_visible_model_text(cg_chunk.message.text)
                            if run_manager:
                                await run_manager.on_llm_new_token(
                                    _message_chunk_token(cg_chunk.message),
                                    chunk=cg_chunk,
                                )
                            yield cg_chunk
                        if self._delivered_final_usage(raw_stream, raw_chunk):
                            break
                if scope is not None:
                    scope.raise_if_cancelled()
                if self._has_real_stream_termination(raw_stream):
                    record_upstream_response(part_state.response_metadata)
                    return
                error = self._incomplete_stream_error(attempt)
                record_upstream_error(error)
                meter.finish("failed")
                if semantic_delta_seen or not should_retry_model_request(error, sends=attempt, limit=attempts, default=True):
                    raise error
            raise self._incomplete_stream_error(attempts)

    def _convert_stream_response_chunk(
        self,
        raw_chunk: Any,
        *,
        first_chunk_yielded: bool,
        part_state: _StreamPartState,
    ) -> list[ChatGenerationChunk]:
        chunk = _as_mapping(raw_chunk)
        usage_metadata = None
        if chunk.get("usage"):
            part_state.response_metadata["usage"] = chunk["usage"]
            usage_metadata = _create_usage_metadata(chunk["usage"])

        choices = chunk.get("choices") or []
        if not choices:
            if usage_metadata is None:
                return []
            message_chunk = AIMessageChunk(content="", usage_metadata=usage_metadata)
            return [ChatGenerationChunk(message=message_chunk)]

        choice = _as_mapping(choices[0])
        delta = dict(_as_mapping(choice.get("delta")))
        if chunk.get("provider_specific_fields"):
            delta["provider_specific_fields"] = chunk["provider_specific_fields"]
        elif chunk.get("vertex_ai_grounding_metadata"):
            delta["vertex_ai_grounding_metadata"] = chunk[
                "vertex_ai_grounding_metadata"
            ]

        result: list[ChatGenerationChunk] = []
        for message_chunk in self._delta_to_message_chunks(
            delta,
            part_state=part_state,
        ):
            if usage_metadata:
                message_chunk.usage_metadata = usage_metadata
            if not first_chunk_yielded:
                message_chunk.response_metadata = {
                    "model_name": self.model_name or self.model,
                    "model_provider": "litellm",
                    "custom_llm_provider": self.custom_llm_provider,
                    "provider_id": self.provider_id,
                    "model_source": self.model_source.to_dict() if self.model_source is not None else None,
                }
                first_chunk_yielded = True
            result.append(ChatGenerationChunk(message=message_chunk))
        if usage_metadata is not None and not result:
            result.append(
                ChatGenerationChunk(
                    message=AIMessageChunk(
                        content="",
                        usage_metadata=usage_metadata,
                    )
                )
            )
        if choice.get("finish_reason") is not None:
            # 终止原因即使与空 delta 同帧也必须参与 LangChain 聚合，不能丢掉截断证据。
            if not result:
                result.append(ChatGenerationChunk(message=AIMessageChunk(content="")))
            part_state.response_metadata["finish_reason"] = choice["finish_reason"]
            result[-1].generation_info = {"finish_reason": choice["finish_reason"]}
        return result

    def _canonicalize_chat_result(
        self, result: ChatResult,
        run_manager: CallbackManagerForLLMRun | AsyncCallbackManagerForLLMRun | None = None,
    ) -> ChatResult:
        generations: list[ChatGeneration] = []
        for generation in result.generations:
            message = generation.message
            if isinstance(message, AIMessage):
                message = canonicalize_ai_message(
                    message,
                    source_provider=self.provider_id,
                )
                metadata = dict(message.response_metadata)
                if self.model_source is not None:
                    metadata["model_source"] = self.model_source.to_dict()
                if run_manager is not None:
                    # 消息 ID 可带 generation 后缀；调用身份只取实际 callback owner。
                    model_call_id = str(run_manager.run_id)
                    if metadata.get("model_call_id") not in (None, model_call_id):
                        raise ValueError("source-mismatch: Provider response 的 callback 身份冲突")
                    metadata["model_call_id"] = model_call_id
                message = message.model_copy(update={"response_metadata": metadata})
            generations.append(
                ChatGeneration(
                    message=message,
                    generation_info=generation.generation_info,
                )
            )
        return ChatResult(generations=generations, llm_output=result.llm_output)

    def _generate_with_cache(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: CallbackManagerForLLMRun | None = None,
        **kwargs: Any,
    ) -> ChatResult:
        """覆盖 LangChain streaming=True 时绕过 _generate 的合并入口。"""
        result = super()._generate_with_cache(
            messages,
            stop=stop,
            run_manager=run_manager,
            **kwargs,
        )
        return self._canonicalize_chat_result(result, run_manager)

    async def _agenerate_with_cache(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: AsyncCallbackManagerForLLMRun | None = None,
        **kwargs: Any,
    ) -> ChatResult:
        """覆盖异步 streaming=True 时绕过 _agenerate 的合并入口。"""
        result = await super()._agenerate_with_cache(
            messages,
            stop=stop,
            run_manager=run_manager,
            **kwargs,
        )
        return self._canonicalize_chat_result(result, run_manager)

    def _generate(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: CallbackManagerForLLMRun | None = None,
        stream: bool | None = None,
        **kwargs: Any,
    ) -> ChatResult:
        if stream is not None and stream != self.streaming:
            raise ValueError("stream 不能改写已配置的 api_mode.streaming")
        if self.streaming:
            return self._canonicalize_chat_result(super()._generate(
                messages, stop=stop, run_manager=run_manager, stream=True, **kwargs,
            ))
        message_dicts, params = self._create_message_dicts(messages, stop, stream=False, **kwargs)
        with capture(self._usage_target) as meter, meter.sending():
            response = self.completion_with_retry(messages=message_dicts, run_manager=run_manager, **params)
            meter.observe(response)
        record_upstream_response(response)
        result = self._create_chat_result(response)
        return self._canonicalize_chat_result(result)

    async def _agenerate(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: AsyncCallbackManagerForLLMRun | None = None,
        stream: bool | None = None,
        **kwargs: Any,
    ) -> ChatResult:
        if stream is not None and stream != self.streaming:
            raise ValueError("stream 不能改写已配置的 api_mode.streaming")
        if self.streaming:
            return self._canonicalize_chat_result(await super()._agenerate(
                messages, stop=stop, run_manager=run_manager, stream=True, **kwargs,
            ))
        message_dicts, params = self._create_message_dicts(messages, stop, stream=False, **kwargs)
        with capture(self._usage_target) as meter, meter.sending():
            response = await self._await_nonstream_response(
                self.acompletion_with_retry(messages=message_dicts, run_manager=run_manager, **params),
            )
            meter.observe(response)
        record_upstream_response(response)
        result = self._create_chat_result(response)
        result = self._canonicalize_chat_result(result)
        await self._publish_nonstream_result(result, run_manager)
        return result

    async def _await_nonstream_response(self, response: Awaitable[Any]) -> Any:
        """等待完整正文时仍响应原 Turn 取消，并结清实际的 SDK 请求。"""
        scope = get_current_turn_execution_scope()
        if scope is None:
            return await response
        signal = scope.effective_cancellation_signal
        task = asyncio.ensure_future(response)

        def cancel(_reason: str) -> None:
            task.cancel()

        hook = signal.add_hook(cancel)
        try:
            signal.raise_if_cancelled()
            return await task
        except asyncio.CancelledError:
            signal.raise_if_cancelled()
            raise
        finally:
            signal.remove_hook(hook)
            if not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)

    async def _publish_nonstream_result(
        self, result: ChatResult, run_manager: AsyncCallbackManagerForLLMRun | None,
    ) -> None:
        """完整回复也沿原 delta bridge 发布一次，保持 model-call 身份和工具配对。"""
        sink = get_current_model_delta_sink()
        if sink is not None:
            model_call_id = resolve_model_run_id(sink, run_manager)
            for generation in result.generations:
                chunk = AIMessageChunk(**generation.message.model_dump(exclude={"type"}))
                await sink.accept_message_chunk(chunk, model_call_id=model_call_id)

    def _create_chat_result(self, response: Mapping[str, Any]) -> ChatResult:
        # SDK Usage 只在协议边界存在；LangChain 会把 llm_output 合入消息 metadata。
        response = _as_dict(response)
        response["usage"] = _as_dict(response.get("usage"))
        result = super()._create_chat_result(response)
        generations: list[ChatGeneration] = []
        raw_choices = response.get("choices") or []
        for generation_index, generation in enumerate(result.generations):
            message = generation.message
            if isinstance(message, AIMessage):
                raw_choice = (
                    _as_dict(raw_choices[generation_index])
                    if generation_index < len(raw_choices)
                    else {}
                )
                raw_message = _as_dict(raw_choice.get("message"))
                additional_kwargs = dict(message.additional_kwargs or {})
                # 这里只读取 LiteLLM/LangChain 响应对象的临时 wire 字段，
                # 立即转换为直接 content；它们不会作为消息的第二份来源保存。
                raw_content = raw_message.get("content", message.content)
                reasoning_content = raw_message.get(
                    "reasoning_content",
                    additional_kwargs.get("reasoning_content", MISSING),
                )
                thinking_blocks = raw_message.get(
                    "thinking_blocks",
                    additional_kwargs.get("thinking_blocks", MISSING),
                )
                reasoning_items = raw_message.get(
                    "reasoning_items",
                    additional_kwargs.get("reasoning_items", MISSING),
                )
                canonical_content = build_ai_message_content(
                    raw_content,
                    source_provider=self.provider_id,
                    source_model=self.model_name or self.model,
                    reasoning_content=reasoning_content,
                    thinking_blocks=thinking_blocks,
                    reasoning_items=reasoning_items,
                )
                for key in (
                    "reasoning_content",
                    "thinking_blocks",
                    "reasoning_items",
                ):
                    additional_kwargs.pop(key, None)
                message = message.model_copy(
                    update={
                        "content": canonical_content,
                        "additional_kwargs": additional_kwargs,
                        "response_metadata": {
                            **message.response_metadata,
                            "model_source": self.model_source.to_dict() if self.model_source is not None else None,
                        },
                    }
                )
            generations.append(
                ChatGeneration(
                    message=message,
                    generation_info=generation.generation_info,
                )
            )
        return ChatResult(generations=generations, llm_output=result.llm_output)

    async def build_stream(
        self,
        scenario: str,
    ) -> AsyncIterator[ChatGenerationChunk]:
        """构造本地 fixture 流，用于 provider 格式自检。"""
        part_state = _StreamPartState()
        if scenario == "reasoning_only":
            for delta in ["先", "思考", "一下", "结论"]:
                message = self._delta_to_message_chunks(
                    {"reasoning_content": delta},
                    part_state=part_state,
                )[0]
                yield ChatGenerationChunk(message=message)
            return
        if scenario == "text_only":
            for delta in ["你好", "，", "世界"]:
                message = self._delta_to_message_chunks(
                    {"content": delta},
                    part_state=part_state,
                )[0]
                yield ChatGenerationChunk(message=message)
            return
        if scenario == "mixed_reasoning_text":
            for delta in ["思考", "中"]:
                message = self._delta_to_message_chunks(
                    {"reasoning_content": delta},
                    part_state=part_state,
                )[0]
                yield ChatGenerationChunk(message=message)
            for delta in ["最终", "回答"]:
                message = self._delta_to_message_chunks(
                    {"content": delta},
                    part_state=part_state,
                )[0]
                yield ChatGenerationChunk(message=message)
            return
        if scenario == "tool_call":
            for message in self._delta_to_message_chunks(
                {
                    "content": "调用工具",
                    "tool_calls": [
                        {
                            "index": 0,
                            "id": "call_abc",
                            "function": {
                                "name": "list_files",
                                "arguments": '{"path": "."}',
                            },
                        }
                    ],
                },
                part_state=part_state,
            ):
                yield ChatGenerationChunk(message=message)
            return
        if scenario == "reasoning_then_tool":
            for message in self._delta_to_message_chunks(
                {"reasoning_content": "思考"},
                part_state=part_state,
            ):
                yield ChatGenerationChunk(message=message)
            for message in self._delta_to_message_chunks(
                {
                    "content": "决定调用",
                    "tool_calls": [
                        {
                            "index": 0,
                            "id": "call_xyz",
                            "function": {
                                "name": "shell",
                                "arguments": '{"cmd": "ls"}',
                            },
                        }
                    ],
                },
                part_state=part_state,
            ):
                yield ChatGenerationChunk(message=message)
            return
        raise ValueError(f"未知 provider 自检场景: {scenario!r}")

    def self_check(self) -> FormatCheckResult:
        import asyncio

        result = asyncio.run(validate_provider_format(self))
        history_sample = [
            AIMessage(
                content=[
                    {
                        "type": "reasoning",
                        "id": "rs_history",
                        "summary": [{"type": "summary_text", "text": "历史推理"}],
                    },
                    {"type": "text", "text": "历史回答"},
                ],
                response_metadata={"model_provider": "openai"},
            )
        ]
        history_check = check_history_messages_accepted(self, history_sample)
        result.add(
            FormatCheckItem(
                name="[history_roundtrip] 历史 reasoning block 可转为 Chat Completions",
                passed=history_check.passed,
                detail=history_check.detail,
                remediation=history_check.remediation,
            )
        )
        return result


def build_litellm_chat_model(
    *,
    provider: dict[str, Any],
    request_parameters: dict[str, Any],
    extra_headers: dict[str, str],
    prompt_cache_key: str | None = None,
    invocation_purpose: ProviderInvocationPurpose = "agent",
) -> BackyardLiteLLMChatModel:
    model_name = provider["model"]

    api_mode = parse_provider_api_mode(provider)
    capabilities = parse_provider_capabilities(provider)
    if prompt_cache_key is not None and PROMPT_CACHE_KEY in capabilities:
        request_parameters["prompt_cache_key"] = prompt_cache_key

    kwargs: dict[str, Any] = {
        "invocation_purpose": invocation_purpose,
        "model": model_name,
        "api_key": provider["api_key"],
        "custom_llm_provider": provider["custom_llm_provider"],
        "max_retries": 0 if invocation_purpose in {"model_test", "derived", "compaction", "composer_prediction"} else 3,
        "streaming": api_mode.streaming,
        "disable_streaming": not api_mode.streaming,
        "model_kwargs": request_parameters,
        "provider_id": provider.get("provider_id"),
        "reasoning_content_replay": api_mode.supports_reasoning.reasoning_content,
        "thinking_blocks_replay": api_mode.supports_reasoning.thinking_blocks,
        "redacted_thinking_replay": api_mode.supports_reasoning.thinking_blocks_redacted_thinking,
        "image_input_replay": "image_input" in capabilities,
        "proxy_routes": provider["proxy_routes"],
    }

    if provider.get("endpoint"):
        kwargs["api_base"] = provider["endpoint"]
    if extra_headers:
        kwargs["extra_headers"] = extra_headers
    return BackyardLiteLLMChatModel(**kwargs)
