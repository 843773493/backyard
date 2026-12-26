"""真实 Gateway 和受管双挂载沿关闭回执保存历史，年度统计使用真实 HTTP。"""

from __future__ import annotations

import asyncio
import json
import shutil
import sqlite3
import time
from collections import defaultdict
from collections.abc import AsyncIterator
from contextlib import closing
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from uuid import UUID

import commentjson
import httpx
import pytest

from app.core.sqlite_state import SQLiteStateDatabase
from app.core.workspace_identity import load_or_create_workspace_id
from app.gateway.control.provider_usage import (
    MIGRATIONS,
    UsageLedger,
    UsageQuery,
    UsageSync,
)
from app.gateway.credentials import load_or_create_gateway_id
from app.services.infrastructure.provider_usage.models import UsageAttempt, UsageMetrics
from app.services.infrastructure.provider_usage.store import UsageStore
from tests.harness.python.run_context import TestRunContext
from tests.support.ports import integration_ports_for_file
from tests.support.processes.gateway import (
    LOCAL_TOKEN_HEADERS,
    GatewayProcess,
    close_gateway_process,
    start_gateway_process,
)
from tests.support.target_gateway_network import (
    TargetGatewayNetwork,
    read_http_observations,
)
from tests.support.workspaces import (
    install_test_workspace_config,
    prepare_default_test_workspace,
)

READ = "/api/gateway/provider-usage"


def _seed_workspace(root: Path, workspace_id: str, gateway_id: str, amount: str, *, day: str, minutes: int) -> None:
    # 模拟过去年度的已提交计量，覆盖预览、交接及保留。上游金额是明确的测试数据。
    import app.services.infrastructure.provider_usage.store as owner

    class FrozenDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls.fromisoformat(day + "T23:55:00+00:00").astimezone(tz)

    with pytest.MonkeyPatch.context() as frozen:
        frozen.setattr(owner, "datetime", FrozenDateTime)
        store = UsageStore(root, workspace_id, gateway_id)
        try:
            store.commit([UsageAttempt(
                provider_id="removed-provider", provider_source="workspace", model="historical-model",
                model_id="historical-model", purpose="model_test", credential_ref="historic-ref",
                credential_version="2", attempt_id=f"past-{amount}", status="succeeded",
                started_at=(datetime.fromisoformat(day + "T23:40:00+00:00") + timedelta(minutes=minutes)).isoformat(),
                elapsed_ms=300, first_output_ms=100, quantities={"input_tokens": 50, "output_tokens": 20},
                upstream={"USD": amount}, reference={"EUR": "0.03"},
            )])
        finally:
            store.close()


@dataclass
class UsageCase:
    context: TestRunContext
    roots: tuple[Path, Path]
    backyard_home: Path
    gateway_id: str
    ids: tuple[str, str]
    client: httpx.AsyncClient
    gateway: GatewayProcess

    async def data(self, method: str, path: str, **kwargs):
        response = await self.client.request(method, path, **kwargs)
        assert response.status_code == 200, response.text
        payload = response.json()
        assert response.headers["X-Request-ID"] == payload["request_id"]
        return payload["data"]

    async def restart(self) -> None:
        await asyncio.to_thread(close_gateway_process, self.gateway)
        self.gateway = await asyncio.to_thread(
            start_gateway_process, workspace_root=self.roots[0], default_backend_url=None, port=self.gateway.port,
            backyard_home=self.backyard_home, artifacts_dir=self.context.artifacts_dir / "gateway-restarted",
        )


