from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any
from unittest.mock import Mock

import pytest
from backyard_plugin_sdk.lifecycle import run_cleanup_shielded

from app.abstractions.terminal.execution_monitor import TerminalCommandSource
from app.abstractions.terminal.resources import TerminalCompletionSuperseded
from app.core.exceptions import NotFoundError
from app.core.session_lifecycle_gate import SessionDeletionPendingError
from app.services.orchestration import (
    terminal_completion_notification_service as steering_module,
)
from app.services.orchestration.terminal_completion_notification_service import (
    TerminalCompletionNotificationService,
)


class _FakeTerminalClient:
    def __init__(self, terminals: list[dict[str, object]]) -> None:
        self.terminals = terminals
        self.finished: list[tuple[str, bool]] = []
        self.claimed: set[str] = set()
        self.list_error: Exception | None = None
        self.closed_session: str | None = None
        self.operation_active = False
        self.finish_failures = 0
        self.changed = asyncio.Event()

    async def runtime_changes(self) -> AsyncIterator[None]:
        yield None
        while True:
            await self.changed.wait()
            self.changed.clear()
            yield None

    @asynccontextmanager
    async def operation(
        self, **arguments: object
    ) -> AsyncIterator[_FakeTerminalClient]:
        assert arguments["thread_id"] == "thr_018f0000000070008000000000000001"
        assert arguments["source_execution_id"] == "execution-origin"
        if arguments["session_id"] == self.closed_session:
            raise SessionDeletionPendingError("来源 Session 正在删除")
        self.operation_active = True
        try:
            yield self
        finally:
            self.operation_active = False

    def command_source(self, terminal_id: str) -> TerminalCommandSource:
        item = next(item for item in self.terminals if item["terminal_id"] == terminal_id)
        return TerminalCommandSource(str(item["session_id"]), "thr_018f0000000070008000000000000001",
                                     "execution-origin", "operation-origin")

    def terminal_uri(self, terminal_id: str) -> str:
        return f"backyard://gateway_0123456789abcdef0123456789abcdef/workspace/ws/resources/terminal/{terminal_id}"

    async def list_resources(
        self,
        *,
        session_id: str | None = None,
        resource_ids: frozenset[str] | None = None,
        include_deleted: bool = False,
    ) -> list[dict[str, object]]:
        if self.list_error is not None:
            raise self.list_error
        return [
            dict(terminal)
            for terminal in self.terminals
            if session_id is None or terminal["session_id"] == session_id
            if resource_ids is None or terminal["terminal_id"] in resource_ids
        ]

    async def claim_terminal_completion_notification(
        self,
        terminal_id: str,
        *,
        completion_event_id: str,
        command_start_sequence: int,
    ) -> dict[str, object]:
        terminal = next(t for t in self.terminals if t["terminal_id"] == terminal_id)
        assert (completion_event_id, command_start_sequence) == (
            terminal["completion_event_id"],
            terminal["command_start_sequence"],
        )
        if terminal["completion_notification_dispatched"]:
            return {"claimed": False}
        self.claimed.add(terminal_id)
        terminal["completion_notification_dispatching"] = True
        return {"claimed": True, "terminal": terminal.copy()}

    async def finish_terminal_completion_notification(
        self,
        terminal_id: str,
        *,
        completion_event_id: str,
        command_start_sequence: int,
        dispatched: bool,
    ) -> dict[str, object]:
        terminal = next(t for t in self.terminals if t["terminal_id"] == terminal_id)
        assert (completion_event_id, command_start_sequence) == (
            terminal["completion_event_id"],
            terminal["command_start_sequence"],
        )
        if self.finish_failures:
            self.finish_failures -= 1
            raise ConnectionError("finish 回执丢失")
        self.finished.append((terminal_id, dispatched))
        terminal["completion_notification_dispatching"] = False
        terminal["completion_notification_dispatched"] = dispatched
        if not dispatched:
            self.claimed.remove(terminal_id)
        return {"terminal_id": terminal_id}


class _FlakyTerminalClient(_FakeTerminalClient):
    def __init__(self, failures: int) -> None:
        super().__init__([])
        self.failures = failures
        self.list_calls = 0
        self.ready = asyncio.Event()

    async def list_resources(
        self,
        *,
        session_id: str | None = None,
        resource_ids: frozenset[str] | None = None,
        include_deleted: bool = False,
    ) -> list[dict[str, object]]:
        self.list_calls += 1
        if self.failures:
            self.failures -= 1
            raise ConnectionRefusedError("terminal manager 未就绪")
        self.ready.set()
        return []


