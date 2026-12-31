"""真实 Saver、共享异步客户端和本机 HTTP 接收端下的编码尝试生命周期。"""

from __future__ import annotations

import asyncio
import json
from contextlib import asynccontextmanager
from contextvars import copy_context
from datetime import UTC, datetime, timedelta
from threading import Event
from types import SimpleNamespace

import httpx
import pytest
from langchain_core.callbacks import BaseCallbackHandler
from langchain_core.messages import ToolMessage

from app import main
from app.agents.providers import provider_http_client as sdk
from app.agents.providers.wire_finalize import chat_wire_profile, responses_wire_profile
from app.agents.sealed_assembly_dispatch import (
    read_sealed_assembly_dispatch,
    sealed_assembly_dispatch_scope,
)
from app.core.checkpoint_config import build_checkpoint_config
from app.core.execution_identity import (
    reset_current_gateway_id,
    set_current_gateway_id,
)
from app.core.identifier import create_uuid_hex
from app.core.path_utils import get_backyard_home
from app.domain.itemized.serialization import normalize_wire_request
from app.services.infrastructure.provider_usage.capture import UsageTarget
from app.services.infrastructure.provider_usage.models import UsageDimensions
from app.services.infrastructure.rollout_context.checkpoint.message_codec import (
    LangChainMessageCodec,
)
from app.services.infrastructure.rollout_context.checkpoint.saver import (
    RolloutCheckpointSaver,
)
from app.services.infrastructure.rollout_context.provider.target_projection import (
    EncodingAttempt,
)
from app.services.infrastructure.rollout_context.runtime.context_sources.context_source_control_state import (
    ContextSourceOwnerKey,
)
from tests.integration.backend.agents.test_compaction_history_failure import (
    _compaction_task,
)
from tests.integration.backend.agents.test_provider_encoding_prefix import (
    _append,
    _model,
    _prepare,
    _send,
)
from tests.integration.backend.agents.test_provider_fallback_boundary import (
    fallback_backend as fallback_backend,  # noqa: PLC0414 - 真实工作区与本地 HTTP 上游
)
from tests.integration.backend.agents.test_provider_projection_routes import (
    _send as send_job,
)
from tests.integration.backend.agents.test_provider_projection_routes import (
    cold_requests as cold_requests,  # noqa: PLC0414 - 同一冻结材料的独立冷投影
)
from tests.integration.backend.sessions.conftest import (
    execution_projections as execution_projections,  # noqa: PLC0414 - 执行结束后检查缓存释放
)
from tests.integration.backend.sessions.itemized_dispatch_helpers import (
    dispatch_execution_scope,
)
from tests.integration.backend.sessions.itemized_dispatch_helpers import (
    native_http_server as native_http_server,  # noqa: PLC0414 - 共用 TCP 接收端
)
from tests.integration.backend.sessions.rollout_context.generation.test_job_config_reload import (
    _publish,
)
from tests.integration.backend.sessions.test_runtime_source_pipeline import _wait_until
from tests.support.api_helpers import create_session
from tests.support.api_waiters import wait_for_job_done
from tests.unit.services.infrastructure.rollout_context.conftest import SourceSealCase
from tests.unit.services.infrastructure.rollout_context.test_checkpoint_write_queue import (
    _checkpoint,
)


