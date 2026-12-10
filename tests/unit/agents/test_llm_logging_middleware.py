from __future__ import annotations

import asyncio
import json
import sqlite3
from contextlib import ExitStack
from dataclasses import asdict
from pathlib import Path
from types import SimpleNamespace

import pytest
from langchain.agents.middleware import ModelRequest, ModelResponse
from langchain_core.language_models.fake_chat_models import FakeListChatModel
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage
from langgraph.runtime import ExecutionInfo, Runtime

from app.agents import llm_logging_middleware
from app.agents.llm_logging_middleware import LLMLoggingMiddleware
from app.agents.upstream_request_trace import (
    apply_upstream_call_details,
    record_upstream_error,
    record_upstream_request,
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
    middleware = LLMLoggingMiddleware(sessions_dir=tmp_path)

    middleware.wrap_model_call(
        request,
        lambda _: ModelResponse(result=[AIMessage(content="done")]),
    )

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
    middleware = LLMLoggingMiddleware(sessions_dir=tmp_path)

    replaced_request = request.override(system_message=SystemMessage(content="after"))
    assert replaced_request.system_message.text == "after"
    assert not hasattr(middleware, "_build_request_replay")


def test_llm_log_merges_redacted_upstream_request_and_response(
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
    middleware = LLMLoggingMiddleware(sessions_dir=tmp_path)
    assert runtime.execution_info is not None
    reference = log_dispatch_reference(session_id, runtime.execution_info.thread_id)

    def invoke(_: ModelRequest) -> ModelResponse:
        record_upstream_request(
            request={
                "model": "big-pickle",
                "messages": [{"role": "user", "content": "hello"}],
                "api_key": "secret",
            },
            model="big-pickle",
            provider="openai",
            api_base="https://example.com/v1",
            call_type="acompletion",
            dispatch_ref=reference,
        )
        apply_upstream_call_details(
            SimpleNamespace(
                logging_obj=SimpleNamespace(
                    model_call_details={
                        "call_type": "acompletion",
                        "custom_llm_provider": "openai",
                        "model": "big-pickle",
                        "additional_args": {
                            "api_base": "https://example.com/v1",
                            "headers": {"Authorization": "Bearer secret"},
                            "complete_input_dict": {
                                "model": "big-pickle",
                                "messages": [{"role": "user", "content": "hello"}],
                                "api_key": "secret",
                            },
                        },
                    }
                )
            )
        )
        record_upstream_response({"choices": [{"message": {"content": "done"}}]})
        return ModelResponse(result=[AIMessage(content="done")])

    middleware.wrap_model_call(request, invoke)

    log_file = next((session_dir / "logs" / "llm_requests").glob("*.json"))
    payload = json.loads(log_file.read_text(encoding="utf-8"))
    attempts = payload["upstream"]["attempts"]
    assert len(attempts) == 1
    assert attempts[0]["request"]["messages"][0]["role"] == "user"
    assert attempts[0]["request"]["api_key"] == "[REDACTED]"
    assert attempts[0]["response"]["choices"][0]["message"]["content"] == "done"
    assert attempts[0]["sealed_dispatch"] == json.loads(json.dumps(asdict(reference)))
    assert attempts[0]["sealed_dispatch"]["tool_set_refs"][0] == reference.tool_set_refs[0].to_dict()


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
    middleware = LLMLoggingMiddleware(sessions_dir=tmp_path)

    middleware._save_log(
        middleware._log_request(request),
        ModelResponse(result=[AIMessage(content="done")]),
        [{"request": "y" * (1024 * 1024)}],
    )

    log_file = next((session_dir / "logs" / "llm_requests").glob("*.json"))
    assert log_file.stat().st_size <= 3 * 256 * 1024 + 1024
    json.loads(log_file.read_text(encoding="utf-8"))
    assert "BoxTeam 已截断" in log_file.read_text(encoding="utf-8")


def test_llm_log_pruning_enforces_file_count_and_total_bytes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    log_dir = tmp_path / "logs" / "llm_requests"
    log_dir.mkdir(parents=True)
    monkeypatch.setattr(llm_logging_middleware, "LLM_LOG_MAX_FILES", 3)
    monkeypatch.setattr(llm_logging_middleware, "LLM_LOG_MAX_TOTAL_BYTES", 10)
    for name, size in (
        ("001.json", 6),
        ("002.json", 5),
        ("003.json", 4),
        ("004.json", 3),
    ):
        (log_dir / name).write_bytes(b"x" * size)

    LLMLoggingMiddleware._prune_session_logs(log_dir)

    assert sorted(path.name for path in log_dir.glob("*.json")) == [
        "003.json",
        "004.json",
    ]
    assert sum(path.stat().st_size for path in log_dir.glob("*.json")) <= 10


def test_llm_log_pruning_reads_each_file_size_once(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    log_dir = tmp_path / "logs" / "llm_requests"
    log_dir.mkdir(parents=True)
    monkeypatch.setattr(llm_logging_middleware, "LLM_LOG_MAX_FILES", 3)
    monkeypatch.setattr(llm_logging_middleware, "LLM_LOG_MAX_TOTAL_BYTES", 100)
    for index in range(4):
        (log_dir / f"{index:03d}.json").write_bytes(b"x")

    original_stat = Path.stat
    stat_counts: dict[str, int] = {}

    def count_stat(path: Path, *args, **kwargs):
        if path.parent == log_dir and path.suffix == ".json":
            stat_counts[path.name] = stat_counts.get(path.name, 0) + 1
        return original_stat(path, *args, **kwargs)

    monkeypatch.setattr(Path, "stat", count_stat)

    LLMLoggingMiddleware._prune_session_logs(log_dir)

    assert stat_counts == {f"{index:03d}.json": 1 for index in range(4)}


def test_llm_log_pruning_keeps_file_count_accurate_when_unlink_fails(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    log_dir = tmp_path / "logs" / "llm_requests"
    log_dir.mkdir(parents=True)
    monkeypatch.setattr(llm_logging_middleware, "LLM_LOG_MAX_FILES", 3)
    monkeypatch.setattr(llm_logging_middleware, "LLM_LOG_MAX_TOTAL_BYTES", 100)
    for index in range(4):
        (log_dir / f"{index:03d}.json").write_bytes(b"x")

    original_unlink = Path.unlink

    def fail_oldest_once(path: Path, *args, **kwargs) -> None:
        if path.name == "000.json":
            raise PermissionError("日志仍被占用")
        original_unlink(path, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", fail_oldest_once)

    LLMLoggingMiddleware._prune_session_logs(log_dir)

    assert sorted(path.name for path in log_dir.glob("*.json")) == [
        "000.json",
        "002.json",
        "003.json",
    ]
    assert "日志轮转失败" in caplog.text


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
    middleware = LLMLoggingMiddleware(sessions_dir=tmp_path)
    assert runtime.execution_info is not None
    reference = log_dispatch_reference(session_id, runtime.execution_info.thread_id)
    model_call_id = "019c47af-8f1a-75e0-8243-db221ad02821"

    def invoke(_: ModelRequest) -> ModelResponse:
        record_upstream_request(
            request={
                "model": "failed-model",
                "messages": [{"role": "user", "content": "hello"}],
            },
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
    expected = "执行数据库失败: error=OperationalError, sqlite_errorcode=14, reason=" + str(error)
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
    middleware = LLMLoggingMiddleware(sessions_dir=tmp_path)
    reference = log_dispatch_reference(session_id, thread_id)
    original = (error.args, error.__cause__, error.__context__)

    def invoke(_: ModelRequest) -> ModelResponse:
        record_upstream_request(
            request={"model": "failed-model", "messages": [{"role": "user", "content": "hello"}]},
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
    log_file, = (session_dir / "logs/llm_requests").glob("*.json")
    raw = log_file.read_text(encoding="utf-8")
    payload = json.loads(raw)
    assert payload["response"]["error"] == expected
    attempt, = payload["upstream"]["attempts"]
    assert attempt["error"] == payload["response"]["error"]
    assert attempt["sealed_dispatch"]["assembly_id"] == reference.assembly_id
    assert attempt["sealed_dispatch"]["callback_model_call_id"] == reference.callback_model_call_id
    assert str(error) in payload["response"]["error"] and marker in raw


@pytest.mark.parametrize("asynchronous", [False, True])
@pytest.mark.parametrize("failure_stage", ["mkdir", "unlink"])
def test_real_log_failure_keeps_original_provider_and_safe_sink_reason(
    tmp_path: Path, log_session, caplog: pytest.LogCaptureFixture, asynchronous: bool,
    failure_stage: str, monkeypatch: pytest.MonkeyPatch,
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
        (blocker / "000.json").mkdir()
        (blocker / "001.json").write_text("旧日志")
        monkeypatch.setattr(llm_logging_middleware, "LLM_LOG_MAX_FILES", 2)
    runtime = Runtime(execution_info=ExecutionInfo(checkpoint_id="checkpoint", checkpoint_ns="",
        task_id="task", thread_id=thread_id))
    request = ModelRequest(model=None, messages=[HumanMessage(content="hello")], runtime=runtime)
    middleware = LLMLoggingMiddleware(sessions_dir=tmp_path)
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
    if failure_stage == "mkdir":
        assert blocker.read_text() == "普通文件阻塞原日志目录"
        assert len(original.__notes__) == 1
        assert "LLM 请求日志写入失败" in original.__notes__[0]
        assert "FileExistsError" in original.__notes__[0] and str(blocker) in original.__notes__[0]
    else:
        assert (blocker / "000.json").is_dir() and not (blocker / "001.json").exists()
        written, = [path for path in blocker.glob("*.json") if path.is_file()]
        assert json.loads(written.read_text())["response"]["error"].endswith("Incorrect API key provided: [redacted]")
        assert not getattr(original, "__notes__", [])
    failure = public_error(original, code="execution_error", stage="agent_execution")
    assert failure["details"]["error_type"] == "RuntimeError"
    assert failure["details"]["cause"]["details"]["error_type"] == "ValueError"
    assert "Incorrect API key provided" in failure["message"]
    report_failure(original, detail="原执行失败")
    import logging

    rendered_logs = [logging.Formatter().format(record) for record in caplog.records]
    assert secret not in json.dumps([failure, getattr(original, "__notes__", []), rendered_logs])
    label = "LLM 请求日志写入失败" if failure_stage == "mkdir" else "LLM 日志轮转失败"
    sink_records = [record for record in caplog.records if label in record.getMessage()]
    assert len(sink_records) == 1 and sink_records[0].exc_info is None
    if failure_stage == "unlink":
        assert "IsADirectoryError" in sink_records[0].getMessage()
        assert str(blocker / "000.json") in sink_records[0].getMessage()
