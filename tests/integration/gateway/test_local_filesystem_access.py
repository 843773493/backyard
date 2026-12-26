"""真实 Launcher、Gateway 和受管 Workspace 的文件权限与重启验收。"""

from __future__ import annotations

import json
import math
import os
import shutil
import subprocess
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from uuid import uuid4

import httpx
from backyard_plugin_sdk.logging_contract import load_runtime_log_contract

from app.core.filesystem import open_private_file
from tests.harness.python.run_context import TestRunContext
from tests.support.gateway_config import (
    prepare_test_home,
    write_source_launcher_manifest,
)
from tests.support.ports import integration_ports_for_file
from tests.support.processes.gateway import wait_for_gateway_json
from tests.support.processes.scope import register_test_process, unregister_test_process
from tests.support.processes.workspace import (
    resolve_workspace_python_executable,
    terminate_process,
)


def _host_evidence(home: Path) -> dict[str, object]:
    if os.name != "nt":
        return {"platform": os.name}

    import win32api
    import win32con
    import win32security

    admins = win32security.CreateWellKnownSid(win32security.WinBuiltinAdministratorsSid, None)
    administrator = bool(win32security.CheckTokenMembership(None, admins))
    token = win32security.OpenProcessToken(win32api.GetCurrentProcess(), win32con.TOKEN_QUERY)
    try:
        sid, _ = win32security.GetTokenInformation(token, win32security.TokenUser)
        elevated = bool(win32security.GetTokenInformation(token, win32security.TokenElevation))
    finally:
        token.Close()
    filesystem = win32api.GetVolumeInformation(home.anchor)[-1]
    evidence = {
        "platform": "windows",
        "account": win32api.GetUserName(),
        "sid": win32security.ConvertSidToStringSid(sid),
        "administrator_enabled": administrator,
        "elevated": elevated,
        "filesystem": filesystem,
    }
    if os.environ.get("BACKYARD_TEST_REQUIRE_STANDARD_WINDOWS_TOKEN") == "1":
        assert not administrator and not elevated and filesystem == "NTFS", evidence
    return evidence


def _inherited(path: Path) -> bool:
    import win32security

    security = win32security.GetNamedSecurityInfo(
        str(path), win32security.SE_FILE_OBJECT, win32security.DACL_SECURITY_INFORMATION,
    )
    acl = security.GetSecurityDescriptorDacl()
    # Windows SDK 的 INHERITED_ACE 并未由当前 pywin32 导出。
    inherited_ace = 0x10
    return bool(acl.GetAceCount()) and all(
        acl.GetAce(index)[0][1] & inherited_ace for index in range(acl.GetAceCount())
    )