@pytest.fixture
def execution(tmp_path, session_bundle_factory, frozen_provider_wire, frozen_provider_activation):
    @asynccontextmanager
    async def open_execution(model, label):
        sessions = tmp_path / ".bkyd" / "sessions"
        session = f"ses_{create_uuid_hex()}"
        session_bundle_factory(sessions, session)
        with RolloutCheckpointSaver(sessions) as saver:
            thread = saver._storage.storage.main_thread_id(session)
            accepted = saver.accept_turn(
                session, thread_id=thread, accepted_ingress_id=label, acceptance_idempotency_key=label,
                job_id=label, admission_idempotency_key=label, payload=f"请求 {label}",
            )
            case = SourceSealCase(
                saver, ContextSourceOwnerKey(session, thread), accepted, frozen_provider_wire, frozen_provider_activation,
            )
            manager = case.manager()
            codec = LangChainMessageCodec()
            messages = [codec.from_dict(codec.project_message(saver._storage.storage.read_items(session, thread)))]
            config = build_checkpoint_config(thread)

            async def prepare(index, delta=None, *, exact_replay=False, extra_body=None):
                nonlocal config
                if delta is None:
                    delta = []
                    _append(delta, model, index)
                    delta[-1].content = f"{label}-{index}"
                if delta:
                    messages.extend(delta)
                    version = str(index + 1)
                    config = await saver.aput(
                        config, _checkpoint(version, messages), {"source": "loop" if index else "input"}, {"messages": version},
                    )
                    await saver.flush_writes()
                options = {"parallel_tool_calls": label == "甲"}
                if extra_body is not None:
                    options["extra_body"] = extra_body
                sealed = await asyncio.to_thread(_prepare, case, manager, model, index, options, exact_replay=exact_replay)
                await saver.flush_writes()
                return sealed, options

            with dispatch_execution_scope(saver, session, str(accepted["turn_id"])):
                async with saver.execution_connections(session, thread):
                    cache = saver.active_writes().selection.projections
                    yield session, prepare, cache
                assert cache.retained_bytes == cache.encoded_bytes == 0

    return open_execution


@pytest.fixture(params=["chat", "responses", "chatgpt"])
async def observed_model(request, native_http_server):
    state, endpoint = native_http_server
    state.raw_requests = []
    model = _model(request.param, endpoint, state.api_key)
    callbacks, rows = [], []

    class Observer(BaseCallbackHandler):
        def on_chat_model_start(self, serialized, messages, *, run_id, **kwargs):
            batch, = messages
            callbacks.append((str(run_id), [m.content for m in batch if isinstance(m, ToolMessage)]))

    model.callbacks = [Observer()]
    model._usage_target = UsageTarget(
        SimpleNamespace(submit=rows.append),
        UsageDimensions(model=model.model, provider_id="test", provider_source="test", purpose="agent"),
        "main", model.custom_llm_provider,
    )
    try:
        yield model, state, callbacks, rows
    finally:
        await model.aclose()


async def test_exact_retry_after_newer_request_uses_original_sdk_body(observed_model, execution, monkeypatch):
    model, state, callbacks, rows = observed_model

    def send_sync(sealed, options):
        with sealed_assembly_dispatch_scope(
            sealed["dispatch_ref"], sealed["snapshot"], resource_refs=sealed["resource_refs"],
            provider_params=sealed["provider_params"], wire_request=sealed["wire_request"],
        ):
            return list(model.stream(sealed["messages"], tools=sealed["tools"], **options))

    def forbidden(*args, **kwargs):
        pytest.fail("精确重放不得复用当前前缀或接管 SDK 编码")

    async with execution(model, "甲") as (_, prepare, cache):
        initial = []
        _append(initial, model, 0)
        initial[-1].content = "a" * (256 << 10)
        sealed, options = await prepare(0, initial, exact_replay=True)
        assert sealed["snapshot"].request_hash is not None
        state.response_status = 503
        with monkeypatch.context() as patch, pytest.raises(sdk.litellm.ServiceUnavailableError, match="injected HTTP failure"):
            patch.setattr(sdk, "begin_provider_encoding", forbidden)
            patch.setattr(sdk, "to_json", forbidden)
            await _send(model, sealed, options)
        assert len(state.raw_requests) == 1 and cache.encoded_bytes == 0
        state.response_status = 200
        assert await _send(model, *await prepare(1))
        before = cache.encoded_bytes
        assert before > 0 and state.raw_requests[0] != state.raw_requests[1]
        retry, options = await prepare(0, [], exact_replay=True)
        assert retry["snapshot"] == sealed["snapshot"]
        monkeypatch.setattr(sdk, "begin_provider_encoding", forbidden)
        monkeypatch.setattr(sdk, "to_json", forbidden)
        assert await _send(model, retry, options)
        assert await asyncio.to_thread(send_sync, retry, options)
        assert cache.encoded_bytes == before
    assert len(callbacks) == len(rows) == len(state.raw_requests) == 4
    assert callbacks[0] == callbacks[2] == callbacks[3] != callbacks[1]
    # 快照持久化会规范化对象键顺序。按原重放合同核完整 JSON，再逐字节核同一快照的两条 SDK 路径。
    assert state.requests[0] == state.requests[2] == state.requests[3]
    assert state.raw_requests[2] == state.raw_requests[3]
    assert [row.status for row in rows] == ["failed", "succeeded", "succeeded", "succeeded"]


