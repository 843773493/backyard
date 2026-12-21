from __future__ import annotations

import json
import logging
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import asdict, dataclass
from functools import partial
from typing import Any, Literal

from backyard_plugin_sdk.lifecycle import run_cleanup_shielded
from langchain.agents.middleware import AgentMiddleware, ModelRequest, ModelResponse
from langchain.agents.middleware.types import ExtendedModelResponse, StateT
from langchain_core.messages import AIMessage, BaseMessage
from langchain_core.tools import BaseTool
from langgraph.runtime import Runtime
from pydantic import JsonValue, TypeAdapter

from app.agents.upstream_request_trace import (
    begin_upstream_capture,
    end_upstream_capture,
    record_upstream_error,
)
from app.core.bounded_json import encode_bounded_json_value
from app.core.execution_admission_context import require_current_execution_admission
from app.core.failures import (
    execution_failure_message,
    failure_message,
    report_failure,
)
from app.core.job_context import get_current_model_plan_binding
from app.core.shielded_cleanup import run_sync_shielded
from app.domain.itemized.execution_admission import (
    DerivedExecutionReference,
    ExecutionAdmission,
)
from app.services.infrastructure.llm_request_log_reader import LLMRequestLogReader

_JSON_VALUE_ADAPTER = TypeAdapter(JsonValue)
LLM_LOG_MAX_PAYLOAD_BYTES = 256 * 1024


def _json_value(value: object) -> JsonValue:
    return _JSON_VALUE_ADAPTER.validate_python(value)


def _json_object(value: object, *, label: str) -> dict[str, JsonValue]:
    normalized = _json_value(value)
    if not isinstance(normalized, dict):
        raise TypeError(
            f"{label} 序列化结果必须为 JSON object，"
            f"实际类型为 {type(normalized).__name__}"
        )
    return normalized


def _serialize_message(message: BaseMessage) -> dict[str, JsonValue]:
    # 消息模型已完成 JSON 转换，只补日志统一字段，不再套模型校验后重新展开。
    payload = message.model_dump(mode="json")
    return {
        "type": payload["type"],
        "content": payload.get("content", ""),
        "additional_kwargs": payload.get("additional_kwargs", {}),
        "response_metadata": payload.get("response_metadata", {}),
        "tool_calls": payload.get("tool_calls", []),
        "tool_call_id": payload.get("tool_call_id"),
        **payload,
    }


def _serialize_tool(tool: BaseTool | dict[str, Any]) -> dict[str, JsonValue]:
    if isinstance(tool, BaseTool):
        payload: object = {
            "type": "tool",
            "name": tool.name,
            "description": tool.description,
            "args": tool.args,
        }
    elif isinstance(tool, Mapping):
        payload = dict(tool)
    else:
        raise TypeError(f"不支持的模型工具定义类型: {type(tool).__name__}")
    return _json_object(payload, label="模型工具定义")


def _response_messages(
    response: ModelResponse[Any] | AIMessage | ExtendedModelResponse[Any],
) -> list[BaseMessage]:
    if isinstance(response, AIMessage):
        return [response]
    if isinstance(response, ModelResponse):
        return list(response.result)
    if isinstance(response, ExtendedModelResponse):
        model_response = response.model_response
        if not isinstance(model_response, ModelResponse):
            raise TypeError(
                "ExtendedModelResponse.model_response 类型无效: "
                f"{type(model_response).__name__}"
            )
        return list(model_response.result)
    raise TypeError(f"不支持的模型响应类型: {type(response).__name__}")


@dataclass(frozen=True, slots=True)
class ModelCallLogRequest:
    """日志只消费真实准入与请求值，不要求 Graph runtime。"""

    admission: ExecutionAdmission
    model: object
    messages: Sequence[BaseMessage]
    tools: Sequence[BaseTool | dict[str, Any]] = ()
    system_message: BaseMessage | None = None
    purpose: Literal["agent", "derived", "compaction"] = "agent"
    derived_reference: DerivedExecutionReference | None = None
    task_type: str | None = None
    model_call_id: str | None = None


