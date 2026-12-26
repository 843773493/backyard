"""真实受管插件只接收当前工作区已授权的新事实。"""

import hashlib
import json
import os
import shutil
import subprocess
import time
import zipfile
from pathlib import Path

import commentjson
import psutil
import pytest
from backyard_process_runtime import bounded_command_args

from tests.harness.python.web_workbench import (
    source_workbench_assets,
)
from tests.harness.python.web_workbench import (
    web_workbench_assets as web_workbench_assets,  # noqa: PLC0414
)
from tests.support.paths import chromium_temporary_environment
from tests.support.plugin_package import install_plugin, native_plugin_target

PLUGIN = """
import asyncio, os
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
import uvicorn
from backyard.gateway.v2.service_plugin_pb2 import PluginHookEvent, PluginHookReply
from google.protobuf.json_format import MessageToDict, ParseDict
from backyard_plugin_sdk.commands import plugin_command_router
from backyard_plugin_sdk.logging import configure_application_logging

configure_application_logging(service="hook-probe")
app = FastAPI()
events = []

async def shutdown():
    server.should_exit = True

@app.middleware("http")
async def authenticate(request, call_next):
    if request.headers.get("X-Local-Token") != os.environ["BACKYARD_RUNTIME_CONTROL_TOKEN"]:
        return JSONResponse({}, status_code=403)
    return await call_next(request)

app.include_router(plugin_command_router({}, shutdown=shutdown))

@app.post("/services/checks/api/hooks/v1")
async def observe(request: Request):
    event = ParseDict(await request.json(), PluginHookEvent())
    events.append(MessageToDict(event, preserving_proto_field_name=True))
    return MessageToDict(PluginHookReply(decision="continue"))

@app.get("/services/checks/observed")
async def observed():
    return events

server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=int(os.environ["BACKYARD_PLUGIN_PORT"]), log_config=None))
asyncio.run(server.serve())
"""


@pytest.fixture(autouse=True)
def hook_assets(request, monkeypatch):
    assets = source_workbench_assets(request, os.getenv("BACKYARD_SOURCE_WEB_ASSETS"))
    monkeypatch.setenv("BACKYARD_WEB_ASSETS", str(assets))