@pytest.fixture
def offsets(monkeypatch):
    offsets = []
    encode = sdk._encode_prefix

    def record(body, key, attempt):
        offsets.append((attempt.offset, len(body[key])))
        return encode(body, key, attempt)

    monkeypatch.setattr(sdk, "_encode_prefix", record)
    return offsets


@pytest.fixture
def tcp_job(fallback_backend, cold_requests, monkeypatch):
    client, workspace, context, state, _ = fallback_backend
    container = main.app.state.workspace_container_registry.get(client.headers["X-Backyard-Workspace-Id"])
    cold, _ = cold_requests
    sent = []
    history = sdk.sdk_history

    def on_delivery(items):
        # 引导期间可能预览未发送的候选。按实际交给 SDK 的计划核对独立全量正文。
        dispatch = read_sealed_assembly_dispatch(invocation_purpose="agent")
        key = dispatch.reference.attempt_key
        sent.append(next(request.wire_request for request in reversed(cold) if request.projection.plan.plan_id == key))
        return history(items)

    monkeypatch.setattr(sdk, "sdk_history", on_delivery)
    yield SimpleNamespace(client=client, workspace=workspace, container=container, state=state, context=context,
                          cold=cold, sent=sent)
    assert [normalize_wire_request(request["body"]) for request in state.requests] == sent


@pytest.mark.parametrize("entry", ["settings", "watcher"])
async def test_hot_reload_and_steering_during_real_stream(tcp_job, execution_projections, offsets, entry):
    case = tcp_job
    client, state = case.client, case.state
    (case.workspace / "README.md").write_text("原执行读取结果", encoding="utf-8")
    state.output_tool_name = "read_file"
    state.tool_rounds = 2
    started, release = Event(), Event()

    def hold_first(ordinal, frame):
        if ordinal == 1:
            started.set()
            assert release.wait(40), "引导替换在途请求超时"
            return False
        return True

    state.after_frame = hold_first
    session = await create_session(client, "在途切换模型参数后引导")
    try:
        first = await send_job(client, session, "检查文件")
        assert await asyncio.to_thread(started.wait, 30)
        await _publish(case, entry, "model")
        owner = f"/api/v1/sessions/{session}/threads/{first['thread_id']}"
        steering = await client.post(f"{owner}/messages", json={
            "operation_id": "sdk-steer", "message": {"content": "只读取一次说明文件"},
            "run": {"delivery": "start_or_steer_turn"},
        })
        assert steering.raise_for_status().json()["data"]["disposition"] == "pending_steering"
        await wait_for_job_done(client, first["job_id"], max_attempts=30)
    finally:
        release.set()
    receipt = (await client.get(f"{owner}/message-submissions/sdk-steer")).raise_for_status().json()["data"]["accepted"]
    assert receipt["disposition"] == "applied" and receipt["execution_id"] == first["execution_id"]
    assert len(state.requests) == 3
    next_job = await send_job(client, session, "按新配置继续")
    await wait_for_job_done(client, next_job["job_id"], max_attempts=30)
    assert len(state.requests) == 4
    # 使用实际 TCP 收包数校验计量。装具在创建帧已报告用量，中断也须计入且终帧不重复计算。
    meter = case.container.provider_usage.store
    now = datetime.now(UTC)
    async with asyncio.timeout(10):
        while True:
            rows = [row for row in meter.details(
                start_day=(now - timedelta(days=1)).date().isoformat(), end_day=now.date().isoformat(),
            ) if row.session_id == session]
            if len(rows) >= len(state.requests):
                break
            await asyncio.sleep(0.05)
    rows.sort(key=lambda row: row.started_at)
    assert len({row.attempt_id for row in rows}) == len(state.requests)
    assert [row.status for row in rows] == ["cancelled", "succeeded", "succeeded", "succeeded"]
    assert [(row.quantities["input_tokens"], row.quantities["output_tokens"]) for row in rows] == [(10, 1)] * 4
    bodies = [request["body"] for request in state.requests]
    for index, body in enumerate(bodies):
        content = json.dumps(body["input"], ensure_ascii=False)
        assert content.count("只读取一次说明文件") == int(index >= 1)
        assert content.count("原执行读取结果") == int(index >= 2)
        assert [item["call_id"] for item in body["input"] if item.get("type") == "function_call_output"] == (
            ["call-native-2"] if index >= 2 else []
        )
    assert [body.get("max_output_tokens") for body in bodies] == [47, 47, 47, None]
    assert [body.get("top_p") for body in bodies] == [None, None, None, 0.73]
    lengths = [len(body["input"]) for body in bodies]
    publications = list(execution_projections.values())
    (case.context.artifacts_dir / "sdk-steering.json").write_text(json.dumps({
        "entry": entry, "publications": publications, "lengths": lengths, "offsets": offsets,
        "sent": len(case.sent), "preparations": len(case.cold),
    }), encoding="utf-8")
    # 引导取消原流后重新投影，工具续跑沿用编码。新 Job 复用已采用投影，
    # 但显式浮点参数仍由 SDK 完整编码，不能用缓存覆盖新参数。
    assert publications == [[False], [False, True], [True]]
    assert bodies[3]["input"][:lengths[2]] == bodies[2]["input"]
    assert offsets == [(0, lengths[0]), (0, lengths[1]), (lengths[1], lengths[2] - lengths[1])]


