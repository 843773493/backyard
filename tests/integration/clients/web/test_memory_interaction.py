"""完整 Workbench 与真实双 Gateway 的个人记忆成本，模型 HTTP 按请求身份回放。"""

import asyncio
import json
import math
import os
import shutil
import subprocess
import time
from pathlib import Path

import commentjson
import psutil
import pytest

from tests.harness.python.run_context import TestRunContext
from tests.harness.python.web_workbench import (
    web_workbench_assets as web_workbench_assets,  # noqa: PLC0414
)
from tests.integration.clients.web.test_basic_chat_tool_loop import (
    chat_loop_web_assets as chat_loop_web_assets,  # noqa: PLC0414
)
from tests.integration.gateway.test_memory_observation import _pair, _select, _write
from tests.support import target_gateway_network as network_module
from tests.support.model_stream.config import model_stream_replay
from tests.support.paths import chromium_temporary_environment
from tests.support.ports import integration_ports_for_file
from tests.support.processes.gateway import LOCAL_TOKEN_HEADERS

_MEMORY = "/api/gateway/agent-memory"


def delayed_gateway():
    app = network_module.create_gateway_app()

    async def delayed(scope, receive, send):
        async def forward(message):
            if message["type"] == "http.response.body" and message.get("body"):
                await asyncio.sleep(0.35)
            await send(message)
        await app(scope, receive, forward if scope.get("path") == _MEMORY + "/events" else send)

    return delayed


@pytest.fixture
def memory_replay(request):
    context = TestRunContext.from_test_file(request.path).prepare()
    with model_stream_replay(context.artifacts_dir, runtime_root=context.runtime_root_for_node(request.node.nodeid),
                             business_assertion="personal-memory-interaction") as replay:
        yield replay


@pytest.fixture
def memory_network(request, integration_workspace_config_path, chat_loop_web_assets, monkeypatch, memory_replay):
    replay = memory_replay
    endpoint = f"http://127.0.0.1:{integration_ports_for_file(request.path).port(10)}/v1"
    config_path = Path(integration_workspace_config_path)
    config = commentjson.loads(config_path.read_text())
    config["profiles"]["provider.primary"]["settings"]["model_options"].update(
        endpoint=endpoint, api_key="${BACKYARD_TEST_MODEL_API_KEY}", custom_llm_provider="openai",
    )
    llm = config["settings"]["workspace"]["llm"]
    llm["providers"]["primary"]["models"]["default"]["model"] = "browser-chat-tool-loop-stub"
    llm["model_plans"]["default"]["fallbacks"] = []
    config_path.write_text(json.dumps(config, ensure_ascii=False))
    monkeypatch.setenv("BACKYARD_WEB_ASSETS", str(chat_loop_web_assets))
    monkeypatch.setenv("BACKYARD_RUNTIME_CONTROL_TOKEN", LOCAL_TOKEN_HEADERS["X-Local-Token"])
    monkeypatch.setenv("LITELLM_LOCAL_MODEL_COST_MAP", "true")
    launch_backend = network_module.start_backend_process
    launch_gateway = network_module.start_gateway_process
    def backend(**options):
        if options["log_name"] == "backend-a":
            options["asgi_app"] = "tests.support.e2e_control.backend_app:app"
            options["env_overrides"].update(replay.environment, BACKYARD_TEST_MODEL_API_KEY="local-replay")
        return launch_backend(**options)

    def gateway(**options):
        if options["artifacts_dir"].name == "gateway-b":
            options["asgi_app"] = f"{__name__}:delayed_gateway"
        return launch_gateway(**options)

    monkeypatch.setattr(network_module, "start_backend_process", backend)
    monkeypatch.setattr(network_module, "start_gateway_process", gateway)
    return request.getfixturevalue("target_gateway_network"), replay, endpoint + "/chat/completions"


