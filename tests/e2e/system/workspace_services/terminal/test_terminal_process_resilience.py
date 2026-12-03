from __future__ import annotations

import asyncio
import json
import shlex
import signal
import sqlite3
import sys
import time
from pathlib import Path

import httpx
import psutil
import pytest
import websockets

from app.core.identifier import create_uuid_hex
from app.core.workspace_identity import load_or_create_workspace_id
from tests.harness.python.developer_tools_process import (
    start_developer_tools_plugin,
    stop_developer_tools_plugin,
)
from tests.harness.python.run_context import TestRunContext
from tests.support.ports import TestFilePorts
from tests.support.terminal_runtime.process_observation import (
    create_terminal_scenario_workspace,
    prepare_empty_terminal_e2e_workspace,
    process_exists,
    wait_process_gone,
)


async def _transport_grant(client: httpx.AsyncClient, terminal_id: str) -> str:
    response = await client.post(
        f"/api/terminals/{terminal_id}/transport-grant",
        json={"owner_revision": 1, "association": None},
    )
    response.raise_for_status()
    return response.json()["data"]["grant_token"]


def _direct_child_pids(pid: int) -> set[int]:
    return {child.pid for child in psutil.Process(pid).children(recursive=False)}


@pytest.fixture(scope="module")
def e2e_workspace_root_path() -> str:
    return prepare_empty_terminal_e2e_workspace(Path(__file__))


@pytest.fixture(scope="module")
def terminal_run_context() -> TestRunContext:
    # artifacts_dir 按当前 pytest 节点动态解析，可复用上下文且仍隔离每个用例的日志。
    return TestRunContext.from_test_file(Path(__file__))


async def _wait_for_output(
    websocket: websockets.ClientConnection,
    text: str,
) -> dict[str, object]:
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        raw = await asyncio.wait_for(
            websocket.recv(),
            timeout=max(deadline - time.monotonic(), 0.1),
        )
        message = json.loads(raw)
        if message.get("type") == "output" and text in str(message.get("data", "")):
            return message
    raise TimeoutError(f"未收到终端输出: {text}")


@pytest.mark.asyncio
async def test_utf8_output_replay_and_snapshot_respect_byte_limits(
    e2e_workspace_root_path: str,
    e2e_service_ports: TestFilePorts,
    terminal_run_context: TestRunContext,
    prepared_developer_tools_package: Path,
) -> None:
    backend_port = e2e_service_ports.port(88)
    workspace_root = create_terminal_scenario_workspace(
        e2e_workspace_root_path, "utf8_output"
    )
    workspace_id = load_or_create_workspace_id(Path(workspace_root))
    service = start_developer_tools_plugin(
        plugin_id="terminal", backend_port=backend_port,
        workspace_root=workspace_root,
        artifacts_dir=terminal_run_context.artifacts_dir,
        prepared_package_root=prepared_developer_tools_package,
    )
    try:
        async with httpx.AsyncClient(
            base_url=service.http_url,
            headers=service.headers,
            timeout=5,
        ) as client:
            response = await client.post(
                "/api/terminals",
                json={
                    "workspace_id": workspace_id,
                    "terminal_id": f"term_{create_uuid_hex()}",
                    "owner_revision": 1,
                    "cwd": workspace_root,
                    "command": sys.executable,
                    "args": ["-c", (
                        "import sys, time; "
                        "sys.stdout.write('中' * 100000 + '\\nUTF8_READY\\n'); "
                        "sys.stdout.flush(); time.sleep(30)"
                    )],
                },
            )
            response.raise_for_status()
            terminal_id = str(response.json()["data"]["terminal_id"])
            async with websockets.connect(
                service.websocket_url + f"?workspace_id={workspace_id}", additional_headers=service.headers
            ) as websocket:
                await websocket.send(json.dumps({
                    "type": "attach", "terminalId": terminal_id,
                    "grantToken": await _transport_grant(client, terminal_id),
                    "afterSequence": 0,
                }))
                attached = json.loads(await asyncio.wait_for(websocket.recv(), timeout=5))
                assert attached["type"] == "attached"
                assert attached["replayMode"] == "incremental"
                output = ""
                deadline = time.monotonic() + 5
                while "UTF8_READY\r\n" not in output:
                    message = json.loads(await asyncio.wait_for(
                        websocket.recv(), timeout=max(deadline - time.monotonic(), 0.01),
                    ))
                    assert message["type"] == "output", message
                    chunk = str(message["data"])
                    assert len(chunk.encode("utf-8")) <= 64 * 1024
                    output += chunk
                    await websocket.send(json.dumps({"type": "ack", "sequence": message["sequence"]}))
                assert output == "中" * 100000 + "\r\nUTF8_READY\r\n"

            snapshot_response = await client.get(f"/api/terminals/{terminal_id}")
            snapshot_response.raise_for_status()
            snapshot = snapshot_response.json()["data"]
            assert snapshot["status"] == "running"
            tail = str(snapshot["buffer"])
            assert len(tail.encode("utf-8")) <= 256 * 1024
            assert "\ufffd" not in tail
            assert output.endswith(tail)
            assert tail.endswith("\r\nUTF8_READY\r\n")
            (await client.delete(f"/api/terminals/{terminal_id}")).raise_for_status()
    finally:
        stop_developer_tools_plugin(service)