@pytest.fixture
async def two_workspaces(request: pytest.FixtureRequest) -> AsyncIterator[UsageCase]:
    context = TestRunContext.from_test_file(Path(request.node.path)).prepare()
    roots = (context.workspace_root / "primary", context.workspace_root / "secondary")
    home = context.backyard_home_for_node(request.node.nodeid)
    gateway_id = load_or_create_gateway_id(home / "state/gateway/identity.json")
    last_year = datetime.now(UTC).year - 1
    workspace_ids: list[str] = []
    for root, amount, day in zip(roots, ("13", "6"), (30, 31), strict=True):
        prepare_default_test_workspace(workspace_root=root, template_root=Path.cwd() / "tests/fixtures/workspaces/default_test_workspace",
                                       fresh_identity=True)
        if root == roots[1]:
            config = install_test_workspace_config(workspace_root=root, config_path=Path.cwd() / "configs/tests/workspace/default.jsonc",
                                                   schema_path=Path.cwd() / "configs/workspace_schema.jsonc")
            source = commentjson.loads(config.read_text(encoding="utf-8"))
            source["settings"]["workspace"]["llm"]["providers"]["removed-provider"] = {
                "config_ref": "#/profiles/provider.primary",
                "models": {"historical-model": {"model": "historical-model", "config_ref": "context:provider/removed-provider"}},
            }
            config.write_text(json.dumps(source, ensure_ascii=False), encoding="utf-8")
        workspace_id = load_or_create_workspace_id(root)
        workspace_ids.append(workspace_id)
        _seed_workspace(root, workspace_id, gateway_id, amount, day=f"{last_year}-12-{day}", minutes=5)
    primary, secondary = workspace_ids
    port = integration_ports_for_file(Path(request.node.path)).port(20)
    handle = await asyncio.to_thread(
        start_gateway_process, workspace_root=roots[0], default_backend_url=None, port=port,
        backyard_home=home, artifacts_dir=context.artifacts_dir / "gateway",
    )
    async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}", headers=LOCAL_TOKEN_HEADERS, timeout=60, trust_env=False) as client:
        case = UsageCase(context, roots, home, gateway_id, (primary, secondary), client, handle)
        try:
            async with asyncio.timeout(45):
                while (await client.get("/api/v1/health", headers={"X-Backyard-Workspace-Id": primary})).status_code != 200:
                    await asyncio.sleep(0.2)
            added = await case.data("POST", "/api/gateway/workspaces/local", json={"root_path": str(roots[1]), "name": "Secondary"})
            assert {item["workspace_id"] for item in added["items"]} == {primary, secondary}
            assert len({item["backend_generation"] for item in added["items"]}) == 1
            yield case
        finally:
            await asyncio.to_thread(close_gateway_process, case.gateway)


async def test_gateway_retains_previous_year_after_stop_remove_and_directory_erasure(two_workspaces: UsageCase) -> None:
    case = two_workspaces
    primary, secondary = case.ids
    gateway_id = case.gateway_id
    headers = {"X-Backyard-Target-Gateway-Id": gateway_id}
    last_year = datetime.now(UTC).year - 1
    dates = {"start_day": f"{last_year}-01-01", "end_day": f"{last_year}-12-31"}
    async with asyncio.timeout(30):
        while (before := await case.data("GET", READ, params=dates, headers=headers))["metrics"]["attempts"] != 2:
            await asyncio.sleep(0.1)
    active_pid = (await case.data("GET", "/api/v1/workspace", headers={"X-Backyard-Workspace-Id": primary}))["runtime"]["pid"]
    await case.data("POST", f"/api/gateway/workspaces/{secondary}/runtime/stop")
    removed = await case.data("DELETE", f"/api/gateway/workspaces/{secondary}")
    assert secondary not in {item["workspace_id"] for item in removed["items"]}
    assert (await case.data("GET", "/api/v1/workspace", headers={"X-Backyard-Workspace-Id": primary}))["runtime"]["pid"] == active_pid
    config = case.roots[1] / ".bkyd/workspace.jsonc"
    assert "removed-provider" in commentjson.loads(config.read_text(encoding="utf-8"))["settings"]["workspace"]["llm"]["providers"]
    config.unlink()
    shutil.rmtree(case.roots[1])
    await case.restart()
    report = await case.data("GET", READ, params=dates, headers=headers)
    assert report["metrics"] == before["metrics"]
    assert report["days"] == before["days"]
    assert report["providers"] == before["providers"]
    assert report["models"] == ["historical-model"]
    assert report["purposes"] == ["model_test"]
    assert report["credentials"] == [{"credential_ref": "historic-ref", "credential_version": "2"}]
    assert report["metrics"]["upstream"] == {"USD": "19"}
    assert report["metrics"]["reference"] == {"EUR": "0.06"}
    assert report["metrics"]["quantities"] == {"input_tokens": 100, "output_tokens": 40}
    assert len(report["days"]) == 2
    historical = next(source for source in report["sources"] if source["workspace_id"] == secondary)
    assert historical["removed"] and historical["closed"] and not historical["pending"]
    for workspace_id, amount in [(primary, "13"), (secondary, "6")]:
        one = await case.data("GET", READ, params={**dates, "workspace_id": workspace_id}, headers=headers)
        assert one["metrics"]["upstream"] == {"USD": amount}
    assert not case.roots[1].exists()
    local = case.roots[0] / ".bkyd/usage/provider-usage.sqlite"
    with closing(sqlite3.connect(local)) as db:
        assert db.execute("SELECT count(*) FROM usage_attempt").fetchone()[0] == 0
    mirrored = case.backyard_home / "state/provider-usage.sqlite"
    with closing(sqlite3.connect(mirrored)) as db:
        assert {item[0] for item in db.execute("SELECT name FROM sqlite_master WHERE type='table'")} == {
            "schema_migrations", "usage_sources", "usage_days", "usage_provider_days",
        }
    (case.context.artifacts_dir / "provider-usage-cross-year.json").write_text(
        json.dumps({"before": before, "after": report, "date_range": dates}, ensure_ascii=False, indent=2), encoding="utf-8",
    )