async def test_compaction_and_fork_start_from_the_adopted_view(tcp_job, execution_projections, offsets, fork_deadlines):
    case = tcp_job
    client, state = case.client, case.state
    session = await create_session(client, "压缩和分支的协议输入")

    async def finish(target, content):
        accepted = await send_job(client, target, content)
        await wait_for_job_done(client, accepted["job_id"], max_attempts=30)
        return accepted["thread_id"]

    thread = await finish(session, "待压缩的第一轮约束 " * 500)
    await finish(session, "保留最新尾部")
    state.response_text = "已压缩的约束"
    await _compaction_task(case, session, thread, expected="completed")
    state.response_text = "采用摘要后回复"
    await finish(session, "继续原工作")
    path = f"/api/v1/sessions/{session}"
    mode = "full_rollout_copy"
    point = (await client.get(f"{path}/fork-source-point", params={
        "thread_id": thread, "mode": mode,
    })).raise_for_status().json()["data"]
    key = "sdk-compacted-copy"
    deadline = fork_deadlines.for_operation(target=point["main_container_uri"], operation_key=key)
    response = await deadline.wait(client.post(f"{path}/fork-context", json={
        "idempotency_key": key, "source_uri": point["source_uri"], "mode": mode,
        "source_view_id": point["source_view_id"], "source_view_revision": point["source_view_revision"],
        "creation_kind": "new_session_main", "target_container_uri": point["main_container_uri"],
    }), "从已压缩视图复制独立分支")
    fork = response.raise_for_status().json()["data"]
    deadline.complete()
    await finish(fork["session"]["session_id"], "只在分支上继续")
    bodies = [request["body"] for request in state.requests]
    assert len(bodies) == 5
    text = [json.dumps(body["input"], ensure_ascii=False) for body in bodies]
    assert "待压缩的第一轮约束" in text[2] and "保留最新尾部" not in text[2]
    for index in (3, 4):
        assert "待压缩的第一轮约束" not in text[index]
        assert text[index].count("已压缩的约束") == text[index].count("保留最新尾部") == 1
        assert text[index].count("只在分支上继续") == int(index == 4)
        assert "previous_response_id" not in bodies[index]
    # 同一 Thread 的第二轮接续真实 SDK 编码，压缩和 Fork 均重新构造。
    first = len(bodies[0]["input"])
    assert list(execution_projections.values())[:2] == [[False], [True]]
    assert offsets[:2] == [(0, first), (first, len(bodies[1]["input"]) - first)]
    assert bodies[1]["input"][:first] == bodies[0]["input"]
    assert offsets[-2:] == [(0, len(body["input"])) for body in bodies[-2:]]
    assert list(execution_projections.values())[-2:] == [[False], [False]]


