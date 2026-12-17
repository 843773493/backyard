"""原生创建后、就绪前失败的真实PTY停止证明与原管理入口重试。"""

from __future__ import annotations

import asyncio
import json
import sys
from uuid import uuid4

import httpx
import pytest

from tests.harness.python.terminal_state import read_terminal_state

pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="核对Linux原生PTY与/proc，不替代Windows验收")


from tests.support.terminal_runtime.startup_failure import (
    TerminalService,
    is_executing,
    process_identity,
    wait_observed,
    workload,
)
from tests.support.terminal_runtime.startup_failure import (
    terminal_service as terminal_service,  # noqa: PLC0414 - pytest fixture
)


@pytest.mark.parametrize("mode", ["stop-succeeds", "stop-fails"])
@pytest.mark.parametrize("fail_sink", [False, True], ids=["healthy-log", "failed-log"])
async def test_startup_failure_requires_native_tree_exit_before_receipt(
    terminal_service: TerminalService, mode: str, fail_sink: bool,
) -> None:
    service = terminal_service
    terminal_id, peer_id = [f"term_{uuid4().hex}" for _ in range(2)]
    (service.control / "mode").write_text(mode)
    if fail_sink:
        (service.control / "fail-sink").touch()
    headers = service.headers
    payload = {"workspace_id": service.workspace_id, "owner_revision": 7, "command": sys.executable}
    state_file = service.root / ".boxteam/terminal-manager/terminals.sqlite"
    async with httpx.AsyncClient(base_url=service.url, headers=headers, timeout=15) as client:
        peer = await client.post("/api/terminals", json=payload | {
            "terminal_id": peer_id, "args": ["-c", "import time; time.sleep(300)"],
        })
        assert peer.status_code == 200, peer.text
        peer_snapshot = peer.json()["data"]
        creation = asyncio.create_task(client.post("/api/terminals", json=payload | {
            "terminal_id": terminal_id, "args": ["-c", workload(service.control)],
        }))
        try:
            observed = await wait_observed(service.control)
            root, child, supervisor = [observed[key] for key in ("root", "child", "supervisor")]
            assert root["processSessionId"] == supervisor["pid"] == child["processSessionId"]
            assert supervisor["pid"] != root["pid"]
            failed = await creation
            assert failed.status_code == 500, failed.text
            assert failed.json()["error"] == (
                f"终端启动失败且清理未完成: terminal_id={terminal_id}" if mode == "stop-fails"
                else f"终端 PTY 启动失败: terminal_id={terminal_id}"
            )
            diagnostics = [json.loads(line)["chunk"] for line in (service.control / "diagnostics.jsonl").read_text().splitlines()]
            assert len(diagnostics) == (2 if mode == "stop-fails" else 1)
            assert "测试屏障：原生创建后、就绪交付前失败" in diagnostics[0]
            if mode == "stop-fails":
                assert "测试屏障拒绝首次PTY停止" in diagnostics[1]
            current = await client.get(f"/api/terminals/{terminal_id}")
            assert current.status_code == 200, current.text
            snapshot = current.json()["data"]
            assert snapshot["os_pid"] == root["pid"]
            assert snapshot["transport_owner_revision"] == 7
            records = read_terminal_state(state_file)["terminals"]
            record = next(record for record in records if record["terminal_id"] == terminal_id)
            assert record["os_pid"] == root["pid"]
            assert record["process_session_id"] == root["processSessionId"]
            if mode == "stop-fails":
                assert "creation_receipt" not in failed.json()
                assert snapshot["status"] == record["status"] == "created"
                assert snapshot["reconciliation_status"] == record["reconciliation_status"] == "unknown"
                assert snapshot["pty_worker_pid"] == supervisor["pid"]
                assert all(is_executing(identity) for identity in observed.values())
            else:
                assert failed.json()["creation_receipt"] == {
                    "resource_id": terminal_id, "workspace_id": service.workspace_id, "owner_revision": 7,
                    "outcome": "failed", "resource": snapshot,
                }
                assert snapshot["status"] == record["status"] == "terminated"
                assert snapshot["reconciliation_status"] == record["reconciliation_status"] == "verified"
                assert snapshot["pty_worker_pid"] is None
                assert all(not is_executing(identity) for identity in observed.values())
            # 未知创建不阻塞其他资源；管理重试必须沿原身份停止，而不是重新创建。
            peer_current = await client.get(f"/api/terminals/{peer_id}")
            assert peer_current.status_code == 200, peer_current.text
            assert peer_current.json()["data"]["os_pid"] == peer_snapshot["os_pid"]
            assert peer_current.json()["data"]["status"] == "running"
            if mode == "stop-fails":
                retried = await client.post(f"/api/terminals/{terminal_id}/kill", json={})
                assert retried.status_code == 200, retried.text
                snapshot = retried.json()["data"]["terminal"]
                assert retried.json()["data"]["killed"] is True
                assert snapshot["os_pid"] == root["pid"] and snapshot["transport_owner_revision"] == 7
                assert snapshot["status"] == "terminated" and snapshot["reconciliation_status"] == "verified"
                assert snapshot["pty_worker_pid"] is None
                assert all(not is_executing(identity) for identity in observed.values())
            records = read_terminal_state(state_file)["terminals"]
            record = next(record for record in records if record["terminal_id"] == terminal_id)
            assert all(record[key] == snapshot[key] for key in record if key != "buffer_dimensions")
            (service.control / "fail-sink").unlink(missing_ok=True)
            assert (await client.post(f"/api/terminals/{peer_id}/kill", json={})).status_code == 200
            assert not is_executing({"pid": peer_snapshot["os_pid"], "processStartTime": peer_snapshot["process_start_time"]})
            service.run.write_result("passed", {"mode": mode, "fail_sink": fail_sink, "observed": observed, "scope": "Linux真实PTY/HTTP及持久记录；不代表Gateway/Web、Windows或未交付PID的native阻塞"})
        finally:
            if not creation.done():
                creation.cancel()
                await asyncio.gather(creation, return_exceptions=True)