class LLMLoggingMiddleware(AgentMiddleware[StateT, Any, Any]):
    """把每次模型调用的完整请求和响应写入当前工作区。"""

    def __init__(self, logs: LLMRequestLogReader) -> None:
        self._logs = logs

    @staticmethod
    def _execution_admission(runtime: Runtime[Any]) -> ExecutionAdmission:
        execution_info = getattr(runtime, "execution_info", None)
        thread_id = getattr(execution_info, "thread_id", None)
        if not isinstance(thread_id, str) or not thread_id:
            raise RuntimeError("模型调用 runtime 缺少真实 thread_id，无法保存 LLM 日志")
        return require_current_execution_admission(langgraph_thread_id=thread_id)

    def _log_request(self, request: ModelRequest[Any]) -> ModelCallLogRequest:
        if request.runtime is None:
            raise RuntimeError("模型请求缺少 runtime，无法关联 LLM 日志")
        return ModelCallLogRequest(
            self._execution_admission(request.runtime), request.model, request.messages,
            request.tools, request.system_message,
        )

    def _save_log(
        self,
        request: ModelCallLogRequest,
        response: ModelResponse[Any] | AIMessage | ExtendedModelResponse[Any] | None,
        upstream_attempts: list[dict[str, Any]],
        error: BaseException | None = None,
    ) -> None:
        admission = request.admission
        session_id = admission.session_id
        # handler 结束或失败后组装日志的 epoch 毫秒时刻。
        logged_at_ms = int(time.time() * 1000)
        serialized_tools = (
            [_serialize_tool(tool) for tool in request.tools]
            if request.tools
            else []
        )
        job_id = admission.job_id
        plan = get_current_model_plan_binding()
        request_log = {
            "timestamp": logged_at_ms,
            "session_id": session_id,
            "job_id": job_id,
            "thread_id": admission.thread_id,
            "execution_id": admission.execution_id,
            "turn_id": admission.turn_id,
            "purpose": request.purpose,
            "task_type": request.task_type,
            "model_plan": None if plan is None else {
                key: plan[key] for key in ("model_plan_id", "model_plan_name", "config_revision")
            },
            "derived_reference": asdict(request.derived_reference) if request.derived_reference is not None else None,
            "model_name": (
                getattr(request.model, "model_name", None)
                or getattr(request.model, "model", None)
            ),
            "messages": [_serialize_message(message) for message in request.messages],
            "tools": serialized_tools or None,
            "system_message": (
                _serialize_message(request.system_message)
                if request.system_message is not None
                else None
            ),
        }
        response_messages = _response_messages(response) if response is not None else []
        response_log = {
            "result": [_serialize_message(message) for message in response_messages],
            "structured_response": _json_value(
                getattr(response, "structured_response", None) if response is not None else None
            ),
            "error": execution_failure_message(error) if error is not None else None,
        }

        header = {
            "format_version": 1,
            "timestamp": logged_at_ms,
            "session_id": session_id,
            "job_id": job_id,
        }
        payloads = {
            "request": request_log,
            "response": response_log,
            "upstream": {"attempts": _json_value(upstream_attempts)},
        }
        # 根对象与保留的段正文各序列化一次，文件字节及诊断定位保持原合同。
        serialized_log = b"".join((
            json.dumps(header, ensure_ascii=False, separators=(",", ":")).encode()[:-1],
            *(
                f',"{name}":'.encode() + encode_bounded_json_value(payload, max_bytes=LLM_LOG_MAX_PAYLOAD_BYTES)
                for name, payload in payloads.items()
            ),
            b"}",
        ))
        model_call_ids = {value for attempt in upstream_attempts
                          if isinstance((value := attempt.get("model_call_id")), str) and value}
        model_call_ids.update(value for message in response_messages
                              if isinstance((value := message.response_metadata.get("model_call_id")), str) and value)
        if request.model_call_id:
            model_call_ids.add(request.model_call_id)
        purpose = request.task_type if request.purpose == "derived" else request.purpose
        if purpose is None:
            raise ValueError("旧派生任务缺少可核实的日志用途")
        self._logs.append(
            session_id, admission.thread_id, purpose, job_id, serialized_log,
            logged_at=logged_at_ms,
            model_call_ids=model_call_ids,
            message_ids={message.id for message in response_messages if message.id},
        )

    def _record(
        self,
        request: ModelRequest[Any] | ModelCallLogRequest,
        response: ModelResponse[Any] | AIMessage | ExtendedModelResponse[Any] | None,
        attempts: list[dict[str, Any]],
        error: BaseException | None = None,
    ) -> None:
        try:
            log_request = request if isinstance(request, ModelCallLogRequest) else self._log_request(request)
            self._save_log(log_request, response, attempts, error)
        except Exception as log_error:  # noqa: BLE001 — 诊断失败不替换模型结果。
            detail = f"LLM 请求日志写入失败: error={type(log_error).__name__}, reason={failure_message(log_error)}"
            if error is not None:
                error.add_note(detail)
            report_failure(error if error is not None else log_error, detail=detail, diagnostic_logger=logging.getLogger(__name__))

    def wrap_model_call(
        self,
        request: ModelRequest[Any],
        handler: Callable[[ModelRequest[Any]], ModelResponse[Any]],
    ) -> ModelResponse[Any] | AIMessage | ExtendedModelResponse[Any]:
        capture_token = begin_upstream_capture()
        try:
            response = handler(request)
        except BaseException as error:
            record_upstream_error(error)
            self._record(request, None, end_upstream_capture(capture_token), error)
            raise
        self._record(request, response, end_upstream_capture(capture_token))
        return response

    async def awrap_model_call(
        self,
        request: ModelRequest[Any],
        handler: Callable[[ModelRequest[Any]], Awaitable[ModelResponse[Any]]],
    ) -> ModelResponse[Any] | AIMessage | ExtendedModelResponse[Any]:
        return await self.alog_call(request, lambda: handler(request))

    async def alog_call(
        self,
        request: ModelRequest[Any] | ModelCallLogRequest,
        handler: Callable[[], Awaitable[ModelResponse[Any]]],
    ) -> ModelResponse[Any] | AIMessage | ExtendedModelResponse[Any]:
        """Graph 与独立派生请求复用同一采集和受保护写盘链。"""
        capture_token = begin_upstream_capture()
        try:
            response = await handler()
        except BaseException as error:
            record_upstream_error(error)
            attempts = end_upstream_capture(capture_token)
            await run_cleanup_shielded(partial(run_sync_shielded, self._record, request, None, attempts, error))
            raise
        await run_sync_shielded(self._record, request, response, end_upstream_capture(capture_token))
        return response