class _FakeResultDispatcher:
    def __init__(
        self,
        *,
        error: Exception | None = None,
        terminal_client: _FakeTerminalClient | None = None,
    ) -> None:
        self.calls: list[dict[str, Any]] = []
        self.error = error
        self.terminal_client = terminal_client

    async def recover_background_result(self, session_id: str, thread_id: str, *, idempotency_key: str) -> bool:
        return any((item["session_id"], item["thread_id"], item["idempotency_key"]) ==
                   (session_id, thread_id, idempotency_key) for item in self.calls)

    async def submit_background_result(
        self,
        session_id: str,
        thread_id: str,
        message: object,
        *,
        source_id: str,
        idempotency_key: str,
        batch: str,
        source_execution_id: str | None,
    ) -> None:
        if self.terminal_client is not None:
            assert not self.terminal_client.operation_active
        if self.error is not None:
            raise self.error
        self.calls.append(
            {
                "session_id": session_id,
                "message": message,
                "batch": batch,
                "source_execution_id": source_execution_id,
                "thread_id": thread_id,
                "source_id": source_id,
                "idempotency_key": idempotency_key,
            }
        )


@pytest.fixture
def terminal_with_unobserved_command_completion() -> dict[str, object]:
    return {
        "terminal_id": "term_completed",
        "session_id": "session_owner",
        "source_thread_id": "thr_018f0000000070008000000000000001",
        "reconciliation_status": "verified",
        "source_thread": {
            "session_id": "session_owner",
            "thread_id": "thr_018f0000000070008000000000000001",
        },
        "status": "running",
        "model_backgrounded": True,
        "last_command_status": "completed",
        "completion_observed_by_model": False,
        "completion_notification_dispatching": False,
        "completion_notification_dispatched": False,
        "completion_event_id": "terminal_completed:term_completed:4",
        "command_start_sequence": 1,
    }


@pytest.fixture
def terminal_client(
    terminal_with_unobserved_command_completion: dict[str, object],
) -> _FakeTerminalClient:
    return _FakeTerminalClient([terminal_with_unobserved_command_completion])


@pytest.fixture
def result_dispatcher(
    terminal_client: _FakeTerminalClient,
) -> _FakeResultDispatcher:
    return _FakeResultDispatcher(terminal_client=terminal_client)


@pytest.fixture
def terminal_completion_notification_service(
    terminal_client: _FakeTerminalClient,
    result_dispatcher: _FakeResultDispatcher,
) -> TerminalCompletionNotificationService:
    return TerminalCompletionNotificationService(
        terminal_client=terminal_client,
        result_dispatcher=result_dispatcher,  # type: ignore[arg-type]
        saver=Mock(execution_queue_input=Mock(return_value=Mock(gateway_id="gateway_0123456789abcdef0123456789abcdef", request_id="req_origin"))),
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("availability", ["disabled", "starting", "unavailable"])
async def test_unavailable_plugin_keeps_monitor_alive_and_resumes_after_enable(
    terminal_client: _FakeTerminalClient,
    result_dispatcher: _FakeResultDispatcher,
    availability: str,
) -> None:
    from app.abstractions.terminal.resources import (
        TerminalPluginDisabled,
        TerminalRequestError,
    )

    observed = asyncio.Event()
    original_list = terminal_client.list_resources

    async def scan_disabled(**kwargs):
        observed.set()
        return await original_list(**kwargs)

    terminal_client.list_resources = scan_disabled
    terminal_client.list_error = (
        TerminalPluginDisabled("未开启") if availability == "disabled"
        else TerminalRequestError(method="GET", path="/api/terminals",
            status=503 if availability == "unavailable" else 409, response_body=availability)
    )
    service = TerminalCompletionNotificationService(
        terminal_client=terminal_client,
        result_dispatcher=result_dispatcher,  # type: ignore[arg-type]
        saver=Mock(execution_queue_input=Mock(return_value=Mock(gateway_id="gateway_0123456789abcdef0123456789abcdef", request_id="req_origin"))),
        reconcile_interval_seconds=0.001, reconnect_delay_seconds=0.001,
    )
    await service.start()
    try:
        await asyncio.wait_for(observed.wait(), 1)
        assert not result_dispatcher.calls
        assert service._task is not None and not service._task.done()
        terminal_client.list_error = None
        async with asyncio.timeout(1):
            while not result_dispatcher.calls:
                await asyncio.sleep(0.001)
        assert len(result_dispatcher.calls) == 1
    finally:
        await service.shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [403, 404, 500])
