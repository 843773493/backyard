from __future__ import annotations

import asyncio
import json
import sqlite3
from contextlib import ExitStack
from pathlib import Path

import pytest
from langchain.agents.middleware import ModelRequest, ModelResponse
from langchain_core.language_models.fake_chat_models import FakeListChatModel
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage
from langgraph.runtime import ExecutionInfo, Runtime

from app.agents.llm_logging_middleware import LLMLoggingMiddleware
from app.agents.upstream_attempts import (
    record_upstream_attempt,
    record_upstream_error,
    record_upstream_response,
)
from app.core.exceptions import NotFoundError
from app.core.execution_admission_context import execution_admission_scope
from app.core.path_utils import get_session_path_resolver
from app.core.session_thread_context import session_thread_owner_scope
from app.domain.itemized.dispatch_ref import SealedContextDispatchRef
from app.domain.itemized.epoch.prefix_epoch import EpochReason
from app.domain.itemized.errors import ItemSchemaError
from app.domain.itemized.execution_admission import ExecutionAdmission
from app.domain.itemized.hashing import canonical_json_bytes, sha256_jcs
from app.domain.itemized.identity.refs import ToolSetRef
from app.domain.itemized.mutation_intents import MutationIntentOwner
from app.services.infrastructure.llm_request_log_reader import LLMRequestLogReader
from tests.support.diagnostic_failures import (
    sqlite_failure as sqlite_failure,  # noqa: PLC0414
)


@pytest.fixture
def log_session(session_bundle_factory):
    """日志测试显式绑定同一 SessionThread 的已准入身份。"""
    with ExitStack() as stack:

        def create(sessions_root: Path, session_id: str) -> Path:
            directory = session_bundle_factory(sessions_root, session_id)
            thread_id = get_session_path_resolver(sessions_root).main_thread_id(
                session_id
            )
            admission = ExecutionAdmission(
                session_id=session_id,
                thread_id=thread_id,
                execution_id="execution-log",
                job_id="job-log",
                admission_idempotency_key="admission-log",
                execution_origin="turn",
                turn_id="turn-log",
            )
            stack.enter_context(
                session_thread_owner_scope(
                    MutationIntentOwner(session_id, thread_id),
                    langgraph_thread_id=thread_id,
                )
            )
            stack.enter_context(
                execution_admission_scope(admission, langgraph_thread_id=thread_id)
            )
            return directory

        yield create


@pytest.fixture
def log_dispatch_reference():
    """日志序列化使用完整 typed 引用，包含嵌套 ToolSet 与 epoch。"""
    def create(session_id: str, thread_id: str) -> SealedContextDispatchRef:
        tool_ref = ToolSetRef.from_tool_snapshot(
            snapshot_id="tools-log", session_id=session_id, thread_id=thread_id,
            plan_id="plan-log", tools=(), source_revision="selection-log",
        )
        return SealedContextDispatchRef(
            session_id=session_id, thread_id=thread_id, execution_id="execution-log",
            turn_id="turn-log", checkpoint_ns="", attempt_key="plan-log",
            callback_model_call_id="019c47af-8f1a-75e0-8243-db221ad02820",
            sealed_model_call_id="model-log", assembly_id="assembly-log",
            plan_hash=sha256_jcs("plan"), request_hash=sha256_jcs("request"),
            provider_version="profile-log", projector_id="projector-log",
            projector_version="v1", target_format="chat_completions",
            prefix_epoch="epoch-log", epoch_reason=EpochReason.INITIAL,
            prefix_hash=sha256_jcs("prefix"), prefix_byte_length=16,
            frame_hashes=(sha256_jcs("frame"),), tool_set_refs=(tool_ref,),
            tool_policy_hash=sha256_jcs("policy"), reference_hash=sha256_jcs("ref"),
        )

    return create