@pytest.mark.asyncio
async def test_pty_worker_crash_is_isolated_and_shell_is_reaped(
    e2e_workspace_root_path: str,
    e2e_service_ports: TestFilePorts,
    terminal_run_context: TestRunContext,
    prepared_developer_tools_package: Path,
) -> None:
    backend_port = e2e_service_ports.port(74)
    workspace_root = create_terminal_scenario_workspace(
        e2e_workspace_root_path, "worker_isolation"
    )
    workspace_id = load_or_create_workspace_id(Path(workspace_root))
    service = start_developer_tools_plugin(
        plugin_id="terminal", backend_port=backend_port,
        workspace_root=workspace_root,
        artifacts_dir=terminal_run_context.artifacts_dir,
        prepared_package_root=prepared_developer_tools_package,
    )
    try:
        async with httpx.AsyncClient(
            base_url=service.http_url,
            headers=service.headers,
            timeout=5,
        ) as client:
            response = await client.post(
                "/api/terminals",
                json={
                    "workspace_id": workspace_id,
                    "terminal_id": f"term_{create_uuid_hex()}",
                    "owner_revision": 1,
                    "title": "worker isolation",
                    "cwd": str(Path(workspace_root).resolve()),
                },
            )
            response.raise_for_status()
            terminal = response.json()["data"]
            terminal_id = str(terminal["terminal_id"])
            shell_pid = int(terminal["os_pid"])
            worker_pid = int(terminal["pty_worker_pid"])
            assert worker_pid not in {service.process.pid, shell_pid}
            survivor_response = await client.post(
                "/api/terminals",
                json={
                    "workspace_id": workspace_id,
                    "terminal_id": f"term_{create_uuid_hex()}",
                    "owner_revision": 1,
                    "title": "worker isolation survivor",
                    "cwd": str(Path(workspace_root).resolve()),
                },
            )
            survivor_response.raise_for_status()
            survivor_id = str(survivor_response.json()["data"]["terminal_id"])

            psutil.Process(worker_pid).kill()
            deadline = time.monotonic() + 5
            snapshot: dict[str, object] | None = None
            while time.monotonic() < deadline:
                candidate = (await client.get(f"/api/terminals/{terminal_id}")).json()[
                    "data"
                ]
                if candidate["status"] == "exited":
                    snapshot = candidate
                    break
                await asyncio.sleep(0.05)

            assert snapshot is not None
            assert snapshot["release_reason"] == "pty_worker_exit"
            wait_process_gone(shell_pid)
            assert not process_exists(worker_pid)

            health = await client.get("/health")
            health.raise_for_status()
            assert health.json()["ok"] is True
            survivor = (await client.get(f"/api/terminals/{survivor_id}")).json()[
                "data"
            ]
            assert survivor["status"] == "running"
            (await client.delete(f"/api/terminals/{survivor_id}")).raise_for_status()
    finally:
        stop_developer_tools_plugin(service)