@pytest.mark.parametrize("fail_sink", [False, True], ids=["healthy-log", "failed-log"])
async def test_cwd_rejection_keeps_not_created_receipt_and_same_target_retry(
    terminal_service: TerminalService, fail_sink: bool,
) -> None:
    service = terminal_service
    headers = service.headers
    file = service.root / "not-a-directory.txt"
    file.write_text("不能因诊断故障改写原件", encoding="utf-8")
    state_file = service.root / ".boxteam/terminal-manager/terminals.sqlite"
    original_state = read_terminal_state(state_file)
    if fail_sink:
        (service.control / "fail-sink").touch()
    terminal_id = f"term_{uuid4().hex}"
    async with httpx.AsyncClient(base_url=service.url, headers=headers, timeout=15, trust_env=False) as client:
        for cwd in ["missing", str(service.root / "absolute-missing"), str(file), "bad\0directory"]:
            response = await client.post("/api/terminals", json={
                "terminal_id": terminal_id, "workspace_id": service.workspace_id, "owner_revision": 7,
                "cwd": cwd, "command": sys.executable, "args": ["-c", "import time; time.sleep(120)"],
            })
            assert response.status_code == 500, response.text
            assert response.json() == {
                "error": "终端工作目录检查失败" if "\0" in cwd else "终端工作目录不存在或不是目录",
                "creation_receipt": {
                    "resource_id": terminal_id, "workspace_id": service.workspace_id,
                    "owner_revision": 7, "outcome": "not_created",
                },
            }
        assert (await client.get("/api/terminals")).json()["data"] == []
        assert not (service.control / "starts.jsonl").exists(), "cwd拒绝不能启动真实PTY"
        assert read_terminal_state(state_file) == original_state
        assert file.read_text(encoding="utf-8") == "不能因诊断故障改写原件"
        diagnostics = [json.loads(line)["chunk"] for line in (service.control / "diagnostics.jsonl").read_text().splitlines()]
        assert len(diagnostics) == 4
        assert all(str(service.root) in chunk for chunk in diagnostics)
        (service.control / "fail-sink").unlink(missing_ok=True)
        response = await client.post("/api/terminals", json={
            "terminal_id": terminal_id, "workspace_id": service.workspace_id, "owner_revision": 7,
            "cwd": str(service.root), "command": sys.executable, "args": ["-c", "import time; time.sleep(120)"],
        })
        assert response.status_code == 200, response.text
        snapshot = response.json()["data"]
        stopped = await client.post(f"/api/terminals/{terminal_id}/kill", json={})
        assert stopped.status_code == 200, stopped.text
        assert not is_executing({"pid": snapshot["os_pid"], "processStartTime": snapshot["process_start_time"]})
        assert process_identity(snapshot["pty_worker_pid"]) is None
        service.run.write_result("passed", {"fail_sink": fail_sink, "terminal_id": terminal_id, "scope": "原HTTP/cwd/Manager准入、真实PTY重试和停止；不代表Gateway/Web或Windows"})


