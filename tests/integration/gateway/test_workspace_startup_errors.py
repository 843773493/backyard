"""通过真实 Gateway 注册与重启核验工作区启动失败的公开诊断。"""

from __future__ import annotations

import json
import os
import re
import sqlite3
from collections import Counter
from contextlib import ExitStack, closing
from errno import EEXIST
from math import ceil
from pathlib import Path

import httpx
import pytest
from backyard_plugin_sdk.logging_contract import load_runtime_log_contract

from app.core.workspace_identity import read_workspace_id
from app.gateway.credentials import FederationCredentialStore
from tests.harness.python.run_context import TestRunContext
from tests.support.ports import integration_ports_for_file
from tests.support.processes.gateway import (
    LOCAL_TOKEN_HEADERS,
    close_gateway_process,
    reset_gateway_persistent_state,
    start_gateway_process,
)
from tests.support.processes.workspace import (
    close_backend_process,
    start_backend_process,
)


@pytest.fixture
def denied_workspace_roots(integration_workspace_root_path: str):
    root = Path(integration_workspace_root_path)
    cases = []
    with ExitStack() as permissions:
        for scope in ("workspace", "metadata"):
            workspace = root / f"denied-{scope}"
            workspace.mkdir()
            denied = workspace if scope == "workspace" else workspace / ".bkyd"
            if scope == "metadata":
                denied.mkdir()
            permissions.callback(denied.chmod, denied.stat().st_mode)
            denied.chmod(0o500)
            if os.access(denied, os.W_OK):
                pytest.skip("当前平台或用户不支持真实目录写权限拒绝")
            cases.append((scope, workspace))
        yield cases


