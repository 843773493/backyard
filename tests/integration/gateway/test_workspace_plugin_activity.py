"""真实 Gateway 的 Workspace 插件活动通知、休眠切版与乱序收敛。"""

from __future__ import annotations

import hashlib
import json
import math
import time

import commentjson
import psutil
import pytest

from tests.support.plugin_package import install_plugin
from tests.support.processes.gateway import prepare_test_home
from tests.support.workspace_plugin_probe import _package


@pytest.mark.parametrize("workspace_plugin_case", ["normal"], indirect=True)
def test_workspace_activity_wakes_latest_version_and_ignores_stale_idle(
    workspace_plugin_case, request: pytest.FixtureRequest,
) -> None:
    client, context, _roots = workspace_plugin_case
    evidence: list[dict[str, object]] = []

    def send(method: str, path: str, body: dict[str, object] | None = None, *, headers: dict[str, str] | None = None):
        started = time.perf_counter()
        response = client.request(method, path, json=body, headers=headers, timeout=90)
        evidence.append({"method": method, "path": path, "status": response.status_code,
                         "bytes": len(response.content), "request_id": response.headers.get("X-Request-ID"),
                         "elapsed_ms": round((time.perf_counter() - started) * 1000, 3)})
        if not response.is_success:
            raise AssertionError(f"Gateway 请求失败: path={path}, status={response.status_code}, detail={response.text}")
        return response.json()["data"]

    def eventually(read, *, timeout: float = 30):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            value = read()
            if value is not None:
                return value
            time.sleep(0.05)
        pytest.fail("Workspace 插件状态未在真实 Gateway 收敛")

    def ready_binding(version: str, state: str) -> dict[str, object] | None:
        slot = status(state)
        if slot is not None and slot["binding"]["package_version"] == version:
            return slot
        return None

    gateway_id = send("GET", "/api/gateway/health")["gateway_id"]
    workspace, = [item for item in send("GET", "/api/gateway/workspaces")["items"] if item["system_default"]]
    workspace_id = workspace["workspace_id"]
    home = context.backyard_home_for_node(request.node.nodeid)
    home.mkdir(parents=True, exist_ok=True)
    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setenv("BACKYARD_HOME", str(home))
    prepare_test_home(home)
    from app.core.gateway_credentials import get_gateway_local_token
    control_token = get_gateway_local_token()

    def workspace_ready() -> dict[str, object] | None:
        response = client.get(f"/api/v1/workspaces/{workspace_id}/workspace", timeout=90)
        evidence.append({"method": "GET", "path": f"/api/v1/workspaces/{workspace_id}/workspace",
                         "status": response.status_code, "bytes": len(response.content),
                         "request_id": response.headers.get("X-Request-ID")})
        if response.status_code == 503:
            return None
        response.raise_for_status()
        return response.json().get("data")

    eventually(workspace_ready, timeout=90)
    # Gateway 启动受管 Backend 时会登记其实际代次；启动前读取的列表投影可能仍是旧代次。
    workspace, = [item for item in send("GET", "/api/gateway/workspaces")["items"]
                  if item["workspace_id"] == workspace_id]
    generation = workspace["backend_generation"]
    assert generation

    for version in ("1.0.0", "2.0.0"):
        archive = _package(context.artifacts_dir / f"activity-{version}.zip", package_id="activity.probe", version=version)
        install_plugin(lambda path, payload: client.post(path, json=payload), gateway_id=gateway_id,
                       path=str(archive), expected_digest=hashlib.sha256(archive.read_bytes()).hexdigest())

    source_path = f"/api/v1/workspaces/{workspace_id}/config/sources/workspace_root_mutable_override"

    def bind(version: str, operation: str) -> dict[str, object]:
        document = send("GET", source_path)
        source = commentjson.loads(document["jsonc"])
        source["settings"]["workspace"].setdefault("plugins", {})["runtime"] = {"entries": [{
            "package_id": "activity.probe", "plugin_id": "probe", "package_version": version, "enabled": True,
        }]}
        return send("PUT", source_path, {
            "gateway_id": gateway_id, "workspace_id": workspace_id,
            "source_key": "workspace_root_mutable_override", "jsonc": json.dumps(source),
            "base_file_digest": document["file_digest"], "base_layer_revision": document["layer_revision"],
            "base_layer_digest": document["layer_digest"], "expected_active_revision": document["active_revision"],
            "expected_active_digest": document["active_digest"], "idempotency_key": operation,
        })

    def status(state: str | None = None) -> dict[str, object] | None:
        slots = send("POST", "/api/gateway/service-plugins/status", {"gateway_id": gateway_id})["plugins"]
        match = next((item for item in slots if item["binding"].get("package_id") == "activity.probe"
                      and item["binding"].get("workspace_id") == workspace_id
                      and (state is None or item["state"] == state)), None)
        return match

    def activity(revision: int, active: bool) -> None:
        send("POST", f"/api/internal/service-plugins/workspaces/{workspace_id}/activity",
             {"activity_revision": revision, "active": active},
             headers={"X-Backyard-Backend-Generation": generation, "X-Local-Token": control_token})

    try:
        bind("1.0.0", "activity-enable-v1")
        sleeping_v1 = eventually(lambda: ready_binding("1.0.0", "sleeping"))
        assert sleeping_v1["instance"] is None

        bind("2.0.0", "activity-sleeping-version-switch")
        sleeping_v2 = eventually(lambda: ready_binding("2.0.0", "sleeping"))
        assert sleeping_v2["instance"] is None

        activity(2, True)
        ready_v2 = eventually(lambda: ready_binding("2.0.0", "ready"))
        instance_v2 = ready_v2["instance"]
        assert instance_v2 is not None and psutil.pid_exists(instance_v2["process_id"])

        activity(1, False)
        stale = client.post(
            f"/api/internal/service-plugins/workspaces/{workspace_id}/activity",
            json={"activity_revision": 99, "active": False},
            headers={"X-Backyard-Backend-Generation": "obsolete", "X-Local-Token": control_token},
        )
        assert stale.status_code == 403, stale.text
        assert status("ready")["instance"]["instance_id"] == instance_v2["instance_id"]

        activity(3, False)
        eventually(lambda: status("sleeping"))
        assert not psutil.pid_exists(instance_v2["process_id"])

        wake_started = time.perf_counter()
        activity(4, True)
        ready_again = eventually(lambda: ready_binding("2.0.0", "ready"))
        wake_elapsed_ms = round((time.perf_counter() - wake_started) * 1000, 3)
        assert ready_again["instance"]["instance_id"] != instance_v2["instance_id"]
        assert ready_again["attempt_id"] != ready_v2["attempt_id"]
        assert psutil.pid_exists(ready_again["instance"]["process_id"])

        # 从 Gateway 实际工作区入口读取一次冷样本与 20 次暖样本。这里计完整 HTTP 响应，
        # 插件启动则从认证活动通知到新实例 ready 单独计时。
        first = send("GET", f"/api/v1/workspaces/{workspace_id}/workspace")
        [send("GET", f"/api/v1/workspaces/{workspace_id}/workspace") for _ in range(20)]
        first_sample = evidence[-21]
        warm_samples = evidence[-20:]
        warm_ms = sorted(float(item["elapsed_ms"]) for item in warm_samples)
        latency = {
            "wake_to_plugin_ready_ms": wake_elapsed_ms,
            "first_workspace_read": first_sample,
            "warm_workspace_reads": warm_samples,
            "warm_ms": {
                "p50": warm_ms[math.ceil(len(warm_ms) * 0.50) - 1],
                "p95": warm_ms[math.ceil(len(warm_ms) * 0.95) - 1],
                "max": warm_ms[-1],
            },
        }
        assert first_sample["request_id"] and all(item["request_id"] for item in warm_samples)
        assert float(first_sample["elapsed_ms"]) <= 3000, latency
        assert latency["warm_ms"]["p95"] <= 500 and latency["warm_ms"]["max"] <= 1500, latency
        assert first["workspace_id"] == workspace_id
    finally:
        (context.artifacts_dir / "workspace-plugin-activity.json").write_text(
            json.dumps({"workspace_id": workspace_id, "backend_generation": generation,
                        "requests": evidence, "latency": latency if "latency" in locals() else None},
                       ensure_ascii=False, indent=2), encoding="utf-8",
        )
        monkeypatch.undo()