@pytest.mark.parametrize("lose_proof", [False, True], ids=["late-stop-proof", "missing-stop-proof"])
async def test_native_stop_receipt_settles_original_creation(
    terminal_service: TerminalService, lose_proof: bool,
) -> None:
    service = terminal_service
    terminal_id = f"term_{uuid4().hex}"
    (service.control / "mode").write_text("stop-receipt")
    if lose_proof:
        (service.control / "drop-stop-proof").touch()
    headers = service.headers
    async with httpx.AsyncClient(base_url=service.url, headers=headers, timeout=15, trust_env=False) as client:
        failed = await client.post("/api/terminals", json={
            "terminal_id": terminal_id, "workspace_id": service.workspace_id, "owner_revision": 7,
            "command": sys.executable, "args": ["-c", workload(service.control, ignore_sigterm=False)],
        })
        assert failed.status_code == 500, failed.text
        observed = await wait_observed(service.control)
        before, = [json.loads(line) for line in (service.control / "shutdown-observations.jsonl").read_text().splitlines()]
        assert before["pid"] == observed["root"]["pid"]
        original, = before["state"]["terminals"]
        assert original["terminal_id"] == terminal_id and original["os_pid"] == before["pid"]
        assert original["status"] == "created" and original["reconciliation_status"] == "unknown"
        response = await client.get(f"/api/terminals/{terminal_id}")
        assert response.status_code == 200, response.text
        snapshot = response.json()["data"]
        assert snapshot["os_pid"] == observed["root"]["pid"]
        assert snapshot["transport_owner_revision"] == 7
        assert snapshot["pty_worker_pid"] == (observed["supervisor"]["pid"] if lose_proof else None)
        assert snapshot["status"] == ("created" if lose_proof else "terminated")
        assert snapshot["reconciliation_status"] == ("unknown" if lose_proof else "verified")
        receipts_file = service.control / "stop-receipts.jsonl"
        assert receipts_file.is_file(), "真实进程树停止后必须交付绑定原生身份的正式结果"
        receipts, = [json.loads(line) for line in receipts_file.read_text().splitlines()]
        assert receipts["pid"] == observed["root"]["pid"] and receipts["cleanupResult"] == "terminated"
        async with asyncio.timeout(3):
            while any(is_executing(identity) for identity in observed.values()):
                await asyncio.sleep(0.02)
        if lose_proof:
            assert "creation_receipt" not in failed.json(), "监督器进程退出不能替代丢失的停止回执"
        else:
            assert failed.json()["creation_receipt"] == {
                "resource_id": terminal_id, "workspace_id": service.workspace_id, "owner_revision": 7,
                "outcome": "failed", "resource": snapshot,
            }
        record, = read_terminal_state(service.root / ".boxteam/terminal-manager/terminals.sqlite")["terminals"]
        assert all(snapshot[key] == value for key, value in record.items() if key != "buffer_dimensions")
        if lose_proof:
            stopped = await client.post(f"/api/terminals/{terminal_id}/kill", json={})
            assert stopped.status_code == 200, stopped.text
            assert stopped.json()["data"]["terminal"]["reconciliation_status"] == "verified"
        service.run.write_result("passed", {"lose_proof": lose_proof, "observed": observed,
                                           "before_shutdown": before, "receipt": receipts, "after": snapshot,
                                           "scope": "Linux真实HTTP/PTY与原生停止回执；不代native阻塞、冷接管、Windows或Gateway/Web"})