def test_llm_log_persists_request_and_tool_stats_without_prompt_replay(
    tmp_path: Path,
    log_session,
) -> None:
    session_id = "ses_019c205391bb7a4b81b6728df70f63e6"
    session_dir = log_session(tmp_path, session_id)
    runtime = Runtime(
        execution_info=ExecutionInfo(
            checkpoint_id="checkpoint",
            checkpoint_ns="",
            task_id="task",
            thread_id=get_session_path_resolver(tmp_path).main_thread_id(session_id),
        )
    )
    request = ModelRequest(
        model=None,
        messages=[HumanMessage(content="hello")],
        system_message=SystemMessage(content="默认指令"),
        tools=[
            {
                "type": "tool",
                "name": "read_file",
                "description": "读取文件",
                "args": {"path": {"type": "string"}},
            }
        ],
        runtime=runtime,
    )
    initial_state = dict(request.state)
    owner = LLMRequestLogReader(tmp_path, limits=lambda _: (128, 64 * 1024**2))
    middleware = LLMLoggingMiddleware(owner)

    middleware.wrap_model_call(
        request,
        lambda _: ModelResponse(result=[AIMessage(content="done")]),
    )

    owner.pending.flush()
    log_file = next((session_dir / "logs" / "llm_requests").glob("*.json"))
    payload = json.loads(log_file.read_text(encoding="utf-8"))
    request_payload = payload["request"]
    assert "replay" not in request_payload
    assert request_payload["messages"][0]["content"] == "hello"
    assert request_payload["system_message"]["content"] == "默认指令"
    assert request_payload["tools"][0]["name"] == "read_file"
    assert request_payload["tools"][0]["args"]["path"]["type"] == "string"
    assert request.state == initial_state, "请求审计元信息不得写入 Agent 上下文状态"


def test_llm_logging_does_not_capture_prompt_replacement_side_channel(
    tmp_path: Path,
) -> None:
    request = ModelRequest(
        model=None,
        messages=[],
        system_message=SystemMessage(content="before"),
    )
    # R17：不再硬编码全局 /tmp（catalog 模式工厂会在其父目录建导航目录，
    # 触发权限错误，也违反测试工作区隔离）；改用测试专属临时目录。
    owner = LLMRequestLogReader(tmp_path, limits=lambda _: (128, 64 * 1024**2))
    middleware = LLMLoggingMiddleware(owner)

    replaced_request = request.override(system_message=SystemMessage(content="after"))
    assert replaced_request.system_message.text == "after"
    assert not hasattr(middleware, "_build_request_replay")


def test_llm_log_keeps_local_views_and_only_safe_upstream_metadata(
    tmp_path: Path,
    log_session,
    log_dispatch_reference,
) -> None:
    session_id = "ses_019bfd6198be7272a4dfb986435f5ce9"
    session_dir = log_session(tmp_path, session_id)
    runtime = Runtime(
        execution_info=ExecutionInfo(
            checkpoint_id="checkpoint",
            checkpoint_ns="",
            task_id="task",
            thread_id=get_session_path_resolver(tmp_path).main_thread_id(session_id),
        )
    )
    request = ModelRequest(
        model=None,
        messages=[HumanMessage(content="hello")],
        runtime=runtime,
    )
    owner = LLMRequestLogReader(tmp_path, limits=lambda _: (128, 64 * 1024**2))
    middleware = LLMLoggingMiddleware(owner)
    assert runtime.execution_info is not None
    reference = log_dispatch_reference(session_id, runtime.execution_info.thread_id)

    def invoke(_: ModelRequest) -> ModelResponse:
        record_upstream_attempt(
            model="fixture-chat",
            provider="openai",
            api_base="https://example.com/v1",
            call_type="acompletion",
            dispatch_ref=reference,
        )
        record_upstream_response({"choices": [{"finish_reason": "stop", "message": {"content": "private"}}]})
        return ModelResponse(result=[AIMessage(
            content="done",
            response_metadata={"model_call_id": "call-local", "finish_reason": "stop",
                               "token_usage": {"prompt_tokens": 7, "input": "private echo"},
                               "request": {"messages": ["private wire"]}},
            additional_kwargs={
                "headers": {"Authorization": "private key"},
                "tool_calls": [{
                    "id": "call-read", "type": "function",
                    "function": {"name": "read", "arguments": "{}"},
                    "provider_specific_fields": {"request": "private raw tool echo"},
                }],
            },
            usage_metadata={"input_tokens": 7, "output_tokens": 2, "total_tokens": 9},
        )])

    middleware.wrap_model_call(request, invoke)

    owner.pending.flush()
    log_file = next((session_dir / "logs" / "llm_requests").glob("*.json"))
    payload = json.loads(log_file.read_text(encoding="utf-8"))
    attempts = payload["upstream"]["attempts"]
    assert len(attempts) == 1
    assert "request" not in attempts[0]
    assert attempts[0]["response"] == {"finish_reason": "stop"}
    assert payload["request"]["messages"][0]["content"] == "hello"
    assert payload["response"]["result"][0]["content"] == "done"
    result, = payload["response"]["result"]
    assert result["response_metadata"]["model_call_id"] == "call-local"
    assert result["response_metadata"]["finish_reason"] == "stop"
    assert result["usage_metadata"]["total_tokens"] == 9
    assert result["tool_calls"][0]["name"] == "read"
    assert "private" not in json.dumps(payload)
    assert attempts[0]["sealed_dispatch"] == reference.binding_identity()