@pytest.mark.asyncio
async def test_failed_terminal_start_rolls_back_session_and_worker(
    e2e_workspace_root_path: str,
    e2e_service_ports: TestFilePorts,
    terminal_run_context: TestRunContext,
    prepared_developer_tools_package: Path,
) -> None:
    backend_port = e2e_service_ports.port(78)
    workspace_root = create_terminal_scenario_workspace(
        e2e_workspace_root_path, "failed_start"
    )
    workspace_id = load_or_create_workspace_id(Path(workspace_root))
    service = start_developer_tools_plugin(
        plugin_id="terminal", backend_port=backend_port,
        workspace_root=workspace_root,
        artifacts_dir=terminal_run_context.artifacts_dir,
        prepared_package_root=prepared_developer_tools_package,
    )
    try:
        initial_children = _direct_child_pids(service.process.pid)
        async with httpx.AsyncClient(
            base_url=service.http_url,
            headers=service.headers,
            timeout=5,
        ) as client:
            response = await client.post(
                "/api/terminals",
                json={
                    "workspace_id": workspace_id,
                    "terminal_id": f"term_{create_uuid_hex()}",
                    "owner_revision": 1,
                    "title": "failed start",
                    "cwd": str(Path(workspace_root).resolve()),
                    "command": f"boxteam-missing-shell-{create_uuid_hex()}",
                    "args": [],
                },
            )
            assert response.status_code == 500
            assert "隔离 PTY Worker 错误" in response.json()["error"]

            terminals = (await client.get("/api/terminals")).json()["data"]
            assert terminals == []
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                if _direct_child_pids(service.process.pid) == initial_children:
                    break
                await asyncio.sleep(0.05)
            assert _direct_child_pids(service.process.pid) == initial_children
            (await client.get("/health")).raise_for_status()
    finally:
        stop_developer_tools_plugin(service)


@pytest.mark.asyncio
async def test_websocket_attach_messages_are_processed_in_order(
    e2e_workspace_root_path: str,
    e2e_service_ports: TestFilePorts,
    terminal_run_context: TestRunContext,
    prepared_developer_tools_package: Path,
) -> None:
    backend_port = e2e_service_ports.port(80)
    workspace_root = create_terminal_scenario_workspace(
        e2e_workspace_root_path, "ordered_attach"
    )
    workspace_id = load_or_create_workspace_id(Path(workspace_root))
    service = start_developer_tools_plugin(
        plugin_id="terminal", backend_port=backend_port,
        workspace_root=workspace_root,
        artifacts_dir=terminal_run_context.artifacts_dir,
        prepared_package_root=prepared_developer_tools_package,
    )
    try:
        async with httpx.AsyncClient(
            base_url=service.http_url,
            headers=service.headers,
            timeout=5,
        ) as client:
            terminal_ids = []
            for title in ("attach A", "attach B"):
                response = await client.post(
                    "/api/terminals",
                    json={
                        "workspace_id": workspace_id,
                        "terminal_id": f"term_{create_uuid_hex()}",
                        "owner_revision": 1,
                        "title": title,
                        "cwd": str(Path(workspace_root).resolve()),
                    },
                )
                response.raise_for_status()
                terminal_ids.append(str(response.json()["data"]["terminal_id"]))

            async with websockets.connect(
                service.websocket_url + f"?workspace_id={workspace_id}", additional_headers=service.headers
            ) as websocket:
                for terminal_id in terminal_ids:
                    await websocket.send(
                        json.dumps(
                            {
                                "type": "attach",
                                "terminalId": terminal_id,
                                "grantToken": await _transport_grant(
                                    client, terminal_id
                                ),
                                "cols": 80,
                                "rows": 24,
                            }
                        )
                    )
                deadline = time.monotonic() + 5
                attached_ids = []
                while time.monotonic() < deadline and len(attached_ids) < 2:
                    message = json.loads(
                        await asyncio.wait_for(websocket.recv(), timeout=1)
                    )
                    if message.get("type") == "attached":
                        attached_ids.append(str(message["terminalId"]))
                assert attached_ids == terminal_ids

                first = (await client.get(f"/api/terminals/{terminal_ids[0]}")).json()[
                    "data"
                ]
                second = (await client.get(f"/api/terminals/{terminal_ids[1]}")).json()[
                    "data"
                ]
                assert first["client_count"] == 0
                assert second["client_count"] == 1

            for terminal_id in terminal_ids:
                (
                    await client.delete(f"/api/terminals/{terminal_id}")
                ).raise_for_status()
    finally:
        stop_developer_tools_plugin(service)