def test_hook_workspace_authorization_and_revocation(workspace_plugin_case, request, unused_tcp_port_factory):
    client, context, roots = workspace_plugin_case
    gateway = client.get("/api/gateway/health").raise_for_status().json()["data"]["gateway_id"]
    hook = {"id": "threads", "service_id": "checks", "version": 1,
            "event": "thread.created", "purpose": "观察新建线程", "tool_ids": []}
    identity = {"package_id": "probe.hooks", "package_version": "1.0.0", "plugin_id": "probe"}
    archive = context.artifacts_dir / "hooks.zip"
    with zipfile.ZipFile(archive, "w") as package:
        package.writestr("plugin.jsonc", json.dumps({
            "manifest_version": 1, "package_id": identity["package_id"], "version": identity["package_version"],
            "name": "Hook probe", "target": native_plugin_target("python"), "extension_contract_version": 1,
            "plugins": [{"id": "probe", "name": "Hook probe", "instance_scope": "workspace", "runtime": "python",
                "entrypoint": ["entry.py"], "management_protocol_version": 1,
                "requires": [{"extension_point": key, "version": 1} for key in ("services", "hooks")],
                "contributes": {"services": [{"service_id": "checks", "service_type": "hook", "protocol": "http"}],
                                "hooks": [hook]}}],
        }))
        package.writestr("entry.py", PLUGIN)

    def install(path: Path) -> str:
        receipt = install_plugin(lambda route, body: client.post(route, json=body), gateway_id=gateway, path=str(path),
                                 expected_digest=hashlib.sha256(path.read_bytes()).hexdigest())
        return receipt.artifact.digest.removeprefix("sha256:")

    digest = install(archive)
    ids = []
    for root in roots:
        path = root / ".bkyd/workspace.jsonc"
        config = commentjson.loads(path.read_text())
        config["settings"]["workspace"].setdefault("plugins", {})["runtime"] = {"entries": [{**identity, "enabled": True}]}
        path.write_text(json.dumps(config))
        items = client.post("/api/gateway/managed-workspaces", json={
            "root_path": str(root), "name": root.name, "create_directory": False,
        }, timeout=90).raise_for_status().json()["data"]["items"]
        ids.append(next(row["workspace_id"] for row in items if row["name"] == root.name))
    first, second = ids
    api = f"/api/v1/workspaces/{first}"
    grant = {**identity, "package_digest": digest, "hook": hook, "state": "enabled"}
    driver = Path(__file__).with_name("workspace_plugin_hooks.mjs")
    with chromium_temporary_environment(context.runtime_root_for_node(request.node.nodeid) / "chromium-tmp") as temporary:
        result = subprocess.run(["bun", str(driver), str(client.base_url), roots[0].name, str(context.artifacts_dir),
                                 str(unused_tcp_port_factory())], env=os.environ | temporary, timeout=120,
                                capture_output=True, text=True, check=False)
    (context.artifacts_dir / "hooks-ui.log").write_text(result.stdout + result.stderr)
    assert result.returncode == 0, result.stderr
    assert client.get(api + "/plugin-hooks").raise_for_status().json()["data"]["items"] == []
    assert client.post(api + "/plugin-hooks", json={**grant, "hook": {**hook, "purpose": "伪造"}}).status_code == 409
    assert client.post(api + "/plugin-hooks", json=grant).raise_for_status().json()["data"]["items"] == [grant]

    def create(workspace):
        return client.post(f"/api/v1/workspaces/{workspace}/sessions",
                           json={"title": "不可交付的正文", "agent_id": "default"}).raise_for_status().json()["data"]

    def events(workspace):
        return client.get("/api/gateway/service-plugins/probe.hooks/probe/services/checks/observed",
                          params={"package_version": "1.0.0", "workspace_id": workspace}).raise_for_status().json()

    def wait_for_events():
        deadline = time.monotonic() + 10
        while not (observed := events(first)):
            assert time.monotonic() < deadline, "已授权的插件未收到新建线程事件"
            time.sleep(0.05)
        return observed

    session = create(first)
    create(second)
    received = wait_for_events()
    assert len(received) == 1 and events(second) == []
    event = received[0]
    assert event == {"version": 1, "workspace_id": first, "hook_id": "threads", "event": "thread.created",
                     "session_id": session["session_id"], "thread_id": event["operation_id"],
                     "operation_id": event["operation_id"], "source": "main"}
    client.get(api + "/sessions/" + session["session_id"]).raise_for_status()
    for state in ("disabled", "revoked"):
        client.post(api + "/plugin-hooks", json={**grant, "state": state}).raise_for_status()
        create(first)
    assert events(first) == received and events(second) == []
    package = {"gateway_id": gateway, "package_id": identity["package_id"], "package_version": identity["package_version"]}
    assert client.post("/api/gateway/service-plugins/uninstall", json=package).status_code == 409

    def set_binding(workspace: str, enabled: bool) -> None:
        source_key = "workspace_root_mutable_override"
        path = f"/api/v1/workspaces/{workspace}/config/sources/{source_key}"
        doc = client.get(path).raise_for_status().json()["data"]
        config = commentjson.loads(doc["jsonc"])
        config["settings"]["workspace"]["plugins"]["runtime"]["entries"] = [{**identity, "enabled": True}] if enabled else []
        client.put(path, json={
            "gateway_id": gateway, "workspace_id": workspace, "source_key": source_key,
            "jsonc": json.dumps(config), "base_file_digest": doc["file_digest"],
            "base_layer_revision": doc["layer_revision"], "base_layer_digest": doc["layer_digest"],
            "expected_active_revision": doc["active_revision"], "expected_active_digest": doc["active_digest"],
            "idempotency_key": f"bind-hooks-{workspace}-{enabled}",
        }).raise_for_status()

    # 保持原授权启用，只解除运行绑定。换包后包名、版本和 Hook 声明均不变。
    assert client.post(api + "/plugin-hooks", json=grant).raise_for_status().json()["data"]["items"] == [grant]
    for workspace in ids:
        set_binding(workspace, False)
    client.post("/api/gateway/service-plugins/uninstall", json=package).raise_for_status()
    inventory = client.post("/api/gateway/service-plugins/inventory", json={"gateway_id": gateway}).raise_for_status()
    assert all(item["manifest"]["package_id"] != identity["package_id"] for item in inventory.json()["data"]["packages"])
    assert client.post(api + "/plugin-hooks", json=grant).status_code == 409

    replacement = context.artifacts_dir / "hooks-repacked.zip"
    with zipfile.ZipFile(archive) as original, zipfile.ZipFile(replacement, "w") as repacked:
        repacked.writestr("plugin.jsonc", original.read("plugin.jsonc"))
        repacked.writestr("entry.py", "# 同版本的第二份制品\n" + PLUGIN)
    replacement_digest = install(replacement)
    assert replacement_digest != digest
    set_binding(first, True)
    # 保存绑定后 Gateway 异步启动新实例，确认它能接收事件再验证授权隔离。
    deadline = time.monotonic() + 25
    while True:
        status = client.post("/api/gateway/service-plugins/status", json={"gateway_id": gateway}).raise_for_status()
        slots = status.json()["data"]["plugins"]
        slot = next((item for item in slots if item["binding"]["workspace_id"] == first
                     and item["binding"]["package_id"] == identity["package_id"]), None)
        if slot and slot["state"] == "ready":
            break
        assert time.monotonic() < deadline and (not slot or slot["state"] != "failed"), slot
        time.sleep(0.1)
    assert events(first) == []
    assert client.post(api + "/plugin-hooks", json=grant).status_code == 409
    create(first)
    deadline = time.monotonic() + 1
    while time.monotonic() < deadline:
        assert events(first) == [], "同版本新制品继承了原制品授权"
        time.sleep(0.05)
    renewed = {**grant, "package_digest": replacement_digest}
    assert client.post(api + "/plugin-hooks", json=renewed).raise_for_status().json()["data"]["items"] == [renewed]
    assert client.post(api + "/plugin-hooks", json={**grant, "state": "revoked"}).status_code == 409
    after = create(first)
    assert [event["session_id"] for event in wait_for_events()] == [after["session_id"]]


