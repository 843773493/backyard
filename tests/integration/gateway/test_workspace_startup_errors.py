"""通过真实 Gateway 注册与重启核验工作区启动失败的公开诊断。"""

from __future__ import annotations

import json
import os
import re
import sqlite3
from contextlib import ExitStack, closing
from errno import EEXIST
from pathlib import Path

import httpx
import pytest
from boxteam_plugin_sdk.logging_contract import load_runtime_log_contract

from app.core.workspace_identity import read_workspace_id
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
            denied = workspace if scope == "workspace" else workspace / ".boxteam"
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
    state_path = context.boxteam_home / "state/gateway/gateway.sqlite"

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
                assert not (workspace / ".boxteam/workspace-identity.json").exists()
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
    gateway_root = context.boxteam_home / "state/gateway"
    log_contract = load_runtime_log_contract()
    log_root = log_contract.path_for(log_contract.root_for(context.boxteam_home), "backend", 1).parent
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