@pytest.mark.asyncio
async def test_websocket_reconnect_replays_only_unacknowledged_output(
    e2e_workspace_root_path: str,
    e2e_service_ports: TestFilePorts,
    terminal_run_context: TestRunContext,
    prepared_developer_tools_package: Path,
) -> None:
    backend_port = e2e_service_ports.port(76)
    workspace_root = create_terminal_scenario_workspace(
        e2e_workspace_root_path, "websocket_reconnect"
    )
    workspace_id = load_or_create_workspace_id(Path(workspace_root))
    service = start_developer_tools_plugin(
        plugin_id="terminal", backend_port=backend_port,
        workspace_root=workspace_root,
        artifacts_dir=terminal_run_context.artifacts_dir,
        prepared_package_root=prepared_developer_tools_package,
    )
    try:
        async with httpx.AsyncClient(
            base_url=service.http_url,
            headers=service.headers,
            timeout=5,
        ) as client:
            response = await client.post(
                "/api/terminals",
                json={
                    "workspace_id": workspace_id,
                    "terminal_id": f"term_{create_uuid_hex()}",
                    "owner_revision": 1,
                    "title": "websocket reconnect",
                    "cwd": str(Path(workspace_root).resolve()),
                },
            )
            response.raise_for_status()
            terminal = response.json()["data"]
            terminal_id = str(terminal["terminal_id"])
            initial_sequence = int(terminal["sequence"])
            websocket_url = service.websocket_url + f"?workspace_id={workspace_id}"

            async with websockets.connect(websocket_url, additional_headers=service.headers) as websocket:
                await websocket.send(
                    json.dumps(
                        {
                            "type": "attach",
                            "terminalId": terminal_id,
                            "grantToken": await _transport_grant(client, terminal_id),
                            "afterSequence": initial_sequence,
                        }
                    )
                )
                attached = json.loads(await websocket.recv())
                assert attached["type"] == "attached"
                assert attached["replayMode"] == "incremental"

                await websocket.send(
                    json.dumps({"type": "input", "data": "printf 'RECONNECT_ONE\\n'\r"})
                )
                first_output = await _wait_for_output(websocket, "RECONNECT_ONE")
                acknowledged_sequence = int(first_output["sequence"])
                await websocket.send(
                    json.dumps({"type": "ack", "sequence": acknowledged_sequence})
                )

            write_response = await client.post(
                f"/api/terminals/{terminal_id}/write",
                json={"data": "printf 'RECONNECT_TWO\\n'\r", "source": "agent"},
            )
            write_response.raise_for_status()
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                snapshot = (await client.get(f"/api/terminals/{terminal_id}")).json()[
                    "data"
                ]
                if "RECONNECT_TWO" in str(snapshot["buffer"]):
                    break
                await asyncio.sleep(0.05)
            else:
                raise TimeoutError("断线期间的终端输出未写入缓冲")

            async with websockets.connect(websocket_url, additional_headers=service.headers) as websocket:
                await websocket.send(
                    json.dumps(
                        {
                            "type": "attach",
                            "terminalId": terminal_id,
                            "grantToken": await _transport_grant(client, terminal_id),
                            "afterSequence": acknowledged_sequence,
                        }
                    )
                )
                attached = json.loads(await websocket.recv())
                assert attached["type"] == "attached"
                assert attached["replayMode"] == "incremental"
                replayed = await _wait_for_output(websocket, "RECONNECT_TWO")
                assert int(replayed["sequence"]) > acknowledged_sequence

            delete_response = await client.delete(f"/api/terminals/{terminal_id}")
            delete_response.raise_for_status()
    finally:
        stop_developer_tools_plugin(service)