def test_llm_log_bounds_large_payload_and_keeps_valid_json(
    tmp_path: Path,
    log_session,
) -> None:
    session_id = "ses_019c3e9e888d763686f44635367d4dd9"
    session_dir = log_session(tmp_path, session_id)
    runtime = Runtime(
        execution_info=ExecutionInfo(
            checkpoint_id="checkpoint",
            checkpoint_ns="",
            task_id="task",
            thread_id=get_session_path_resolver(tmp_path).main_thread_id(session_id),
        )
    )
    request = ModelRequest(
        model=None,
        messages=[HumanMessage(content="payload-" + "x" * (1024 * 1024))],
        runtime=runtime,
    )
    owner = LLMRequestLogReader(tmp_path, limits=lambda _: (128, 64 * 1024**2))
    middleware = LLMLoggingMiddleware(owner)

    middleware.wrap_model_call(request, lambda _: ModelResponse(result=[AIMessage(content="done")]))

    owner.pending.flush()
    log_file = next((session_dir / "logs" / "llm_requests").glob("*.json"))
    assert log_file.stat().st_size <= 3 * 256 * 1024 + 1024
    json.loads(log_file.read_text(encoding="utf-8"))
    assert "Backyard 已截断" in log_file.read_text(encoding="utf-8")


@pytest.mark.parametrize("handler_error", [None, "provider-profile-change-requires-rebuild"])
def test_llm_log_persists_failed_upstream_attempt(
    tmp_path: Path,
    log_session,
    log_dispatch_reference,
    handler_error: str | None,
) -> None:
    session_id = "ses_019c47af8f1a75e08243db221ad02820"
    session_dir = log_session(tmp_path, session_id)
    runtime = Runtime(
        execution_info=ExecutionInfo(
            checkpoint_id="checkpoint",
            checkpoint_ns="",
            task_id="task",
            thread_id=get_session_path_resolver(tmp_path).main_thread_id(session_id),
        )
    )
    request = ModelRequest(
        model=None,
        messages=[HumanMessage(content="hello")],
        runtime=runtime,
    )
    owner = LLMRequestLogReader(tmp_path, limits=lambda _: (128, 64 * 1024**2))
    middleware = LLMLoggingMiddleware(owner)
    assert runtime.execution_info is not None
    reference = log_dispatch_reference(session_id, runtime.execution_info.thread_id)
    model_call_id = "019c47af-8f1a-75e0-8243-db221ad02821"

    def invoke(_: ModelRequest) -> ModelResponse:
        record_upstream_attempt(
            model="failed-model",
            provider="openai",
            api_base=None,
            call_type="acompletion",
            dispatch_ref=reference,
            model_call_id=model_call_id,
        )
        if handler_error is not None:
            record_upstream_error(RuntimeError("upstream unavailable"))
        raise RuntimeError(handler_error or "upstream unavailable")

    with pytest.raises(RuntimeError, match=handler_error or "upstream unavailable"):
        middleware.wrap_model_call(request, invoke)

    owner.pending.flush()
    log_file = next((session_dir / "logs" / "llm_requests").glob("*.json"))
    payload = json.loads(log_file.read_text(encoding="utf-8"))
    assert payload["response"]["error"] == (handler_error or "upstream unavailable")
    assert payload["upstream"]["attempts"][0]["error"] == "upstream unavailable"
    assert payload["upstream"]["attempts"][0]["sealed_dispatch"]["assembly_id"] == reference.assembly_id
    assert payload["upstream"]["attempts"][0]["sealed_dispatch"]["callback_model_call_id"] == reference.callback_model_call_id
    reader = LLMRequestLogReader(tmp_path)
    match = reader.find_item_request(
        session_id, thread_id=reference.thread_id, model_call_id=model_call_id, message_id=None, job_id=None,
    )
    assert match.reference.file_name == log_file.name
    for thread_id, call_id in ((reference.thread_id, reference.callback_model_call_id), ("other-thread", model_call_id)):
        with pytest.raises(NotFoundError):
            reader.find_item_request(
                session_id, thread_id=thread_id, model_call_id=call_id, message_id=None, job_id=None,
            )