def test_launcher_managed_workspace_files_and_restart(request, integration_workspace_root_path: str) -> None:
    project = Path.cwd().resolve()
    context = TestRunContext.from_test_file(Path(request.node.path)).prepare()
    workspace = Path(integration_workspace_root_path)
    home = context.backyard_home_for_node(request.node.nodeid)
    prepare_test_home(home, workspace_root=workspace)
    gateway_root = home / "state/gateway"
    credential_path = gateway_root / "credentials/local-token"
    assert not credential_path.exists()
    source = workspace / "filesystem-acceptance.txt"
    source.write_text("原件", encoding="utf-8")
    evidence = _host_evidence(home)
    artifacts = context.artifacts_dir
    artifacts.mkdir(parents=True, exist_ok=True)
    (artifacts / "host.json").write_text(json.dumps(evidence, indent=2), encoding="utf-8")

    python = resolve_workspace_python_executable(project)
    node = shutil.which("node")
    assert node is not None, "Launcher 验收需要 Node"
    runtime = write_source_launcher_manifest(
        context.runtime_root_for_node(request.node.nodeid) / "runtime-manifest.json", python_executable=python,
    )
    ports = integration_ports_for_file(Path(request.node.path))
    port = ports.port(12)
    endpoint = f"http://127.0.0.1:{port}"
    launcher = [node, "packages/launcher/bin/bkyd.mjs"]
    environment = {
        **os.environ, "BACKYARD_HOME": str(home), "BACKYARD_RUNTIME_MANIFEST": str(runtime),
        "BACKYARD_DEFAULT_USER_WORKSPACE_ROOT": str(workspace), "WORKSPACE_ROOT": str(workspace),
        "BACKYARD_GATEWAY_PORT": str(port), "BACKYARD_DEFAULT_BACKEND_PORT": str(ports.port(13)),
        "LITELLM_LOCAL_MODEL_COST_MAP": "True",
    }
    receipts: list[dict[str, object]] = []

    @contextmanager
    def running(stage: str) -> Iterator[tuple[str, dict]]:
        started = time.perf_counter()
        with (
            (artifacts / f"{stage}.stdout.log").open("w", encoding="utf-8") as stdout,
            (artifacts / f"{stage}.stderr.log").open("w", encoding="utf-8") as stderr,
        ):
            process = subprocess.Popen(
                [*launcher, "start", "--no-open"], cwd=project, env=environment,
                stdout=stdout, stderr=stderr, text=True,
            )
            register_test_process(process, lambda: terminate_process(process))
            try:
                health = wait_for_gateway_json(
                    endpoint + "/api/gateway/health", "", process,
                    lambda body: body.get("code") == 0, timeout_seconds=80,
                )
                with open_private_file(credential_path) as stream:
                    token = stream.read().decode("utf-8").strip()
                assert token
                workspaces = wait_for_gateway_json(
                    endpoint + "/api/gateway/workspaces", token, process,
                    lambda body: bool(body.get("data", {}).get("items")), timeout_seconds=80,
                )
                workspace_id = next(item["workspace_id"] for item in workspaces["data"]["items"] if item["system_default"])
                ready = wait_for_gateway_json(
                    endpoint + f"/api/v1/workspaces/{workspace_id}/workspace", token, process,
                    lambda body: body.get("code") == 0, timeout_seconds=80,
                )
                receipts.append({"operation": stage, "elapsed_ms": (time.perf_counter() - started) * 1000,
                                 "request_id": ready["request_id"], "gateway_request_id": health["request_id"]})
                yield token, health["data"]
            finally:
                if process.poll() is None:
                    stop = subprocess.run(
                        [*launcher, "stop"], cwd=project, env=environment, stdout=stdout, stderr=stderr,
                        text=True, timeout=45, check=False,
                    )
                    assert stop.returncode == 0, f"Launcher 停止失败，见 {stderr.name}"
                    assert process.wait(timeout=20) == 0, f"Launcher 异常退出，见 {stderr.name}"
                if process.poll() is not None:
                    unregister_test_process(process)

    def request_data(client: httpx.Client, method: str, path: str, **kwargs) -> dict:
        started = time.perf_counter()
        response = client.request(method, path, **kwargs)
        elapsed = (time.perf_counter() - started) * 1000
        receipts.append({"operation": f"{method} {path}", "status": response.status_code,
                         "elapsed_ms": elapsed, "bytes": len(response.content),
                         "request_id": response.headers.get("X-Request-ID")})
        assert response.status_code == 200, (response.status_code, path, response.headers.get("X-Request-ID"))
        body = response.json()
        assert body["code"] == 0 and body["request_id"] == response.headers["X-Request-ID"]
        return body["data"]

    secret_id = f"sec_{uuid4().hex}"
    secret_value = "local-filesystem-test-secret"
    binding = {"purpose": "model", "target": "https://models.example/v1", "provider_id": "primary"}
    navigation = "/api/gateway/workspace-navigation"
    vault = "/api/gateway/secrets"
    with running("start") as (token, health), httpx.Client(
        base_url=endpoint, headers={"X-Local-Token": token}, timeout=12, trust_env=False,
    ) as client:
        owner = next(item for item in request_data(client, "GET", "/api/gateway/workspaces")["items"]
                     if item["system_default"])
        workspace_id = owner["workspace_id"]
        content_path = f"/api/v1/workspaces/{workspace_id}/workspace/files/content"
        content = request_data(client, "GET", content_path, params={"path": source.name})
        for index in range(20):
            label = f"隔离导航 {index}"
            tree = request_data(client, "POST", f"{navigation}/folders", json={"name": label})
            assert any(node["name"] == label for node in tree["nodes"])
            expected_content = f"已保存 {index}"
            content = request_data(client, "PUT", content_path, params={"path": content["path"]}, json={
                "content": expected_content, "expected_revision": content["revision"],
            })
            assert content["content"] == expected_content
        assert source.read_text(encoding="utf-8") == expected_content
        saved = request_data(client, "POST", vault, json={"id": secret_id, "name": "测试值", "value": secret_value,
                                                       "purpose": "model", "bindings": [binding]})
        assert saved["item"]["id"] == secret_id and "value" not in saved["item"]

    with running("restart") as (reopened_token, new_health), httpx.Client(
        base_url=endpoint, headers={"X-Local-Token": token}, timeout=12, trust_env=False,
    ) as client:
        assert reopened_token == token and new_health["gateway_id"] == health["gateway_id"]
        for _ in range(20):
            tree = request_data(client, "GET", navigation)
            assert any(node["kind"] == "workspace_ref" and node["workspace"]["workspace_id"] == workspace_id
                       for node in tree["nodes"])
            assert any(node["name"] == label for node in tree["nodes"])
            content = request_data(client, "GET", content_path, params={"path": content["path"]})
            assert content["content"] == expected_content
        resolved = request_data(client, "POST", "/api/gateway/internal/secrets/resolve", json={
            "gateway_id": health["gateway_id"], "uses": [{"id": secret_id, "binding": binding}],
        })
        assert resolved["items"][secret_id]["value"] == secret_value
        tree = request_data(client, "POST", f"{navigation}/folders", json={"name": "重启后保存"})
        assert any(node["name"] == "重启后保存" for node in tree["nodes"])
        saved_content = request_data(client, "PUT", content_path, params={"path": content["path"]}, json={
            "content": "重启后保存", "expected_revision": content["revision"],
        })
        assert saved_content["content"] == source.read_text(encoding="utf-8") == "重启后保存"

    log_root = load_runtime_log_contract().root_for(home)
    logs = sorted(log_root.glob("backend/*.log"))
    save_request = next(receipt["request_id"] for receipt in receipts if receipt["operation"] == f"PUT {content_path}")
    assert logs and any(workspace_id in text and save_request in text
                        for text in (path.read_text(encoding="utf-8") for path in logs))
    secrets_root = gateway_root / "credentials/secrets"
    private_paths = [credential_path, secrets_root / "master.key", secrets_root / "vault.json", *logs]
    for path in private_paths:
        with open_private_file(path) as stream:
            assert stream.read(1), path
    inheritance = {}
    if os.name == "nt":
        for path in [gateway_root / "navigation/workspace-tree.json", *private_paths[1:]]:
            inheritance[str(path.relative_to(home))] = _inherited(path)
        assert all(inheritance.values()), inheritance

    statistics = {}
    for operation in (f"POST {navigation}/folders", f"GET {navigation}", f"PUT {content_path}", f"GET {content_path}"):
        samples = [float(row["elapsed_ms"]) for row in receipts if row["operation"] == operation]
        cold = samples.pop(0) if operation == f"GET {content_path}" else None
        durations = sorted(samples)
        statistics[operation] = {
            "samples": len(durations),
            **({"first_ms": cold} if cold is not None else {}),
            "p50_ms": durations[math.ceil(len(durations) * 0.50) - 1],
            "p95_ms": durations[math.ceil(len(durations) * 0.95) - 1],
            "max_ms": durations[-1],
        }
    (artifacts / "filesystem-receipts.json").write_text(json.dumps({
        "host": evidence, "gateway_id": health["gateway_id"], "workspace_id": workspace_id,
        "inheritance": inheritance, "statistics": statistics, "receipts": receipts,
    }, ensure_ascii=False, indent=2), encoding="utf-8")
    for operation in (f"GET {navigation}", f"GET {content_path}"):
        reading = statistics[operation]
        assert reading["p95_ms"] <= 500 and reading["max_ms"] <= 1500, reading