@pytest.mark.parametrize("fallback_backend", ["no_backup"], indirect=True)
async def test_withdrawal_before_http_retry_releases_encoded_history(tcp_job, execution_projections, offsets, request):
    case = tcp_job
    client, state = case.client, case.state
    home = case.context.backyard_home_for_node(request.node.nodeid)
    assert get_backyard_home() == home
    path = home / "AGENTS.md"
    assert not path.exists()
    instruction = "仅第一份请求可见的说明"
    session = await create_session(client, "发送失败前撤回个人说明")

    path.write_text(instruction, encoding="utf-8")
    state.response_status = 503
    state.release_response.clear()
    try:
        job = await send_job(client, session, "检查本轮约束")
        assert await asyncio.to_thread(state.request_ready.wait, 30)
        assert instruction in json.dumps(state.requests[0]["body"]["input"], ensure_ascii=False)
        owner, = execution_projections
        cache = owner()
        assert cache.encoded_bytes > 0
        path.unlink()
        token = set_current_gateway_id(client.headers["X-Backyard-Gateway-Id"])
        try:
            await _wait_until(lambda: (source := case.container.checkpointer.read_user_instructions())
                              is not None and source[0].content is None)
        finally:
            reset_current_gateway_id(token)
    finally:
        state.release_response.set()
    async with asyncio.timeout(30):
        while True:
            result = (await client.get(f"/api/v1/jobs/{job['job_id']}")).raise_for_status().json()["data"]
            if result["status"] in {"cancelled", "completed", "failed", "timed_out", "execution_lost"}:
                break
            await asyncio.sleep(0.05)
    assert result["status"] == "failed" and "user-instructions-withdrawn" in result["error_message"]
    received, = state.requests
    assert offsets == [(0, len(received["body"]["input"]))]
    assert cache.retained_bytes == cache.encoded_bytes == 0


async def test_extension_body_keeps_full_history_and_resumes_from_previous_cut(observed_model, execution, offsets, monkeypatch):
    model, state, callbacks, rows = observed_model
    extra = {"vendor_nullable": None, "vendor_meta": {"label": "甲", "order": 0}}
    async with execution(model, "甲") as (_, prepare, cache):
        assert await _send(model, *await prepare(0))
        previous = cache.encoded_bytes
        field = "messages" if "messages" in state.requests[0]["body"] else "input"
        cut = len(state.requests[0]["body"][field])
        for index in (1, 2):
            sealed, options = await prepare(index, extra_body=extra if index == 1 else None)
            with monkeypatch.context() as patch:
                patch.setattr(sdk, "_LITELLM_VERSION", "unverified")
                assert await _send(model, sealed, options)
            assert await _send(model, sealed, options)
            assert state.raw_requests[-2] == state.raw_requests[-1]
            body = state.requests[-1]["body"]
            assert len(body[field]) == cut + 2 * index and "extra_body" not in body
            if index == 1:
                assert {key: body[key] for key in extra} == extra
                assert cache.encoded_bytes == previous > 0
            else:
                assert not extra.keys() & body.keys()
        assert offsets == [(0, cut), (cut, 4)]
    assert len(callbacks) == len(rows) == len(state.raw_requests) == 5
    assert all(row.status == "succeeded" for row in rows)


async def test_lost_response_before_headers_never_repeats_received_request(observed_model, execution, monkeypatch):
    model, state, callbacks, _ = observed_model
    sdk_client = model._provider_http_client(is_async=True)
    http = sdk_client._client if isinstance(sdk_client, sdk.AsyncOpenAI) else sdk_client.client
    transport = http._transport
    send = transport.handle_async_request

    async def lose_response(request):
        response = await send(request)
        await response.aclose()
        raise httpx.ReadError("接收端已读完请求，响应在传输中丢失", request=request)

    monkeypatch.setattr(transport, "handle_async_request", lose_response)
    model.max_retries = 3
    async with execution(model, "甲") as (_, prepare, _):
        sealed, options = await prepare(0)
        with pytest.raises(RuntimeError, match="模型请求发送结果未知") as failure:
            await _send(model, sealed, options)
        assert sealed["dispatch_ref"].callback_model_call_id in str(failure.value)
        assert len(state.raw_requests) == len(callbacks) == 1