@pytest.mark.parametrize("asynchronous", [False, True], ids=["sync", "async"])
@pytest.mark.parametrize("internal_schema", [False, True], ids=["sqlite", "canonical"])
def test_llm_log_internal_failure_preserves_same_reason_in_both_error_records(
    tmp_path: Path, log_session, log_dispatch_reference,
    sqlite_failure: sqlite3.OperationalError, asynchronous: bool, internal_schema: bool,
) -> None:
    error: Exception = sqlite_failure
    expected = "执行数据库失败: error=OperationalError, sqlite_errorcode=14"
    marker = "sqlite-execution-private"
    if internal_schema:
        with pytest.raises(ItemSchemaError) as rejected:
            canonical_json_bytes({"/private/llm-canonical-field.sqlite": float("nan")})
        error = rejected.value
        expected = str(error)
        marker = "llm-canonical-field.sqlite"
    session_id = "ses_019c47af8f1a75e08243db221ad02820"
    session_dir = log_session(tmp_path, session_id)
    thread_id = get_session_path_resolver(tmp_path).main_thread_id(session_id)
    runtime = Runtime(execution_info=ExecutionInfo(
        checkpoint_id="checkpoint", checkpoint_ns="", task_id="task", thread_id=thread_id,
    ))
    request = ModelRequest(
        model=FakeListChatModel(responses=["unused"]),
        messages=[HumanMessage(content="hello")], runtime=runtime,
    )
    owner = LLMRequestLogReader(tmp_path, limits=lambda _: (128, 64 * 1024**2))
    middleware = LLMLoggingMiddleware(owner)
    reference = log_dispatch_reference(session_id, thread_id)
    original = (error.args, error.__cause__, error.__context__)

    def invoke(_: ModelRequest) -> ModelResponse:
        record_upstream_attempt(
            model="failed-model", provider="openai", api_base=None,
            call_type="acompletion" if asynchronous else "completion", dispatch_ref=reference,
        )
        raise error

    async def invoke_async(request: ModelRequest) -> ModelResponse:
        return invoke(request)

    with pytest.raises(type(error)) as caught:
        if asynchronous:
            asyncio.run(middleware.awrap_model_call(request, invoke_async))
        else:
            middleware.wrap_model_call(request, invoke)
    assert caught.value is error
    assert (error.args, error.__cause__, error.__context__) == original
    assert sqlite_failure.sqlite_errorcode == sqlite3.SQLITE_CANTOPEN
    assert sqlite_failure.sqlite_errorname == "SQLITE_CANTOPEN"
    owner.pending.flush()
    log_file, = (session_dir / "logs/llm_requests").glob("*.json")
    raw = log_file.read_text(encoding="utf-8")
    payload = json.loads(raw)
    assert payload["response"]["error"] == expected
    attempt, = payload["upstream"]["attempts"]
    assert attempt["error"] == payload["response"]["error"]
    assert attempt["sealed_dispatch"]["assembly_id"] == reference.assembly_id
    assert attempt["sealed_dispatch"]["callback_model_call_id"] == reference.callback_model_call_id
    if internal_schema:
        assert marker in raw
    else:
        assert str(error) not in raw and marker not in raw


