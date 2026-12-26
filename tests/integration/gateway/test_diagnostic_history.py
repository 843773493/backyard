"""通过独立 Gateway 验证配置回执、完成计数和重启后的历史。"""

import asyncio
import hashlib
import json
import time
from contextlib import ExitStack
from itertools import chain
from pathlib import Path

import commentjson
import httpx
import psutil
import pytest
from backyard_plugin_sdk.observation import (
    RuntimeProcessResources,
    StatisticsRuntimeSettings,
)

from app.core.identifier import create_prefixed_id
from app.gateway.runtime import diagnostic_history as diagnostics
from app.gateway.runtime.diagnostic_history import (
    DAY,
    HOUR,
    MINUTE,
    DiagnosticHistory,
    history_path,
    open_history,
)
from app.protocol.gateway_http import TARGET_GATEWAY_ID_HEADER
from tests.harness.python.run_context import TestRunContext
from tests.integration.gateway.config.test_source_edit import LOCAL, SourceGateway
from tests.support.ports import integration_ports_for_file
from tests.support.processes.gateway import (
    LOCAL_TOKEN_HEADERS,
    close_gateway_process,
    start_gateway_process,
)
from tests.support.processes.workspace import (
    close_backend_process,
    start_backend_process,
    workspace_backend_id_for_root,
)

ENDPOINT = "/api/gateway/diagnostics/history"


def _page(client: httpx.Client, gateway_id: str, kind: str, **params) -> httpx.Response:
    response = client.get(ENDPOINT, headers={TARGET_GATEWAY_ID_HEADER: gateway_id},
                          params={"kind": kind, "window_ms": DAY, **params}).raise_for_status()
    assert response.headers["X-Request-ID"] == response.json()["request_id"]
    return response


def _observation(client: httpx.Client) -> dict:
    return client.get("/api/gateway/diagnostics", params={"include_tail": "false"}).raise_for_status().json()["data"]["observation"]


def _configure(case: SourceGateway, *, telemetry: bool, statistics: bool, key: str,
               interval: int = 5000, expected_revision: str | None = None) -> dict:
    config = commentjson.loads(case.document(LOCAL)["jsonc"])
    gateway = config.setdefault("settings", {}).setdefault("gateway", {})
    gateway["telemetry"] = {"runtime": {"enabled": telemetry}}
    gateway["statistics"] = {"runtime": {"enabled": statistics, "collection_interval_ms": interval}}
    saved, _ = case.edit(LOCAL, json.dumps(config), key)
    assert saved["edit"]["state"] == "active", saved["status"]
    status = _observation(case.client)
    assert status["applied_revision"] == saved["status"]["revision"]
    assert expected_revision != status["applied_revision"]
    assert status["telemetry"] == {"enabled": telemetry, "sample_ratio": 1, "sample_buffer_limit": 256}
    assert status["statistics"] == {"enabled": statistics, "collection_interval_ms": interval}
    return status


def test_real_gateway_applies_switches_and_recovers_history(plugin_control_gateway, request: pytest.FixtureRequest) -> None:
    client, context, restart = plugin_control_gateway
    home = context.backyard_home_for_node(request.node.nodeid)
    case = SourceGateway(client, home / "config", context.artifacts_dir)
    health = client.get("/api/gateway/health").raise_for_status().json()["data"]
    gateway_id = health["gateway_id"]
    initial = _observation(client)
    assert not initial["telemetry"]["enabled"] and not initial["statistics"]["enabled"]
    assert _page(client, gateway_id, "http").json()["data"]["http_totals"] == []
    assert not history_path(home).exists()
    assert client.get(ENDPOINT, params={"kind": "http", "window_ms": DAY}).status_code == 422

    telemetry = _configure(case, telemetry=True, statistics=False, key="telemetry", expected_revision=initial["applied_revision"])
    for _ in range(260):
        client.get("/api/gateway/health").raise_for_status()
    reported = _observation(client)
    assert len(reported["samples"]) == 256 and reported["requests"] is None
    assert not history_path(home).exists()

    selected = _configure(case, telemetry=False, statistics=True, key="statistics", interval=1_000,
                          expected_revision=telemetry["applied_revision"])
    assert selected["samples"] == [] and selected["processes"][0]["service"] == "gateway"
    assert {row["source"] for row in _page(client, gateway_id, "resources").json()["data"]["resources"]} == {"gateway"}
    retired = _configure(case, telemetry=False, statistics=True, key="interval", interval=5_000,
                         expected_revision=selected["applied_revision"])
    client.get("/api/gateway/health").raise_for_status()
    _configure(case, telemetry=False, statistics=False, key="disabled", expected_revision=retired["applied_revision"])
    page = _page(client, gateway_id, "http").json()["data"]
    assert not page["enabled"] and page["http_totals"][0]["requests"] > 0 and not page["error"]
    for _ in range(5):
        client.get("/api/gateway/health").raise_for_status()
    assert _page(client, gateway_id, "http").json()["data"]["http_totals"] == page["http_totals"]
    with open_history(home, read_only=True) as db:
        assert [tuple(row) for row in db.execute("SELECT revision,closed FROM collection_coverage ORDER BY start_ms")] == [
            (selected["applied_revision"], 1), (retired["applied_revision"], 1),
        ]

    restart()
    assert _observation(client)["samples"] == []
    restarted = _page(client, gateway_id, "http").json()["data"]
    assert restarted["http_totals"] == page["http_totals"] and not restarted["error"]
    aggregate = _page(client, gateway_id, "resources").json()["data"]["resources"]
    assert aggregate and {row["precision"] for row in aggregate} == {"minute"}


