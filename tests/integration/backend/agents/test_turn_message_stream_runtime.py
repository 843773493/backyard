from __future__ import annotations

import asyncio
import json
import shutil
from collections.abc import Mapping
from pathlib import Path

import pytest

from app.core.filesystem import native_io_path
from app.core.path_utils import get_session_path_resolver
from app.core.session_catalog_resolver import SessionCatalogPathResolver
from app.core.turn_execution_scope import (
    AgentControlInbox,
    AgentLoopControlCoordinator,
    TurnControlCoordinator,
    TurnExecutionScope,
)
from app.services.infrastructure.external_resource_leases import (
    ExternalResourceLeaseLedger,
)
from app.services.infrastructure.message_stream_store import MessageStreamStore
from app.services.orchestration.message_stream.activities import (
    ActivityCapabilities,
    ActivityHandlerRegistry,
    ActivityRuntime,
    DefaultActivityHandler,
)
from app.services.orchestration.message_stream.runtime import MessageStreamRuntime
from tests.harness.python.run_context import TestRunContext
from tests.support.catalog_session_bundle import seed_catalog_session_bundle
from tests.support.messages import (
    accepted_stream_interrupt,
    admit_message_stream_writer,
)


@pytest.fixture
def runtime_context(request: pytest.FixtureRequest) -> tuple[MessageStreamStore, SessionCatalogPathResolver, str, Path]:
    context = TestRunContext.from_test_file(Path(request.node.path)).prepare()
    workspace_root = context.workspace_root
    if workspace_root.exists():
        shutil.rmtree(workspace_root)
    resource_state_path = context.runtime_root_for_node(request.node.nodeid) / "resources.sqlite"
    sessions_root = workspace_root / ".bkyd" / "sessions"
    resolver = get_session_path_resolver(sessions_root)
    resolver.initialize()
    # canonical session_id 必须是 UUIDv4 位 profile（第 13 位为 4、第 17 位属 8/9/a/b）
    session_id = "ses_019bc29b34e276e6870ef6d46174d4da"
    seed_catalog_session_bundle(sessions_root, session_id)
    return (
        MessageStreamStore(path_resolver=resolver),
        resolver,
        session_id,
        resource_state_path,
    )


@pytest.mark.asyncio
async def test_model_tool_scopes_share_turn_cancellation_and_close_provider(
    runtime_context: tuple[MessageStreamStore, SessionCatalogPathResolver, str, Path],
) -> None:
    store, _, session_id, _ = runtime_context
    writer = await store.open(thread_id=store._path_resolver.main_thread_id(session_id), session_id=session_id, turn_id="job_scope_propagation")
    runtime = MessageStreamRuntime(writer)
    turn_scope = TurnExecutionScope(writer.turn_stream_id)
    model_scope = turn_scope.child("model-1")
    tool_scope = turn_scope.child("tool-1")
    closed: list[str] = []

    async def close_provider(_reason: str) -> None:
        closed.append("provider")

    model_scope.register_abort(close_provider)
    tool_scope.register_abort(lambda _reason: closed.append("tool"))

    await runtime.start_model("model_1", "primary")
    await writer.commit(
        "block.started",
        {"block_id": "text_1", "block_index": 0, "carrier_type": "text"},
        block_id="text_1",
    )
    await writer.commit(
        "block.delta",
        {
            "block_id": "text_1",
            "block_index": 0,
            "carrier_type": "text",
            "operation": "append",
            "text": "已提交",
        },
        block_id="text_1",
    )
    await writer.commit(
        "interrupt.requested",
        {"interrupt_request_id": "intr_scope", "reason": "user_requested"},
    )
    assert await turn_scope.cancel("user_requested") is True
    await runtime.finalize_interruption_facts()
    await writer.commit("stream.interrupted", {"interrupt_request_id": "intr_scope", "status": "interrupted"})

    assert model_scope.cancellation_signal.is_cancelled is True
    assert tool_scope.cancellation_signal.is_cancelled is True
    assert sorted(closed) == ["provider", "tool"]
    state = await store.get_state(writer.turn_stream_id)
    assert state["stream_status"] == "interrupted"
    assert state["blocks"][0]["partial"] is True
    await turn_scope.close()