@pytest.mark.parametrize("asynchronous", [False, True])
@pytest.mark.parametrize("failure_stage", ["mkdir", "unlink"])
def test_real_log_failure_keeps_original_provider_and_safe_sink_reason(
    tmp_path: Path, log_session, caplog: pytest.LogCaptureFixture, asynchronous: bool,
    failure_stage: str,
) -> None:
    from app.core.failures import mark_provider_failure, public_error, report_failure

    session_id = "ses_019c205391bb7a4b81b6728df70f63e6"
    session_dir = log_session(tmp_path, session_id)
    thread_id = get_session_path_resolver(tmp_path).main_thread_id(session_id)
    logs = session_dir / "logs"
    logs.mkdir(exist_ok=True)
    blocker = logs / "llm_requests"
    if failure_stage == "mkdir":
        blocker.write_text("普通文件阻塞原日志目录")
    else:
        blocker.mkdir()
        # 真实 unlink 目录产生 IsADirectoryError，不替换生产 Path 方法。
        seed = LLMRequestLogReader(tmp_path, limits=lambda _: (1, 1024**2))
        seed.append(session_id, thread_id, "agent", "job-log", b"{}", logged_at=1000,
                    model_call_ids=set(), message_ids=set())
        old_log, = blocker.glob("*.json")
        old_log.unlink()
        old_log.mkdir()
    runtime = Runtime(execution_info=ExecutionInfo(checkpoint_id="checkpoint", checkpoint_ns="",
        task_id="task", thread_id=thread_id))
    request = ModelRequest(model=None, messages=[HumanMessage(content="hello")], runtime=runtime)
    owner = LLMRequestLogReader(tmp_path, limits=lambda _: (1, 1024**2))
    middleware = LLMLoggingMiddleware(owner)
    secret = "unit-log-source-credential-629014"
    cause = ValueError("上游cause包含裸值 " + secret)
    original = RuntimeError("Incorrect API key provided: " + secret)
    original.__cause__ = cause
    mark_provider_failure(original, secrets=(secret,))
    identity = (original.args, original.__cause__, original.__context__)

    def invoke(_request):
        raise original

    async def invoke_async(_request):
        return invoke(_request)

    with pytest.raises(RuntimeError) as caught:
        if asynchronous:
            asyncio.run(middleware.awrap_model_call(request, invoke_async))
        else:
            middleware.wrap_model_call(request, invoke)
    assert caught.value is original
    assert (original.args, original.__cause__, original.__context__) == identity
    owner.pending.flush()
    assert owner.pending.counts["failed"] == 1
    assert not getattr(original, "__notes__", [])
    if failure_stage == "mkdir":
        assert blocker.read_text() == "普通文件阻塞原日志目录"
    else:
        assert old_log.is_dir()
        written, = [path for path in blocker.glob("*.json") if path.is_file()]
        assert json.loads(written.read_text())["response"]["error"].endswith("Incorrect API key provided: [redacted]")
    failure = public_error(original, code="execution_error", stage="agent_execution")
    assert failure["details"]["error_type"] == "RuntimeError"
    assert failure["details"]["cause"]["details"]["error_type"] == "ValueError"
    assert "Incorrect API key provided" in failure["message"]
    report_failure(original, detail="原执行失败")
    import logging

    rendered_logs = [logging.Formatter().format(record) for record in caplog.records]
    assert secret not in json.dumps([failure, getattr(original, "__notes__", []), rendered_logs])
    label = "LLM 请求日志写入失败"
    sink_records = [record for record in caplog.records if label in record.getMessage()]
    assert len(sink_records) == 1 and sink_records[0].exc_info is None
    if failure_stage == "mkdir":
        assert "NotADirectoryError" in sink_records[0].getMessage()
        assert str(blocker) in sink_records[0].getMessage()
    if failure_stage == "unlink":
        assert "IsADirectoryError" in sink_records[0].getMessage()
        assert str(old_log) in sink_records[0].getMessage()


