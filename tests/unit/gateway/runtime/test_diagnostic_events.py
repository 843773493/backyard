"""监督者交接、退出身份、日志轮转和事件覆盖边界。"""

import asyncio
import json
import os
from pathlib import Path
from unittest.mock import Mock

import pytest
from backyard_plugin_sdk.logging import runtime_log_path_identity
from backyard_plugin_sdk.logging_contract import load_runtime_log_contract

from app.gateway.runtime import diagnostic_events, diagnostic_history, managed_backend
from app.gateway.runtime.diagnostic_history import (
    DAY,
    DiagnosticHistory,
    history_path,
    open_history,
)
from app.gateway.runtime.managed_backend import (
    ManagedBackendContract,
    ManagedBackendMember,
    ManagedBackendOwner,
)
from app.gateway.runtime.process_lifecycle import ManagedProcess

NOW = 120 * DAY
GATEWAY = "gateway_" + "a" * 32


@pytest.fixture
def history(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> DiagnosticHistory:
    monkeypatch.setattr(diagnostic_events, "time", Mock(time_ns=lambda: NOW * 1_000_000))
    monkeypatch.setattr(diagnostic_history, "_now", lambda: NOW)
    return DiagnosticHistory(tmp_path, GATEWAY, "generation")


async def page(history: DiagnosticHistory, **params) -> dict:
    return await history.query(kind="events", start_ms=0, end_ms=NOW + 1, **params)


async def test_duplicate_exit_and_log_rotation_keep_original_evidence(history: DiagnosticHistory) -> None:
    contract = load_runtime_log_contract()
    path = contract.path_for(contract.root_for(history.home), "service-plugin", "worker")
    path.parent.mkdir(parents=True)
    private = "Authorization: private-token; --command request-body Traceback"
    path.write_text(private)
    events = history.events
    await events.recovered("plugin", "terminal")
    assert not history_path(history.home).exists()
    await events.record("plugin", "terminal", "worker", exit_code=23,
                        log_instance="worker", log_identity=runtime_log_path_identity(path))
    await events.record("plugin", "terminal", "worker", exit_code=42)
    row, = (await page(history))["items"]
    assert row["exit_code"] == 23 and row["log_name"] == path.name and not row["log_expired"]
    path.rename(path.with_suffix(".log.1"))
    path.write_text("新实例")
    await events.record("plugin", "terminal", "retry", restart_failed=True)
    await events.recovered("plugin", "different")
    assert all(item["recovered_ms"] is None for item in (await page(history))["items"])
    await events.recovered("plugin", "terminal")
    retry, crash = (await page(history))["items"]
    assert crash == row | {"log_expired": True, "recovered_ms": NOW}
    assert retry["reason"] == "restart_failed" and retry["recovered_ms"] == NOW
    with open_history(history.home, read_only=True) as db:
        assert private not in "\n".join(db.iterdump())


async def test_retention_is_per_gateway_and_excludes_expired_before_pruning(history: DiagnosticHistory) -> None:
    with open_history(history.home) as db:
        db.executemany("""INSERT INTO diagnostic_events(gateway_id,kind,service,instance_id,at_ms,reason)
            VALUES (?, 'plugin','service',?,?,'exit')""",
            ((GATEWAY, str(i), NOW - 10_000 + i) for i in range(10_000)))
    other = DiagnosticHistory(history.home, "gateway_" + "b" * 32, "other")
    await other.events.record("plugin", "service", "foreign")
    await history.events.record("plugin", "service", "latest")
    assert (await page(other))["items"][0]["instance_id"] == "foreign"
    last = await page(history, limit=2, offset=9998)
    assert [row["instance_id"] for row in last["items"]] == ["2", "1"]
    assert not last["has_more"] and last["coverage_start_ms"] == NOW - 9999
    with open_history(history.home) as db:
        db.execute("UPDATE diagnostic_events SET at_ms=? WHERE instance_id='1'", (NOW - 90 * DAY,))
        db.execute("UPDATE diagnostic_events SET at_ms=? WHERE instance_id='2'", (NOW - 90 * DAY + 1,))
    assert not (await page(history, instance_id="1"))["items"]
    assert (await page(history))["coverage_start_ms"] == NOW - 90 * DAY + 1
    await history.prune()
    with open_history(history.home, read_only=True) as db:
        assert db.execute("SELECT count(*) FROM diagnostic_events WHERE gateway_id=?", (GATEWAY,)).fetchone()[0] == 9999


async def test_interrupted_gateway_import_retries_both_batches_without_replaying_logs(history: DiagnosticHistory) -> None:
    handoff = history.home / "state/gateway/diagnostic-handoff.json"
    handoff.parent.mkdir(parents=True)
    previous = handoff.with_suffix(".importing.json")
    incident = {"instance_id": "a" * 32, "at_ms": NOW - 12, "exit_code": None, "signal": "SIGKILL",
                    "reason": "signal", "device": None, "inode": None}
    batch = {"version": 1, "gateway_id": GATEWAY, "events": [incident]}
    previous.write_text(json.dumps(batch))
    handoff.write_text(json.dumps(batch | {"events": [incident, incident | {"instance_id": "b" * 32}]}))
    await history.events.resume_gateway()
    assert not previous.exists() and not handoff.exists()
    previous.write_text(json.dumps(batch))
    await history.events.resume_gateway()
    first, second = (await page(history))["items"]
    assert first["instance_id"] != second["instance_id"]
    assert first["log_expired"] and first["recovered_ms"] == NOW and second["signal"] == "SIGKILL"


@pytest.mark.parametrize("outcome", ["exit", "disconnect", "stop", "handoff"])
async def test_backend_only_records_confirmed_unexpected_exit(
    history: DiagnosticHistory, monkeypatch: pytest.MonkeyPatch, outcome: str,
) -> None:
    contract = ManagedBackendContract(GATEWAY, "owner", "generation",
        (ManagedBackendMember("00000000-0000-4000-8000-000000000001"),), "http://127.0.0.1:8010")
    owner = ManagedBackendOwner(contract)
    process = Mock(spec=ManagedProcess, pid=123)
    process.process.pid = 123
    process.process.poll.return_value = -9 if os.name == "posix" else 3
    owner.set_process(process)
    complete = asyncio.Event()

    async def wait(pid: int, *, started_by: float) -> None:
        assert pid == 123 and started_by > 0
        await complete.wait()
        if outcome == "disconnect":
            raise ConnectionError("没有退出证据")

    monkeypatch.setattr(managed_backend, "wait_process_exit", wait)
    owner.watch_exit(history.events, contract, 8010)
    task = owner.exit_waiter
    assert task is not None
    if outcome == "stop":
        owner.close()
    if outcome == "handoff":
        owner.detach()
    complete.set()
    await asyncio.gather(task, return_exceptions=True)
    await history.events.scope.close()
    rows = (await page(history))["items"]
    if outcome == "exit":
        row, = rows
        assert row["service"] == "owner" and row["kind"] == "backend"
        assert row["signal"] == "SIGKILL" if os.name == "posix" else row["exit_code"] == 3
    else:
        assert rows == []