def _counts(network):
    return {role: [r["path"] for line in network.observation_paths[role].read_text().splitlines()
                   if (r := json.loads(line))["path"].startswith(_MEMORY)] for role in ("gateway-a", "gateway-b")}


def _summary(rows):
    result = {}
    for key in ("api_ms", "interactive_ms", "provider_ms"):
        values = sorted(r[key] for r in rows if r["sample"])
        result[key] = {"p50": values[math.ceil(len(values) / 2) - 1],
                       "p95": values[math.ceil(len(values) * .95) - 1], "max": values[-1]}
    return result


def test_personal_memory_interaction(memory_network):
    network, replay, endpoint = memory_network
    artifacts = network.context.artifacts_dir
    local = network.clients[0]
    selection = _pair(network)
    gateway = network.gateway_ids[0]
    topology = json.loads((artifacts / "topology.json").read_text())
    owners = [psutil.Process(pid) for pid in (*topology["backend_pids"],
              *(e["pid"] for e in network.gateway_history if e["action"] == "started"))]

    def usage():
        return {p.pid: {"rss": p.memory_info().rss, "writes": p.io_counters().write_bytes} for p in owners}

    for client, identity, label in zip(network.clients, network.gateway_ids, ("local", "remote"), strict=True):
        for index in range(32):
            _write(client, identity, f"benchmark-{label}-{index:02} " + "x" * 320)
    for mode, count in (("off", 1), ("local", 1), ("remote", 1), ("parallel", 2)):
        _select(local, selection if mode in ("remote", "parallel") else None, enabled=mode != "off")
        headers = {"X-Backyard-Target-Gateway-Id": gateway, "X-Backyard-Workspace-Id": network.workspace_id}
        sessions = [local.post("/api/v1/sessions", headers=headers, json={"agent_id": "default"})
                    .raise_for_status().json()["data"] for _ in range(count)]
        case = {"base": str(local.base_url), "gateway": gateway, "workspace": network.workspace_id,
                "sessions": sessions, "mode": mode, "artifacts": str(artifacts), "endpoint": endpoint}
        initial = usage()
        before = _counts(network)
        offset = time.time() - time.monotonic()
        with chromium_temporary_environment(network.context.runtime_root_for_node(mode) / "chromium") as tmp:
            proc = subprocess.run(["bun", "tests/integration/clients/web/memory_interaction.mjs"], timeout=480,
                capture_output=True, text=True, check=False, env={
                    **os.environ, **tmp, **replay.environment, "BACKYARD_MEMORY_CASE": json.dumps(case),
                    "PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH": os.getenv("PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH") or shutil.which("chromium"),
                })
        (artifacts / f"{mode}.log").write_text(proc.stdout + proc.stderr)
        assert proc.returncode == 0, proc.stderr
        after = _counts(network)
        rows = [json.loads(line) for line in proc.stdout.splitlines()]
        assert len(rows) == count * 21 and len({r["request_id"] for r in rows}) == len(rows)
        arrivals = {e["operation_id"]: e["at"] for e in replay.control.events if e["phase"] == "model.request_received"}
        for row in rows:
            call = row["call"]
            row["provider_ms"] = (arrivals[call] + offset) * 1000 - row["start_ms"]
            assert 0 < row["provider_ms"] < row["interactive_ms"]
            wire = json.loads((replay.artifacts / f"{call}.json").read_text())
            text = json.dumps(wire["request"]["messages"])
            assert text.count("benchmark-local-") == (32 if mode == "local" else 0)
            assert text.count("benchmark-remote-") == (32 if mode in ("remote", "parallel") else 0)
        (artifacts / f"{mode}.json").write_text(json.dumps({
            "samples": rows, "summary": _summary(rows), "before": before, "after": after,
            "initial": initial, "final": usage(),
        }, indent=2))
        for role, paths in after.items():
            new = paths[len(before[role]):]
            assert not new or (not before[role].count(_MEMORY + "/events") and new == [_MEMORY + "/events"])