@pytest.mark.parametrize("asynchronous", [False, True])
def test_slow_log_writer_merges_unencoded_calls_and_detaches_mutable_fields(
    tmp_path, log_session, monkeypatch, asynchronous,
):
    from threading import Event, get_ident

    from langchain_core.tools import StructuredTool
    from pydantic import BaseModel

    from app.agents import llm_log_view
    from app.agents import llm_logging_middleware as middleware_module

    class Input(BaseModel):
        path: str

    session_id = "ses_019c205391bb7a4b81b6728df70f63e6"
    directory = log_session(tmp_path, session_id) / "logs/llm_requests"
    thread = get_session_path_resolver(tmp_path).main_thread_id(session_id)
    runtime = Runtime(execution_info=ExecutionInfo(
        checkpoint_id="checkpoint", checkpoint_ns="", task_id="task", thread_id=thread,
    ))
    owner = LLMRequestLogReader(tmp_path, limits=lambda _: (1, 1024**2))
    middleware = LLMLoggingMiddleware(owner)
    original = middleware_module.encode_log
    encoded = []
    entered, release = Event(), Event()
    history = HumanMessage(content="稳定历史")
    tool = StructuredTool(name="read_bound", description="读取文件", args_schema=Input)
    producer = get_ident()
    captured, expanded, schemas = [], [], []
    take = llm_log_view.LogView.take
    display, properties = llm_log_view._Message.display, llm_log_view._bound_properties

    def observe_capture(view, value):
        if value is history.content:
            captured.append(value)
        return take(view, value)

    def observe_message(message):
        if message.kind == "human":
            expanded.append((get_ident(), message.content))
        return display(message)

    def observe_binding(schema):
        schemas.append((get_ident(), schema))
        return properties(schema)

    monkeypatch.setattr(llm_log_view.LogView, "take", observe_capture)
    monkeypatch.setattr(llm_log_view._Message, "display", observe_message)
    monkeypatch.setattr(llm_log_view, "_bound_properties", observe_binding)

    def blocked(header, sections, maximum):
        text = sections["response"]["result"][0]["content"]
        encoded.append(text)
        if text == "A":
            entered.set()
            assert release.wait(15)
        return original(header, sections, maximum)

    monkeypatch.setattr(middleware_module, "encode_log", blocked)

    async def send(value):
        image = "data:image/png;base64," + "f" * (2 * 1024**2)
        message = HumanMessage(content=[
            {"type": "text", "text": value},
            {"type": "image_url", "image_url": {"url": image}},
        ])
        request = ModelRequest(model=None, messages=[history, message], runtime=runtime, tools=[
            {"name": "read_file", "args": {"path": {"type": "string"}}}, tool,
        ])
        result = ModelResponse(result=[AIMessage(content=value)])

        async def reply(_):
            return result

        if asynchronous:
            assert await middleware.awrap_model_call(request, reply) is result
        else:
            assert middleware.wrap_model_call(request, lambda _: result) is result
        message.content[0]["text"] = "不应写入"
        request.tools[0]["args"]["path"]["type"] = "不应写入"
        result.result[0].content = "不应写入"

    try:
        asyncio.run(send("A"))
        assert entered.wait(5)
        for value in "BCD":
            asyncio.run(send(value))
        assert encoded == ["A"]
        assert captured == [history.content]
        assert expanded == schemas == []
        assert owner.pending.counts == {"merged": 2}
    finally:
        release.set()
        owner.pending.flush(close=True)
    assert encoded == ["A", "D"]
    assert all(worker != producer for worker, _ in expanded + schemas)
    assert [value for _, value in schemas] == [tool.tool_call_schema] * 2
    assert [text[0]["text"] for _, text in expanded if isinstance(text, list)] == ["A", "D"]
    assert [text is history.content for _, text in expanded if isinstance(text, str)] == [True, True]
    path, = directory.glob("*.json")
    data = json.loads(path.read_bytes())
    assert data["request"]["messages"][0]["content"] == history.content
    assert data["request"]["messages"][1]["content"] == [{"type": "text", "text": "D"}, {"type": "image_url"}]
    assert data["request"]["tools"][0]["args"]["path"]["type"] == "string"
    assert data["request"]["tools"][1]["args"]["path"]["type"] == "string"
    assert data["response"]["result"][0]["content"] == "D"
    assert path.stat().st_size < 2048