async def test_monitor_reports_non_transition_http_failures(
    terminal_client: _FakeTerminalClient,
    terminal_completion_notification_service: TerminalCompletionNotificationService,
    status: int,
) -> None:
    from app.abstractions.terminal.resources import TerminalRequestError

    error = TerminalRequestError(method="GET", path="/api/terminals", status=status, response_body="失败")
    terminal_client.list_error = error
    with pytest.raises(TerminalRequestError) as failed:
        await terminal_completion_notification_service._run()
    assert failed.value is error


@pytest.mark.asyncio
async def test_scan_dispatches_one_terminal_completion_message(
    terminal_client: _FakeTerminalClient,
    result_dispatcher: _FakeResultDispatcher,
    terminal_completion_notification_service: TerminalCompletionNotificationService,
) -> None:
    await terminal_completion_notification_service.scan_once()
    await terminal_completion_notification_service.scan_once()

    assert len(result_dispatcher.calls) == 1
    assert result_dispatcher.calls[0]["session_id"] == "session_owner"
    assert result_dispatcher.calls[0]["batch"] == "terminal:execution-origin"
    assert result_dispatcher.calls[0]["source_execution_id"] == "execution-origin"
    message = result_dispatcher.calls[0]["message"]
    assert message.metadata["structured_prompt_kind"] == (
        "terminal_execution_completed"
    )
    assert terminal_client.finished == [("term_completed", True)]


@pytest.mark.asyncio
async def test_partial_change_only_dispatches_selected_completion_without_full_read(
    terminal_with_unobserved_command_completion: dict[str, object],
    terminal_client: _FakeTerminalClient,
    result_dispatcher: _FakeResultDispatcher,
    terminal_completion_notification_service: TerminalCompletionNotificationService,
) -> None:
    terminal_client.terminals.append({**terminal_with_unobserved_command_completion,
                                      "terminal_id": "term_other"})
    await terminal_completion_notification_service.scan_once(frozenset({"term_completed"}))
    assert terminal_client.finished == [("term_completed", True)]
    assert len(result_dispatcher.calls) == 1