@pytest.mark.asyncio
@pytest.mark.skipif(
    sys.platform != "linux", reason="孤儿进程树清理断言仅覆盖当前 Linux 环境"
)
async def test_manager_sigkill_reaps_terminal_and_term_resistant_descendant(
    e2e_workspace_root_path: str,
    e2e_service_ports: TestFilePorts,
    terminal_run_context: TestRunContext,
    prepared_developer_tools_package: Path,
) -> None:
    backend_port = e2e_service_ports.port(82)
    workspace_root = create_terminal_scenario_workspace(
        e2e_workspace_root_path, "manager_sigkill"
    )
    workspace_id = load_or_create_workspace_id(Path(workspace_root))
    service = start_developer_tools_plugin(
        plugin_id="terminal", backend_port=backend_port,
        workspace_root=workspace_root,
        artifacts_dir=terminal_run_context.artifacts_dir,
        prepared_package_root=prepared_developer_tools_package,
    )
    worker_pid = 0
    shell_pid = 0
    descendant_pid = 0
    try:
        async with httpx.AsyncClient(
            base_url=service.http_url,
            headers=service.headers,
            timeout=5,
        ) as client:
            response = await client.post(
                "/api/terminals",
                json={
                    "workspace_id": workspace_id,
                    "terminal_id": f"term_{create_uuid_hex()}",
                    "owner_revision": 1,
                    "title": "manager sigkill",
                    "cwd": str(Path(workspace_root).resolve()),
                },
            )
            response.raise_for_status()
            terminal = response.json()["data"]
            terminal_id = str(terminal["terminal_id"])
            worker_pid = int(terminal["pty_worker_pid"])
            shell_pid = int(terminal["os_pid"])

            command = (
                "sh -c 'trap \"\" TERM HUP INT; while :; do sleep 1; done' "
                "& printf '__CHILD_PID__:%s\\n' \"$!\"\r"
            )
            write_response = await client.post(
                f"/api/terminals/{terminal_id}/write",
                json={"data": command, "source": "agent"},
            )
            write_response.raise_for_status()
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                snapshot = (await client.get(f"/api/terminals/{terminal_id}")).json()[
                    "data"
                ]
                marker = "__CHILD_PID__:"
                buffer = str(snapshot["buffer"])
                marker_index = buffer.rfind(marker)
                if marker_index >= 0:
                    pid_text = buffer[marker_index + len(marker) :].splitlines()[0]
                    if pid_text.strip().isdigit():
                        descendant_pid = int(pid_text.strip())
                        break
                await asyncio.sleep(0.05)
            assert descendant_pid > 0
            assert process_exists(descendant_pid)

        service.process.kill()
        service.process.wait(timeout=5)
        wait_process_gone(worker_pid)
        wait_process_gone(shell_pid)
        wait_process_gone(descendant_pid)
    finally:
        stop_developer_tools_plugin(service)


@pytest.mark.asyncio
async def test_concurrent_kill_and_delete_share_one_release(
    e2e_workspace_root_path: str,
    e2e_service_ports: TestFilePorts,
    terminal_run_context: TestRunContext,
    prepared_developer_tools_package: Path,
) -> None:
    backend_port = e2e_service_ports.port(84)
    workspace_root = create_terminal_scenario_workspace(
        e2e_workspace_root_path, "concurrent_release"
    )
    workspace_id = load_or_create_workspace_id(Path(workspace_root))
    service = start_developer_tools_plugin(
        plugin_id="terminal", backend_port=backend_port,
        workspace_root=workspace_root,
        artifacts_dir=terminal_run_context.artifacts_dir,
        prepared_package_root=prepared_developer_tools_package,
    )
    try:
        async with httpx.AsyncClient(
            base_url=service.http_url,
            headers=service.headers,
            timeout=10,
        ) as client:
            response = await client.post(
                "/api/terminals",
                json={
                    "workspace_id": workspace_id,
                    "terminal_id": f"term_{create_uuid_hex()}",
                    "owner_revision": 1,
                    "title": "concurrent release",
                    "cwd": str(Path(workspace_root).resolve()),
                },
            )
            response.raise_for_status()
            terminal = response.json()["data"]
            terminal_id = str(terminal["terminal_id"])
            shell_pid = int(terminal["os_pid"])

            kill_response, delete_response = await asyncio.gather(
                client.post(f"/api/terminals/{terminal_id}/kill"),
                client.delete(f"/api/terminals/{terminal_id}"),
            )
            kill_response.raise_for_status()
            delete_response.raise_for_status()
            snapshot = (await client.get(f"/api/terminals/{terminal_id}")).json()[
                "data"
            ]
            assert snapshot["status"] == "deleted"
            wait_process_gone(shell_pid)
            (await client.get("/health")).raise_for_status()
    finally:
        stop_developer_tools_plugin(service)


