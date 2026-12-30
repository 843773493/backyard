"""真实 Workbench 选择模板，经过目标配置和任务 owner 提交并核实独立副本。"""

import json
import os
import shutil
import subprocess
import time
import zipfile
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import commentjson
from backyard_process_runtime import bounded_command_args

from app.core.resource_uri import thread_resource_uri
from tests.harness.python.web_workbench import source_workbench_assets
from tests.support.paths import chromium_temporary_environment
from tests.support.plugin_package import install_plugin, plugin_uninstall_payload
from tests.support.workspace_plugin_probe import (
    workspace_plugin_case as workspace_plugin_case,  # noqa: PLC0414
)


def test_plugin_templates(request, monkeypatch, unused_tcp_port_factory):
    assets = source_workbench_assets(request, os.getenv("BACKYARD_SOURCE_WEB_ASSETS"))
    monkeypatch.setenv("BACKYARD_WEB_ASSETS", str(assets))
    client, context, roots = request.getfixturevalue("workspace_plugin_case")
    result = client.post("/api/gateway/managed-workspaces",
        json={"root_path": str(roots[0]), "name": "Template workspace"}, timeout=100).raise_for_status()
    target = next(row for row in result.json()["data"]["items"] if row["name"] == "Template workspace")
    gateway_id, workspace_id = target["gateway_id"], target["workspace_id"]
    root = f"/api/v1/workspaces/{workspace_id}"
    session = client.post(root + "/sessions", json={"title": "Task recipient"}).raise_for_status().json()["data"]
    session_id = session["session_id"]
    thread_id = client.get(f"{root}/sessions/{session_id}/main-thread").raise_for_status().json()["data"]["thread_id"]
    uri = thread_resource_uri(workspace_id, session_id, thread_id, gateway_authority=gateway_id)

    def template(kind, name, **values):
        return {"id": kind, "kind": kind, "format_version": 1, "name": name, "values": values}

    due = (datetime.now(ZoneInfo("Asia/Shanghai")) + timedelta(seconds=190)).replace(second=0, microsecond=0)
    templates = [
        template("model_plan", "New plan", fallback_count=0),
        dict(template("agent", "New agent", system_prompt="Summarize."), depends_on=["model_plan"]),
        template("configuration", "Summary switch", auto_summarize=False),
        template("skill_set", "Local skills", bundled_groups=["agent-management"]),
        template("persistent_task", "Daily digest", daily_at=due.strftime("%H:%M"), timezone="Asia/Shanghai",
                 content="Collect status", delivery_mode="context_only"),
        template("channel", "Unsupported channel", platform="not-installed", authorization="Read"),
        template("mcp", "App example", transport="streamable_http", authorization="Read"),
    ]
    manifest = {"package_id": "templates.example", "name": "Examples", "version": "1.0.0", "plugins": [{
        "id": "examples", "name": "Example templates", "instance_scope": "workspace",
        "requires": [{"extension_point": "templates", "version": 1}], "contributes": {"templates": templates},
    }]}
    archive = context.artifacts_dir / "templates.zip"
    with zipfile.ZipFile(archive, "w") as package:
        package.writestr("plugin.jsonc", json.dumps(manifest))
    install_plugin(lambda path, data: client.post(path, json=data), gateway_id=gateway_id, path=str(archive))
    payload = {"baseUrl": str(client.base_url), "artifacts": str(context.artifacts_dir),
        "cdpPort": unused_tcp_port_factory(), "uri": uri, "dailyAt": due.strftime("%H:%M")}
    command = [*bounded_command_args(context.project_root), "--memory-limit-kb", "4194304", "--timeout-seconds", "125",
               "--", "node", str(context.test_file.with_name("plugin_templates.mjs"))]
    with chromium_temporary_environment(context.runtime_root_for_node(request.node.nodeid) / "chromium-tmp") as temporary:
        browser = subprocess.run(command, cwd=context.project_root, timeout=140, check=False, capture_output=True,
            env={**os.environ, **temporary,
                 "PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH": os.getenv("PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH") or shutil.which("chromium"),
                 "BACKYARD_TEMPLATES_INPUT": json.dumps(payload)})
    (context.artifacts_dir / "browser-process.json").write_text(json.dumps({"command": command, "exit_code": browser.returncode,
        "stdout": browser.stdout.decode(), "stderr": browser.stderr.decode()}, ensure_ascii=False))
    assert browser.returncode == 0, browser.stderr.decode()
    # 切版和停用通过原配置 owner 执行，已导入的任务仍只依赖目标 Thread。
    source_path = root + "/config/sources/workspace_root_mutable_override"
    def bind(version, enabled):
        document = client.get(source_path).raise_for_status().json()["data"]
        payload = commentjson.loads(document["jsonc"])
        plugins = payload["settings"]["workspace"].setdefault("plugins", {})
        plugins["runtime"] = {"entries": [{
            "package_id": manifest["package_id"], "package_version": version, "plugin_id": "examples", "enabled": enabled,
        }] if version else []}
        saved = client.put(source_path, json={
            "gateway_id": gateway_id, "workspace_id": workspace_id, "source_key": document["source_key"],
            "base_file_digest": document["file_digest"], "base_layer_revision": document["layer_revision"],
            "base_layer_digest": document["layer_digest"], "expected_active_revision": document["active_revision"],
            "expected_active_digest": document["active_digest"], "idempotency_key": f"templates-{version}-{enabled}",
            "jsonc": json.dumps(payload),
        }, timeout=60).raise_for_status().json()["data"]
        assert saved["edit"]["state"] == "active"
        definitions = client.get(root + "/persistent-tasks").raise_for_status().json()["data"]["items"]
        assert len(definitions) == 1 and definitions[0]["configuration"]["context"]["content"] == "Collect status"

    bind("1.0.0", True)
    manifest["version"] = "2.0.0"
    next(item for item in templates if item["kind"] == "persistent_task")["values"]["content"] = "Changed"
    updated = context.artifacts_dir / "templates-v2.zip"
    with zipfile.ZipFile(updated, "w") as package:
        package.writestr("plugin.jsonc", json.dumps(manifest))
    install_plugin(lambda path, data: client.post(path, json=data), gateway_id=gateway_id, path=str(updated))
    bind("2.0.0", True)
    bind("2.0.0", False)
    bind(None, False)
    for version in ("1.0.0", "2.0.0"):
        inventory = client.post("/api/gateway/service-plugins/inventory", json={"gateway_id": gateway_id},
            timeout=60).raise_for_status().json()["data"]
        uninstall = plugin_uninstall_payload(inventory, package_id=manifest["package_id"], package_version=version)
        client.post("/api/gateway/service-plugins/uninstall", json=uninstall, timeout=60).raise_for_status()
    source = client.get(root + "/config/sources/workspace_root_mutable_override").raise_for_status().json()["data"]
    config = source["source_effective"]
    assert config["ui"]["auto_summarize"] is False
    agent, = [item for item in config["agents"].values() if item["name"] == "New agent"]
    assert agent["tools"]["denylist"] == ["all"]
    assert config["llm"]["model_plans"][agent["model_plan_id"]]["name"] == "New plan"
    task, = client.get(root + "/persistent-tasks").raise_for_status().json()["data"]["items"]
    assert task["lifecycle"] == "paused" and datetime.fromisoformat(task["next_run_at"]) == due
    configuration = task["configuration"]
    assert configuration["action"]["target_uri"] == uri
    assert configuration["trigger"]["expression"] == f"{due.minute} {due.hour} * * *"
    assert configuration["trigger"]["timezone"] == "Asia/Shanghai"
    path = root + "/persistent-tasks/" + task["task_id"]
    invalid = {**configuration, "action": {**configuration["action"], "target_uri":
        thread_resource_uri(workspace_id, session_id, "thr_missing", gateway_authority=gateway_id)}}
    rejected = client.put(path, json={"expected_revision": task["revision"], "configuration": invalid})
    assert rejected.status_code in {400, 404}, rejected.text
    assert client.get(path).raise_for_status().json()["data"]["revision"] == task["revision"]
    assert not client.get(path + "/runs").raise_for_status().json()["data"]["items"]
    enabled = client.post(path + "/control", json={"expected_revision": task["revision"], "action": "resume"}).raise_for_status().json()["data"]
    assert enabled["lifecycle"] == "active" and enabled["next_run_at"]
    assert datetime.fromisoformat(enabled["next_run_at"]) == due
    time.sleep(max(0, (due - datetime.now(UTC)).total_seconds()))
    deadline = time.monotonic() + 20
    while True:
        runs = client.get(path + "/runs").raise_for_status().json()["data"]["items"]
        if runs and runs[0]["phase"] == "delivered":
            break
        assert time.monotonic() < deadline, runs
        time.sleep(0.5)
    run, = runs
    assert run["trigger_type"] == "cron" and run["delivery"]["state"] == "saved"
    detail = client.get(path + "/runs/" + run["run_id"]).raise_for_status().json()["data"]
    assert detail["work_target"]["thread_id"] == thread_id
    assert detail["action_content"].count("Collect status") == 1
    (context.artifacts_dir / "task-receipt.json").write_text(json.dumps(detail, ensure_ascii=False))