def test_log_reuses_only_unchanged_fields_and_clips_before_display(monkeypatch):
    from app.agents import llm_log_view

    history = [HumanMessage(id=str(index), content=f"原文-{index}") for index in range(128)]
    original = llm_log_view.LogView(1024**2).request({}, history, None, [])
    history[1].content = "新正文"
    history[2].additional_kwargs["field"] = "新增字段"
    updated = llm_log_view.LogView(1024**2).request({}, history, None, [], previous=original)
    before, after = original["messages"], updated["messages"]
    assert before[0] is after[0]
    assert before[1].content == "原文-1" and after[1].content == "新正文"
    assert before[2].display()["additional_kwargs"] == {}
    assert after[2].display()["additional_kwargs"] == {"field": "新增字段"}
    shown = []
    display = llm_log_view._Message.display

    def observe(message):
        shown.append(message.content)
        return display(message)

    monkeypatch.setattr(llm_log_view._Message, "display", observe)
    clipped = llm_log_view._display_request(updated, 256)
    assert clipped["__backyard_truncated__"]
    assert shown == ["原文-127"]
    assert [item["content"] for item in clipped["messages"]] == shown


def test_tool_log_shares_only_immutable_bound_properties():
    from langchain_core.tools import StructuredTool
    from pydantic import BaseModel

    from app.agents.llm_log_view import LogView, _display_request

    class Input(BaseModel):
        path: str

    class OtherInput(BaseModel):
        directory: str

    tool = StructuredTool(name="read_file", description="读取文件", args_schema=Input)
    first, second = LogView(4096), LogView(4096)
    def args_for(view):
        return _display_request(view.request({}, [], None, [tool]), 4096)["tools"][0]["args"]

    args = args_for(first)
    assert args_for(second) is args
    assert first.retained == second.retained > 0
    with pytest.raises(TypeError):
        args["path"]["type"] = "number"
    tool.args_schema = OtherInput
    assert set(args_for(LogView(4096))) == {"directory"}
    assert set(args) == {"path"}


def test_log_isolates_empty_collections_and_redacts_response_labels():
    from app.agents.llm_log_view import LogView

    message = HumanMessage(
        content="正文", additional_kwargs={"items": [], "meta": {}},
        response_metadata={"model_call_id": "run-123.abc", "model_name": "Bearer secret"},
    )
    first = LogView(4096).request({}, [message], None, [])
    message.additional_kwargs["items"].append("新增")
    message.additional_kwargs["meta"]["key"] = "新值"
    message.response_metadata["model_name"] = "test"
    second = LogView(4096).request({}, [message], None, [], previous=first)
    before, after = (result["messages"][0].display() for result in (first, second))
    assert before["additional_kwargs"] == {"items": [], "meta": {}}
    assert before["response_metadata"] == {"model_call_id": "run-123.abc", "model_name": "Bearer [redacted]"}
    assert after["additional_kwargs"] == message.additional_kwargs
    assert after["response_metadata"] == message.response_metadata


def test_log_keeps_only_complete_model_source_and_detaches_it():
    from app.agents.llm_log_view import LogView
    from app.domain.itemized.identity.model_source import ModelSource

    source = ModelSource("gateway", "workspace", "provider", "id", "responses", "local", "model", "auth")
    message = AIMessage(content="正文", response_metadata={"model_source": source.to_dict()})
    fields = message.response_metadata["model_source"]
    before = LogView(4096).request({}, [message], None, [])
    fields["model"] = "已改写"
    fields["headers"] = {"Authorization": "不应采集"}
    after = LogView(4096).request({}, [message], None, [], previous=before)
    assert before["messages"][0].display()["response_metadata"] == {"model_source": source.to_dict()}
    assert after["messages"][0].display()["response_metadata"] == {}