@pytest.mark.asyncio
async def test_concurrent_turn_events_allocate_contiguous_event_sequences(
    runtime_context: tuple[MessageStreamStore, SessionCatalogPathResolver, str, Path],
) -> None:
    store, _, session_id, _ = runtime_context
    writer = await store.open(thread_id=store._path_resolver.main_thread_id(session_id), session_id=session_id, turn_id="job_concurrent_events")

    await asyncio.gather(
        *(
            writer.commit(
                "block.delta",
                {
                    "block_id": f"block_{index}",
                    "block_index": index,
                    "carrier_type": "text",
                    "operation": "append",
                    "text": str(index),
                },
                block_id=f"block_{index}",
            )
            for index in range(12)
        )
    )

    events = await store.list_events(
        session_id=session_id,
        turn_stream_id=writer.turn_stream_id,
    )
    assert [event["event_seq"] for event in events] == list(range(1, 14))


@pytest.mark.asyncio
async def test_model_call_local_deadline_does_not_cancel_turn(
    runtime_context: tuple[MessageStreamStore, SessionCatalogPathResolver, str, Path],
) -> None:
    turn_scope = TurnExecutionScope("stream_timeout")
    model_scope = turn_scope.child("model-1", timeout_seconds=0.001)
    await asyncio.sleep(0.01)

    assert await model_scope.enforce_deadline() is True
    assert model_scope.cancellation_signal.reason == "scope_deadline_exceeded"
    assert turn_scope.cancellation_signal.is_cancelled is False
    await turn_scope.close()


@pytest.mark.asyncio
async def test_resource_cancel_stop_and_crash_reconcile_are_independent(
    runtime_context: tuple[MessageStreamStore, SessionCatalogPathResolver, str, Path],
) -> None:
    _, _, _, resource_state_path = runtime_context
    manager = ExternalResourceLeaseLedger(state_path=resource_state_path)
    manager.register_external(
        resource_id="browser_1",
        kind="browser_context",
        lifetime_scope="session",
    )
    lease = manager.acquire_operation(
        resource_id="browser_1",
        holder_id="stream_resource",
        operation_id="navigate_1",
    )

    released = manager.release_turn_leases("stream_resource")
    assert [item.lease_id for item in released] == [lease.lease_id]
    assert manager.get("browser_1").status == "running"  # type: ignore[union-attr]

    manager.register_external(
        resource_id="mcp_1",
        kind="mcp_connection",
        lifetime_scope="workspace",
    )
    manager.acquire_operation(
        resource_id="mcp_1",
        holder_id="stream_crashed",
        operation_id="call_1",
    )
    restarted = ExternalResourceLeaseLedger(state_path=resource_state_path)
    records = await restarted.reconcile({"browser_1": "stopped", "mcp_1": "running"})
    statuses = {record.resource_id: record.status for record in records}
    assert statuses["mcp_1"] == "recovered"
    assert restarted.leases_for_turn("stream_crashed")[0].status == "reconcile_required"


@pytest.mark.asyncio
async def test_control_race_accepts_interrupt_once_and_rejects_resume(
    runtime_context: tuple[MessageStreamStore, SessionCatalogPathResolver, str, Path],
) -> None:
    store, _, session_id, _ = runtime_context
    writer = await store.open(thread_id=store._path_resolver.main_thread_id(session_id), session_id=session_id, turn_id="job_control_race")
    scope = TurnExecutionScope(writer.turn_stream_id)
    inbox = await AgentControlInbox.open(writer.turn_stream_id)
    coordinator = AgentLoopControlCoordinator(scope, inbox, accepted_stream_interrupt(writer))
    interrupt = await inbox.accept(
        command_id="cmd_interrupt",
        kind="interrupt",
        idempotency_key="idem_interrupt",
        payload={"reason": "user_requested"},
    )
    resume = await inbox.accept(
        command_id="cmd_resume",
        kind="resume",
        idempotency_key="idem_resume",
    )

    results = await asyncio.gather(
        coordinator.process(interrupt),
        coordinator.process(resume),
    )
    assert results[0]["type"] == "interrupt.requested"
    assert results[1]["status"] == "rejected"
    events = await store.list_events(
        session_id=session_id,
        turn_stream_id=writer.turn_stream_id,
    )
    assert [event["type"] for event in events].count("interrupt.requested") == 1
    await scope.close()