@pytest.mark.asyncio
@pytest.mark.skipif(
    sys.platform != "linux", reason="PTY session 后代清理断言仅覆盖当前 Linux 环境"
)
async def test_normal_shell_exit_reaps_term_resistant_descendant(
    e2e_workspace_root_path: str,
    e2e_service_ports: TestFilePorts,
    terminal_run_context: TestRunContext,
    prepared_developer_tools_package: Path,
) -> None:
    backend_port = e2e_service_ports.port(86)
    workspace_root = create_terminal_scenario_workspace(
        e2e_workspace_root_path, "normal_exit_cleanup"
    )
    workspace_id = load_or_create_workspace_id(Path(workspace_root))
    service = start_developer_tools_plugin(
        plugin_id="terminal", backend_port=backend_port,
        workspace_root=workspace_root,
        artifacts_dir=terminal_run_context.artifacts_dir,
        prepared_package_root=prepared_developer_tools_package,
    )
    try:
        async with httpx.AsyncClient(
            base_url=service.http_url,
            headers=service.headers,
            timeout=10,
        ) as client:
            response = await client.post(
                "/api/terminals",
                json={
                    "workspace_id": workspace_id,
                    "terminal_id": f"term_{create_uuid_hex()}",
                    "owner_revision": 1,
                    "title": "normal exit cleanup",
                    "cwd": str(Path(workspace_root).resolve()),
                },
            )
            response.raise_for_status()
            terminal = response.json()["data"]
            terminal_id = str(terminal["terminal_id"])
            worker_pid = int(terminal["pty_worker_pid"])
            command = (
                "sh -c 'trap \"\" TERM HUP INT; while :; do sleep 1; done' "
                "& printf '__CHILD_PID__:%s\\n' \"$!\"; exit\r"
            )
            (
                await client.post(
                    f"/api/terminals/{terminal_id}/write",
                    json={"data": command, "source": "agent"},
                )
            ).raise_for_status()

            descendant_pid = 0
            deadline = time.monotonic() + 8
            while time.monotonic() < deadline:
                snapshot = (await client.get(f"/api/terminals/{terminal_id}")).json()[
                    "data"
                ]
                marker = "__CHILD_PID__:"
                buffer = str(snapshot["buffer"])
                marker_index = buffer.rfind(marker)
                if marker_index >= 0:
                    pid_text = buffer[marker_index + len(marker) :].splitlines()[0]
                    if pid_text.strip().isdigit():
                        descendant_pid = int(pid_text.strip())
                if snapshot["status"] == "exited" and descendant_pid > 0:
                    break
                await asyncio.sleep(0.05)
            assert snapshot["status"] == "exited"
            assert descendant_pid > 0
            wait_process_gone(descendant_pid)
            wait_process_gone(worker_pid)
    finally:
        stop_developer_tools_plugin(service)


