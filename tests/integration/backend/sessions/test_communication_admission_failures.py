"""通信准入失败保留原 inbox 恢复身份，诊断原文只留日志。"""

from __future__ import annotations

import asyncio
import copy
import errno
import json
import sqlite3
from contextlib import closing
from dataclasses import asdict

import pytest
from pydantic import ValidationError

from app.abstractions.state_conflict import SessionArchiveConflictError
from app.core.session_control_store import CommunicationInboxRecord, SessionControlStore
from app.domain.itemized.execution_queue import ComposerQueueReceipt
from app.services.business.communication.errors import CommunicationContractError
from app.services.orchestration.communication.inbox_admission_worker import (
    InboxAdmissionError,
)
from tests.integration.backend.sessions.test_communication_observation_lifecycle import (
    _AdmissionProbe,
    _Case,
)
from tests.integration.backend.sessions.test_communication_observation_lifecycle import (
    admission_case as admission_case,  # noqa: PLC0414 — 复用真实准入与生命周期 owner
)
from tests.integration.backend.sessions.test_communication_observation_lifecycle import (
    lifecycle_case as lifecycle_case,  # noqa: PLC0414 — 为复用准入fixture提供依赖
)


@pytest.fixture(params=[
    "/private/admission/workspace", r"C:\private\admission\workspace",
    r"\\server\private\admission\workspace",
])
def native_path(request: pytest.FixtureRequest) -> str:
    return request.param


@pytest.fixture(params=["runtime", "os", "sqlite"])
def submission_failure(request: pytest.FixtureRequest, native_path: str) -> Exception:
    if request.param == "os":
        return OSError(errno.EACCES, "原生提交失败", native_path)
    if request.param == "sqlite":
        error = sqlite3.OperationalError("原生数据库失败: " + native_path)
        error.sqlite_errorcode = sqlite3.SQLITE_IOERR
        return error
    return RuntimeError("原生提交失败: " + native_path)


@pytest.fixture(params=[None, RuntimeError, KeyError, OSError, sqlite3.OperationalError])
def record_failure(request: pytest.FixtureRequest, native_path: str) -> Exception | None:
    return request.param("失败记录存储错误: " + native_path) if request.param else None


