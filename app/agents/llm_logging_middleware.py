from __future__ import annotations

import logging
import sys
import time
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import asdict, dataclass
from functools import partial
from typing import Any, Literal

from langchain.agents.middleware import AgentMiddleware, ModelRequest, ModelResponse
from langchain.agents.middleware.types import ExtendedModelResponse, StateT
from langchain_core.messages import AIMessage, BaseMessage
from langchain_core.tools import BaseTool
from langgraph.runtime import Runtime

from app.agents.llm_log_view import MAX_SECTION_BYTES, LogView, encode_log
from app.agents.upstream_attempts import (
    begin_upstream_attempts,
    end_upstream_attempts,
    record_upstream_error,
)
from app.core.execution_admission_context import require_current_execution_admission
from app.core.failures import (
    execution_failure_message,
    failure_message,
    report_failure,
)
from app.core.job_context import get_current_model_plan_binding
from app.domain.itemized.execution_admission import (
    DerivedExecutionReference,
    ExecutionAdmission,
)
from app.services.infrastructure.llm_request_log_reader import LLMRequestLogReader
from app.services.infrastructure.llm_request_logs.pending import LogCandidate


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
    """记录本地模型视图和上游尝试，以当前会话的诊断额度为限。"""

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

    def _enqueue(
        self,
        request: ModelCallLogRequest,
        response: ModelResponse[Any] | AIMessage | ExtendedModelResponse[Any] | None,
        upstream_attempts: list[dict[str, Any]],
        error: BaseException | None,
    ) -> None:
        admission = request.admission
        purpose = request.task_type if request.purpose == "derived" else request.purpose
        if purpose is None:
            raise ValueError("派生任务缺少可核实的日志用途")
        records, size = self._logs.limits(purpose)
        logged_at = time.time_ns() // 1_000_000
        if records == 0:
            # 把同组旧记录的轮转交回原写入队列，不捕获本次正文。
            self._logs.pending.submit(LogCandidate(
                admission.session_id, admission.thread_id, purpose, admission.job_id, logged_at,
                frozenset(), frozenset(), 512, None,
            ), records)
            return
        header = {
            "format_version": 1, "timestamp": logged_at,
            "session_id": admission.session_id, "job_id": admission.job_id,
        }
        plan = get_current_model_plan_binding()
        local, result = LogView(size // 3), LogView(size // 3)
        request_log = local.request({
            "timestamp": logged_at, "session_id": admission.session_id, "job_id": admission.job_id,
            "thread_id": admission.thread_id, "execution_id": admission.execution_id, "turn_id": admission.turn_id,
            "purpose": request.purpose, "task_type": request.task_type,
            "model_plan": None if plan is None else {
                key: plan[key] for key in ("model_plan_id", "model_plan_name", "config_revision")
            },
            "derived_reference": asdict(request.derived_reference) if request.derived_reference is not None else None,
            "model_name": getattr(request.model, "model_name", None) or getattr(request.model, "model", None),
        }, request.messages, request.system_message, request.tools,
            previous=self._logs.pending.retained_request((admission.session_id, admission.thread_id, purpose)),
        )
        responses = _response_messages(response) if response is not None else []
        # 每次尝试先保留结果与派发身份。较大的来源目录不能挤掉后续尝试。
        attempts = []
        attempt_bytes = 0
        per_attempt = min(size // 3, MAX_SECTION_BYTES) // max(len(upstream_attempts), 1)
        for attempt in upstream_attempts:
            view = LogView(per_attempt)
            attempts.append(view.section(attempt))
            attempt_bytes += view.retained + 16
        sections = {
            "request": request_log,
            "response": result.section({
                "error": execution_failure_message(error) if error is not None else None,
                "result": responses, "structured_response": getattr(response, "structured_response", None),
            }),
            "upstream": {"attempts": attempts},
        }
        calls = {value for attempt in upstream_attempts
                 if isinstance((value := attempt.get("model_call_id")), str) and value}
        calls.update(value for message in responses
                     if isinstance((value := message.response_metadata.get("model_call_id")), str) and value)
        if request.model_call_id:
            calls.add(request.model_call_id)
        message_ids = frozenset(message.id for message in responses if message.id)
        identities = sum(sys.getsizeof(value) + 128 for value in (*calls, *message_ids))
        self._logs.pending.submit(LogCandidate(
            admission.session_id, admission.thread_id, purpose, admission.job_id, logged_at,
            frozenset(calls), message_ids, local.retained + result.retained + attempt_bytes + identities + 2048,
            partial(encode_log, header, sections), request=request_log,
        ), records)

    def _record(
        self,
        request: ModelRequest[Any] | ModelCallLogRequest,
        response: ModelResponse[Any] | AIMessage | ExtendedModelResponse[Any] | None,
        attempts: list[dict[str, Any]],
        error: BaseException | None = None,
    ) -> None:
        try:
            log_request = request if isinstance(request, ModelCallLogRequest) else self._log_request(request)
            self._enqueue(log_request, response, attempts, error)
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
        attempts_token = begin_upstream_attempts()
        try:
            response = handler(request)
        except BaseException as error:
            record_upstream_error(error)
            self._record(request, None, end_upstream_attempts(attempts_token), error)
            raise
        self._record(request, response, end_upstream_attempts(attempts_token))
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
        """调用上下文内结束采集。后台写入不延长成功、取消或失败路径。"""
        attempts_token = begin_upstream_attempts()
        try:
            response = await handler()
        except BaseException as error:
            record_upstream_error(error)
            attempts = end_upstream_attempts(attempts_token)
            self._record(request, None, attempts, error)
            raise
        self._record(request, response, end_upstream_attempts(attempts_token))
        return response