@pytest.mark.asyncio
@pytest.mark.skipif(
    sys.platform != "linux", reason="PTY ready 前后代清理断言仅覆盖当前 Linux 环境"
)
async def test_pre_ready_exit_reaps_term_resistant_descendant(
    e2e_workspace_root_path: str,
    e2e_service_ports: TestFilePorts,
    terminal_run_context: TestRunContext,
    prepared_developer_tools_package: Path,
) -> None:
    backend_port = e2e_service_ports.port(88)
    workspace_root = create_terminal_scenario_workspace(
        e2e_workspace_root_path, "pre_ready_cleanup"
    )
    child_pid_file = Path(workspace_root) / "pre-ready-child.pid"
    workspace_id = load_or_create_workspace_id(Path(workspace_root))
    service = start_developer_tools_plugin(
        plugin_id="terminal", backend_port=backend_port,
        workspace_root=workspace_root,
        artifacts_dir=terminal_run_context.artifacts_dir,
        prepared_package_root=prepared_developer_tools_package,
    )
    try:
        async with httpx.AsyncClient(
            base_url=service.http_url,
            headers=service.headers,
            timeout=10,
        ) as client:
            command = (
                "sh -c 'trap \"\" TERM HUP INT; while :; do sleep 1; done' & "
                f"printf '%s' \"$!\" > {shlex.quote(str(child_pid_file))}; exit 0"
            )
            response = await client.post(
                "/api/terminals",
                json={
                    "workspace_id": workspace_id,
                    "terminal_id": f"term_{create_uuid_hex()}",
                    "owner_revision": 1,
                    "title": "pre-ready cleanup",
                    "cwd": str(Path(workspace_root).resolve()),
                    "command": "/bin/sh",
                    "args": ["-c", command],
                },
            )
            assert response.status_code == 500
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline and not child_pid_file.exists():
                await asyncio.sleep(0.05)
            descendant_pid = int(child_pid_file.read_text(encoding="utf-8"))
            wait_process_gone(descendant_pid)
            assert (await client.get("/api/terminals")).json()["data"] == []
    finally:
        stop_developer_tools_plugin(service)


@pytest.mark.asyncio
async def test_shutdown_persist_failure_allows_explicit_retry(
    e2e_workspace_root_path: str,
    e2e_service_ports: TestFilePorts,
    terminal_run_context: TestRunContext,
    prepared_developer_tools_package: Path,
) -> None:
    backend_port = e2e_service_ports.port(90)
    workspace_root = create_terminal_scenario_workspace(e2e_workspace_root_path, "shutdown_failure")
    service = start_developer_tools_plugin(
        plugin_id="terminal", backend_port=backend_port, workspace_root=workspace_root, artifacts_dir=terminal_run_context.artifacts_dir,
        prepared_package_root=prepared_developer_tools_package,
    )
    state_file = Path(workspace_root) / ".boxteam/terminal-manager/terminals.sqlite"
    with sqlite3.connect(state_file) as connection:
        connection.execute("CREATE TRIGGER fail_shutdown BEFORE UPDATE ON terminal_state BEGIN SELECT RAISE(ABORT, 'shutdown-save-failure'); END")
    try:
        service.process.send_signal(signal.SIGTERM)
        async with asyncio.timeout(8):
            while True:
                diagnostics = "\n".join(file.read_text() for file in terminal_run_context.artifacts_dir.glob("terminal-plugin-*.stderr.log"))
                if "关闭失败，保留原任务与 HTTP 管理入口" in diagnostics:
                    break
                assert service.process.poll() is None
                await asyncio.sleep(0.02)
        assert "stage=事务写入" in diagnostics and "shutdown-save-failure" in diagnostics
        async with httpx.AsyncClient(base_url=service.http_url, headers=service.headers, timeout=5) as client:
            response = await client.get("/api/terminals")
            assert response.status_code == 200 and response.json()["data"] == []
        with sqlite3.connect(state_file) as connection:
            connection.execute("DROP TRIGGER fail_shutdown")
        service.process.send_signal(signal.SIGTERM)
        assert await asyncio.to_thread(service.process.wait, timeout=8) == 128 + signal.SIGTERM
    finally:
        with sqlite3.connect(state_file) as connection:
            connection.execute("DROP TRIGGER IF EXISTS fail_shutdown")
        stop_developer_tools_plugin(service)