@pytest.mark.asyncio
async def test_failed_control_acceptance_retries_once_before_interrupting_real_stream(
    runtime_context: tuple[MessageStreamStore, SessionCatalogPathResolver, str, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store, _, session_id, resource_state_path = runtime_context
    writer = await store.open(
        thread_id=store._path_resolver.main_thread_id(session_id),
        session_id=session_id, turn_id="job_control_write_retry",
    )
    scope = TurnExecutionScope(writer.turn_stream_id)
    state_path = resource_state_path.with_name("control.json")
    state_path.unlink(missing_ok=True)
    inbox = await AgentControlInbox.open(writer.turn_stream_id, session_id=session_id, state_path=state_path)
    coordinator = TurnControlCoordinator(scope, inbox, accepted_stream_interrupt(writer))
    cancellations: list[str] = []
    scope.register_abort(cancellations.append)
    initial = await store.list_events(session_id=session_id, turn_stream_id=writer.turn_stream_id)
    failure = OSError("控制日志原子替换失败")
    replace = Path.replace

    def fail_control_replace(source: Path, target: str | Path) -> Path:
        if target == native_io_path(state_path):
            raise failure
        return replace(source, target)

    try:
        with monkeypatch.context() as patch:
            patch.setattr(Path, "replace", fail_control_replace)
            with pytest.raises(OSError) as caught:
                await coordinator.submit_interrupt(command_id="cmd_retry", idempotency_key="idem_retry")
        assert caught.value is failure
        assert not scope.cancellation_signal.is_cancelled
        assert cancellations == []
        assert inbox.snapshot() == []
        assert inbox._pending.empty()
        assert not state_path.exists()
        assert await store.list_events(session_id=session_id, turn_stream_id=writer.turn_stream_id) == initial

        accepted, duplicate = await asyncio.gather(
            coordinator.submit_interrupt(command_id="cmd_retry", idempotency_key="idem_retry"),
            coordinator.submit_interrupt(command_id="cmd_duplicate", idempotency_key="idem_retry"),
        )
        assert accepted["type"] == "interrupt.requested"
        assert accepted["command_id"] == "cmd_retry"
        assert duplicate == {"status": "consumed", "command_id": "cmd_retry"}
        assert cancellations == ["user_requested"]
        assert scope.cancellation_signal.reason == "user_requested"
        queued = await inbox.next()
        assert queued.command_id == "cmd_retry"
        assert queued.control_seq == 1
        assert inbox._pending.empty()
        assert await AgentLoopControlCoordinator(scope, inbox, accepted_stream_interrupt(writer)).process(queued) == duplicate
        restored = await AgentControlInbox.open(writer.turn_stream_id, session_id=session_id, state_path=state_path)
        assert restored.snapshot() == inbox.snapshot()
        assert [command.status for command in restored.snapshot()] == ["consumed"]
        assert restored._pending.empty()

        await writer.commit("stream.interrupted", {"interrupt_request_id": "cmd_retry", "status": "interrupted"})
        restarted = MessageStreamStore(path_resolver=store._path_resolver)
        await restarted.open_existing(
            session_id=session_id, thread_id=writer.thread_id,
            turn_id="job_control_write_retry", turn_stream_id=writer.turn_stream_id,
        )
        events = await restarted.list_events(session_id=session_id, turn_stream_id=writer.turn_stream_id)
        interrupts = [event for event in events if event["type"] == "interrupt.requested"]
        assert len(interrupts) == 1
        assert interrupts[0]["event_id"] == "cmd_retry"
        assert interrupts[0]["payload"]["interrupt_request_id"] == "cmd_retry"
        assert (await restarted.get_state(writer.turn_stream_id))["stream_status"] == "interrupted"
        assert cancellations == ["user_requested"]
    finally:
        await scope.close()


@pytest.mark.parametrize("written", [False, True])
async def test_accepted_interrupt_cancels_even_if_projection_fails(
    runtime_context: tuple[MessageStreamStore, SessionCatalogPathResolver, str, Path],
    monkeypatch: pytest.MonkeyPatch, written: bool,
) -> None:
    store, resolver, session_id, _ = runtime_context
    writer = await store.open(
        session_id=session_id, thread_id=resolver.main_thread_id(session_id), turn_id="job_interrupt_lost_reply",
    )
    scope = TurnExecutionScope(writer.turn_stream_id)
    inbox = await AgentControlInbox.open(writer.turn_stream_id)
    coordinator = TurnControlCoordinator(scope, inbox, accepted_stream_interrupt(writer))
    published, cancelled = [], []
    scope.register_abort(cancelled.append)
    failure = OSError("中断写入回执未知")
    index = type(store._stream_index(session_id))
    persist = index.record_facts

    def fail_write(*args, **kwargs):
        if written:
            persist(*args, **kwargs)
        raise failure

    async def interrupt():
        return await coordinator.submit_interrupt(
            command_id="intr_reply", idempotency_key="intr_reply", on_accepted=lambda: published.append("intr_reply"),
        )

    try:
        with monkeypatch.context() as patch:
            patch.setattr(index, "record_facts", fail_write)
            with pytest.raises(OSError) as caught:
                await interrupt()
        assert caught.value is failure
        assert published == ["intr_reply"]
        assert cancelled == ["user_requested"]
        assert (await writer.get_event("intr_reply") is not None) == written
        await writer.commit(
            "interrupt.requested", {"interrupt_request_id": "intr_reply", "reason": "user_requested"},
            event_id="intr_reply",
        )
        assert published == ["intr_reply"]
        assert cancelled == ["user_requested"]
        events = await store.list_events(session_id=session_id, turn_stream_id=writer.turn_stream_id)
        assert [event["event_id"] for event in events if event["type"] == "interrupt.requested"] == ["intr_reply"]
    finally:
        await scope.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("close_scope", [False, True])
@pytest.mark.parametrize("reopen_writer", [False, True])
async def test_interrupt_settlement_retry_uses_committed_event_without_repeating_effects(
    runtime_context: tuple[MessageStreamStore, SessionCatalogPathResolver, str, Path],
    monkeypatch: pytest.MonkeyPatch,
    close_scope: bool,
    reopen_writer: bool,
) -> None:
    store, resolver, session_id, resource_state_path = runtime_context
    writer = await store.open(
        thread_id=resolver.main_thread_id(session_id), session_id=session_id,
        turn_id="job_interrupt_settlement",
    )
    scope = TurnExecutionScope(writer.turn_stream_id)
    path = resource_state_path.with_name("control-settlement.json")
    path.unlink(missing_ok=True)
    inbox = await AgentControlInbox.open(writer.turn_stream_id, session_id=session_id, state_path=path)
    coordinator = TurnControlCoordinator(scope, inbox, accepted_stream_interrupt(writer))
    cancellations: list[str] = []
    callbacks: list[str] = []
    scope.register_abort(cancellations.append)
    failure = OSError("中断已接受后的控制终态写入失败")
    replace = Path.replace

    def fail_consumed_replace(source: Path, target: str | Path) -> Path:
        if target == native_io_path(path):
            persisted = json.loads(source.read_text())
            if any(command["status"] == "consumed" for command in persisted["commands"]):
                raise failure
        return replace(source, target)

    try:
        with monkeypatch.context() as patch:
            patch.setattr(Path, "replace", fail_consumed_replace)
            with pytest.raises(OSError) as caught:
                await coordinator.submit_interrupt(
                    command_id="cmd_settle", idempotency_key="idem_settle",
                    on_accepted=lambda: callbacks.append("accepted"),
                )
        assert caught.value is failure
        assert cancellations == ["user_requested"]
        assert callbacks == ["accepted"]
        assert [command.status for command in inbox.snapshot()] == ["accepted"]
        assert (await AgentControlInbox.open(writer.turn_stream_id, session_id=session_id, state_path=path)).snapshot() == inbox.snapshot()
        events = await store.list_events(session_id=session_id, turn_stream_id=writer.turn_stream_id)
        committed, = [event for event in events if event["type"] == "interrupt.requested"]
        if close_scope:
            await scope.close()
        if reopen_writer:
            cold_store = MessageStreamStore(path_resolver=resolver)
            writer = await cold_store.open_existing(
                session_id=session_id, thread_id=writer.thread_id,
                turn_id=writer.turn_id, turn_stream_id=writer.turn_stream_id,
            )
            coordinator = TurnControlCoordinator(scope, inbox, accepted_stream_interrupt(writer))

        with pytest.raises(ValueError, match="重复打断命令内容"):
            await coordinator.submit_interrupt(
                command_id="cmd_settle", idempotency_key="idem_settle", reason="different_reason",
            )
        assert [command.status for command in inbox.snapshot()] == ["accepted"]
        retried = await coordinator.submit_interrupt(
            command_id="cmd_settle", idempotency_key="idem_settle",
            on_accepted=lambda: callbacks.append("repeated"),
        )
        assert retried == {**committed, "command_id": "cmd_settle"}
        observed = await writer.get_event("cmd_settle")
        assert observed is not None
        assert observed == committed
        observed["payload"]["reason"] = "changed_copy"
        assert await writer.get_event("cmd_settle") == committed
        assert [command.status for command in inbox.snapshot()] == ["consumed"]
        assert (await AgentControlInbox.open(writer.turn_stream_id, session_id=session_id, state_path=path)).snapshot() == inbox.snapshot()
        assert await store.list_events(session_id=session_id, turn_stream_id=writer.turn_stream_id) == events
        async def already_interrupted(_command, _accepted):
            return {"type": "interrupt.rejected", "reason": "already_interrupting"}

        late = await TurnControlCoordinator(scope, inbox, already_interrupted).submit_interrupt(
            command_id="late", idempotency_key="late",
        )
        assert late["type"] == "interrupt.rejected"
        assert late["reason"] == "already_interrupting"
        assert await writer.get_event("late") is None
        assert cancellations == ["user_requested"]
        assert callbacks == ["accepted"]
        assert await store.list_events(session_id=session_id, turn_stream_id=writer.turn_stream_id) == events
        await writer.commit("stream.interrupted", {"interrupt_request_id": "cmd_settle", "status": "interrupted"})
    finally:
        await scope.close()


@pytest.mark.asyncio
async def test_disconnect_does_not_cancel_background_turn_and_snapshot_recovers(
    runtime_context: tuple[MessageStreamStore, SessionCatalogPathResolver, str, Path],
) -> None:
    store, resolver, session_id, _ = runtime_context
    writer = await store.open(thread_id=store._path_resolver.main_thread_id(session_id), session_id=session_id, turn_id="job_disconnect")
    scope = TurnExecutionScope(writer.turn_stream_id)
    subscription = await store.subscribe(writer.turn_stream_id)
    await store.unsubscribe(subscription)

    await writer.commit(
        "block.delta",
        {
            "block_id": "block_background",
            "block_index": 0,
            "carrier_type": "text",
            "operation": "append",
            "text": "后台继续",
        },
        block_id="block_background",
    )
    assert scope.cancellation_signal.is_cancelled is False
    snapshot = await writer.snapshot()
    assert snapshot["payload"]["blocks"][0]["text"] == "后台继续"
    restarted = MessageStreamStore(path_resolver=resolver)
    recovered_writer = await restarted.open_existing(
        thread_id=restarted._path_resolver.main_thread_id(session_id), session_id=session_id,
        turn_id="job_disconnect",
        turn_stream_id=writer.turn_stream_id,
    )
    recovered_snapshot = await recovered_writer.snapshot()
    assert recovered_snapshot["payload"]["blocks"] == []
    assert recovered_snapshot["payload"]["stream_epoch"] != snapshot["payload"]["stream_epoch"]
    await scope.close()


@pytest.mark.asyncio
async def test_crash_after_interrupt_request_recovers_execution_lost(
    runtime_context: tuple[MessageStreamStore, SessionCatalogPathResolver, str, Path],
) -> None:
    store, resolver, session_id, _ = runtime_context
    writer = await store.open(thread_id=store._path_resolver.main_thread_id(session_id), session_id=session_id, turn_id="job_crash_recovery", job_id="job_crash_recovery_owner")
    await writer.commit(
        "tool.started",
        {
            "tool_execution_id": "tool_crash",
            "tool_call_id": "call_crash",
            "tool_name": "write_file",
        },
        tool_execution_id="tool_crash",
    )
    await writer.commit(
        "interrupt.requested",
        {"interrupt_request_id": "intr_crash", "reason": "user_requested"},
    )

    restarted = MessageStreamStore(path_resolver=resolver)
    thread_id = resolver.main_thread_id(session_id)
    assert await restarted.reconcile_thread(
        session_id, thread_id, terminal_status_writer=admit_message_stream_writer(writer, resolver),
    ) == 1
    state = await restarted.get_state(writer.turn_stream_id)
    assert state["stream_status"] == "failed"
    assert state["failure"]["code"] == "execution_lost"
    assert state["failure"]["after_interrupt_requested"] is True
    assert state["tool_executions"][0]["outcome"] == "outcome_unknown"


@pytest.mark.asyncio
@pytest.mark.parametrize("native_path", ["/private-activity/detail.json", r"C:\private-activity\detail.json", r"\\server\private-activity\detail.json"])
@pytest.mark.parametrize("error_type", [PermissionError, RuntimeError])
async def test_activity_projection_failure_keeps_native_location_in_diagnostics(
    runtime_context: tuple[MessageStreamStore, SessionCatalogPathResolver, str, Path],
    native_path: str, error_type: type[Exception], caplog: pytest.LogCaptureFixture,
) -> None:
    store, _, session_id, _ = runtime_context
    error = error_type(13, f"投影无法读取 {native_path}", native_path) if error_type is PermissionError else error_type(native_path)

    class RepairableHandler(DefaultActivityHandler):
        failure: Exception | None = error

        def normalize(self, payload: Mapping[str, object]) -> Mapping[str, object]:
            if self.failure is not None:
                raise self.failure
            return super().normalize(payload)

    handler = RepairableHandler()
    registry = ActivityHandlerRegistry()
    registry.register(kind="test.projection", handler=handler, capabilities=ActivityCapabilities(detail=True))
    writer = await store.open(
        session_id=session_id, thread_id=store._path_resolver.main_thread_id(session_id), turn_id="activity-error",
    )
    runtime = ActivityRuntime(writer, registry)
    subscription = await store.subscribe(writer.turn_stream_id)
    events = [
        await runtime.started(activity_id="activity-1", kind="test.projection", summary="处理资源"),
        await runtime.updated(activity_id="activity-1", kind="test.projection", summary="读取详情"),
        await runtime.completed(activity_id="activity-1", kind="test.projection", summary="处理完成"),
    ]
    for event in events:
        payload = event["payload"]
        assert isinstance(payload, dict)
        assert payload["detail_available"] is False
        detail_error = payload["detail_error"]
        assert isinstance(detail_error, str)
        assert "stage=projection" in detail_error
        assert "<path>" in detail_error
        assert error_type.__name__ in detail_error
        assert "private-activity" not in json.dumps(event)
        if error_type is PermissionError:
            assert "errno=13" in detail_error
        assert await subscription.get() == event
    await store.unsubscribe(subscription)
    diagnostics = [record for record in caplog.records if record.name == "app.core.failures"]
    assert len(diagnostics) == 3
    assert all(record.exc_info is None and str(error) in record.getMessage() for record in diagnostics)

    # 同一owner修复后正常发布，不替换handler或消息流。
    handler.failure = None
    repaired = await runtime.started(activity_id="activity-2", kind="test.projection", summary="再次处理")
    assert isinstance(repaired["payload"], dict)
    assert "detail_error" not in repaired["payload"]
    await runtime.completed(activity_id="activity-2", kind="test.projection", summary="再次处理完成")
    await writer.commit("stream.completed", {"status": "completed"})
    replay = await store.list_events(session_id=session_id, turn_stream_id=writer.turn_stream_id)
    assert [event["event_seq"] for event in replay] == list(range(1, 8))
    snapshot = await writer.snapshot()
    assert [activity["status"] for activity in snapshot["payload"]["activities"]] == ["completed", "completed"]

    assert not any(path.exists() for path in store._process_paths(session_id, writer.turn_stream_id))
    assert b"private-activity" not in store._stream_index(session_id).path.read_bytes()
    restarted = MessageStreamStore(path_resolver=store._path_resolver)
    cold = await restarted.open_existing(
        session_id=session_id, thread_id=writer.thread_id, turn_id="activity-error", turn_stream_id=writer.turn_stream_id,
    )
    restored = await restarted.list_events(session_id=session_id, turn_stream_id=writer.turn_stream_id)
    assert [item["event_id"] for item in restored] == [replay[-1]["event_id"]]
    recovered = await cold.snapshot()
    assert recovered["payload"]["stream_status"] == "completed"
    assert recovered["payload"]["activities"] == []
    assert "private-activity" not in json.dumps(recovered)