def _seed_annual(path: Path, gateway_id: str) -> tuple[list[str], int]:
    workspaces = [str(UUID(int=index + 1)) for index in range(1000)]
    first = date(2025, 1, 1)
    dates = [first + timedelta(days=index * 3) for index in range(122)]
    now = "2026-01-01T00:00:00+00:00"
    db = SQLiteStateDatabase(path=path, schema_version=len(MIGRATIONS), migrations=MIGRATIONS)
    try:
        with closing(db.connection()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.executemany("INSERT INTO usage_sources VALUES (?,?,?,?,?,?,?,?,?,?,?,?)", (
                (gateway_id, wid, "perf", len(dates), len(dates), "2024-01-01T00:00:00+00:00", now, 0, 1, 0, 1, "perf")
                for wid in workspaces
            ))
            templates = {n: UsageMetrics(attempts=1, succeeded=1, upstream_samples=1, upstream={"USD": str(n)},
                                         quantities={"input_tokens": n, "output_tokens": n + 1}).model_dump_json()
                         for n in range(1, 1025)}
            totals = defaultdict(lambda: [0, 0])

            def groups():
                for index, wid in enumerate(workspaces):
                    for offset, day in enumerate(dates):
                        provider = f"provider-{(index + offset) % 24}"
                        amount = (index * 151 + offset * 113) % len(templates) + 1
                        key = (day.isoformat(), provider)
                        totals[key][0] += 1
                        totals[key][1] += amount
                        yield (gateway_id, wid, key[0], provider, "shared", f"model-{(index + offset) % 48}",
                               ("agent", "embedding", "compaction")[index % 3], f"ref-{index % 48}",
                               str(index % 4), offset + 1, templates[amount])

            conn.executemany("INSERT INTO usage_days VALUES (?,?,?,?,?,?,?,?,?,?,?)", groups())
            conn.executemany("INSERT INTO usage_provider_days VALUES (?,?,?,?,?)", (
                (gateway_id, day, provider, "shared", UsageMetrics(
                    attempts=count, succeeded=count, upstream_samples=count, upstream={"USD": str(total)},
                    quantities={"input_tokens": total, "output_tokens": total + count},
                ).model_dump_json()) for (day, provider), (count, total) in totals.items()
            ))
    finally:
        db.close()
    return workspaces, len(workspaces) * len(dates)


def test_annual_provider_usage_budget(request: pytest.FixtureRequest) -> None:
    context = TestRunContext.from_test_file(Path(request.node.path)).prepare()
    root = context.workspace_root
    root.mkdir(exist_ok=True)
    load_or_create_workspace_id(root)
    home = context.backyard_home_for_node(request.node.nodeid)
    identity = home / "state/gateway/identity.json"
    gateway_id = load_or_create_gateway_id(identity)
    path = home / "state/provider-usage.sqlite"
    _, rows = _seed_annual(path, gateway_id)
    with closing(sqlite3.connect(path)) as conn:
        plan = conn.execute("EXPLAIN QUERY PLAN SELECT metrics FROM usage_provider_days WHERE gateway_id=? AND day BETWEEN ? AND ?",
                            (gateway_id, "2025-01-01", "2025-12-31")).fetchall()
    assert any("USING PRIMARY KEY (gateway_id=? AND day>? AND day<?)" in line[-1] for line in plan)
    port = integration_ports_for_file(Path(request.node.path)).port(35)
    gateway = start_gateway_process(workspace_root=root, default_backend_url=None, port=port,
                                    backyard_home=home, artifacts_dir=context.artifacts_dir / "budget-gateway",
                                    bootstrap_workspace=False)
    samples = []
    try:
        with httpx.Client(base_url=f"http://127.0.0.1:{port}", trust_env=False, timeout=30,
                          headers={**LOCAL_TOKEN_HEADERS, "X-Backyard-Target-Gateway-Id": gateway_id}) as client:
            for _ in range(21):
                started = time.perf_counter()
                response = client.get(READ, params={"start_day": "2025-01-01", "end_day": "2025-12-31"})
                latency = (time.perf_counter() - started) * 1000
                assert response.status_code == 200, response.text[:1000]
                payload = response.json()
                assert response.headers["X-Request-ID"] == payload["request_id"]
                assert payload["data"]["metrics"]["attempts"] == rows
                assert len(payload["data"]["sources"]) == 1000
                samples.append({"ms": latency, "bytes": len(response.content), "request_id": payload["request_id"]})
    finally:
        close_gateway_process(gateway)
        warm = sorted(sample["ms"] for sample in samples[1:])
        (context.artifacts_dir / "provider-usage-budget.json").write_text(json.dumps({
            "historical_workspaces": 1000, "providers": 24, "models": 48, "daily_groups": rows, "query_plan": plan,
            "database_bytes": path.stat().st_size, "client_requests": len(samples), "samples": samples,
            "warm_ms": {"p50": warm[(len(warm)-1)//2], "p95": warm[(95*len(warm)+99)//100-1], "max": warm[-1]} if warm else {},
        }, indent=2), encoding="utf-8")
    assert len(samples) == 21
    assert samples[0]["ms"] <= 3000
    assert warm[18] <= 500 and warm[-1] <= 1500
    assert max(sample["bytes"] for sample in samples) <= 512 * 1024


def test_moved_workspace_is_accounted_by_origin_and_explicit_connection(
    target_gateway_network: TargetGatewayNetwork, tmp_path: Path,
) -> None:
    network = target_gateway_network
    entrance, native = network.clients
    local_id, remote_id = network.gateway_ids
    topology = json.loads((network.context.artifacts_dir / "topology.json").read_text(encoding="utf-8"))
    historical_id = load_or_create_workspace_id(tmp_path)
    # 同一离线工作区前后挂入两个 Gateway，沿两个 owner 交接。网络部分只验证真实授权与读取。
    for gateway_id, home, amount in zip(network.gateway_ids, network.gateway_homes, ("13", "6"), strict=True):
        _seed_workspace(tmp_path, historical_id, gateway_id, amount, day="2025-12-31", minutes=1)
        ledger = UsageLedger(gateway_id, home / "state/provider-usage.sqlite")
        store = UsageStore(tmp_path, historical_id, gateway_id)
        try:
            for closed in (False, True):
                page = UsageSync.model_validate(store.page(closed=closed))
                store.acknowledge(asyncio.run(ledger.receive(historical_id, page)))
        finally:
            store.close()
    connections = set()
    for username in ("usage-first", "usage-second"):
        registered = entrance.post("/api/gateway/remote-gateways", json={
            "name": username, "host": "127.0.0.1", "port": 22, "username": username,
            "private_key_path": topology["private_key"], "remote_gateway_port": topology["ports"][3],
        }).raise_for_status().json()["data"]
        projected, = [item for item in registered["items"] if item["gateway_id"] == remote_id]
        connections = {item["gateway_connection_id"] for item in projected["remote_gateways"]}
    first, second = sorted(connections)
    dates = {"start_day": "2025-01-01", "end_day": "2025-12-31"}

    def read(client: httpx.Client, target: str, connection: str | None = None) -> httpx.Response:
        params = dates | ({"gateway_connection_id": connection} if connection else {})
        return client.get(READ, params=params, headers={"X-Backyard-Target-Gateway-Id": target})

    assert read(entrance, remote_id).status_code == 404
    expected = read(native, remote_id).raise_for_status().json()["data"]
    assert expected["metrics"]["upstream"] == {"USD": "6"}
    for connection in (first, second):
        response = read(entrance, remote_id, connection).raise_for_status()
        assert response.json()["data"] == expected
        request_id = response.headers["X-Request-ID"]
        assert len(read_http_observations(network.observation_paths["gateway-b"], request_id)) == 1
        for role in ("backend-a", "backend-b"):
            assert not read_http_observations(network.observation_paths[role], request_id)
    entrance.delete(f"/api/gateway/remote-gateways/{first}").raise_for_status()
    assert read(entrance, remote_id, first).status_code == 404
    assert read(entrance, remote_id, second).raise_for_status().json()["data"] == expected
    assert read(entrance, local_id).raise_for_status().json()["data"]["metrics"]["upstream"] == {"USD": "13"}
    with httpx.Client(base_url=native.base_url, headers={"X-Backyard-Workspace-Id": network.workspace_id},
                      trust_env=False) as workspace:
        assert read(workspace, remote_id).status_code == 401


async def test_unconfirmed_pages_resume_from_original_workspace_after_forced_detach(tmp_path: Path) -> None:
    root = tmp_path / "workspace"
    root.mkdir()
    workspace_id = load_or_create_workspace_id(root)
    gateway_id = load_or_create_gateway_id(tmp_path / "gateway/identity.json")
    ledger = UsageLedger(gateway_id, tmp_path / "gateway/provider-usage.sqlite")
    query = UsageQuery(start_day=date(2025, 12, 30), end_day=date(2025, 12, 31))
    for day, amount in (("2025-12-30", "13"), ("2025-12-31", "6")):
        _seed_workspace(root, workspace_id, gateway_id, amount, day=day, minutes=1)
    store = UsageStore(root, workspace_id, gateway_id)
    try:
        page = UsageSync.model_validate(store.page(limit=1))
        assert page.revision < page.latest_revision
        # 第一次提交成功但未收到确认，跨日积压仍在原工作区。
        await ledger.receive(workspace_id, page)
        assert store.page(limit=1)["after_revision"] == 0
        with pytest.raises(ValueError, match="未结清"):
            await ledger.require_settled(workspace_id, False)
        await ledger.require_settled(workspace_id, True)
        assert ledger.query(query, set(), set()).sources[0].pending
    finally:
        store.close(clean=False)
    # 用原 owner 重新打开，不复制明细或恢复单次请求。
    resumed = UsageLedger(gateway_id, ledger.path)
    store = UsageStore(root, workspace_id, gateway_id)
    try:
        expected = UsageSync.model_validate(store.page())
        assert len(expected.groups) == 2
        for closed in (False, True):
            page = UsageSync.model_validate(store.page(limit=1, closed=closed))
            store.acknowledge(await resumed.receive(workspace_id, page))
        assert not store.page()["groups"]
        await resumed.require_settled(workspace_id, False)
        result = resumed.query(query, set(), set())
        assert result.metrics.upstream == {"USD": "19"}
        assert result.sources[0].has_gap and result.sources[0].closed and not result.sources[0].pending
        assert [(d.day, d.metrics) for d in result.days] == [(g.day, g.metrics) for g in expected.groups]
        with closing(sqlite3.connect(ledger.path)) as db:
            rows = db.execute("""SELECT day, provider_id, provider_source, model, purpose, credential_ref,
                                 credential_version, revision, metrics FROM usage_days ORDER BY revision""")
            assert [(*row[:-1], UsageMetrics.model_validate_json(row[-1])) for row in rows] == [
                (g.day, g.provider_id, g.provider_source, g.model, g.purpose, g.credential_ref,
                 g.credential_version, g.revision, g.metrics) for g in expected.groups
            ]
    finally:
        store.close()