def _timed_requests(client: httpx.Client, gateway_id: str, kind: str, window_end: int) -> dict:
    samples = []
    for _ in range(21):
        started = time.perf_counter_ns()
        response = _page(client, gateway_id, kind, end_ms=window_end, window_ms=30 * DAY, limit=100)
        elapsed = (time.perf_counter_ns() - started) / 1e6
        data = response.json()["data"]
        assert data["gateway_id"] == gateway_id and data["error"] is None
        assert len(data[kind]) == 100 and data["has_more"]
        samples.append({"elapsed_ms": elapsed, "request_id": response.headers["X-Request-ID"], "bytes": len(response.content)})
    warm = sorted(row["elapsed_ms"] for row in samples[1:])
    return {"samples": samples, "warm_p50_ms": warm[9], "warm_p95_ms": warm[18], "warm_max_ms": warm[-1]}


def _wal_transactions(path: Path) -> int:
    wal = path.with_name(path.name + "-wal")
    data = wal.read_bytes() if wal.exists() else b""
    if not data:
        return 0
    # WAL 帧的数据库页数非零表示事务提交。持读事务避免测量期间重置 WAL。
    page_bytes = int.from_bytes(data[8:12])
    return sum(int.from_bytes(data[offset + 4:offset + 8]) != 0
               for offset in range(32, len(data), page_bytes + 24))


def _collection_cost(client: httpx.Client, case: SourceGateway, home: Path) -> dict:
    process = psutil.Process(client.get("/api/gateway/health").raise_for_status().json()["data"]["process_id"])
    path = history_path(home)
    wal = path.with_name(path.name + "-wal")
    results = {}
    with open_history(home, read_only=True) as db:
        db.execute("SELECT COUNT(*) FROM schema_migrations").fetchone()
        for enabled in (False, True):
            before_transactions = _wal_transactions(path)
            before_disk = path.stat().st_size + (wal.stat().st_size if wal.exists() else 0)
            if enabled:
                _configure(case, telemetry=False, statistics=True, interval=1000, key="cost-enabled")
            before = process.cpu_times()
            before_rss = process.memory_info().rss
            started = time.perf_counter()
            for _ in range(120):
                client.get("/api/gateway/health").raise_for_status()
                time.sleep(0.025)
            elapsed = time.perf_counter() - started
            after = process.cpu_times()
            after_rss = process.memory_info().rss
            observed = _observation(client)
            if enabled:
                assert observed["requests"]["count"] >= 120 and observed["processes"]
                _configure(case, telemetry=False, statistics=False, key="cost-disabled")
            after_disk = path.stat().st_size + (wal.stat().st_size if wal.exists() else 0)
            results["enabled" if enabled else "disabled"] = {
                "workload_requests": 120, "statistics_interval_ms": 1000 if enabled else None,
                "elapsed_s": elapsed, "cpu_user_s": after.user - before.user,
                "cpu_system_s": after.system - before.system, "rss_before_bytes": before_rss,
                "rss_after_bytes": after_rss,
                "diagnostic_transactions_including_configure_and_stop": _wal_transactions(path) - before_transactions,
                "diagnostic_disk_growth_including_wal_bytes": after_disk - before_disk,
            }
    assert results["disabled"]["diagnostic_transactions_including_configure_and_stop"] == 0
    assert 2 <= results["enabled"]["diagnostic_transactions_including_configure_and_stop"] <= 3
    return results


