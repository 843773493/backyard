"""通过真实 HTTP 与 Launcher 既有 socket 核实进程日志控制。"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import time
from pathlib import Path

import commentjson
import httpx
from boxteam_plugin_sdk.logging_contract import load_runtime_log_contract

from app.core.workspace_identity import read_workspace_id
from tests.support.workspaces import prepare_default_test_workspace


def join_runtime_logging_workspaces(gateway_url: str, token: str, workspace_root: Path, *, artifacts: Path) -> None:
    """只准备隔离配置，完整 Backend 成员关系由产品生命周期入口建立。"""
    secondary_root = prepare_default_test_workspace(
        workspace_root=workspace_root / "logging-secondary",
        template_root=Path.cwd() / "tests/fixtures/workspaces/default_test_workspace",
        shared_skill_root=Path.cwd() / "resources/skills",
    )
    (secondary_root / ".boxteam/workspace-identity.json").unlink(missing_ok=True)
    shutil.copy2(workspace_root / ".boxteam/workspace.jsonc", secondary_root / ".boxteam/workspace.jsonc")
    with httpx.Client(base_url=gateway_url, headers={"X-Local-Token": token}, timeout=120, trust_env=False) as client:
        listing = client.get("/api/gateway/workspaces").raise_for_status().json()["data"]
        active = listing["active_workspace"]
        assert active is not None
        primary = next(item for item in listing["items"]
                       if {"gateway_id": item["gateway_id"], "workspace_id": item["workspace_id"]} == active)
        assert primary["workspace_id"] == read_workspace_id(workspace_root)
        added = client.post("/api/gateway/workspaces/local", json={"root_path": str(secondary_root), "name": "Logging Secondary"}).raise_for_status().json()["data"]
        secondary_id = read_workspace_id(secondary_root)
        secondary = next(item for item in added["items"]
                         if item["gateway_id"] == primary["gateway_id"] and item["workspace_id"] == secondary_id)
        assert secondary["status"] == "ready" and secondary["backend_generation"] != primary["backend_generation"]
        client.post(f"/api/gateway/workspaces/{secondary['workspace_id']}/runtime/stop").raise_for_status()
        desired = [primary["workspace_id"], secondary["workspace_id"]]
        joined = client.post(f"/api/gateway/workspaces/{primary['workspace_id']}/runtime/restart-safe", json={
            "expected_backend_generation": primary["backend_generation"],
            "expected_workspace_ids": primary["affected_workspace_ids"], "desired_workspace_ids": desired,
        }).raise_for_status().json()["data"]
        assert joined["status"] == "restarted", joined
        assert set(joined["affected_workspace_ids"]) == set(desired)
        members = joined["workspaces"]["items"]
        assert len(members) == 2 and all(item["status"] == "ready" for item in members)
        assert {item["backend_generation"] for item in members} == {joined["backend_generation"]}
        assert len({item["services"]["workspace_api"]["local_url"] for item in members}) == 1
    (artifacts / "runtime-logging-shared-backend.json").write_text(json.dumps(joined, indent=2) + "\n", encoding="utf-8")


def verify_runtime_logging_reload(gateway_url: str, token: str, home: Path, *, artifacts: Path) -> None:
    """只编辑用户来源，由真实 watcher、配置事务和进程 owner 完成状态转换。"""
    path = home / "config" / "gateway.jsonc"
    original = path.read_text(encoding="utf-8")
    document = commentjson.loads(original)
    observed = []
    with httpx.Client(timeout=5, trust_env=False, headers={"X-Local-Token": token}) as client:
        listing = client.get(f"{gateway_url}/api/gateway/workspaces").raise_for_status().json()["data"]
        targets = listing["items"]
        urls = {"gateway": f"{gateway_url}/api/gateway/internal/runtime-logging"}
        resources = []
        for target in targets:
            url = target["services"]["workspace_api"]["local_url"].rstrip("/") + "/api/v1/internal/runtime-logging"
            if url not in urls.values():
                urls[f"backend:{target['workspace_id']}"] = url
        active_workspace = listing["active_workspace"]
        assert active_workspace is not None
        target = next(item for item in targets
                      if {"gateway_id": item["gateway_id"], "workspace_id": item["workspace_id"]} == active_workspace)
        headers = {"X-BoxTeam-Workspace-Id": target["workspace_id"]}
        session = client.post(f"{gateway_url}/api/v1/sessions", headers=headers, json={"title": "日志热应用资源保持"}).raise_for_status().json()["data"]
        for kind in ("terminal", "browser"):
            created = client.post(f"{gateway_url}/api/v1/resources/{kind}s", headers=headers, timeout=45, json={
                "session_id": session["session_id"], "thread_id": session["thread_id"],
                "retention_scope": "workspace", "title": f"logging-{kind}",
            }).raise_for_status().json()["data"]
            resources.append((target["workspace_id"], created))

        def resource_identity(resource):
            metadata = resource["metadata"]
            fields = ("os_pid",) if resource["kind"] == "terminal" else ("page_id", "runtime_generation", "started_at")
            assert all(metadata[field] is not None for field in fields), resource
            assert resource["status"] == "running" and resource["reconciliation_status"] == "verified", resource
            return {field: resource[field] for field in ("resource_id", "workspace_id", "owner_revision", "source_thread", "thread_associations")} | {field: metadata[field] for field in fields}

        resource_identities = {resource["resource_id"]: resource_identity(resource) for _, resource in resources}

        def states():
            result = {role: client.get(url).raise_for_status().json()["data"] for role, url in urls.items()}
            result["launcher"] = _launcher_control(home, {"action": "status", "token": token})
            return result

        before = states()
        expected_roles = set(urls) | {"launcher"}
        assert set(before) == expected_roles, before
        assert len([role for role in urls if role.startswith("backend:")]) == 1, urls
        assert len({state["runtime_instance_id"] for state in before.values()}) == len(expected_roles), before
        original_level, original_pretty = before["gateway"]["level"], before["gateway"]["pretty"]
        workspace_ids = tuple(sorted(target["workspace_id"] for target in targets))
        configured_plugins = document["settings"]["gateway"]["plugins"]["workspace_defaults"]["entries"]
        expected_processes = [("gateway", ()), ("launcher", ()), ("backend", workspace_ids)] + [
            (f"{entry['package_id']}/{entry['plugin_id']}", (workspace_id,))
            for workspace_id in workspace_ids for entry in configured_plugins if entry["enabled"]
        ]

        def process_diagnostics():
            response = client.get(f"{gateway_url}/api/gateway/diagnostics").raise_for_status()
            envelope = response.json()
            assert response.headers["X-Request-ID"] == envelope["request_id"]
            diagnostic = envelope["data"]
            assert diagnostic["status"] == "ready", diagnostic
            processes = diagnostic["processes"]
            assert sorted((process["service"], tuple(sorted(process["workspace_ids"])))
                          for process in processes) == sorted(expected_processes), processes
            assert all(process["error"] is None and process["state"] is not None for process in processes), processes
            assert str(home) not in json.dumps(processes)
            by_instance = {process["state"]["runtime_instance_id"]: process for process in processes}
            assert len(by_instance) == len(processes), processes
            return diagnostic, by_instance

        _, diagnostic_before = process_diagnostics()

        def wait_for_settings(level: str, pretty: bool) -> None:
            deadline = time.monotonic() + 20
            last = None
            while time.monotonic() < deadline:
                last = client.get(f"{gateway_url}/api/gateway/config/reload-status").raise_for_status().json()["data"]
                if last["state"] in {"rejected", "conflict", "recovery_required"}:
                    raise AssertionError(last)
                actual = states()
                if last["state"] == "active" and all(
                    state["applied_revision"] == last["revision"] and state["level"] == level and state["pretty"] is pretty
                    for state in actual.values()
                ):
                    for role, state in actual.items():
                        assert state == before[role] | {"applied_revision": last["revision"], "level": level, "pretty": pretty}, role
                    diagnostic, by_instance = process_diagnostics()
                    assert by_instance.keys() == diagnostic_before.keys()
                    actual_by_instance = {state["runtime_instance_id"]: state for state in actual.values()}
                    for instance_id, process in by_instance.items():
                        current = process["state"]
                        previous = diagnostic_before[instance_id]
                        expected_state = previous["state"] | {
                            "applied_revision": last["revision"], "level": level, "pretty": pretty,
                        }
                        assert process == previous | {"state": expected_state}, process
                        if instance_id not in actual_by_instance:
                            continue
                        state = actual_by_instance[instance_id]
                        assert current | {"log_sink": state["log_sink"]} == state
                        if state["log_sink"] is None:
                            assert process["output_mode"] == "stdout-only"
                        else:
                            assert process["output_mode"] == "file"
                            sink = current["log_sink"]
                            assert sink | {"path": state["log_sink"]["path"]} == state["log_sink"] | {"log_id": sink["log_id"]}
                            assert sink["log_id"] in {log["log_id"] for log in diagnostic["logs"]}
                    for workspace_id, resource in resources:
                        snapshot = client.get(f"{gateway_url}/api/v1/resources/{resource['resource_id']}", headers={"X-BoxTeam-Workspace-Id": workspace_id}).raise_for_status().json()["data"]
                        assert resource_identity(snapshot) == resource_identities[resource["resource_id"]]
                    observed.append({"revision": last["revision"], "processes": actual, "diagnostics": diagnostic["processes"], "resources": resource_identities})
                    return
                time.sleep(0.05)
            raise AssertionError(f"产品日志热应用未结算: {last}")

        try:
            for level, pretty in (("debug", False), ("warning", True)):
                logging = document.setdefault("settings", {}).setdefault("gateway", {}).setdefault("logging", {})
                logging.setdefault("runtime", {}).update(level=level, pretty=pretty)
                path.write_text(json.dumps(document, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
                wait_for_settings(level, pretty)
        finally:
            path.write_text(original, encoding="utf-8")
        wait_for_settings(original_level, original_pretty)
        assert observed[-1]["revision"] == before["gateway"]["applied_revision"]
        debug_revision = observed[0]["revision"]
        warning_revision = observed[1]["revision"]
        contract = load_runtime_log_contract()
        for role, state in before.items():
            log_path = contract.path_for(contract.root_for(home), "gateway") if role == "gateway" else Path(state["log_sink"]["path"])
            text = log_path.read_text(encoding="utf-8")
            assert text.count(f"应用产品日志设置: revision={debug_revision}") == 1, role
            assert f"应用产品日志设置: revision={warning_revision}" not in text, role
    (artifacts / "runtime-logging-reload.json").write_text(json.dumps(observed, indent=2) + "\n", encoding="utf-8")


def _launcher_control(home: Path, payload: dict[str, object]) -> dict[str, object]:
    result = subprocess.run(
        ["node", "--input-type=module", "--eval", """
          import { readFileSync } from 'node:fs';
          import { gatewaySupervisorControlAddress, requestGatewaySupervisorControl }
            from './packages/launcher/src/gateway/control-channel.mjs';
          const input = JSON.parse(readFileSync(0, 'utf8'));
          try {
            const result = await requestGatewaySupervisorControl({
              address: gatewaySupervisorControlAddress(input.home), payload: input.payload, timeoutMs: 5000,
            });
            if (!result.handled) throw new Error('Launcher control 未监听');
            process.stdout.write(JSON.stringify(result.data));
          } catch (error) { process.stdout.write(JSON.stringify({ error: error.message })); }
        """],
        input=json.dumps({"home": str(home), "payload": {"operation": "runtime_logging", **payload}}),
        capture_output=True, text=True, check=True, timeout=10,
    )
    return json.loads(result.stdout)


def verify_runtime_logging_diagnostics_ui(gateway_url: str, *, artifacts: Path) -> None:
    """真实页面走 Gateway 初始化与管理入口；不拦截或伪造 API。"""
    chromium = os.environ.get("PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH") or shutil.which("chromium") or shutil.which("chromium-browser")
    if chromium is None:
        raise RuntimeError("日志诊断 Web 验收需要 Chromium")
    result = subprocess.run(
        ["bun", "tests/integration/clients/web/runtime_logging_diagnostics.mjs"],
        env=os.environ | {"BOXTEAM_BROWSER_BASE_URL": gateway_url, "BOXTEAM_BROWSER_ARTIFACTS": str(artifacts),
                          "PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH": chromium},
        capture_output=True, text=True, timeout=90, check=False,
    )
    (artifacts / "runtime-logging-web.raw").write_text(result.stdout + result.stderr, encoding="utf-8")
    assert result.returncode == 0, result.stdout + result.stderr


def verify_runtime_logging_controls(
    gateway_url: str, token: str, home: Path, *, launcher_pid: int, artifacts: Path,
) -> dict[str, dict[str, object]]:
    states: dict[str, dict[str, object]] = {}
    contract = load_runtime_log_contract()
    log_root = contract.root_for(home)
    with httpx.Client(timeout=5, trust_env=False) as client:
        workspaces = client.get(f"{gateway_url}/api/gateway/workspaces", headers={"X-Local-Token": token})
        workspaces.raise_for_status()
        listing = workspaces.json()["data"]
        active = listing["active_workspace"]
        assert active is not None
        target = next(item for item in listing["items"]
                      if {"gateway_id": item["gateway_id"], "workspace_id": item["workspace_id"]} == active)
        urls = {"gateway": f"{gateway_url}/api/gateway/internal/runtime-logging"}
        base = target["services"]["workspace_api"]["local_url"]
        assert base
        urls["backend"] = f"{base.rstrip('/')}/api/v1/internal/runtime-logging"
        authority_revision = client.get(urls["gateway"], headers={"X-Local-Token": token}).json()["data"]["applied_revision"]
        assert isinstance(authority_revision, str) and authority_revision
        for service, url in urls.items():
            headers = {"X-Local-Token": token}
            for invalid in (None, "wrong-token", "local-dev-token"):
                response = client.get(url, headers={} if invalid is None else {"X-Local-Token": invalid})
                assert response.status_code == 401, (service, response.text)
            assert client.get(url, headers=headers | {"Origin": "http://localhost"}).status_code == 403
            initial = client.get(url, headers=headers)
            initial.raise_for_status()
            before = initial.json()["data"]
            assert before["service"] == service
            assert before["applied_revision"] == authority_revision
            if service in {"backend", "gateway"}:
                assert initial.headers["X-Request-ID"] == initial.json()["request_id"]
            payload = {"runtime_instance_id": before["runtime_instance_id"], "expected_revision": before["applied_revision"],
                           "revision": f"control-{service}-debug", "level": "DEBUG", "pretty": False}
            for invalid in ({"pretty": "false"}, {"pretty": 0}, {"level": "warn"},
                            {"expected_revision": 1}, {"revision": " "}, {"unknown": True}):
                assert client.post(url, headers=headers, json=payload | invalid).status_code == 422
            applied = client.post(url, headers=headers, json=payload)
            applied.raise_for_status()
            debug = applied.json()["data"]
            assert debug == before | {"level": "debug", "pretty": False, "applied_revision": payload["revision"]}
            assert client.post(url, headers=headers, json=payload).json()["data"] == debug
            for conflict in ({"runtime_instance_id": "old-instance"}, {"revision": "late"}, {"pretty": True}):
                assert client.post(url, headers=headers, json=payload | conflict).status_code == 409
            assert client.get(url, headers=headers).json()["data"] == debug
            warning = payload | {"revision": f"control-{service}-warning", "expected_revision": debug["applied_revision"], "level": "warning", "pretty": True}
            assert client.post(url, headers=headers, json=warning).json()["data"]["level"] == "warning"
            assert client.post(url, headers=headers, json=payload).status_code == 409
            restore = payload | {"revision": before["applied_revision"], "expected_revision": warning["revision"], "level": before["level"], "pretty": before["pretty"]}
            final = client.post(url, headers=headers, json=restore).json()["data"]
            assert final["pid"] == before["pid"] and final["runtime_instance_id"] == before["runtime_instance_id"]
            states[service] = final
            log_path = (contract.path_for(log_root, "gateway") if service == "gateway"
                        else contract.path_for(log_root, service, httpx.URL(url).port))
            if service != "gateway":
                sink = before["log_sink"]
                assert sink["path"] == str(log_path) and sink["source"] == "gateway"
                assert sink["role"] == service
                identity = log_path.stat()
                assert (sink["device"], sink["inode"]) == (str(identity.st_dev), str(identity.st_ino))
                ownership = json.loads(log_path.with_name(log_path.name + ".owner.json").read_text())
                assert ownership["owner_id"] == sink["owner_id"]
                assert ownership["phase"] == "process" and ownership["pid"] == before["pid"]
            text = log_path.read_text(encoding="utf-8")
            assert text.count(f"应用产品日志设置: revision=control-{service}-debug") == 1
            assert f"应用产品日志设置: revision=control-{service}-warning" not in text
            assert token not in text

    for invalid in (None, "wrong-token", "local-dev-token"):
        assert "invalid runtime control token" in str(_launcher_control(home, {"action": "status", "token": invalid})["error"])
    before = _launcher_control(home, {"action": "status", "token": token})
    assert before["service"] == "launcher" and before["pid"] == launcher_pid
    launcher_sink = before["log_sink"]
    assert isinstance(launcher_sink, dict)
    assert launcher_sink["path"] == str(contract.path_for(log_root, "launcher"))
    assert launcher_sink["role"] == "launcher"
    assert before["applied_revision"] == authority_revision
    payload = {"runtime_instance_id": before["runtime_instance_id"], "expected_revision": before["applied_revision"],
                   "revision": "control-launcher-debug", "level": "debug", "pretty": False}
    debug = _launcher_control(home, {"action": "apply", "token": token, "payload": payload})
    assert debug["level"] == "debug" and debug["applied_revision"] == payload["revision"]
    assert _launcher_control(home, {"action": "apply", "token": token, "payload": payload}) == debug
    assert "运行实例已变化" in str(_launcher_control(home, {"action": "apply", "token": token, "payload": payload | {"runtime_instance_id": "old"}})["error"])
    restore = payload | {"revision": before["applied_revision"], "expected_revision": payload["revision"], "level": before["level"], "pretty": before["pretty"]}
    states["launcher"] = _launcher_control(home, {"action": "apply", "token": token, "payload": restore})
    assert states["launcher"]["pid"] == launcher_pid
    launcher_text = contract.path_for(log_root, "launcher").read_text(encoding="utf-8")
    assert launcher_text.count("应用产品日志设置: revision=control-launcher-debug") == 1
    assert len({state["runtime_instance_id"] for state in states.values()}) == len(states), states
    (artifacts / "runtime-logging-control.json").write_text(json.dumps(states, indent=2) + "\n", encoding="utf-8")
    return states