@pytest.mark.asyncio
async def test_scan_conflict_retries_without_disconnect(
    terminal_client: _FakeTerminalClient,
    terminal_completion_notification_service: TerminalCompletionNotificationService,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = terminal_completion_notification_service
    connections = 0
    calls = []
    reconciled = asyncio.Event()

    async def changes():
        nonlocal connections
        connections += 1
        yield None
        yield frozenset({"next"})
        await asyncio.Event().wait()

    async def scan(resource_ids=None):
        calls.append(resource_ids)
        if len(calls) == 1:
            raise steering_module.ResourceConflict("列表已变化")
        if resource_ids is None:
            reconciled.set()

    monkeypatch.setattr(terminal_client, "runtime_changes", changes)
    monkeypatch.setattr(service, "scan_once", scan)
    service._reconnect_delay_seconds = 0.05
    await service.start()
    try:
        await asyncio.wait_for(reconciled.wait(), 1)
        assert connections == 1
        assert calls == [None, frozenset({"next"}), None]
    finally:
        await service.shutdown()


@pytest.mark.asyncio
async def test_continuous_partial_events_do_not_postpone_periodic_full_reconciliation(
    terminal_client: _FakeTerminalClient,
    terminal_completion_notification_service: TerminalCompletionNotificationService,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    partials = 0
    reconciled = asyncio.Event()

    async def changes():
        # 持续变化比对账间隔更密集；旧的相对超时逻辑永远等不到一次全量对账。
        while True:
            await asyncio.sleep(0.001)
            yield frozenset({"term_completed"})

    async def scan(resource_ids=None):
        nonlocal partials
        if resource_ids is None:
            reconciled.set()
        else:
            partials += 1

    monkeypatch.setattr(terminal_client, "runtime_changes", changes)
    monkeypatch.setattr(terminal_completion_notification_service, "scan_once", scan)
    terminal_completion_notification_service._reconcile_interval_seconds = 0.03
    await terminal_completion_notification_service.start()
    try:
        await asyncio.wait_for(reconciled.wait(), 0.5)
        assert partials > 0
    finally:
        await terminal_completion_notification_service.shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize("released_at", ["claim", "finish"])
async def test_released_terminal_does_not_kill_completion_monitor(
    terminal_client: _FakeTerminalClient,
    result_dispatcher: _FakeResultDispatcher,
    terminal_completion_notification_service: TerminalCompletionNotificationService,
    monkeypatch: pytest.MonkeyPatch,
    released_at: str,
) -> None:
    original_operation = terminal_client.operation
    entered = 0

    @asynccontextmanager
    async def released_operation(**arguments: object) -> AsyncIterator[_FakeTerminalClient]:
        nonlocal entered
        entered += 1
        if entered == (1 if released_at == "claim" else 2):
            terminal_client.terminals.clear()
            raise NotFoundError("原临时终端已由 write_stdin 完成回收")
        async with original_operation(**arguments) as operation:
            yield operation

    monkeypatch.setattr(terminal_client, "operation", released_operation)
    await terminal_completion_notification_service.scan_once()
    await terminal_completion_notification_service.scan_once()
    assert len(result_dispatcher.calls) == (0 if released_at == "claim" else 1)
    assert not terminal_client.finished


@pytest.mark.asyncio
async def test_stale_completion_does_not_skip_other_terminals_in_scan(
    terminal_with_unobserved_command_completion: dict[str, object],
    terminal_client: _FakeTerminalClient,
    result_dispatcher: _FakeResultDispatcher,
    terminal_completion_notification_service: TerminalCompletionNotificationService,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    terminal_client.terminals.append({
        **terminal_with_unobserved_command_completion, "terminal_id": "term_other",
    })
    claim = terminal_client.claim_terminal_completion_notification

    async def claim_with_stale_snapshot(
        terminal_id: str, *, completion_event_id: str, command_start_sequence: int,
    ) -> dict[str, object]:
        if terminal_id == "term_completed":
            raise TerminalCompletionSuperseded("原终端完成事件已被新的命令代替。")
        return await claim(
            terminal_id, completion_event_id=completion_event_id,
            command_start_sequence=command_start_sequence,
        )

    monkeypatch.setattr(terminal_client, "claim_terminal_completion_notification", claim_with_stale_snapshot)
    await terminal_completion_notification_service.scan_once()
    assert [call["message"].metadata["terminal_id"] for call in result_dispatcher.calls] == ["term_other"]
    assert terminal_client.finished == [("term_other", True)]


@pytest.mark.asyncio
async def test_pending_claim_retries_original_event_after_finish_failure(
    terminal_with_unobserved_command_completion: dict[str, object],
    terminal_client: _FakeTerminalClient,
    result_dispatcher: _FakeResultDispatcher,
    terminal_completion_notification_service: TerminalCompletionNotificationService,
) -> None:
    terminal_client.finish_failures = 1

    with pytest.raises(ExceptionGroup, match="未收敛"):
        await terminal_completion_notification_service.scan_once()
    assert terminal_with_unobserved_command_completion["completion_notification_dispatching"] is True
    await terminal_completion_notification_service.scan_once()

    assert len(result_dispatcher.calls) == 1
    assert result_dispatcher.calls[0]["idempotency_key"] == terminal_with_unobserved_command_completion["completion_event_id"]
    assert terminal_with_unobserved_command_completion["completion_notification_dispatched"] is True
    assert terminal_client.finished == [("term_completed", True)]


@pytest.mark.asyncio
async def test_scan_releases_claim_when_dispatch_fails(
    terminal_client: _FakeTerminalClient,
    result_dispatcher: _FakeResultDispatcher,
    terminal_completion_notification_service: TerminalCompletionNotificationService,
) -> None:
    result_dispatcher.error = RuntimeError("dispatch failed")

    with pytest.raises(RuntimeError, match="dispatch failed"):
        await terminal_completion_notification_service.scan_once()

    assert terminal_client.finished == [("term_completed", False)]


@pytest.mark.asyncio
async def test_scan_ignores_completion_already_observed_by_model(
    terminal_with_unobserved_command_completion: dict[str, object],
    terminal_client: _FakeTerminalClient,
    result_dispatcher: _FakeResultDispatcher,
    terminal_completion_notification_service: TerminalCompletionNotificationService,
) -> None:
    terminal_with_unobserved_command_completion["completion_observed_by_model"] = True

    await terminal_completion_notification_service.scan_once()

    assert result_dispatcher.calls == []
    assert terminal_client.finished == []


@pytest.mark.asyncio
async def test_monitor_retries_when_terminal_manager_is_temporarily_unavailable() -> (
    None
):
    terminal_client = _FlakyTerminalClient(failures=2)
    service = TerminalCompletionNotificationService(
        terminal_client=terminal_client,
        result_dispatcher=_FakeResultDispatcher(),  # type: ignore[arg-type]
        saver=Mock(execution_queue_input=Mock(return_value=Mock(gateway_id="gateway_0123456789abcdef0123456789abcdef", request_id="req_origin"))),
        reconcile_interval_seconds=0.001, reconnect_delay_seconds=0.001,
    )

    await service.start()
    await asyncio.wait_for(terminal_client.ready.wait(), timeout=1)
    await service.shutdown()

    assert terminal_client.list_calls >= 3


@pytest.mark.asyncio
async def test_missing_command_source_does_not_suppress_other_completion(
    terminal_client, result_dispatcher, terminal_completion_notification_service, monkeypatch,
) -> None:
    from app.services.business.workspace_resources.owner import ResourceConflict

    origin = terminal_client.command_source
    terminal_client.terminals.insert(0, {**terminal_client.terminals[0], "terminal_id": "term_unresolved"})

    def lookup(terminal_id: str):
        if terminal_id == "term_unresolved":
            raise ResourceConflict("命令发起者待核实")
        return origin(terminal_id)

    monkeypatch.setattr(terminal_client, "command_source", lookup)
    with pytest.raises(ExceptionGroup, match="未收敛"):
        await terminal_completion_notification_service.scan_once()
    assert len(result_dispatcher.calls) == 1
    assert terminal_client.finished == [("term_completed", True)]


@pytest.mark.asyncio
async def test_source_session_delete_race_does_not_block_other_completion(
    terminal_with_unobserved_command_completion: dict[str, object],
    terminal_client: _FakeTerminalClient,
    result_dispatcher: _FakeResultDispatcher,
    terminal_completion_notification_service: TerminalCompletionNotificationService,
) -> None:
    other = {
        **terminal_with_unobserved_command_completion,
        "session_id": "other-session",
        "terminal_id": "term_other",
    }
    terminal_client.terminals.append(other)
    terminal_client.closed_session = "session_owner"
    await terminal_completion_notification_service.scan_once()
    assert [call["session_id"] for call in result_dispatcher.calls] == [
        "other-session"
    ]
    assert terminal_client.finished == [("term_other", True)]


@pytest.fixture
def protected_scan_monitor(
    terminal_client: _FakeTerminalClient,
    result_dispatcher: _FakeResultDispatcher,
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[TerminalCompletionNotificationService, asyncio.Event, asyncio.Event, list[str]]:
    entered, release = asyncio.Event(), asyncio.Event()
    calls: list[str] = []
    terminal_client.terminals.clear()

    async def finish() -> None:
        await release.wait()

    async def scan(**kwargs) -> list[dict[str, object]]:
        calls.append("list")
        entered.set()
        # 复用真实owner的结算原语：扫描可在完成清理后正常返回，消耗关闭取消。
        await run_cleanup_shielded(finish)
        return []

    monkeypatch.setattr(terminal_client, "list_resources", scan)
    service = TerminalCompletionNotificationService(
        terminal_client=terminal_client,
        result_dispatcher=result_dispatcher,  # type: ignore[arg-type]
        saver=Mock(execution_queue_input=Mock(return_value=Mock(gateway_id="gateway_0123456789abcdef0123456789abcdef", request_id="req_origin"))),
        reconcile_interval_seconds=3600,
    )
    return service, entered, release, calls


@pytest.mark.parametrize("close_count", [1, 2], ids=["single", "overlap"])
async def test_shutdown_does_not_poll_again_after_protected_scan_consumes_cancellation(
    protected_scan_monitor: tuple[TerminalCompletionNotificationService, asyncio.Event, asyncio.Event, list[str]],
    close_count: int,
) -> None:
    service, entered, release, calls = protected_scan_monitor
    await service.start()
    await asyncio.wait_for(entered.wait(), 1)
    monitor = service._task
    assert monitor is not None
    closing = [asyncio.create_task(service.shutdown()) for _ in range(close_count)]
    try:
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        assert not monitor.done() and monitor.cancelling() == 1
        release.set()
        done, _pending = await asyncio.wait(closing, timeout=1)
        assert done == set(closing), "关闭取消已被扫描收尾消耗，原监控却继续轮询睡眠"
        assert monitor.done() and service._task is None
        assert calls == ["list"]
        await service.shutdown()
        # 仍沿原start/shutdown支持同一service重新启动，不遗留第二监控。
        await service.start()
        await service.shutdown()
        assert service._task is None and calls == ["list"]
    finally:
        release.set()
        if not monitor.done():
            monitor.cancel()
        await asyncio.gather(monitor, *closing, return_exceptions=True)


@pytest.mark.parametrize("failed_before_close", [False, True], ids=["during-close", "already-failed"])
async def test_shutdown_propagates_original_monitor_failure_once(
    protected_scan_monitor: tuple[TerminalCompletionNotificationService, asyncio.Event, asyncio.Event, list[str]],
    terminal_client: _FakeTerminalClient,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    failed_before_close: bool,
) -> None:
    service, entered, release, calls = protected_scan_monitor
    original_scan = terminal_client.list_resources
    failure = OSError(5, "原终端扫描失败")

    async def scan(**kwargs) -> list[dict[str, object]]:
        await original_scan(**kwargs)
        raise failure

    monkeypatch.setattr(terminal_client, "list_resources", scan)
    await service.start()
    await asyncio.wait_for(entered.wait(), 1)
    monitor = service._task
    assert monitor is not None
    closing = None
    try:
        if failed_before_close:
            release.set()
            done, _pending = await asyncio.wait((monitor,), timeout=1)
            assert done == {monitor}
        closing = asyncio.create_task(service.shutdown())
        await asyncio.sleep(0)
        release.set()
        with pytest.raises(OSError) as caught:
            await asyncio.wait_for(asyncio.shield(closing), 1)
        assert caught.value is failure and monitor.exception() is failure
        assert any(record.exc_info and record.exc_info[1] is failure for record in caplog.records)
        assert service._task is None and calls == ["list"]
        await service.shutdown()
        assert calls == ["list"]
    finally:
        release.set()
        await asyncio.gather(monitor, *([closing] if closing is not None else []), return_exceptions=True)


@pytest.mark.parametrize("late_failure", [False, True], ids=["success", "late-failure"])
async def test_cancelled_shutdown_observer_keeps_original_monitor_for_retry(
    protected_scan_monitor: tuple[TerminalCompletionNotificationService, asyncio.Event, asyncio.Event, list[str]],
    terminal_client: _FakeTerminalClient,
    monkeypatch: pytest.MonkeyPatch,
    late_failure: bool,
) -> None:
    service, entered, release, calls = protected_scan_monitor
    original_scan = terminal_client.list_resources
    failure = OSError(5, "原监控迟到失败")

    async def scan(**kwargs) -> list[dict[str, object]]:
        result = await original_scan(**kwargs)
        if late_failure:
            raise failure
        return result

    monkeypatch.setattr(terminal_client, "list_resources", scan)
    await service.start()
    await asyncio.wait_for(entered.wait(), 1)
    monitor = service._task
    assert monitor is not None
    closing = asyncio.create_task(service.shutdown())
    try:
        await asyncio.sleep(0)
        assert monitor.cancelling() == 1
        closing.cancel("取消关闭观察")
        done, _pending = await asyncio.wait((closing,), timeout=1)
        assert done == {closing}, "关闭观察取消不应等待或再次取消原监控"
        with pytest.raises(asyncio.CancelledError, match="取消关闭观察"):
            await closing
        assert service._task is monitor and not monitor.done() and monitor.cancelling() == 1
        with pytest.raises(RuntimeError, match="已经启动"):
            await service.start()
        release.set()
        done, _pending = await asyncio.wait((monitor,), timeout=1)
        assert done == {monitor} and service._task is monitor
        if late_failure:
            with pytest.raises(OSError) as caught:
                await service.shutdown()
            assert caught.value is failure
        else:
            await service.shutdown()
        assert service._task is None and calls == ["list"]
    finally:
        release.set()
        await asyncio.gather(monitor, closing, return_exceptions=True)


@pytest.mark.parametrize("failure_type", [None, OSError, TimeoutError, ConnectionError],
                         ids=["success", "failure", "timeout", "connection"])
async def test_shutdown_timeout_retains_original_monitor_and_late_result(
    protected_scan_monitor: tuple[TerminalCompletionNotificationService, asyncio.Event, asyncio.Event, list[str]],
    terminal_client: _FakeTerminalClient,
    monkeypatch: pytest.MonkeyPatch,
    failure_type: type[Exception] | None,
) -> None:
    service, entered, release, calls = protected_scan_monitor
    original_scan = terminal_client.list_resources
    failure = None if failure_type is None else failure_type("原监控迟到失败")

    async def scan(**kwargs) -> list[dict[str, object]]:
        result = await original_scan(**kwargs)
        if failure is not None:
            raise failure
        return result

    monkeypatch.setattr(terminal_client, "list_resources", scan)
    # 单测压缩观察时间；默认30秒另由真实Workspace生命周期验收。
    monkeypatch.setattr(steering_module, "MONITOR_CLOSE_WAIT_SECONDS", 0.01, raising=False)
    await service.start()
    await asyncio.wait_for(entered.wait(), 1)
    monitor = service._task
    assert monitor is not None
    closing: list[asyncio.Task[None]] = []
    try:
        for _ in range(2):
            closing.append(asyncio.create_task(service.shutdown()))
            with pytest.raises(TimeoutError, match="终端完成监控关闭等待超过"):
                await asyncio.wait_for(asyncio.shield(closing[-1]), 0.5)
            assert service._task is monitor and not monitor.done() and monitor.cancelling() == 1
            assert calls == ["list"]
            with pytest.raises(RuntimeError, match="已经启动"):
                await service.start()
        release.set()
        await asyncio.wait((monitor,), timeout=1)
        assert monitor.done() and service._task is monitor
        if failure is None:
            await service.shutdown()
        else:
            with pytest.raises(type(failure)) as caught:
                await service.shutdown()
            assert caught.value is failure and monitor.exception() is failure
        assert service._task is None and calls == ["list"]
        await service.shutdown()
    finally:
        release.set()
        await asyncio.gather(monitor, *closing, return_exceptions=True)


@pytest.mark.asyncio
async def test_idle_monitor_waits_for_change_without_repeated_resource_queries(
    terminal_client: _FakeTerminalClient,
    result_dispatcher: _FakeResultDispatcher,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    scanned = asyncio.Queue()
    calls = []
    original = terminal_client.list_resources

    async def read(**kwargs):
        calls.append(None)
        result = await original(**kwargs)
        scanned.put_nowait(None)
        return result

    monkeypatch.setattr(terminal_client, "list_resources", read)
    service = TerminalCompletionNotificationService(terminal_client=terminal_client,
        result_dispatcher=result_dispatcher, saver=Mock(execution_queue_input=Mock(return_value=Mock(gateway_id="gateway_0123456789abcdef0123456789abcdef", request_id="req_origin"))), reconcile_interval_seconds=60)
    await service.start()
    try:
        await asyncio.wait_for(scanned.get(), 0.5)
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(scanned.get(), 0.04)
        assert len(calls) == 1
        terminal_client.changed.set()
        await asyncio.wait_for(scanned.get(), 0.5)
        assert len(calls) == 2
        assert len(result_dispatcher.calls) == 1
    finally:
        await service.shutdown()


@pytest.mark.asyncio
async def test_sleeping_monitor_starts_reconciliation_only_after_subscription(
    terminal_client, terminal_completion_notification_service, monkeypatch,
) -> None:
    active, scanned = asyncio.Event(), asyncio.Event()
    service = terminal_completion_notification_service
    service._reconcile_interval_seconds = 0.01

    async def changes():
        await active.wait()
        yield None
        await asyncio.Event().wait()

    async def scan(resource_ids=None):
        assert resource_ids is None
        scanned.set()

    monkeypatch.setattr(terminal_client, "runtime_changes", changes)
    monkeypatch.setattr(service, "scan_once", scan)
    await service.start()
    try:
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(scanned.wait(), timeout=0.04)
        active.set()
        await asyncio.wait_for(scanned.wait(), timeout=1)
        scanned.clear()
        await asyncio.wait_for(scanned.wait(), timeout=1)
    finally:
        await service.shutdown()