@pytest.mark.asyncio
async def test_managed_startup_access_failure_keeps_root_out_of_public_and_persisted_errors(
    request: pytest.FixtureRequest,
    integration_workspace_root_path: str,
    denied_workspace_roots: list[tuple[str, Path]],
) -> None:
    context = TestRunContext.from_test_file(Path(__file__)).prepare()
    primary = Path(integration_workspace_root_path)
    reset_gateway_persistent_state(workspace_root=primary)
    ports = integration_ports_for_file(Path(request.node.fspath))
    evidence = {}
    state_path = context.backyard_home / "state/gateway/gateway.sqlite"

    def persisted_state() -> dict[str, object]:
        with closing(sqlite3.connect(f"{state_path.as_uri()}?mode=ro", uri=True)) as connection:
            rows = connection.execute(
                "SELECT gateway_id, workspace_id, payload_json FROM gateway_workspace_registry "
                "ORDER BY gateway_id, workspace_id",
            ).fetchall()
            metadata, = connection.execute(
                "SELECT payload_json FROM gateway_config WHERE config_key='workspace_registry_meta'",
            ).fetchone()
        return {
            "targets": [(gateway_id, workspace_id, json.loads(payload)["root_path"])
                        for gateway_id, workspace_id, payload in rows],
            "managed_backends": json.loads(metadata)["managed_backends"],
        }

    async def inspect_public_errors(client: httpx.AsyncClient, stage: str) -> None:
        for check_health in (False, True):
            response = await client.get("/api/gateway/workspaces", params={"check_health": check_health})
            assert response.status_code == 200, response.text
            body = response.json()
            assert body["request_id"] == response.headers["X-Request-ID"]
            assert {(item["gateway_id"], item["workspace_id"]) for item in body["data"]["items"]} == expected_owners
            for _, workspace in denied_workspace_roots:
                assert str(workspace) not in response.text
                assert not (workspace / ".bkyd/workspace-identity.json").exists()
            evidence[f"{stage}-{check_health}"] = body
        # 身份准备失败发生于 target/Backend owner 登记前，不能留下半登记事实。
        actual_registry = persisted_state()
        assert actual_registry == initial_registry
        evidence[f"registry-{stage}"] = actual_registry

    with ExitStack() as processes:
        backend = start_backend_process(
            workspace_root=str(primary), port=ports.port(0), log_name="primary-backend",
        )
        processes.callback(close_backend_process, backend)

        def start_gateway():
            gateway = start_gateway_process(
                workspace_root=primary, default_backend_url=f"http://127.0.0.1:{backend.port}",
                port=ports.port(1), artifacts_dir=context.artifacts_dir,
            )
            processes.callback(close_gateway_process, gateway)
            return gateway

        gateway = start_gateway()
        credential = FederationCredentialStore(storage_path=state_path.parent / "credentials/federation.json").issue(
            connection_id="rgw_test_directory_permission", peer_gateway_id="gateway_test_directory_permission",
            issued_via_ssh_pairing=True,
        )
        async with httpx.AsyncClient(
            base_url=f"http://127.0.0.1:{gateway.port}", headers=LOCAL_TOKEN_HEADERS, timeout=60,
        ) as client:
            initial_response = await client.get("/api/gateway/workspaces")
            assert initial_response.status_code == 200, initial_response.text
            expected_owners = {(item["gateway_id"], item["workspace_id"])
                               for item in initial_response.json()["data"]["items"]}
            initial_registry = persisted_state()
            evidence["initial_registry"] = initial_registry
            for scope, workspace in denied_workspace_roots:
                for route, endpoint, headers in (
                    ("local", "/api/gateway/managed-workspaces", LOCAL_TOKEN_HEADERS),
                    ("federation", "/api/gateway/federation/managed-workspaces",
                     {"X-Local-Token": "", "X-Backyard-Federation-Token": credential.token}),
                ):
                    managed_create = await client.post(endpoint, json={"root_path": str(workspace)}, headers=headers)
                    assert managed_create.status_code == 422, managed_create.text
                    managed_body = managed_create.json()
                    assert managed_body["detail"]["code"] == "workspace_directory_access_denied"
                    assert str(workspace) in managed_body["detail"]["message"]
                    assert "写入 .bkyd" in managed_body["detail"]["message"]
                    assert managed_body["request_id"] == managed_create.headers["X-Request-ID"]
                    assert "Traceback" not in managed_create.text
                    evidence[f"managed-create-{scope}-{route}"] = managed_body
                response = await client.post(
                    "/api/gateway/workspaces/local", json={"root_path": str(workspace), "name": scope},
                )
                assert response.status_code == 500, response.text
                assert response.json()["request_id"] == response.headers["X-Request-ID"]
                assert str(workspace) not in response.text
                evidence[f"register-{scope}"] = {"status": response.status_code, "body": response.json()}
            await inspect_public_errors(client, "registered")

        close_gateway_process(gateway)
        gateway = start_gateway()
        async with httpx.AsyncClient(
            base_url=f"http://127.0.0.1:{gateway.port}", headers=LOCAL_TOKEN_HEADERS, timeout=60,
        ) as client:
            await inspect_public_errors(client, "restarted")

        logs = (context.artifacts_dir / "gateway.stderr.log").read_text()
        entries = re.split(r"(?m)(?=^\d{4}-\d{2}-\d{2}T)", logs)
        for scope, workspace in denied_workspace_roots:
            request_id = evidence[f"register-{scope}"]["body"]["request_id"]
            assert any(
                f'request_id="{request_id}"' in entry and str(workspace) in entry
                and "Workspace backend UUID CLI" in entry and "PermissionError" in entry
                for entry in entries
            ), "真实权限错误及位置只保留在同一请求的 Gateway 自有诊断日志"
        (context.artifacts_dir / "managed-startup-access-errors.json").write_text(
            json.dumps(evidence, ensure_ascii=False, indent=2) + "\n", encoding="utf-8",
        )