def test_plugin_catalog_recommendations(workspace_plugin_case, request, unused_tcp_port_factory):
    """计时覆盖实际目录请求至完整响应，另测真实输入提交到推荐选项可操作。"""
    client, context, roots = workspace_plugin_case
    gateway = client.get("/api/gateway/health").raise_for_status().json()["data"]["gateway_id"]
    home = context.backyard_home_for_node(request.node.nodeid)
    evidence = context.artifacts_dir / "catalog.json"
    reports = []
    count = 128

    def resources():
        files = [p for p in (home / "plugins/packages").rglob("*") if p.is_file() and p.name != ".install.lock"]
        return {"packageFiles": len(files), "packageBytes": sum(p.stat().st_size for p in files),
                "rssByPid": {p.pid: p.memory_info().rss for p in psutil.Process().children(recursive=True)}}

    def measure(stage):
        before = resources()
        readings = []
        for _ in range(21):
            start = time.monotonic()
            response = client.post("/api/gateway/service-plugins/inventory", json={"gateway_id": gateway})
            body = response.raise_for_status().json()
            elapsed = (time.monotonic() - start) * 1000
            assert body["request_id"] and body["request_id"] == response.headers["X-Request-ID"]
            manifests = [row["manifest"] for row in body["data"]["packages"] if row["manifest"]["package_id"] == "probe.catalog"]
            assert [len(m["plugins"]) for m in manifests] == ([] if stage == "empty" else [count + 1])
            readings.append({"ms": elapsed, "requestId": body["request_id"], "bytes": len(response.content)})
        warm = sorted(row["ms"] for row in readings[1:])
        after = resources()
        reports.append({"stage": stage, "first": readings[0], "warm": readings[1:], "p50": warm[9], "p95": warm[18],
                        "max": warm[-1], "before": before, "after": after, "plugins": sum(len(m["plugins"]) for m in manifests)})
        evidence.write_text(json.dumps(reports, indent=2))
        assert before["packageFiles"] == after["packageFiles"] and before["packageBytes"] == after["packageBytes"]
        assert set(before["rssByPid"]) == set(after["rssByPid"])

    # 就绪前的默认工作区进程启动不能混入目录读取的子进程计数。
    initial = client.post("/api/gateway/managed-workspaces", json={"root_path": str(roots[1]), "name": roots[1].name},
                          timeout=90).raise_for_status().json()["data"]["items"]
    ready_id = next(row["workspace_id"] for row in initial if row["name"] == roots[1].name)
    client.get(f"/api/v1/workspaces/{ready_id}/sessions", timeout=90).raise_for_status()
    measure("empty")
    hook = {"id": "threads", "service_id": "checks", "version": 1, "event": "thread.created",
            "purpose": "观察新建线程", "tool_ids": []}
    identity = {"package_id": "probe.catalog", "package_version": "1.0.0", "plugin_id": "probe"}
    plugins = [{"id": f"archive-{n}", "name": f"Archive {n}", "instance_scope": "workspace",
                "requires": [{"extension_point": "presentation", "version": 1}],
                "contributes": {"presentation": {"keywords": ["归档"], "capabilities": ["压缩"]}}}
               for n in range(count)]
    plugins.append({"id": "probe", "name": "Hook probe", "instance_scope": "workspace", "runtime": "python",
                    "entrypoint": ["entry.py"], "management_protocol_version": 1,
                    "requires": [{"extension_point": key, "version": 1} for key in ("services", "hooks")],
                    "contributes": {"services": [{"service_id": "checks", "service_type": "hook", "protocol": "http"}],
                                    "hooks": [hook]}})
    archive = context.artifacts_dir / "catalog.zip"
    with zipfile.ZipFile(archive, "w") as package:
        package.writestr("plugin.jsonc", json.dumps({
            "package_id": identity["package_id"], "version": identity["package_version"], "name": "Catalog",
            "target": native_plugin_target("python"), "plugins": plugins,
        }))
        package.writestr("entry.py", PLUGIN)
    receipt = install_plugin(lambda path, body: client.post(path, json=body), gateway_id=gateway, path=str(archive))
    measure("installed")
    root = roots[0]
    path = root / ".bkyd/workspace.jsonc"
    config = commentjson.loads(path.read_text())
    config["settings"]["workspace"].setdefault("plugins", {})["runtime"] = {"entries": [{**identity, "enabled": True}]}
    path.write_text(json.dumps(config))
    items = client.post("/api/gateway/managed-workspaces", json={"root_path": str(root), "name": root.name},
                        timeout=90).raise_for_status().json()["data"]["items"]
    workspace = next(row["workspace_id"] for row in items if row["name"] == root.name)
    client.post(f"/api/v1/workspaces/{workspace}/plugin-hooks",
                json={**identity, "package_digest": receipt.artifact.digest.removeprefix("sha256:"),
                      "hook": hook, "state": "enabled"}).raise_for_status()

    def events():
        return client.get("/api/gateway/service-plugins/probe.catalog/probe/services/checks/observed",
                          params={"package_version": "1.0.0", "workspace_id": workspace}).raise_for_status().json()

    assert events() == []
    measure("enabled")
    command = [*bounded_command_args(context.project_root), "--memory-limit-kb", "4194304", "--timeout-seconds", "125",
               "--", "node", str(context.test_file.with_name("plugin_recommendations.mjs")), str(client.base_url),
               root.name, str(context.artifacts_dir), str(unused_tcp_port_factory())]
    with chromium_temporary_environment(context.runtime_root_for_node(request.node.nodeid) / "chromium-tmp") as temporary:
        browser = subprocess.run(command, timeout=140, check=False, capture_output=True, text=True,
            env={**os.environ, **temporary,
                 "PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH": os.getenv("PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH") or shutil.which("chromium")})
    (context.artifacts_dir / "browser-process.json").write_text(json.dumps({"command": command, "exit": browser.returncode,
        "stdout": browser.stdout, "stderr": browser.stderr}, ensure_ascii=False))
    assert browser.returncode == 0, browser.stderr
    assert events() == []
    for report in reports:
        assert report["first"]["ms"] <= 3000 and report["p95"] <= 500 and report["max"] <= 1500
        assert max(row["bytes"] for row in report["warm"]) <= 512 * 1024
