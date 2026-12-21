"""真实 Gateway 文件入口、HTTP、消费者与 SQLite 的同组故障结算。"""

from __future__ import annotations

import json
import sqlite3
import time
from collections.abc import Iterator
from contextlib import ExitStack
from dataclasses import dataclass
from pathlib import Path

import httpx
import pytest

from configs.runtime import read_jsonc_object
from tests.harness.python.run_context import TestRunContext
from tests.support.ports import integration_ports_for_file
from tests.support.processes.gateway import (
    LOCAL_TOKEN_HEADERS,
    close_gateway_process,
    start_gateway_process,
)
from tests.support.processes.workspace import (
    close_backend_process,
    start_backend_process,
)


@dataclass(frozen=True)
class SettlementGateway:
    client: httpx.Client
    home: Path
    artifacts: Path

    def state(self) -> dict:
        with sqlite3.connect(f"file:{self.home / 'state/gateway/gateway.sqlite'}?mode=ro", uri=True) as db:
            db.row_factory = sqlite3.Row
            return {
                name: [dict(row) for row in db.execute(
                    f"SELECT * FROM {table} WHERE config_domain='gateway'"
                )]
                for name, table in (
                    ("active", "config_active_snapshot"),
                    ("pending", "config_pending_candidate"),
                    ("claim", "config_apply_claim"),
                    ("journals", "config_apply_journal"),
                )
            }

    def read(self, endpoint: str) -> dict:
        response = self.client.get(endpoint)
        response.raise_for_status()
        body = response.json()
        if endpoint.startswith("/api/"):
            assert body["request_id"] == response.headers["X-Request-ID"]
            return body["data"]
        return body


@pytest.fixture
def settlement_gateway(
    request: pytest.FixtureRequest, integration_workspace_root_path: str,
) -> Iterator[SettlementGateway]:
    context = TestRunContext.from_test_file(Path(request.node.path)).prepare()
    workspace = Path(integration_workspace_root_path)
    home = context.backyard_home_for_node(request.node.nodeid)
    ports = integration_ports_for_file(Path(request.node.path))
    with ExitStack() as resources:
        backend = start_backend_process(
            workspace_root=str(workspace), port=ports.port(0), log_name="settlement-backend",
        )
        resources.callback(close_backend_process, backend)
        gateway = start_gateway_process(
            workspace_root=workspace, default_backend_url=f"http://127.0.0.1:{backend.port}",
            port=ports.port(1), backyard_home=home, artifacts_dir=context.artifacts_dir,
            asgi_app="tests.integration.gateway.config.apply_settlement_app:app",
            extra_env={"BACKYARD_SETTLEMENT_TEST_SCENARIO": request.node.callspec.params["scenario"]},
        )
        resources.callback(close_gateway_process, gateway)
        client = resources.enter_context(httpx.Client(
            base_url=f"http://127.0.0.1:{gateway.port}", headers=LOCAL_TOKEN_HEADERS,
            timeout=10, trust_env=False,
        ))
        yield SettlementGateway(client, home, context.artifacts_dir)


@pytest.mark.parametrize("scenario", [
    "precommit", "confirmation_loss", "postcommit_cleanup", "turnover",
])
def test_gateway_apply_settlement_preserves_authoritative_result_and_generation(
    settlement_gateway: SettlementGateway, scenario: str,
) -> None:
    case = settlement_gateway
    before = case.state()
    runtime_before = case.read("/__test__/config-runtime")
    config_path = case.home / "config/gateway.jsonc"
    document = read_jsonc_object(config_path)
    document.setdefault("settings", {}).setdefault("gateway", {}).setdefault(
        "features", {},
    ).setdefault("session_catalog", {}).setdefault("sync", {})["max_concurrency"] = 3
    started = time.monotonic()
    config_path.write_text(json.dumps(document) + "\n", encoding="utf-8")
    observed = []
    deadline = started + 15
    while time.monotonic() < deadline:
        status = case.read("/api/gateway/config/reload-status")
        observed.append(status)
        if status["last_error"]:
            break
        time.sleep(0.05)
    else:
        raise AssertionError(f"Gateway 配置故障未结算: {observed}")
    elapsed_ms = (time.monotonic() - started) * 1000
    after = case.state()
    runtime = case.read("/__test__/config-runtime")
    events = case.read("/api/gateway/config/events")["events"]
    (case.artifacts / "settlement.json").write_text(json.dumps({
        "scenario": scenario, "elapsed_ms": elapsed_ms, "before": before, "after": after,
        "runtime_before": runtime_before, "runtime": runtime, "status": observed, "events": events,
    }, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    active, = after["active"]
    pending, = after["pending"]
    assert not status["healthy"]
    assert runtime["pid"] == runtime_before["pid"]
    assert [event["apply_id"] for event in events] == [
        journal["apply_id"] for journal in after["journals"]
        if journal["state"] in {"committed", "compensated"}
    ]
    if scenario in {"confirmation_loss", "postcommit_cleanup"}:
        assert active["active_revision"] > before["active"][0]["active_revision"]
        assert active["candidate_id"] == pending["candidate_id"]
        assert active["promoted_apply_id"] == pending["last_apply_id"]
        assert pending["state"] == status["state"] == "active"
        assert [journal["state"] for journal in after["journals"]] == ["committed"]
        assert after["claim"] == []
        assert [event["result"] for event in events] == ["applied"]
        assert runtime["owner_revision"] == runtime["runtime_revision"] == active["effective_digest"]
        assert runtime["health"]["details"]["max_concurrency"] == 3
        assert ("确认丢失" if scenario == "confirmation_loss" else "资源释放失败") in status["last_error"]
    else:
        assert after["active"] == before["active"]
        assert runtime["owner_revision"] == runtime_before["owner_revision"]
        if scenario == "precommit":
            assert pending["state"] == status["state"] == "conflict"
            assert [journal["state"] for journal in after["journals"]] == ["compensated"]
            assert [event["result"] for event in events] == ["conflict"]
            assert after["claim"] == []
            assert runtime == runtime_before
        else:
            claim, = after["claim"]
            assert claim["owner"] == "gateway-config-recovery-test"
            assert claim["apply_id"] == pending["last_apply_id"]
            assert pending["state"] == "applying"
            assert {journal["state"] for journal in after["journals"]} == {"recovery_required", "applying"}
            assert events == []
            assert runtime["health"]["details"]["max_concurrency"] == 3
            assert "尚无法核实" in status["last_error"]