@pytest.mark.asyncio
async def test_managed_process_failure_stays_explicit_without_persisting_native_location(
    request: pytest.FixtureRequest, integration_workspace_root_path: str,
) -> None:
    context = TestRunContext.from_test_file(Path(__file__)).prepare()
    primary = Path(integration_workspace_root_path)
    reset_gateway_persistent_state(workspace_root=primary)
    ports = integration_ports_for_file(Path(request.node.fspath))
    workspace = primary / "managed-backend-log-failure"
    workspace.mkdir()
    gateway_root = context.backyard_home / "state/gateway"
    log_contract = load_runtime_log_contract()
    log_root = log_contract.path_for(log_contract.root_for(context.backyard_home), "backend", 1).parent
    native_location = str(log_root)
    evidence = {}
    with ExitStack() as processes:
        backend = start_backend_process(workspace_root=str(primary), port=ports.port(0), log_name="primary-backend")
        processes.callback(close_backend_process, backend)

        def start_gateway():
            gateway = start_gateway_process(
                workspace_root=primary, default_backend_url=f"http://127.0.0.1:{backend.port}",
                port=ports.port(1), artifacts_dir=context.artifacts_dir,
            )
            processes.callback(close_gateway_process, gateway)
            return gateway

        gateway = start_gateway()
        # 主工作区使用附加 Backend；仅让新受管 Backend 的日志目录创建失败。
        log_root.parent.mkdir(parents=True, exist_ok=True)
        with log_root.open("x", encoding="utf-8") as blocker:
            blocker.write("not a directory")
        for stage in ("registered", "restarted"):
            if stage == "restarted":
                # 启动故障已记录。恢复诊断读取已持久化的状态，撤掉注入以隔离启动时的日志维护。
                assert log_root.read_text() == "not a directory"
                log_root.unlink()
                close_gateway_process(gateway)
                gateway = start_gateway()
            async with httpx.AsyncClient(
                base_url=f"http://127.0.0.1:{gateway.port}", headers=LOCAL_TOKEN_HEADERS, timeout=60,
            ) as client:
                if stage == "registered":
                    response = await client.post("/api/gateway/workspaces/local", json={"root_path": str(workspace)})
                    assert response.status_code == 500, response.text
                    assert response.json()["request_id"] == response.headers["X-Request-ID"]
                    assert native_location not in response.text
                    evidence["registration"] = response.json()
                workspace_id = read_workspace_id(workspace)
                for check_health in (False, True):
                    response = await client.get("/api/gateway/workspaces", params={"check_health": check_health})
                    assert response.status_code == 200, response.text
                    body = response.json()
                    assert body["request_id"] == response.headers["X-Request-ID"]
                    assert native_location not in response.text
                    assert str(workspace) not in response.text
                    item = next(item for item in body["data"]["items"] if item["workspace_id"] == workspace_id)
                    assert item["gateway_id"] == body["data"]["active_workspace"]["gateway_id"]
                    assert item["status"] == "offline"
                    assert item["connection_error"]
                    assert item["services"]["workspace_api"]["status"] == "offline"
                    if stage == "registered" and not check_health:
                        assert re.fullmatch(
                            r"Backend 启动失败: owner=backend_owner_[0-9a-f]+"
                            rf": stage=backend_start, error=FileExistsError, errno={EEXIST}, "
                            rf"reason=\[Errno {EEXIST}\] 进程日志访问失败: log=local-backend-\d+\.log, "
                            r"stage=create_directory, error_type=FileExistsError",
                            item["connection_error"],
                        )
                    evidence[f"{stage}-{check_health}"] = item
            with closing(sqlite3.connect(f"{(gateway_root / 'gateway.sqlite').as_uri()}?mode=ro", uri=True)) as connection:
                row, = connection.execute(
                    "SELECT payload_json FROM gateway_workspace_registry WHERE gateway_id=? AND workspace_id=?",
                    (item["gateway_id"], workspace_id),
                ).fetchone()
            record = json.loads(row)
            assert record["gateway_id"] == item["gateway_id"]
            assert record["workspace_id"] == workspace_id
            assert record["root_path"] == str(workspace)
            assert record["connection_error"]
            assert native_location not in record["connection_error"]
            evidence[f"persisted-{stage}"] = record["connection_error"]
        logs = (context.artifacts_dir / "gateway.stderr.log").read_text()
        assert native_location in logs
        assert "FileExistsError" in logs
        assert "stage=create_directory" in logs
        (context.artifacts_dir / "managed-backend-log-errors.json").write_text(
            json.dumps(evidence, ensure_ascii=False, indent=2) + "\n", encoding="utf-8",
        )


def startup_readiness_test_app():
    """真实 Gateway 的测试入口，只推迟受管进程的准入证明。"""
    import asyncio

    from app.gateway.main import app
    from app.gateway.runtime import local_workspace

    gate = Path(os.environ["BACKYARD_TEST_WORKSPACE_STARTUP_GATE"])
    verify = local_workspace.verify_managed_backend_group

    async def wait_then_verify(*args, **kwargs):
        gate.with_suffix(".entered").touch()
        async with asyncio.timeout(90):
            while not gate.is_file():
                await asyncio.sleep(0.05)
        if gate.read_text(encoding="utf-8") == "fail":
            raise RuntimeError("测试受管 Backend 准入证明失败")
        return await verify(*args, **kwargs)

    local_workspace.verify_managed_backend_group = wait_then_verify
    return app