def test_real_gateway_counts_target_proxy_completions(request: pytest.FixtureRequest,
                                                       integration_workspace_root_path: str) -> None:
    context = TestRunContext.from_test_file(Path(request.node.path)).prepare()
    home = context.backyard_home_for_node(request.node.nodeid)
    workspace = Path(integration_workspace_root_path)
    ports = integration_ports_for_file(context.test_file)
    with ExitStack() as cleanup:
        backend = start_backend_process(workspace_root=str(workspace), port=ports.port(0), log_name="diagnostics-backend")
        cleanup.callback(close_backend_process, backend)
        gateway = start_gateway_process(workspace_root=workspace, default_backend_url=f"http://127.0.0.1:{backend.port}",
                                        port=ports.port(1), backyard_home=home, artifacts_dir=context.artifacts_dir)
        cleanup.callback(close_gateway_process, gateway)
        client = cleanup.enter_context(httpx.Client(base_url=f"http://127.0.0.1:{gateway.port}",
                                                  headers=LOCAL_TOKEN_HEADERS, timeout=10, trust_env=False))
        case = SourceGateway(client, home / "config", context.artifacts_dir)
        gateway_id = client.get("/api/gateway/health").raise_for_status().json()["data"]["gateway_id"]
        _configure(case, telemetry=False, statistics=True, key="proxy-statistics")
        headers = {"X-Backyard-Workspace-Id": workspace_backend_id_for_root(workspace)}
        assert client.get("/api/v1/workspace", headers=headers).status_code == 200
        assert client.get("/api/v1/sessions/" + create_prefixed_id("ses"), headers=headers).status_code == 404
        data = _page(client, gateway_id, "http").json()["data"]
        actual, proxy = data["http_totals"]
        assert actual["scope"] == "all" and actual["requests"] > proxy["requests"]
        assert (proxy["scope"], proxy["requests"], proxy["failures"]) == ("proxy", 2, 1)


def test_history_roundtrip_and_collection_cost(plugin_control_gateway, request: pytest.FixtureRequest,
                                                monkeypatch: pytest.MonkeyPatch) -> None:
    client, context, restart = plugin_control_gateway
    home = context.backyard_home_for_node(request.node.nodeid)
    gateway_id = client.get("/api/gateway/health").raise_for_status().json()["data"]["gateway_id"]
    end = time.time_ns() // 1_000_000
    start = end // HOUR * HOUR - 30 * DAY + HOUR

    async def seed() -> None:
        now = start
        with monkeypatch.context() as clock:
            clock.setattr(diagnostics, "_now", lambda: now)
            clock.setattr(diagnostics, "_monotonic", lambda: now / 1000)
            owner = DiagnosticHistory(home, gateway_id, "recorded-instance")
            await owner.configure(StatisticsRuntimeSettings(enabled=True), "recorded-revision")
            for minute in chain(range(0, 29 * 24 * 60, 60), range(29 * 24 * 60, 30 * 24 * 60 - 60)):
                now = start + minute * MINUTE
                owner.request(120, minute % 19 == 0, minute % 2 == 0)
                await owner.resources([
                    (RuntimeProcessResources(service=source, pid=pid, rss_bytes=50_000 + minute, cpu_seconds=minute / 10), 1.0)
                    for source, pid in (("gateway", 1), ("backend", 2), ("plugin", 3))
                ])
            await owner.close()

    # 历史通过独立 fixture 写入，真实 Gateway 只承担正常采集和 HTTP 查询。
    asyncio.run(seed())
    path = history_path(home)
    with open_history(home, read_only=True) as db:
        size = {table: db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
                for table in ("http_history", "resource_history", "collection_coverage")}
    restart()
    payload = {"size": size, "database_bytes": path.stat().st_size, "window_ms": 30 * DAY,
               "source_sha256": hashlib.sha256(Path(diagnostics.__file__).read_bytes()).hexdigest()}
    for kind in ("http", "resources"):
        payload[kind] = _timed_requests(client, gateway_id, kind, end)
    payload["collection_cost"] = _collection_cost(client, SourceGateway(client, home / "config", context.artifacts_dir), home)
    output = context.artifacts_dir / "diagnostic-history-performance.json"
    output.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    for kind in ("http", "resources"):
        timings = payload[kind]
        assert timings["samples"][0]["elapsed_ms"] <= 3000
        assert timings["warm_p95_ms"] <= 500 and timings["warm_max_ms"] <= 1500
        assert max(sample["bytes"] for sample in timings["samples"]) <= 512 * 1024