async def test_retry_after_http_503_reuses_complete_encoded_request(observed_model, execution, offsets, monkeypatch):
    model, state, callbacks, rows = observed_model
    client = model._provider_http_client(is_async=True)
    chat = isinstance(client, sdk.AsyncOpenAI)
    http = client._client if chat else client.client
    field = "messages" if chat else "input"

    async def recover_after_failure(response):
        if response.status_code == 503:
            state.response_status = 200

    http.event_hooks["response"].append(recover_after_failure)
    # Chat 的发送上限包含首次请求，Responses 配置的是额外重试次数。
    model.max_retries = 2 if chat else 1
    async with execution(model, "甲") as (_, prepare, cache):
        first, options = await prepare(0)
        assert await _send(model, first, options)
        sealed, options = await prepare(1)
        with monkeypatch.context() as patch:
            patch.setattr(sdk, "_LITELLM_VERSION", "unverified")
            assert await _send(model, sealed, options)
        state.response_status = 503
        assert await _send(model, sealed, options)
        start, end = len(first["wire_request"][field]), len(sealed["wire_request"][field])
        assert offsets == [(0, start), (start, end - start), (end, 0)]
        assert cache.encoded_bytes > 0
    assert len(callbacks) == 3 and callbacks[1] == callbacks[2] != callbacks[0]
    assert len(state.raw_requests) == 4 and state.raw_requests[1] == state.raw_requests[2] == state.raw_requests[3]
    assert [row.status for row in rows] == ["succeeded", "succeeded", "failed", "succeeded"]


async def test_shared_client_cancel_retry_and_late_publication(observed_model, execution, monkeypatch):
    model, state, callbacks, rows = observed_model
    sdk_client = model._provider_http_client(is_async=True)
    http = sdk_client._client if isinstance(sdk_client, sdk.AsyncOpenAI) else sdk_client.client
    received, encoded, resume = asyncio.Event(), asyncio.Event(), asyncio.Event()
    late = []
    publish = EncodingAttempt.publish

    def defer_once(attempt, block):
        if attempt.offset and not late:
            late.append((copy_context(), attempt, block))
            return False
        return publish(attempt, block)

    async def before_send(request):
        if received.is_set() and not resume.is_set():
            encoded.set()
            await resume.wait()

    async def after_receive(response):
        if late and not received.is_set():
            received.set()
            await asyncio.Future()

    http.event_hooks["request"].insert(0, before_send)
    http.event_hooks["response"].append(after_receive)
    monkeypatch.setattr(EncodingAttempt, "publish", defer_once)
    expected = []

    async def issue(parts):
        sealed, options = parts
        expected.append((sealed["dispatch_ref"].callback_model_call_id, [
            m.content for m in sealed["messages"] if isinstance(m, ToolMessage)
        ]))
        return await _send(model, sealed, options)

    async def compare_full(parts):
        with monkeypatch.context() as patch:
            patch.setattr(sdk, "_LITELLM_VERSION", "unverified")
            assert await issue(parts)
        return state.raw_requests[-1]

    async with asyncio.timeout(60), execution(model, "甲") as (first, prepare, cache):
        assert await issue(await prepare(0))
        previous = cache.encoded_bytes
        a = await prepare(1)
        baseline = await compare_full(a)
        # 甲的完整正文已经实收，编码块尚未发布。乙使用同一客户端和等长的不同历史。
        async with asyncio.TaskGroup() as tasks:
            task = tasks.create_task(issue(a))
            await received.wait()
            assert state.raw_requests[-1] == baseline
            async with execution(model, "乙") as (second, prepare_b, other):
                resume.set()
                assert await issue(await prepare_b(0))
                b = await prepare_b(1)
                control = await compare_full(b)
                assert control != baseline
                resume.clear()
                async with asyncio.TaskGroup() as group:
                    pending = group.create_task(issue(b))
                    await encoded.wait()
                    task.cancel()
                    with pytest.raises(asyncio.CancelledError):
                        await task
                    context, old, block = late.pop()
                    assert not old.blocks and cache.encoded_bytes == previous > 0
                    assert other.encoded_bytes > 0
                    resume.set()
                assert pending.result() and state.raw_requests[-1] == control
            monkeypatch.setattr(EncodingAttempt, "publish", publish)
            assert await issue(a)
            assert state.raw_requests[-1] == baseline
            assert cache.encoded_bytes > previous
            next_request = await prepare(2)
            control = await compare_full(next_request)
            assert await issue(next_request)
            assert state.raw_requests[-1] == control
            latest = cache.encoded_bytes
            assert not context.run(publish, old, block)
            assert not old.blocks and cache.encoded_bytes == latest
    assert callbacks == expected
    assert len(callbacks) == len(rows) == len(state.raw_requests) == 9
    assert [(row.session_id, row.status) for row in rows] == [
        (first, "succeeded"), (first, "succeeded"), (second, "succeeded"), (second, "succeeded"),
        (first, "cancelled"), (second, "succeeded"), *[(first, "succeeded")] * 3,
    ]