@pytest.mark.asyncio
async def test_directory_and_ready_workspace_are_available_during_slow_startup(
    request: pytest.FixtureRequest, integration_workspace_root_path: str,
) -> None:
    import asyncio
    import time

    from websockets.asyncio.client import connect

    context = TestRunContext.from_test_file(Path(__file__)).prepare()
    primary = Path(integration_workspace_root_path)
    reset_gateway_persistent_state(workspace_root=primary)
    ports = integration_ports_for_file(Path(request.node.fspath))
    managed = primary / "slow-managed-member"
    managed.mkdir()
    gate = context.artifacts_dir / "workspace-startup-gate"
    timings: dict[str, object] = {}

    with ExitStack() as processes:
        backend = start_backend_process(workspace_root=str(primary), port=ports.port(0), log_name="ready-backend")
        processes.callback(close_backend_process, backend)

        def start_gateway(*, delayed: bool = False):
            options = {
                "asgi_app": f"{__name__}:startup_readiness_test_app",
                "extra_env": {"BACKYARD_TEST_WORKSPACE_STARTUP_GATE": str(gate)},
            } if delayed else {}
            gateway = start_gateway_process(
                workspace_root=primary, default_backend_url=f"http://127.0.0.1:{backend.port}",
                port=ports.port(1), artifacts_dir=context.artifacts_dir, **options,
            )
            processes.callback(close_gateway_process, gateway)
            return gateway

        gateway = await asyncio.to_thread(start_gateway)
        base_url = f"http://127.0.0.1:{gateway.port}"
        async with httpx.AsyncClient(base_url=base_url, headers=LOCAL_TOKEN_HEADERS, timeout=15, trust_env=False) as client:
            request_paths: Counter[str] = Counter()

            async def observe_request(outbound: httpx.Request) -> None:
                request_paths[outbound.url.path] += 1

            client.event_hooks["request"].append(observe_request)
            registered = await client.post("/api/gateway/managed-workspaces", json={"root_path": str(managed)}, timeout=45)
            registered.raise_for_status()
            id_a, id_b = read_workspace_id(primary), read_workspace_id(managed)
            header_a, header_b = ({"X-Backyard-Workspace-Id": value} for value in (id_a, id_b))
            await asyncio.to_thread(close_gateway_process, gateway)

            started = time.monotonic()
            gateway = await asyncio.to_thread(start_gateway, delayed=True)
            async with asyncio.timeout(12):
                while not gate.with_suffix(".entered").is_file():
                    await asyncio.sleep(0.05)
            blocked_at = time.monotonic()
            timings["owner_entered_ms"] = (blocked_at - started) * 1000
            async with connect(f"ws://127.0.0.1:{gateway.port}/api/gateway/realtime") as socket:
                await socket.send(json.dumps({"type": "auth", "token": LOCAL_TOKEN_HEADERS["X-Local-Token"]}))
                assert json.loads(await socket.recv())["type"] == "ready"
                await socket.send(json.dumps({"type": "subscribe", "subscription_id": 1,
                                              "path": "/api/gateway/workspaces/events"}))

                async def directory_event(subscription_id: int, event_name: str, *, after: str | None = None):
                    async with asyncio.timeout(10):
                        while True:
                            raw = await socket.recv()
                            frame = json.loads(raw)
                            if frame["type"] == "headers":
                                assert frame["status"] == 200, frame
                                continue
                            if frame["type"] in {"event", "heartbeat"}:
                                await socket.send(json.dumps({"type": "ack", "subscription_id": frame["subscription_id"],
                                                              "consumed_bytes": len(raw.encode())}))
                            if (frame.get("subscription_id") == subscription_id and frame.get("event") == event_name
                                    and (after is None or frame["data"].get("directory_cursor") != after)):
                                return frame["data"]

                initial = (await client.get("/api/gateway/workspaces")).raise_for_status().json()
                streamed = await directory_event(1, "snapshot")
                assert streamed["directory_cursor"] == initial["data"]["directory_cursor"]
                entries = {item["workspace_id"]: item for item in streamed["items"]}
                assert len(entries) == 2
                assert entries[id_a]["status"] == "ready" and not entries[id_a]["starting"]
                assert entries[id_b]["status"] == "offline" and entries[id_b]["starting"]
                assert not gate.exists()
                timings["directory_ms"] = (time.monotonic() - started) * 1000
                timings["directory_request_id"] = initial["request_id"]

                readable = (await client.get("/api/v1/workspace", headers=header_a)).raise_for_status()
                assert readable.json()["data"]["workspace_id"] == id_a
                await socket.send(json.dumps({"type": "subscribe", "subscription_id": 2,
                                              "path": "/api/v1/session-catalog/snapshot/events", "headers": header_a}))
                await directory_event(2, "session_navigation")
                timings["ready_workspace_ms"] = (time.monotonic() - started) * 1000
                timings["ready_request_id"] = readable.headers["X-Request-ID"]
                (await client.get("/api/gateway/health")).raise_for_status()
                (await client.get("/api/gateway/management/gateways")).raise_for_status()

                refused = await client.get("/api/v1/workspace", headers=header_b)
                assert refused.status_code == 503
                assert refused.json()["detail"]["code"] == "workspace_starting"
                assert refused.json()["detail"]["directory_cursor"] == streamed["directory_cursor"]
                assert refused.json()["request_id"] == refused.headers["X-Request-ID"]
                timings["waiting_request_id"] = refused.headers["X-Request-ID"]

                await socket.send(json.dumps({"type": "subscribe", "subscription_id": 3,
                                              "path": "/api/v1/session-catalog/snapshot/events", "headers": header_b}))
                async with asyncio.timeout(10):
                    while True:
                        frame = json.loads(await socket.recv())
                        if frame.get("subscription_id") == 3:
                            break
                assert frame["type"] == "headers" and frame["status"] == 503, frame
                error = json.loads(frame["error_body"])
                assert error["detail"] == refused.json()["detail"]
                assert error["request_id"] == frame["headers"]["x-request-id"]
                timings["waiting_subscription_request_id"] = error["request_id"]

                await asyncio.sleep(max(0, blocked_at + 15.5 - time.monotonic()))
                gate.write_text("ready", encoding="utf-8")
                timings["held_ms"] = (time.monotonic() - blocked_at) * 1000
                updated = await directory_event(1, "snapshot", after=streamed["directory_cursor"])
                new = next(item for item in updated["items"] if item["workspace_id"] == id_b)
                assert new["status"] == "ready" and not new["starting"] and new["backend_generation"]
                settled = (await client.get("/api/v1/workspace", headers=header_b)).raise_for_status()
                assert settled.json()["data"]["workspace_id"] == id_b
                timings["second_workspace_ms"] = (time.monotonic() - started) * 1000
                timings["second_workspace_request_id"] = settled.headers["X-Request-ID"]

                before_warm = request_paths.copy()
                warm = []
                for _ in range(20):
                    started_read = time.monotonic()
                    response = (await client.get("/api/v1/workspace", headers=header_b)).raise_for_status()
                    assert response.json()["data"]["workspace_id"] == id_b
                    warm.append({"elapsed_ms": (time.monotonic() - started_read) * 1000,
                                 "request_id": response.headers["X-Request-ID"], "bytes": len(response.content)})
                durations = sorted(sample["elapsed_ms"] for sample in warm)
                assert request_paths - before_warm == {"/api/v1/workspace": len(warm)}
                timings["warm_read"] = {"samples": warm, "p50_ms": durations[ceil(len(warm) * 0.50) - 1],
                                        "p95_ms": durations[ceil(len(warm) * 0.95) - 1],
                                        "max_ms": durations[-1], "requests": dict(request_paths - before_warm)}

            gate.write_text("fail", encoding="utf-8")
            gate.with_suffix(".entered").unlink()
            await asyncio.to_thread(close_gateway_process, gateway)
            gateway = await asyncio.to_thread(start_gateway, delayed=True)
            async with asyncio.timeout(20):
                while True:
                    data = (await client.get("/api/gateway/workspaces")).raise_for_status().json()["data"]
                    failed = next(item for item in data["items"] if item["workspace_id"] == id_b)
                    if not failed["starting"]:
                        break
                    await asyncio.sleep(0.05)
            assert failed["connection_error"] and "准入证明失败" in failed["connection_error"]
            failure = await client.get("/api/v1/workspace", headers=header_b)
            assert failure.status_code == 503
            assert failure.json()["detail"] == failed["connection_error"]
            assert failure.json()["request_id"] == failure.headers["X-Request-ID"]
            (await client.get("/api/v1/workspace", headers=header_a)).raise_for_status()
            timings["failure_request_id"] = failure.headers["X-Request-ID"]

    (context.artifacts_dir / "workspace-startup-readiness.json").write_text(
        json.dumps(timings, ensure_ascii=False, indent=2) + "\n", encoding="utf-8",
    )
    assert durations[ceil(len(warm) * 0.95) - 1] <= 500 and durations[-1] <= 1500