async def test_send_failure_keeps_safe_diagnostics_and_original_inbox_restart(
    admission_case: tuple[_Case, _AdmissionProbe], submission_failure: Exception,
    record_failure: Exception | None, native_path: str,
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    case, _probe = admission_case
    calls: list[CommunicationInboxRecord] = []
    record_messages: list[str] = []

    async def fail_submit(inbox: CommunicationInboxRecord) -> ComposerQueueReceipt:
        calls.append(inbox)
        raise submission_failure

    monkeypatch.setattr(case.service, "_submit_inbox", fail_submit)
    with monkeypatch.context() as record_patch:
        if record_failure is not None:
            def fail_record(_store, *args, **kwargs):
                record_messages.append(kwargs["last_error"])
                raise record_failure

            record_patch.setattr(SessionControlStore, "update_communication_inbox_admission_error", fail_record)
        receipt = await case.send("cop_failed_submission_recovery")
        async with asyncio.timeout(5):
            while case.service._failure is None:
                await asyncio.sleep(0)
        with pytest.raises(RuntimeError) as stopped:
            await case.service.stop()
    assert isinstance(stopped.value.__cause__, InboxAdmissionError)
    assert stopped.value.__cause__ is case.service._failure
    public = str(stopped.value)
    detail = (
        f"inbox admission 失败: session_id={case.target}, communication_id={receipt.communication_id}, "
        f"stage=thread_input_admission, error_type={type(submission_failure).__name__}"
    )
    for name in ("errno", "winerror", "sqlite_errorcode"):
        if isinstance(value := getattr(submission_failure, name, None), int):
            detail += f", {name}={value}"
    assert "private" not in public and native_path not in public
    assert detail in public
    if record_failure is not None:
        assert f"record_error_type={type(record_failure).__name__}" in public
        assert record_messages == [detail]
    with closing(case.service._store(case.target)) as store:
        original = store.get_communication_inbox(receipt.communication_id)
        lease = store.find_lease_by_operation("communication-target|" + receipt.communication_id)
        assert original.state == "target_accepted" and lease.state == "settling"
        assert original.last_error == (detail if record_failure is None else None)
        assert "private" not in json.dumps(asdict(original))
    assert len(calls) == 1 and calls[0].communication_id == receipt.communication_id
    for error in (submission_failure, record_failure):
        if error is not None:
            assert any(record.exc_info and record.exc_info[1] is error for record in caplog.records)
    case.restore()
    recovered_probe = _AdmissionProbe(case.sessions)
    monkeypatch.setattr(case.service, "_submit_inbox", recovered_probe)
    await case.service.start()
    with closing(case.service._store(case.target)) as store:
        recovered = store.get_communication_inbox(receipt.communication_id)
        assert (recovered.admission_id, recovered.payload_hash, recovered.wakeup_key,
                recovered.target_thread_id, recovered.request_id, recovered.content) == (
            original.admission_id, original.payload_hash, original.wakeup_key,
            original.target_thread_id, original.request_id, original.content,
        )
        assert recovered.state == "target_accepted" and recovered.last_error is None
        assert recovered.admission_claim_generation > original.admission_claim_generation
        assert store.get_lease(lease.lease_id).state == "completed"
    assert list(recovered_probe.receipts) == [receipt.communication_id]
    input_receipt = recovered_probe.receipts[receipt.communication_id]
    assert (input_receipt.operation_id, input_receipt.submission_hash) == (recovered.admission_id, recovered.payload_hash)
    assert recovered.job_id is recovered.execution_id is recovered.turn_id is None
    assert len(calls) == 1


async def test_archive_settles_delayed_outbox_recovery_and_keeps_original_receipts(
    admission_case: tuple[_Case, _AdmissionProbe], monkeypatch: pytest.MonkeyPatch,
) -> None:
    case, _ = admission_case
    receipt = await case.send("cop_completed_before_archive")
    send_id = "cop_waiting_before_archive"
    original_operation = case.transport.operation
    calls = []
    waiting, return_ready = asyncio.Event(), asyncio.Event()

    async def disconnected(**_kwargs):
        raise ConnectionError("source 到 target 的路由中断")

    async def wait_ready(**_kwargs):
        waiting.set()
        await return_ready.wait()

    async def operation(**kwargs):
        calls.append(kwargs["body"]["communication_id"])
        return await original_operation(**kwargs)

    monkeypatch.setattr(case.transport, "operation", disconnected)
    with pytest.raises(ConnectionError, match="路由中断"):
        await case.send(send_id)
    with closing(case.service._store(case.source)) as store:
        outbox, = store.list_pending_communication_outboxes()
        assert outbox.send_operation_id == send_id and outbox.state == "routing"
    monkeypatch.setattr(case.transport, "operation", operation)
    monkeypatch.setattr(case.transport, "wait_ready", wait_ready, raising=False)
    await case.service.stop()
    await case.service.start()
    await asyncio.wait_for(waiting.wait(), 5)
    recovery, = (task for task in case.service._tasks if task.get_name() == "communication-outbox-recovery")
    async with case.service.deletion_holder.lock_for(case.source):
        await case.service.drain_for_archive(case.source, None)
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(recovery, 5)
    assert case.service._failure is None
    with pytest.raises(SessionArchiveConflictError) as stopped:
        await case.send(send_id)
    assert stopped.value.code == "communication_cancelled_by_archive"
    assert await case.send("cop_completed_before_archive") == receipt
    assert outbox.communication_id not in calls
    with closing(case.service._store(case.source)) as store:
        assert store.get_communication_outbox(send_id).state == "cancelled"
        assert store.find_lease_by_operation("communication-source|" + send_id).state == "cancelled"

    async def set_target_archived(archived: bool) -> None:
        catalog = case.workspace.resolver.catalog_store
        async with case.sessions.archive_admission(case.target):
            revision = catalog.get_node(case.target).revision
            with catalog.write_transaction() as connection:
                catalog.set_session_archived(connection, case.target, expected_revision=revision, archived=archived)

    await set_target_archived(True)
    assert await case.send("cop_completed_before_archive") == receipt
    with pytest.raises(SessionArchiveConflictError) as denied:
        await case.send("cop_rejected_by_target_archive")
    assert denied.value.code == "session_archived"
    await set_target_archived(False)
    calls_before_retry = calls[:]
    with pytest.raises(SessionArchiveConflictError) as retry:
        await case.send("cop_rejected_by_target_archive")
    assert retry.value.code == "communication_cancelled_by_archive" and calls == calls_before_retry
    with closing(case.service._store(case.source)) as store:
        assert store.get_communication_outbox("cop_rejected_by_target_archive").abort_reason == "target-archived"
        assert store.list_pending_communication_outboxes() == ()


@pytest.mark.parametrize("damage", ["extra_field", "state", "payload_hash", "target_thread"])
async def test_invalid_target_receipt_keeps_original_send_retry_identity(
    admission_case: tuple[_Case, _AdmissionProbe], native_path: str, damage: str,
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    case, probe = admission_case
    original_operation = case.transport.operation
    requests: list[dict[str, object]] = []
    received: list[dict[str, object]] = []
    rejected = True

    async def malformed_operation(**kwargs):
        requests.append(copy.deepcopy(kwargs))
        result = await original_operation(**kwargs)
        received.append(copy.deepcopy(result))
        if rejected:
            if damage == "extra_field":
                result[native_path] = "unexpected"
            elif damage == "target_thread":
                result["target"]["thread_id"] = native_path
            elif damage == "payload_hash":
                result["payload_hash"] = {native_path: "unexpected"}
            else:
                result["state"] = native_path
        return result

    monkeypatch.setattr(case.transport, "operation", malformed_operation)
    operation_id = "cop_invalid_target_receipt"
    expected_type = CommunicationContractError if damage == "target_thread" else ValueError
    with pytest.raises(expected_type) as failed:
        await case.send(operation_id)
    public = str(failed.value)
    assert native_path not in public and "private" not in public
    original = failed.value.__cause__
    original_type = CommunicationContractError if damage == "target_thread" else ValidationError
    assert isinstance(original, original_type) and "private" in str(original)
    detail = (
        f"通信目标回执无效: session_id={case.source}, thread_id={case.source_thread}, "
        f"communication_id={received[0]['communication_id']}, request_id=req_communication_lifecycle, "
        f"stage=target_receipt_validation, error_type={type(original).__name__}"
    )
    if damage == "target_thread":
        assert failed.value.code == original.code == "communication-target-not-main"
        assert failed.value.detail == detail
    else:
        assert public == detail
    assert any(record.exc_info and record.exc_info[1] is original for record in caplog.records)
    with closing(case.service._store(case.source)) as store:
        outbox = store.get_communication_outbox(operation_id)
        lease = store.find_lease_by_operation("communication-source|" + operation_id)
        assert outbox.state == "routing" and outbox.latest_receipt is None
        assert lease.state == "settling"
        assert "private" not in json.dumps(asdict(outbox))
    communication_id = outbox.communication_id
    async with asyncio.timeout(5):
        while True:
            with closing(case.service._store(case.target)) as store:
                target_lease = store.find_lease_by_operation("communication-target|" + communication_id)
                if target_lease is not None and target_lease.state == "completed":
                    inbox = store.get_communication_inbox(communication_id)
                    break
            await asyncio.sleep(0)
    assert list(probe.receipts) == [communication_id]
    rejected = False
    retry = await case.send(operation_id)
    assert retry.model_dump(mode="json") == received[0] == received[1]
    assert requests[0] == requests[1]
    with closing(case.service._store(case.source)) as store:
        recovered = store.get_communication_outbox(operation_id)
        assert recovered.state == "target_accepted"
        assert recovered.latest_receipt == retry.model_dump_json()
        assert (recovered.communication_id, recovered.payload_hash, recovered.target_ref,
                recovered.request_id, recovered.content) == (
            outbox.communication_id, outbox.payload_hash, outbox.target_ref,
            outbox.request_id, outbox.content,
        )
        assert store.get_lease(lease.lease_id).state == "completed"
    with closing(case.service._store(case.target)) as store:
        assert store.get_communication_inbox(communication_id) == inbox
    assert list(probe.receipts) == [communication_id] and case.service._failure is None