async def test_lost_eligibility_encoding_failure_and_disconnect(observed_model, execution, offsets, monkeypatch):
    model, state, callbacks, rows = observed_model
    client = model._provider_http_client(is_async=True)
    chat = isinstance(client, sdk.AsyncOpenAI)
    field = "messages" if chat else "input"
    profile = chat_wire_profile(model) if chat else responses_wire_profile(model)

    def fail(_):
        raise ValueError("104 编码中断")

    async with execution(model, "甲") as (_, prepare, cache):
        initial = []
        for index in range(48):
            _append(initial, model, index)
        _append(initial, model, 48, images=True)
        seed, options = await prepare(0, initial)
        assert cache.lookup(profile).frame_count == len(seed["messages"]) == 100
        with monkeypatch.context() as patch:
            patch.setattr(sdk, "_LITELLM_VERSION", "unverified")
            assert await _send(model, seed, options)
        assert await _send(model, seed, options)
        assert state.raw_requests[0] == state.raw_requests[1]
        cut = len(seed["wire_request"][field])
        before = cache.encoded_bytes
        assert before > 0 and offsets == [(0, cut)]

        async def append_groups(index):
            # 单工具带图片并保留同源推理，再追加一个普通工具组。四帧产生五个协议元素。
            delta = []
            _append(delta, model, 48 + index, images=True)
            delta[0].tool_calls.pop()
            delta.pop(1)
            _append(delta, model, 100 + index)
            sealed, options = await prepare(index, delta)
            assert cache.lookup(profile).frame_count == len(sealed["messages"]) == 100 + index * 4
            assert len(sealed["wire_request"][field]) == cut + index * 5
            return sealed, options

        sealed, options = await append_groups(1)
        with monkeypatch.context() as patch, pytest.raises(ValueError, match="不完整的历史"):
            patch.setitem(client._custom_headers if chat else client.client.headers, "X-Signature", "test")
            await _send(model, sealed, options)
        with monkeypatch.context() as patch, pytest.raises(ValueError, match="104 编码中断"):
            patch.setattr(sdk, "to_json", fail)
            await _send(model, sealed, options)
        assert len(state.raw_requests) == len(rows) == 2 and cache.encoded_bytes == before
        assert len(callbacks) == 4 and callbacks[-1] == callbacks[-2]
        assert offsets[-1] == (cut, 5)

        sealed, options = await append_groups(2)
        with monkeypatch.context() as patch:
            patch.setattr(sdk, "_LITELLM_VERSION", "unverified")
            assert await _send(model, sealed, options)
        # 接收完整请求后只发首帧，关闭 TCP 连接。
        state.after_frame = lambda *_: False
        with pytest.raises(sdk.litellm.exceptions.MidStreamFallbackError) as interrupted:
            await _send(model, sealed, options)
        # Chat SDK 会把断流包装为 APIConnectionError，原始收包不足仍须出现在原因链。
        cause = interrupted.value
        while not isinstance(cause, httpx.RemoteProtocolError):
            cause = cause.__cause__ or cause.__context__
            assert cause is not None, "没有收到 HTTP 响应截断的证据"
        assert "peer closed connection" in str(cause)
        assert offsets == [(0, cut), (cut, 5), (cut, 10)]
        assert len(state.raw_requests) == 4 and state.raw_requests[-1] == state.raw_requests[-2]
        assert len(callbacks) == 6 and callbacks[-1] == callbacks[-2]
        assert [row.status for row in rows] == ["succeeded", "succeeded", "succeeded", "failed"]
